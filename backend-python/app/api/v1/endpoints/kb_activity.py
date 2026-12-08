"""知识库活动日志（audit_logs 读侧）—— 阶段 B3。

## 迁移范围

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | /api/v1/knowledge-bases/{id}/activity | 该知识库的审计事件流（游标分页） |

## 契约对齐依据

对照 契约定义（ListKnowledgeBaseActivity / parseAuditCursor /
auditLogListResponse）、契约定义（List）、
数据类型契约（AuditLog）、
路由契约（`RegisterKnowledgeBaseActivityRoutes`）。

- 门禁（三层，缺一不可）：
  1. `g.OwnedKBOrAdmin()` + `KBAccessRead("id")` —— KB 必须可读；
  2. **KB 必须属于调用者自己的租户** —— 共享 KB 的活动日志对借入方不可见
     （Go 原文：`knowledge base activity is only available in the owner workspace`）；
  3. **调用者必须是该 KB 的创建者，或 Admin+** —— 普通 Contributor 即使能读
     KB 内容，也看不到其活动流。这一条常被忽略，但它限制了"谁能审计谁"。
- 响应：`{"success": true, "data": [...], "next_cursor": n}`；游标是**该页最后一条的 id**，
  空页时为 0。下一页把它当 `after_id` 传入（`id < after_id`，即向前翻旧记录）。
- 过滤：action / outcome / actor 三个精确匹配；强制 `scope_type='knowledge_base'`
  且 `scope_id=:kb_id`（只看这个 KB 的事件）。
- 默认 limit=50，上限 `auditLogListLimitMax`。

## 为什么这个端点在只读范围内仍然安全

它只 SELECT，不写审计表。D3 要求"审计只由 Python 写一次"，那是**写**侧的约束；
本端点不参与写入，读它不会造成双写。
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.gotime import go_time
from app.core.exceptions import forbidden, not_found
from app.db.session import get_session
from app.middleware.auth import AuthPrincipal, get_principal
from app.services.auth_service import ROLE_ADMIN, ROLE_LEVEL
from app.services.kb_authorization import (
    KBAccessDenied,
    KBAccessNotFound,
    resolve_kb_access,
)

router = APIRouter(prefix="/knowledge-bases", tags=["知识库"])

DEFAULT_LIMIT = 50
MAX_LIMIT = 100


def _iso(value: Any) -> str | None:
    """Go RFC3339Nano 对齐（时区偏移 + 裁尾零），见 app/core/gotime.py。"""
    return go_time(value)


def _json_col(value: Any) -> Any:
    if value is None:
        return {}
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return {}
    return {}


def _to_audit_log(row: Any) -> dict[str, Any]:
    """对齐 types.AuditLog 的 JSON 形态（字段全量、无 omitempty）。"""
    return {
        "id": int(row["id"]),
        "tenant_id": int(row["tenant_id"]),
        "actor_user_id": row["actor_user_id"] or "",
        "actor_role": row["actor_role"] or "",
        "action": row["action"],
        "scope_type": row["scope_type"] or "",
        "scope_id": row["scope_id"] or "",
        "target_type": row["target_type"] or "",
        "target_id": row["target_id"] or "",
        "target_user_id": row["target_user_id"] or "",
        "request_path": row["request_path"] or "",
        "request_method": row["request_method"] or "",
        "outcome": row["outcome"] or "success",
        "details": _json_col(row["details"]),
        "created_at": _iso(row["created_at"]),
    }


@router.get("/{kb_id}/activity", summary="知识库活动日志")
async def list_kb_activity(
    kb_id: str,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
    after_id: int = Query(default=0, ge=0, description="游标：返回 id 小于此值的记录"),
    limit: int = Query(default=DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
    action: str = Query(default=""),
    outcome: str = Query(default=""),
    actor: str = Query(default=""),
) -> dict[str, Any]:
    try:
        kb = await resolve_kb_access(session, principal, kb_id, required_role="viewer")
    except KBAccessNotFound:
        raise not_found("knowledge base not found") from None
    except KBAccessDenied:
        raise forbidden("access denied") from None

    # 门禁 2：只允许 KB 归属租户查看自己的活动流（共享 KB 对借入方不可见）
    if int(kb["tenant_id"]) != int(principal.tenant_id):
        raise forbidden("knowledge base activity is only available in the owner workspace")

    # 门禁 3：必须是创建者本人，或 Admin+
    creator_id = kb.get("creator_id") or ""
    is_admin = ROLE_LEVEL.get(principal.role or "", 0) >= ROLE_LEVEL[ROLE_ADMIN]
    if creator_id != principal.user["id"] and not is_admin:
        raise forbidden("knowledge base activity requires creator or admin access")

    where = [
        "tenant_id = :tenant_id",
        "scope_type = 'knowledge_base'",
        "scope_id = :kb_id",
    ]
    params: dict[str, Any] = {"tenant_id": int(kb["tenant_id"]), "kb_id": kb_id}
    if after_id > 0:
        where.append("id < :after_id")
        params["after_id"] = after_id
    if action:
        where.append("action = :action")
        params["action"] = action
    if outcome:
        where.append("outcome = :outcome")
        params["outcome"] = outcome
    if actor:
        where.append("actor_user_id = :actor")
        params["actor"] = actor

    rows = (
        await session.execute(
            text(
                "SELECT id, tenant_id, actor_user_id, actor_role, action, scope_type, "
                "scope_id, target_type, target_id, target_user_id, request_path, "
                "request_method, outcome, details, created_at FROM audit_logs "
                f"WHERE {' AND '.join(where)} ORDER BY id DESC LIMIT :limit"
            ),
            {**params, "limit": limit},
        )
    ).mappings().all()

    entries = [_to_audit_log(r) for r in rows]
    next_cursor = entries[-1]["id"] if entries else 0

    return {"success": True, "data": entries, "next_cursor": next_cursor}


__all__ = ["router"]
