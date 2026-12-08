"""KB move 服务（M2-08 批次 1 分项 A：OD-1 move/delete 共同锁协议编排层）。

任务书 §4.5.4（R-2）：本模块编排「取锁 -> 锁后状态复核 -> UPDATE knowledge_base_id」，
复用 kb_delete_repo 的锁原语。拒绝语义统一为 KBMoveRejected（HTTP 409 Conflict +
明确 code），不得静默跳过或部分提交。

不变量（§4.5）：
- I-1  全系统「KB 行锁 -> knowledge 行锁」单向顺序；两 KB 锁按 kb_id 升序（防 ABBA）。
- I-7  行锁 ≠ 业务状态安全：锁后必须二次读行内容复核 deleted_at。
- move 拒绝语义：源已删 -> KB_DELETE_IN_PROGRESS；目标已删 -> KB_MOVE_TARGET_DELETED。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.repositories.kb_delete_repo import (
    lock_kb_rows_ordered,
    lock_knowledge_rows,
    set_lock_timeout_sql,
)
from app.repositories import kb_move_repo as move_repo

logger = get_logger(__name__)

# 拒绝错误码（§4.5.3 拒绝语义契约）
CODE_KB_MOVE_TARGET_DELETED = "KB_MOVE_TARGET_DELETED"
CODE_KB_DELETE_IN_PROGRESS = "KB_DELETE_IN_PROGRESS"
CODE_KB_MOVE_KB_MISSING = "KB_MOVE_KB_MISSING"
CODE_KB_MOVE_KNOWLEDGE_DELETED = "KB_MOVE_KNOWLEDGE_DELETED"

# HTTP 状态（本批 Go 端点不改，隔离测试经 Python 侧服务形态覆盖）
HTTP_CONFLICT = 409


class KBMoveRejected(Exception):
    """move 被状态复核拒绝（上层映射 409 Conflict + code + 统一信封）。"""

    def __init__(self, code: str, reason: str) -> None:
        super().__init__(f"{code}: {reason}")
        self.code = code
        self.reason = reason
        self.http_status = HTTP_CONFLICT


@dataclass
class KBMoveOutcome:
    """move 成功结果。"""

    knowledge_id: str
    source_kb_id: str
    target_kb_id: str
    knowledge_rows_moved: int = 0
    embedding_rows_moved: int = 0


async def move_knowledge(
    session: AsyncSession,
    *,
    tenant_id: int,
    knowledge_id: str,
    source_kb_id: str,
    target_kb_id: str,
) -> KBMoveOutcome:
    """move knowledge 主链（调用方负责在事务内编排 commit/rollback）。

    顺序：
    1. SET LOCAL lock_timeout（防悬挂，I-3）；
    2. 锁源/目标 KB 行（按 kb_id 升序，防 ABBA）；
    3. 锁后状态复核源/目标 deleted_at（I-7）；
    4. 锁 knowledge 行（KB 行锁之后，I-1）；
    5. 复核 knowledge 未软删；
    6. UPDATE knowledges.knowledge_base_id + embeddings.knowledge_base_id。

    任一状态复核不满足 -> 抛 KBMoveRejected，调用方回滚（绝不部分提交）。
    """
    # 1. 锁超时（必须在取锁前、同一事务内）
    await session.execute(set_lock_timeout_sql())

    # 2. KB 行锁（升序）
    kb_rows = await lock_kb_rows_ordered(session, [source_kb_id, target_kb_id])
    src = kb_rows.get(source_kb_id)
    tgt = kb_rows.get(target_kb_id)

    # 3. 锁后状态复核（源/目标）
    verdict = move_repo.check_kb_move_result(src, tgt)
    if verdict == move_repo.MOVE_STATE_KB_MISSING:
        raise KBMoveRejected(CODE_KB_MOVE_KB_MISSING, "source or target KB not found")
    if verdict == move_repo.MOVE_STATE_SOURCE_DELETED:
        raise KBMoveRejected(CODE_KB_DELETE_IN_PROGRESS, "source KB is being deleted")
    if verdict == move_repo.MOVE_STATE_TARGET_DELETED:
        raise KBMoveRejected(CODE_KB_MOVE_TARGET_DELETED, "target KB is deleted")

    # 4. knowledge 行锁
    krows = await lock_knowledge_rows(session, tenant_id, [knowledge_id])
    if not krows or krows[0].get("deleted_at") is not None:
        raise KBMoveRejected(CODE_KB_MOVE_KNOWLEDGE_DELETED, "knowledge is deleted")

    # 5. UPDATE 归属
    k_moved = await move_repo.update_knowledge_base_id(
        session, tenant_id=tenant_id, knowledge_id=knowledge_id, target_kb_id=target_kb_id
    )
    e_moved = await move_repo.update_embeddings_kb_id(
        session, knowledge_id=knowledge_id, target_kb_id=target_kb_id
    )
    logger.info(
        "kb move applied",
        extra={
            "knowledge_id": knowledge_id,
            "source_kb_id": source_kb_id,
            "target_kb_id": target_kb_id,
            "knowledge_rows_moved": k_moved,
            "embedding_rows_moved": e_moved,
        },
    )
    return KBMoveOutcome(
        knowledge_id=knowledge_id,
        source_kb_id=source_kb_id,
        target_kb_id=target_kb_id,
        knowledge_rows_moved=k_moved,
        embedding_rows_moved=e_moved,
    )