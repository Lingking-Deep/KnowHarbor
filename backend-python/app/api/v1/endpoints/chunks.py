"""分块（chunks）只读端点 —— 阶段 B3。

## 迁移范围

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | /api/v1/chunks/{knowledge_id} | 按知识文档分页列分块 |
| GET | /api/v1/chunks/by-id/{id} | 按分块 ID 取单条（不带租户过滤） |
| GET | /api/v1/chunks/{knowledge_id}/{id}/revisions | 分块历史版本列表 |

写操作（PUT /chunks/{kid}/{id}、POST revert）仍由 Go 处理，本模块只注册读路由。

## 契约对齐依据

对照 契约定义、数据类型契约（Chunk struct）、
数据类型契约（Pagination / PageResult）、
路由契约（`RegisterCoreChunkRoutes`）：

- 门禁：`g.Viewer()` + `KBAccessReadFromKnowledgeIDParam` —— 契约层的守卫会**从
  分块/知识 ID 反查父 KB** 再校验读权限，而不是只看 tenant。本模块用
  `resolve_kb_access_from_knowledge` 复刻该"沿 ID 上溯到 KB"的语义；
- 列表响应是**扁平分页**（`{"success","data","total","page","page_size"}`），
  与 契约层的 `PageResult` 展开方式一致，不套 ApiEnvelope；
- 分页默认值与契约不同：Go 该端点默认 `page_size=10`（不是 20），
  上限 100。这里按端点的真实默认值实现，不套用全局默认；
- `chunk_type` 支持重复 query 参数（`?chunk_type=a&chunk_type=b`），
  缺省为 `["text"]` —— 与契约`QueryArray` + 默认值的行为一致。

## 字段对齐说明

`Chunk` 结构体中有两个 `json:"-"` 字段（`source_content` / `context_header`），
它们**不允许**出现在响应里；`source_locators` 带 `omitempty`，
且 Go 用 gorm 关联时该字段可能为空 —— 这里保持"有值才输出"。

`by-id` 端点刻意**不加租户过滤**：契约定义注释写明分块可能属于共享 KB，
越权已由路由层对父 KB 的授权检查拦下。为免绕过该检查，本模块的
`by-id` 会先取出该分块，再对其所属 KB 做一次 `resolve_kb_access`，
做到"既不限制同租户、也不放过跨租户越权"。
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.gotime import go_time
from app.core.exceptions import not_found
from app.db.session import get_session
from app.middleware.auth import AuthPrincipal, get_principal
from app.api.v1.endpoints.kb_knowledge import _require_kb_read

router = APIRouter(prefix="/chunks", tags=["分块"])

# Go 该端点独立默认值：page=1、page_size=10（与知识列表的 20 不同）
DEFAULT_PAGE = 1
DEFAULT_PAGE_SIZE = 10
MAX_PAGE_SIZE = 100

_DEFAULT_CHUNK_TYPES = ("text",)

# 排除 source_content / context_header（契约侧 json:"-"）
# last_editor_id 必须包含：types.Chunk.LastEditorID 无 omitempty
#（数据类型契约:156 `json:"last_editor_id"`），Go 恒输出该键，
# 无值时为 ""。实测 \d chunks 确认本部署该列存在。
_CHUNK_COLUMNS = """
    id, seq_id, tenant_id, knowledge_id, knowledge_base_id, tag_id, content,
    content_revision, index_status, chunk_index, is_enabled, flags, status,
    start_at, end_at, pre_chunk_id, next_chunk_id, chunk_type, parent_chunk_id,
    relation_chunks, indirect_relation_chunks, metadata, content_hash, image_info,
    last_editor_id, created_at, updated_at, source_locators, error_message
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


def _to_chunk(row: Any) -> dict[str, Any]:
    """对齐 types.Chunk 的 JSON 形态。"""
    payload: dict[str, Any] = {
        "id": row["id"],
        "seq_id": int(row["seq_id"] or 0),
        "tenant_id": int(row["tenant_id"]),
        "knowledge_id": row["knowledge_id"],
        "knowledge_base_id": row["knowledge_base_id"],
        "tag_id": row["tag_id"] or "",
        "content": row["content"],
        "content_revision": int(row["content_revision"] or 0),
        "index_status": row["index_status"],
        "error_message": row["error_message"],
        "chunk_index": int(row["chunk_index"]),
        "is_enabled": bool(row["is_enabled"]),
        "flags": int(row["flags"] or 0),
        "status": int(row["status"] or 0),
        "start_at": int(row["start_at"] or 0),
        "end_at": int(row["end_at"] or 0),
        "pre_chunk_id": row["pre_chunk_id"] or "",
        "next_chunk_id": row["next_chunk_id"] or "",
        "chunk_type": row["chunk_type"],
        "parent_chunk_id": row["parent_chunk_id"] or "",
        "relation_chunks": _json_col(row["relation_chunks"]),
        "indirect_relation_chunks": _json_col(row["indirect_relation_chunks"]),
        "metadata": _json_col(row["metadata"]),
        "content_hash": row["content_hash"] or "",
        "image_info": row["image_info"] or "",
        "last_editor_id": row["last_editor_id"] or "",
        "created_at": _iso(row["created_at"]),
        "updated_at": _iso(row["updated_at"]),
        "deleted_at": None,
    }
    locators = _json_col(row["source_locators"])
    if locators:
        payload["source_locators"] = locators
    return payload


