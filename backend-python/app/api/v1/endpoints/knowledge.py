"""跨知识库文档读端点 —— 阶段 B3。

## 迁移范围

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | /api/v1/knowledge/batch | 按 id 列表批量取文档 |
| GET | /api/v1/knowledge/search | 按关键字跨 KB 搜索文档 |

## 契约对齐依据

对照 契约定义（GetKnowledgeBatch / SearchKnowledge）、
契约定义、契约定义
（GetKnowledgeBatch / SearchKnowledge）、
路由契约（`RegisterCoreKnowledgeRoutes`）。

- 门禁：`g.Viewer()`。这两个端点**没有**单 KB 的 `KBAccessRead`，
  因为它们是跨 KB 的；契约层的做法是"先按租户取，再逐个 KB 校验读权限过滤"。
  本模块照此实现：取回后对每条文档的 KB 做授权，未授权的剔除
  （而不是整体 403 —— 混合列表里有部分有权是正常场景）。
- batch 响应：`{"success": true, "data": [...]}`；
- search 响应：`{"success": true, "data": [...], "has_more": bool, "total": n}`
  —— **不是**分页结构，是 offset/limit + has_more 的游标风格；
- search 的 `keyword` 兼容 `?keyword=` 与 `?query=`（Go 先读 keyword，空则读 query）；
  两者都空且未传 `recent=true` → 400；
- search 只搜 `knowledge_bases.type = 'document'` 的库。

## 与 契约层的一处已知差异（显式记录，不伪装成已对齐）

契约层的 `SearchKnowledge` 还支持 `agent_id` 共享智能体作用域、API key 的
KB 白名单交集等分支。当前 Python 侧尚无共享智能体与 API key 作用域上下文，
因此这些分支不实现 —— 传 `agent_id` 时本端点忽略它，按调用者自身可读的
KB 返回。属能力缺口而非契约偏差，已记入 `remaining-endpoints.md`。
对普通前端调用（不带 agent_id）行为完全一致。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import bad_request
from app.db.session import get_session
from app.middleware.auth import AuthPrincipal, get_principal
from app.services.kb_authorization import (
    KBAccessDenied,
    KBAccessNotFound,
    resolve_kb_access,
)
from app.api.v1.endpoints.kb_knowledge import _KNOWLEDGE_COLUMNS, _to_knowledge

router = APIRouter(prefix="/knowledge", tags=["知识库"])

DEFAULT_LIMIT = 20
MAX_LIMIT = 100

# 带 k. 前缀的列清单（跨表 JOIN 时裸列名会歧义，必须显式限定）
_KNOWLEDGE_COLUMNS_K = """
    k.id, k.tenant_id, k.knowledge_base_id, k.type, k.title, k.description, k.source,
    k.channel, k.parse_status, k.pending_subtasks_count, k.summary_status, k.profile,
    k.enable_status, k.embedding_model_id, k.file_name, k.folder_path, k.file_type,
    k.file_size, k.file_hash, k.file_path, k.storage_size, k.metadata,
    k.custom_metadata, k.last_faq_import_result, k.created_at, k.updated_at,
    k.processed_at, k.error_message
