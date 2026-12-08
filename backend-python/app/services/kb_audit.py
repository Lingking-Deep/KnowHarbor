"""知识库活动审计写入（对齐契约 recordKBActivity）。

## 为什么需要单独一层

契约层的 `recordKBActivity` 会在**每次 KB 内容写操作**后往 `audit_logs` 落一行，
`/knowledge-bases/{id}/activity` 端点直接读这张表。阶段 C 让 Python 接管写操作，
若不同时接管审计写入，切换后「活动流」会突然变空 —— 这是功能倒退，
不是"暂未迁移"。

## 与 契约层的语义对齐点

1. **目标字段**：`target_type` / `target_id` 由调用方给（如
   `knowledge_tag` / tag_id），不是从 ctx 推导；
2. **scope 字段**：`scope_type='kb'`、`scope_id=<kb_id>` —— 这是
   `/knowledge-bases/{id}/activity` 的过滤键，写错则活动流查不到；
3. **outcome 缺省为 `success`**（Go 亦然）；
4. **details 只在非空时写 JSON**（Go：`if len(activityDetails) > 0`）；
5. **actor_role 只在 actor 非空时填**（Go：`if actorID != ""`）。

## 刻意不实现的部分

Go 还会往 details 里塞 `api_key_id` / `agent_session_id` / `task_id` 等
上下文派生字段。这些依赖 契约层的 context 值（API key 元数据、Agent 会话、
异步任务元信息），Python 侧当前没有对应来源。不硬编码空值 —— 那会让
审计里出现"有键但无意义"的噪声。缺口记入 `remaining-endpoints.md`。
"""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger

logger = get_logger(__name__)


async def record_kb_activity(
    session: AsyncSession,
    *,
    tenant_id: int,
    kb_id: str,
    action: str,
    target_type: str,
    target_id: str,
    outcome: str = "success",
    details: dict[str, Any] | None = None,
    actor_user_id: str = "",
    actor_role: str = "",
) -> None:
    """写一行 KB 活动审计。

    审计失败**不阻断业务**（契约侧 `_ = audit.Log(...)` 忽略返回值）——
    活动流缺失是可见的功能退化，但不应让已经成功的写操作整体回滚。
    因此这里吞掉异常并只记日志。
    """
    if not kb_id or not action or int(tenant_id or 0) <= 0:
        return

    payload = dict(details or {})
    detail_json = json.dumps(payload, ensure_ascii=False) if payload else "{}"

    try:
        await session.execute(
            text(
                "INSERT INTO audit_logs ("
                "tenant_id, actor_user_id, actor_role, action, target_type, target_id, "
                "outcome, details, scope_type, scope_id"
                ") VALUES ("
                ":tenant_id, :actor_user_id, :actor_role, :action, :target_type, :target_id, "
                ":outcome, CAST(:details AS jsonb), 'kb', :scope_id"
                ")"
            ),
            {
                "tenant_id": int(tenant_id),
                "actor_user_id": actor_user_id or "",
                "actor_role": actor_role if actor_user_id else "",
                "action": action,
                "target_type": target_type,
                "target_id": target_id,
                "outcome": outcome or "success",
                "details": detail_json,
                "scope_id": kb_id,
            },
        )
    except Exception as exc:  # noqa: BLE001 - 审计失败不阻断业务（对齐契约）
        logger.warning(
            "kb activity audit write failed",
            extra={
                "kb_id": kb_id,
                "action": action,
                "exception_type": type(exc).__name__,
            },
        )
