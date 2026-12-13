"""会话与消息只读端点 —— 阶段 B3。

## 迁移范围

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | /api/v1/sessions | 当前空间的会话列表（分页 / 关键字 / 来源筛选） |
| GET | /api/v1/sessions/{id} | 会话详情 |
| GET | /api/v1/messages/{session_id}/load | 会话内消息列表 |

写操作（POST/PUT/DELETE 会话、clear、pin、stream、fork 等）仍由 Go 处理。

## 契约对齐依据

对照 契约定义（GetSession / GetSessionsByTenant）、
数据类型契约（Session / SessionListItem）、
路由契约（RegisterCoreSessionRoutes / RegisterCoreMessageRoutes）。

- 门禁：`g.Viewer()`（会话列表/详情）+ `apiKeyChat` 能力。本模块用
  `principal.tenant_id` 强制租户过滤，并额外按 `user_id` 收窄 ——
  契约层的会话列表**只返回调用者自己的会话**（`ListSessions` 内部按
  user_id 过滤），不是"整个租户所有会话"，这是容易搞错的点；
- 列表是**扁平分页**：`{"success","data","total","page","page_size"}`；
- 列表排序：置顶优先（is_pinned DESC），随后 pinned_at DESC、updated_at DESC
  —— 与 `idx_sessions_tenant_user_pin` 索引的定义完全一致；
- `kind` 只接受空串或 `assistant`；其它值 → 400 `invalid session kind`。

## 字段对齐说明

`Session` 有多个 `json:"-"` 字段（sandbox_config_tenant_id / fork_bootstrap），
**不能**出现在响应里。带 `omitempty` 的字段（user_id / owner_auth_source /
pinned_at / last_request_state / sandbox_config_id / host_workspace_dir /
parent_session_id / forked_from_message_id / im_*）在有值时才输出。

`last_request_state` 映射到数据库的 `agent_config` 列（契约定义注释明确说明
这是为了避免新增迁移而复用旧列），因此读 `agent_config`。

## 为什么不实现 SSE / fork / pin

这些端点要么是写操作（pin / fork / stop），要么是长连接流式响应（stream /
continue-stream）。后者属阶段 D 的验证对象，不在 B 的口径内；即使实现也只算
一个"路由数"，却会引入最长的 bug 半径，不做。
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.gotime import go_time
from app.core.exceptions import bad_request, not_found
from app.db.session import get_session
from app.middleware.auth import AuthPrincipal, get_principal

router = APIRouter(tags=["会话"])

DEFAULT_PAGE = 1
DEFAULT_PAGE_SIZE = 20
MAX_PAGE_SIZE = 100

# 对齐 types.IsValidSessionKind：空串（普通会话）或 assistant
_VALID_SESSION_KINDS = frozenset({"", "assistant"})

_SESSION_COLUMNS = """
    id, title, description, tenant_id, kind, user_id, owner_auth_source,
    is_pinned, pinned_at, agent_config, sandbox_config_id, host_workspace_dir,
    parent_session_id, forked_from_message_id, created_at, updated_at
"""

_MESSAGE_COLUMNS = """
    id, request_id, session_id, role, content, knowledge_references, agent_steps,
    is_completed, created_at, updated_at, mentioned_items, is_fallback,
    agent_duration_ms, knowledge_id, images, channel, rendered_content,
    attachments, agent_id, agent_tenant_id, model_id, execution_context,
    artifacts, usage, run_state