"""


async def _readable_kb_ids(
    session: AsyncSession, principal: AuthPrincipal, kb_ids: set[str]
) -> set[str]:
    """对给定 KB 逐个校验读权限，返回可读子集（任何异常按不可读处理）。"""
    allowed: set[str] = set()
    for kb_id in kb_ids:
        if not kb_id:
            continue
        try:
            await resolve_kb_access(session, principal, kb_id, required_role="viewer")
        except (KBAccessNotFound, KBAccessDenied):
            continue
        allowed.add(kb_id)
    return allowed


def _escape_like(raw: str) -> str:
    """转义 LIKE 通配符，避免用户输入的 % / _ 变成通配。"""
    return raw.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


@router.get("/batch", summary="按 ID 列表批量取文档")
async def get_knowledge_batch(
    ids: list[str] = Query(default_factory=list, description="知识文档 ID 列表（可重复传）"),
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """对齐契约 GetKnowledgeBatch（参数形态是重复 query：`?ids=a&ids=b`）。"""
    clean = [i for i in ids if i]
    if not clean:
        # Go 用 binding:"required"，空列表 400；这里同样报错，
        # 避免"静默返回空数组"掩盖调用方 bug。
        raise bad_request("ids is required")

    rows = (
        await session.execute(
            text(
                f"SELECT {_KNOWLEDGE_COLUMNS} FROM knowledges "
                "WHERE tenant_id = :tenant_id AND id = ANY(:ids) AND deleted_at IS NULL"
            ),
            {"tenant_id": int(principal.tenant_id), "ids": clean},
        )
    ).mappings().all()

    # 逐 KB 授权过滤：混合列表里部分有权是正常场景，不能整体 403
    allowed = await _readable_kb_ids(session, principal, {r["knowledge_base_id"] for r in rows})
    return {"success": True, "data": [_to_knowledge(r) for r in rows if r["knowledge_base_id"] in allowed]}


@router.get("/search", summary="跨知识库搜索文档")
async def search_knowledge(
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
    keyword: str = Query(default=""),
    query: str = Query(default=""),
    recent: bool = Query(default=False),
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
    file_types: str = Query(default=""),
) -> dict[str, Any]:
    """对齐契约 SearchKnowledge（不含 agent_id 共享作用域分支，见模块 docstring）。"""
    kw = (keyword or "").strip() or (query or "").strip()
    if not kw and not recent:
        raise bad_request("missing search keyword: pass ?keyword=... or ?query=...")

    where = [
        "k.tenant_id = :tenant_id",
        "k.deleted_at IS NULL",
        "kb.type = 'document'",
        "kb.deleted_at IS NULL",
    ]
    params: dict[str, Any] = {"tenant_id": int(principal.tenant_id)}

    if kw:
        where.append(
            "(LOWER(k.file_name) LIKE LOWER(:kw) ESCAPE '\\' "
            "OR LOWER(k.title) LIKE LOWER(:kw) ESCAPE '\\')"
        )
        params["kw"] = f"%{_escape_like(kw)}%"

    # 文件类型过滤：url/html 归为"网页"，其余按扩展名后缀匹配文件名
    types = [t.strip().lower().lstrip(".") for t in (file_types or "").split(",") if t.strip()]
    if types:
        wants_web = any(t in {"url", "html"} for t in types)
        exts = [t for t in types if t not in {"url", "html"}]
        clauses: list[str] = []
        if wants_web:
            clauses.append("k.file_type IN ('url', 'html')")
        for i, ext in enumerate(exts):
            key = f"ext{i}"
            clauses.append(f"LOWER(k.file_name) LIKE :{key}")
            params[key] = f"%.{ext}"
        if clauses:
            where.append("(" + " OR ".join(clauses) + ")")

    where_sql = " AND ".join(where)
    join_sql = "FROM knowledges k JOIN knowledge_bases kb ON kb.id = k.knowledge_base_id "

    total = (
        await session.execute(text(f"SELECT count(*) {join_sql}WHERE {where_sql}"), params)
    ).scalar_one()

    # 多取一条用于判定 has_more（与 契约层的 hasMore 语义一致，避免二次 count）
    rows = (
        await session.execute(
            text(
                f"SELECT {_KNOWLEDGE_COLUMNS_K} {join_sql}WHERE {where_sql} "
                "ORDER BY k.updated_at DESC, k.id ASC LIMIT :limit OFFSET :offset"
            ),
            {**params, "limit": limit + 1, "offset": offset},
        )
    ).mappings().all()

    has_more = len(rows) > limit
    rows = rows[:limit]

    allowed = await _readable_kb_ids(session, principal, {r["knowledge_base_id"] for r in rows})
    data = [_to_knowledge(r) for r in rows if r["knowledge_base_id"] in allowed]

    return {"success": True, "data": data, "has_more": has_more, "total": int(total)}


__all__ = ["router"]


@router.get("/{knowledge_id}", summary="知识文档详情（跨 KB，按 KB 授权）")
async def get_knowledge_by_id(
    knowledge_id: str,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """对齐契约 GetKnowledge（`GET /knowledge/{id}`）。

    ## 与 `GET /knowledge-bases/{kb_id}/knowledge/{knowledge_id}` 的分工

    前者是"从 KB 里取一篇"（路径已带 kb_id，直接对那个 KB 鉴权）；
    本端点是"按知识 ID 直接取"（用于搜索结果的跳转、收藏、批量操作回填），
    路径里没有 kb_id，必须先查行拿到 `knowledge_base_id` 再鉴权。

    ## 顺序：先查行，再鉴权

    反过来（先按调用者 tenant 查再鉴权）在共享 KB 场景下会 404 —— 共享 KB 的
    `knowledges.tenant_id` 是**所有者**租户，不是借用方租户。契约层的
    `resolveKnowledgeAndValidateKBAccess` 就是"先按 id 无租户取，再走 KB 授权"。
    """
    row = (
        await session.execute(
            text(
                f"SELECT {_KNOWLEDGE_COLUMNS} FROM knowledges "
                "WHERE id = :id AND deleted_at IS NULL LIMIT 1"
            ),
            {"id": knowledge_id},
        )
    ).mappings().first()
    if row is None:
        from app.core.exceptions import not_found

        raise not_found("Knowledge not found")

    try:
        await resolve_kb_access(
            session, principal, str(row["knowledge_base_id"]), required_role="viewer"
        )
    except KBAccessNotFound:
        from app.core.exceptions import not_found

        raise not_found("Knowledge not found") from None
    except KBAccessDenied:
        from app.core.exceptions import forbidden

        raise forbidden("access denied") from None

    from app.api.v1.endpoints.kb_knowledge import _load_tags

    tags = (await _load_tags(session, [knowledge_id])).get(knowledge_id)
    return {"success": True, "data": _to_knowledge(row, tags=tags)}
