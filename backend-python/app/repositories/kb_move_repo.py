"""KB move 仓储（M2-08 批次 1 分项 A：OD-1 move/delete 共同锁协议承接层）。

任务书 §4.5.4（R-2）：move 的「源/目标 KB 锁 + 锁后状态复核 + UPDATE
knowledge_base_id」由本模块承接，与 kb_delete_repo.py 共享同一「KB 行锁 ->
knowledge 行锁」单向顺序，避免两套锁实现漂移。

重复使用 kb_delete_repo 的锁原语（lock_kb_rows_ordered / lock_knowledge_rows），
本模块只负责 move 特有的：状态判定、knowledge 行归属更新、embeddings 归属同步。
"""
from __future__ import annotations

from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

# 业务状态校验结果码（供 service 映射 409 + code）
MOVE_STATE_OK = "ok"
MOVE_STATE_SOURCE_DELETED = "source_deleted"
MOVE_STATE_TARGET_DELETED = "target_deleted"
MOVE_STATE_KNOWLEDGE_DELETED = "knowledge_deleted"
MOVE_STATE_KB_MISSING = "kb_missing"


def check_kb_deleted(row: dict[str, Any] | None) -> bool:
    """软删判定：deleted_at IS NOT NULL 视为已删除（§4.5.4）。"""
    return row is None or row.get("deleted_at") is not None


def check_kb_move_result(
    source_row: dict[str, Any] | None,
    target_row: dict[str, Any] | None,
) -> str:
    """锁后状态复核：源/目标 KB 任一已软删即拒绝（不变量 I-7）。"""
    if source_row is None or target_row is None:
        return MOVE_STATE_KB_MISSING
    if check_kb_deleted(source_row):
        return MOVE_STATE_SOURCE_DELETED
    if check_kb_deleted(target_row):
        return MOVE_STATE_TARGET_DELETED
    return MOVE_STATE_OK


async def update_knowledge_base_id(
    session: AsyncSession, *, tenant_id: int, knowledge_id: str, target_kb_id: str
) -> int:
    """UPDATE knowledges.knowledge_base_id（仅未软删行），返回受影响行数。"""
    result = await session.execute(
        text(
            "UPDATE knowledges SET knowledge_base_id = :target "
            "WHERE tenant_id = :t AND id = :kid AND deleted_at IS NULL"
        ),
        {"target": target_kb_id, "t": tenant_id, "kid": knowledge_id},
    )
    return result.rowcount or 0


async def update_embeddings_kb_id(
    session: AsyncSession, *, knowledge_id: str, target_kb_id: str
) -> int:
    """同步 embeddings.knowledge_base_id（对齐契约 postgres MoveKnowledgeIndices）。"""
    result = await session.execute(
        text(
            "UPDATE embeddings SET knowledge_base_id = :target, tag_id = '' "
            "WHERE knowledge_id = :kid"
        ),
        {"target": target_kb_id, "kid": knowledge_id},
    )
    return result.rowcount or 0


async def get_knowledge_kb(
    session: AsyncSession, *, tenant_id: int, knowledge_id: str
) -> str | None:
    """读 knowledge 当前归属 KB（软删过滤；已删返回 None）。"""
    row = (
        await session.execute(
            text(
                "SELECT knowledge_base_id FROM knowledges "
                "WHERE tenant_id = :t AND id = :kid AND deleted_at IS NULL"
            ),
            {"t": tenant_id, "kid": knowledge_id},
        )
    ).first()
    return str(row[0]) if row and row[0] else None