async def _resolve_kb_of_knowledge(
    session: AsyncSession, knowledge_id: str
) -> tuple[str, int] | None:
    """沿 knowledge_id 反查 (knowledge_base_id, tenant_id)。

    对应 契约层的 `KBAccessReadFromKnowledgeIDParam`：守卫需要先把分块/知识 ID
    上溯到父 KB 才能判定读权限。找不到返回 None（由调用方转 404）。
    """
    row = (
        await session.execute(
            text(
                "SELECT knowledge_base_id, tenant_id FROM knowledges "
                "WHERE id = :id AND deleted_at IS NULL LIMIT 1"
            ),
            {"id": knowledge_id},
        )
    ).mappings().first()
    if row is None:
        return None
    return row["knowledge_base_id"], int(row["tenant_id"])


@router.get("/by-id/{chunk_id}", summary="按分块 ID 取单条")
async def get_chunk_by_id_only(
    chunk_id: str,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """对齐契约 GetChunkByIDOnly：不加租户过滤，但必须校验其父 KB 的读权限。

    注意路由顺序：本路由必须注册在 `/{knowledge_id}` 之前，否则
    `by-id` 会被当成 knowledge_id 吞掉（Starlette 按注册顺序匹配）。
    """
    if not chunk_id:
        raise not_found("Chunk ID cannot be empty")

    row = (
        await session.execute(
            text(
                f"SELECT {_CHUNK_COLUMNS} FROM chunks "
                "WHERE id = :id AND deleted_at IS NULL LIMIT 1"
            ),
            {"id": chunk_id},
        )
    ).mappings().first()
    if row is None:
        raise not_found("Chunk not found")

    # 关键：契约层的路由层已用父 KB 授权拦截；这里补上等价检查，
    # 避免"知道分块 ID 就能跨租户读取"。
    await _require_kb_read(session, principal, row["knowledge_base_id"])

    return {"success": True, "data": _to_chunk(row)}


@router.get("/{knowledge_id}", summary="按知识文档分页列分块")
async def list_knowledge_chunks(
    knowledge_id: str,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
    page: int = Query(default=DEFAULT_PAGE, ge=1),
    page_size: int = Query(default=DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE),
    chunk_type: list[str] | None = Query(default=None),
) -> dict:
    if not knowledge_id:
        raise not_found("Knowledge ID cannot be empty")

    kb = await _resolve_kb_of_knowledge(session, knowledge_id)
    if kb is None:
        raise not_found("Knowledge not found")
    kb_id, tenant_id = kb
    await _require_kb_read(session, principal, kb_id)

    types = [t for t in (chunk_type or []) if t] or list(_DEFAULT_CHUNK_TYPES)

    where = [
        "tenant_id = :tenant_id",
        "knowledge_id = :knowledge_id",
        "deleted_at IS NULL",
        "chunk_type = ANY(:chunk_types)",
    ]
    params: dict[str, Any] = {
        "tenant_id": tenant_id,
        "knowledge_id": knowledge_id,
        "chunk_types": types,
    }

    total = (
        await session.execute(
            text(f"SELECT count(*) FROM chunks WHERE {' AND '.join(where)}"), params
        )
    ).scalar_one()

    rows = (
        await session.execute(
            text(
                f"SELECT {_CHUNK_COLUMNS} FROM chunks WHERE {' AND '.join(where)} "
                "ORDER BY chunk_index ASC, seq_id ASC LIMIT :limit OFFSET :offset"
            ),
            {**params, "limit": page_size, "offset": (page - 1) * page_size},
        )
    ).mappings().all()

    return {
        "success": True,
        "data": [_to_chunk(r) for r in rows],
        "total": int(total),
        "page": page,
        "page_size": page_size,
    }


@router.get("/{knowledge_id}/{chunk_id}/revisions", summary="分块历史版本")
async def list_chunk_revisions(
    knowledge_id: str,
    chunk_id: str,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """对齐契约 ListChunkRevisions：返回该分块的编辑历史（用于回滚预览）。"""
    kb = await _resolve_kb_of_knowledge(session, knowledge_id)
    if kb is None:
        raise not_found("Knowledge not found")
    kb_id, tenant_id = kb
    await _require_kb_read(session, principal, kb_id)

    # 列名严格对齐 types.ChunkRevision：revision / edit_source / edited_at，
    # 不是 content_revision / source（我曾按直觉猜错过，此处以模型定义为准）。
    rows = (
        await session.execute(
            text(
                "SELECT id, tenant_id, knowledge_base_id, knowledge_id, chunk_id, "
                "revision, content, is_enabled, editor_id, edit_source, "
                "edited_at, created_at FROM chunk_revisions "
                "WHERE chunk_id = :chunk_id AND knowledge_id = :knowledge_id "
                "AND tenant_id = :tenant_id "
                "ORDER BY revision DESC"
            ),
            {"chunk_id": chunk_id, "knowledge_id": knowledge_id, "tenant_id": tenant_id},
        )
    ).mappings().all()

    data = [
        {
            "id": r["id"],
            "tenant_id": int(r["tenant_id"]),
            "knowledge_base_id": r["knowledge_base_id"],
            "knowledge_id": r["knowledge_id"],
            "chunk_id": r["chunk_id"],
            "revision": int(r["revision"]),
            "content": r["content"],
            "is_enabled": bool(r["is_enabled"]),
            "editor_id": r["editor_id"] or "",
            "edit_source": r["edit_source"] or "",
            "edited_at": _iso(r["edited_at"]),
            "created_at": _iso(r["created_at"]),
        }
        for r in rows
    ]
    return {"success": True, "data": data}


__all__ = ["router"]