"""


def _iso(value: Any) -> str | None:
    """Go RFC3339Nano 对齐（时区偏移 + 裁尾零），见 app/core/gotime.py。"""
    return go_time(value)


def _json_col(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def _to_session(row: Any, *, with_im: bool = False) -> dict[str, Any]:
    """对齐 types.Session 的 JSON 形态（含 omitempty 规则）。"""
    payload: dict[str, Any] = {
        "id": row["id"],
        "title": row["title"] or "",
        "description": row["description"] or "",
        "tenant_id": int(row["tenant_id"]),
        "kind": row["kind"] or "",
        "is_pinned": bool(row["is_pinned"]),
        "created_at": _iso(row["created_at"]),
        "updated_at": _iso(row["updated_at"]),
        "deleted_at": None,
    }
    if row["user_id"]:
        payload["user_id"] = row["user_id"]
    if row["owner_auth_source"]:
        payload["owner_auth_source"] = row["owner_auth_source"]
    if row["pinned_at"] is not None:
        payload["pinned_at"] = _iso(row["pinned_at"])
    # Go 把 last_request_state 存在旧列 agent_config 上（避免新增迁移）
    state = _json_col(row["agent_config"])
    if state is not None:
        payload["last_request_state"] = state
    if row["sandbox_config_id"]:
        payload["sandbox_config_id"] = row["sandbox_config_id"]
    if row["host_workspace_dir"]:
        payload["host_workspace_dir"] = row["host_workspace_dir"]
    if row["parent_session_id"]:
        payload["parent_session_id"] = row["parent_session_id"]
    if row["forked_from_message_id"]:
        payload["forked_from_message_id"] = row["forked_from_message_id"]
    if with_im:
        for col in ("im_platform", "im_chat_id", "im_thread_id", "im_user_id", "im_agent_id", "im_channel_id"):
            if col in row and row[col]:
                payload[col] = row[col]
    return payload


def _to_message(row: Any) -> dict[str, Any]:
    """对齐 types.Message 的 JSON 形态。

    ## 三类字段的处理规则（逐条对应 Go struct tag）

    **A. `json:"-"` —— 绝不输出**（早期版本把它们都输出了，属真实契约偏差）：
      - `rendered_content`：含完整 RAG 上下文，体积巨大且属内部数据，
        Go 故意不返回（实测 Go 响应里没有该键，Python 却输出了整段
        "## Reference materials..." 文本）
      - `agent_tenant_id`：共享智能体的源租户 id，跨租户信息，不暴露
      - `execution_context`：本轮请求的非敏感作用域快照，仅供服务端
        后续生成追问，不返回前端

    **B. 无 omitempty 且必须始终出现**：
      - `knowledge_references`（References）：Go 输出 `[]` 或数组，永不为 null
      - `deleted_at`：Go 输出 `null`（gorm.DeletedAt 的 JSON 形态）

    **C. 带 omitempty —— 零值必须整键消失**：
      `agent_steps` / `mentioned_items` / `images` / `attachments` /
      `artifacts` / `run_state` / `is_fallback` / `agent_duration_ms` /
      `usage` / `channel` / `agent_id` / `model_id` / `knowledge_id`。
      注意 契约层的 omitempty 对 bool 是"false 即省略"、对 int 是"0 即省略"、
      对 slice/map 是"len==0 即省略"、对指针是"nil 即省略"。
      早期版本把这些全部按零值输出（`"is_fallback": false` 等），
      必须逐一按 omitempty 规则剔除。
    """
    payload: dict[str, Any] = {
        "id": row["id"],
        "session_id": row["session_id"],
        "request_id": row["request_id"],
        "content": row["content"],
        "role": row["role"],
        # References 无 omitempty：nil slice 序列化为 []（不是 null）
        "knowledge_references": _json_col(row["knowledge_references"]) or [],
        "is_completed": bool(row["is_completed"]),
        "created_at": _iso(row["created_at"]),
        "updated_at": _iso(row["updated_at"]),
        # gorm.DeletedAt 的 JSON：未删除时为 null
        "deleted_at": None,
    }

    # --- C 类：omitempty，零值整键消失 ---
    agent_steps = _json_col(row["agent_steps"])
    if agent_steps:
        payload["agent_steps"] = agent_steps

    mentioned_items = _json_col(row["mentioned_items"])
    if mentioned_items:
        payload["mentioned_items"] = mentioned_items

    images = _json_col(row["images"])
    if images:
        payload["images"] = images

    attachments = _json_col(row["attachments"])
    if attachments:
        payload["attachments"] = attachments

    artifacts = _json_col(row["artifacts"])
    if artifacts:
        payload["artifacts"] = artifacts

    if row["run_state"]:
        payload["run_state"] = row["run_state"]
    if bool(row["is_fallback"]):
        payload["is_fallback"] = True
    if int(row["agent_duration_ms"] or 0):
        payload["agent_duration_ms"] = int(row["agent_duration_ms"])

    usage = _json_col(row["usage"])
    if usage is not None:
        payload["usage"] = usage

    if row["channel"]:
        payload["channel"] = row["channel"]
    if row["agent_id"]:
        payload["agent_id"] = row["agent_id"]
    if row["model_id"]:
        payload["model_id"] = row["model_id"]
    if row["knowledge_id"]:
        payload["knowledge_id"] = row["knowledge_id"]

    return payload


@router.get("/sessions", summary="会话列表")
async def list_sessions(
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
    page: int = Query(default=DEFAULT_PAGE, ge=1),
    page_size: int = Query(default=DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE),
    kind: str = Query(default=""),
    keyword: str = Query(default=""),
    source: str = Query(default=""),
) -> dict[str, Any]:
    if kind not in _VALID_SESSION_KINDS:
        raise bad_request("invalid session kind")

    user_id = principal.user["id"]
    tenant_id = int(principal.tenant_id)

    # 关键：契约层的会话列表只返回「调用者自己的」会话，不是整个租户的。
    where = [
        "tenant_id = :tenant_id",
        "user_id = :user_id",
        "kind = :kind",
        "deleted_at IS NULL",
    ]
    params: dict[str, Any] = {"tenant_id": tenant_id, "user_id": user_id, "kind": kind}
    if keyword:
        where.append("title ILIKE :kw")
        params["kw"] = f"%{keyword}%"

    where_sql = " AND ".join(where)
    total = (
        await session.execute(
            text(f"SELECT count(*) FROM sessions WHERE {where_sql}"), params
        )
    ).scalar_one()

    rows = (
        await session.execute(
            text(
                f"SELECT {_SESSION_COLUMNS} FROM sessions WHERE {where_sql} "
                # 排序与 idx_sessions_tenant_user_pin 索引定义一致
                "ORDER BY is_pinned DESC, pinned_at DESC NULLS LAST, updated_at DESC "
                "LIMIT :limit OFFSET :offset"
            ),
            {**params, "limit": page_size, "offset": (page - 1) * page_size},
        )
    ).mappings().all()

    return {
        "success": True,
        "data": [_to_session(r) for r in rows],
        "total": int(total),
        "page": page,
        "page_size": page_size,
    }


@router.get("/sessions/{session_id}", summary="会话详情")
async def get_session_detail(
    session_id: str,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    if not session_id:
        raise bad_request("invalid session id")

    row = (
        await session.execute(
            text(
                f"SELECT {_SESSION_COLUMNS} FROM sessions "
                "WHERE id = :id AND tenant_id = :tenant_id "
                "AND user_id = :user_id AND deleted_at IS NULL LIMIT 1"
            ),
            {
                "id": session_id,
                "tenant_id": int(principal.tenant_id),
                "user_id": principal.user["id"],
            },
        )
    ).mappings().first()

    if row is None:
        # 跨租户 / 他人的会话 / 不存在，统一 404，避免探测
        raise not_found("session not found")

    return {"success": True, "data": _to_session(row)}


@router.delete("/sessions/{session_id}", summary="删除会话（软删，级联软删消息）")
async def delete_session(
    session_id: str,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """删除会话 —— 前端左栏每条的垃圾桶按钮调用。

    ## 为什么必须有这个端点

    前端此前只在 localStorage 里把条目过滤掉，数据库记录原封不动；
    而页面挂载时 `syncConversationsFromServer()` 会以数据库为准补齐缺失项，
    于是「删掉的对话刷新后又回来」。删除必须落到库里才算删掉。

    ## 口径

    - 只允许删调用者自己的会话（`tenant_id` + `user_id` 双重收窄）；
      他人会话 / 跨租户 / 不存在，统一 404，避免探测；
    - **软删除**（`deleted_at = now()`），与 kb_members / documents 的删除口径一致。
      会话列表与历史消息查询都带 `deleted_at IS NULL`，删除后自然不再出现；
    - 级联软删该会话下的 messages，避免留下孤儿消息；
    - 幂等：会话已删除时按 404 处理（已是"不存在"的语义），不会误删他人数据。
    """
    if not session_id:
        raise bad_request("invalid session id")

    owner = (
        await session.execute(
            text(
                "SELECT id FROM sessions WHERE id = :id AND tenant_id = :tenant_id "
                "AND user_id = :user_id AND deleted_at IS NULL LIMIT 1"
            ),
            {
                "id": session_id,
                "tenant_id": int(principal.tenant_id),
                "user_id": principal.user["id"],
            },
        )
    ).mappings().first()
    if owner is None:
        # 跨租户 / 他人的会话 / 不存在 / 已删除，统一 404
        raise not_found("session not found")

    try:
        await session.execute(
            text("UPDATE sessions SET deleted_at = now(), updated_at = now() WHERE id = :id"),
            {"id": session_id},
        )
        await session.execute(
            text(
                "UPDATE messages SET deleted_at = now() "
                "WHERE session_id = :id AND deleted_at IS NULL"
            ),
            {"id": session_id},
        )
        await session.commit()
    except Exception:  # noqa: BLE001
        await session.rollback()
        raise

    return {"success": True, "message": "Session deleted", "data": {"id": session_id}}


@router.get("/sessions/{session_id}/messages", summary="会话历史消息（回放）")
@router.get("/messages/{session_id}/load", summary="加载会话消息")
async def load_messages(
    session_id: str,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """对齐契约 LoadMessages：先校验会话归属，再取该会话全部消息。"""
    if not session_id:
        raise bad_request("invalid session id")

    owner = (
        await session.execute(
            text(
                "SELECT id FROM sessions WHERE id = :id AND tenant_id = :tenant_id "
                "AND user_id = :user_id AND deleted_at IS NULL LIMIT 1"
            ),
            {
                "id": session_id,
                "tenant_id": int(principal.tenant_id),
                "user_id": principal.user["id"],
            },
        )
    ).mappings().first()
    if owner is None:
        raise not_found("session not found")

    rows = (
        await session.execute(
            text(
                f"SELECT {_MESSAGE_COLUMNS} FROM messages "
                "WHERE session_id = :session_id AND deleted_at IS NULL "
                # 同一轮里 user 与 assistant 的 created_at 相同（同一事务 now()），
                # 只按 id 排会把 assistant 排到前面（..._a < ..._u）。这里显式让
                # user 先于 assistant，保证历史回放是按「问 → 答」成对出现。
                "ORDER BY created_at ASC, CASE role WHEN 'user' THEN 0 ELSE 1 END ASC, id ASC"
            ),
            {"session_id": session_id},
        )
    ).mappings().all()

    return {"success": True, "data": [_to_message(r) for r in rows]}


__all__ = ["router"]
