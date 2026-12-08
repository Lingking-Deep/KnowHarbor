"""知识库 Wiki 只读端点（阶段 C3：wiki 读侧 Python 化）。

## 迁移范围（7 条只读路由）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | /api/v1/knowledgebase/{kb_id}/wiki/pages          | 页面分页列表 |
| GET | /api/v1/knowledgebase/{kb_id}/wiki/pages/{slug}   | 页面详情 |
| GET | /api/v1/knowledgebase/{kb_id}/wiki/folders        | 目录树直接子节点 |
| GET | /api/v1/knowledgebase/{kb_id}/wiki/revisions/{slug}| 版本历史 |
| GET | /api/v1/knowledgebase/{kb_id}/wiki/stats          | 统计 |
| GET | /api/v1/knowledgebase/{kb_id}/wiki/issues         | 质量问题列表 |
| GET | /api/v1/knowledgebase/{kb_id}/wiki/search         | 页面搜索 |

## 契约对齐依据

- 契约定义：ListPages / GetPage / ListFolders /
  ListRevisions / GetStats / ListIssues / SearchPages；
- 数据类型契约：WikiPage 字段与 WikiPageListResponse
  （`{pages,total,page,page_size,total_pages}`，**不是**统一信封）；
- 路由契约：全部 `g.Viewer() + KBAccessRead("kb_id")`。

## 为什么列表响应不套 success 信封

契约层的 wiki 列表端点直接 `c.JSON(http.StatusOK, resp)`，返回的是裸分页结构
（`pages/total/page/page_size/total_pages`），没有 `success` 字段。前端 wiki
浏览器按 `resp.pages` 解析。套上统一信封会让 `resp.pages` 变 undefined，
是实打实的契约回归 —— 因此这里逐字复刻。

## 未接管

写路径（CreatePage / UpdatePage / DeletePage / MovePage / RevertPage /
folder CRUD / rebuild-links / auto-fix / issue status）都涉及 wiki 版本快照与
链接索引重算，属跨表编排，本阶段不接管（见 remaining-endpoints.md）。
`GET /wiki/index`、`/wiki/graph`、`/wiki/lint` 依赖链接图聚合与规则引擎，
同样留待后续批次。
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import forbidden, not_found
from app.core.gotime import go_time
from app.core.logging import get_logger
from app.db.session import get_session
from app.middleware.auth import AuthPrincipal, get_principal
from app.services.kb_authorization import KBAccessDenied, KBAccessNotFound, resolve_kb_access

logger = get_logger(__name__)

router = APIRouter(prefix="/knowledgebase", tags=["知识库 Wiki"])

DEFAULT_PAGE = 1
DEFAULT_PAGE_SIZE = 20
MAX_PAGE_SIZE = 200

_PAGE_COLUMNS = (
    "id, tenant_id, knowledge_base_id, slug, title, page_type, status, content, summary, "
    "aliases, parent_slug, folder_id, category_path, wiki_path, depth, sort_order, "
    "source_refs, chunk_refs, in_links, out_links, page_metadata, version, "
    "last_edit_source, last_editor_id, created_at, updated_at"
)


async def _require_wiki_read(
    session: AsyncSession, principal: AuthPrincipal, kb_id: str
) -> dict[str, Any]:
    """Go: g.Viewer() + KBAccessRead("kb_id") —— 读侧只需 viewer 级 KB 授权。"""
    try:
        return await resolve_kb_access(session, principal, kb_id, required_role="viewer")
    except KBAccessNotFound:
        raise not_found("knowledge base not found") from None
    except KBAccessDenied:
        raise forbidden("access denied") from None


def _json_list(value: Any) -> list[Any]:
    """json/jsonb 列 → list（StringArray 的对齐）。"""
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except ValueError:
            return []
        return parsed if isinstance(parsed, list) else []
    return []


def _json_obj(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return None


def _page_payload(row: Any) -> dict[str, Any]:
    """对齐 types.WikiPage 的 JSON 形状（omitempty 字段按空值省略）。"""
    payload: dict[str, Any] = {
        "id": row["id"],
        "tenant_id": int(row["tenant_id"]),
        "knowledge_base_id": row["knowledge_base_id"],
        "slug": row["slug"],
        "title": row["title"] or "",
        "page_type": row["page_type"] or "",
        "status": row["status"] or "",
        "content": row["content"] or "",
        "summary": row["summary"] or "",
        "aliases": _json_list(row["aliases"]),
        "source_refs": _json_list(row["source_refs"]),
        "chunk_refs": _json_list(row["chunk_refs"]),
        "in_links": _json_list(row["in_links"]),
        "out_links": _json_list(row["out_links"]),
        "page_metadata": _json_obj(row["page_metadata"]),
        "version": int(row["version"] or 1),
        "created_at": go_time(row["created_at"]),
        "updated_at": go_time(row["updated_at"]),
        "deleted_at": None,
    }
    # 以下字段 Go 用 omitempty：空值时不出现
    if row["parent_slug"]:
        payload["parent_slug"] = row["parent_slug"]
    if row["folder_id"]:
        payload["folder_id"] = row["folder_id"]
    category = _json_list(row["category_path"])
    if category:
        payload["category_path"] = category
    if row["wiki_path"]:
        payload["wiki_path"] = row["wiki_path"]
    if int(row["depth"] or 0):
        payload["depth"] = int(row["depth"] or 0)
    if int(row["sort_order"] or 0):
        payload["sort_order"] = int(row["sort_order"] or 0)
    if row["last_edit_source"]:
        payload["last_edit_source"] = row["last_edit_source"]
    if row["last_editor_id"]:
        payload["last_editor_id"] = row["last_editor_id"]
    return payload


@router.get("/{kb_id}/wiki/pages", summary="Wiki 页面分页列表", response_model=None)
async def list_wiki_pages(
    kb_id: str,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
    page: int = Query(default=DEFAULT_PAGE, ge=1),
    page_size: int = Query(default=DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE),
    page_type: str = Query(default=""),
    status: str = Query(default=""),
    query: str = Query(default=""),
    folder_id: str | None = Query(default=None),
    sort_by: str = Query(default="updated_at"),
    sort_order: str = Query(default="desc"),
) -> JSONResponse:
    kb = await _require_wiki_read(session, principal, kb_id)
    tenant_id = int(kb["tenant_id"])

    where = ["tenant_id = :t", "knowledge_base_id = :kb", "deleted_at IS NULL"]
    params: dict[str, Any] = {"t": tenant_id, "kb": kb_id}
    if page_type:
        where.append("page_type = :pt")
        params["pt"] = page_type
    if status:
        where.append("status = :st")
        params["st"] = status
    if query.strip():
        kw = f"%{query.strip()}%"
        where.append("(title ILIKE :kw OR slug ILIKE :kw OR summary ILIKE :kw)")
        params["kw"] = kw
    # folder_id 出现即过滤：空串表示根目录（契约层的 GetQuery 语义）
    if folder_id is not None:
        where.append("COALESCE(folder_id, '') = :fid")
        params["fid"] = folder_id.strip()

    valid_sort = {"updated_at", "created_at", "title", "sort_order", "version"}
    if sort_by not in valid_sort:
        sort_by = "updated_at"
    direction = "DESC" if str(sort_order).lower() != "asc" else "ASC"

    where_sql = " AND ".join(where)
    total = (
        await session.execute(
            text(f"SELECT count(*) AS c FROM wiki_pages WHERE {where_sql}"), params
        )
    ).mappings().first()["c"]

    rows = (
        await session.execute(
            text(
                f"SELECT {_PAGE_COLUMNS} FROM wiki_pages WHERE {where_sql} "
                f"ORDER BY {sort_by} {direction}, slug ASC LIMIT :lim OFFSET :off"
            ),
            {**params, "lim": page_size, "off": (page - 1) * page_size},
        )
    ).mappings().all()

    total_pages = (int(total) + page_size - 1) // page_size if page_size else 0
    return JSONResponse(
        status_code=200,
        content={
            "pages": [_page_payload(r) for r in rows],
            "total": int(total),
            "page": page,
            "page_size": page_size,
            "total_pages": total_pages,
        },
    )


@router.get("/{kb_id}/wiki/pages/{slug:path}", summary="Wiki 页面详情", response_model=None)
async def get_wiki_page(
    kb_id: str,
    slug: str,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> JSONResponse:
    kb = await _require_wiki_read(session, principal, kb_id)
    row = (
        await session.execute(
            text(
                f"SELECT {_PAGE_COLUMNS} FROM wiki_pages "
                "WHERE tenant_id = :t AND knowledge_base_id = :kb AND slug = :slug AND deleted_at IS NULL"
            ),
            {"t": int(kb["tenant_id"]), "kb": kb_id, "slug": slug},
        )
    ).mappings().first()
    if row is None:
        raise not_found("wiki page not found")

    payload = _page_payload(row)
    # WikiPageDetail：in_link_titles 补齐反链页面的标题
    in_links = payload.get("in_links") or []
    titles: dict[str, str] = {}
    if in_links:
        title_rows = (
            await session.execute(
                text(
                    "SELECT slug, title FROM wiki_pages "
                    "WHERE tenant_id = :t AND knowledge_base_id = :kb AND slug = ANY(:slugs) "
                    "AND deleted_at IS NULL"
                ),
                {"t": int(kb["tenant_id"]), "kb": kb_id, "slugs": list(in_links)},
            )
        ).mappings().all()
        titles = {r["slug"]: (r["title"] or "") for r in title_rows}
    payload["in_link_titles"] = titles
    return JSONResponse(status_code=200, content=payload)


@router.get("/{kb_id}/wiki/folders", summary="Wiki 目录子节点", response_model=None)
async def list_wiki_folders(
    kb_id: str,
    parent_id: str = Query(default=""),
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> JSONResponse:
    kb = await _require_wiki_read(session, principal, kb_id)
    tenant_id = int(kb["tenant_id"])

    rows = (
        await session.execute(
            text(
                "SELECT f.id, f.parent_id, f.name, f.path, f.depth, f.sort_order, "
                "       f.created_at, f.updated_at, "
                "       (SELECT count(*) FROM wiki_pages p "
                "         WHERE p.tenant_id = f.tenant_id AND p.knowledge_base_id = f.knowledge_base_id "
                "           AND COALESCE(p.folder_id,'') = f.id AND p.deleted_at IS NULL) AS page_count, "
                "       EXISTS(SELECT 1 FROM wiki_folders c "
                "         WHERE c.tenant_id = f.tenant_id AND c.knowledge_base_id = f.knowledge_base_id "
                "           AND c.parent_id = f.id AND c.deleted_at IS NULL) AS has_children "
                "FROM wiki_folders f "
                "WHERE f.tenant_id = :t AND f.knowledge_base_id = :kb AND f.deleted_at IS NULL "
                "  AND COALESCE(f.parent_id,'') = :pid "
                "ORDER BY f.sort_order ASC, f.name ASC LIMIT :lim"
            ),
            {"t": tenant_id, "kb": kb_id, "pid": (parent_id or "").strip(), "lim": MAX_PAGE_SIZE},
        )
    ).mappings().all()

    folders = [
        {
            "id": r["id"],
            "parent_id": r["parent_id"] or "",
            "name": r["name"] or "",
            "path": r["path"] or "",
            "depth": int(r["depth"] or 0),
            "sort_order": int(r["sort_order"] or 0),
            "page_count": int(r["page_count"] or 0),
            "has_children": bool(r["has_children"]),
            "created_at": go_time(r["created_at"]),
            "updated_at": go_time(r["updated_at"]),
        }
        for r in rows
    ]
    # types.WikiFolderListResponse：{folders:[...]}
    return JSONResponse(status_code=200, content={"folders": folders})


@router.get("/{kb_id}/wiki/revisions/{slug:path}", summary="Wiki 版本历史", response_model=None)
async def list_wiki_revisions(
    kb_id: str,
    slug: str,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
    limit: int = Query(default=50, ge=1, le=200),
) -> JSONResponse:
    kb = await _require_wiki_read(session, principal, kb_id)
    rows = (
        await session.execute(
            text(
                "SELECT id, tenant_id, knowledge_base_id, page_id, slug, version, title, "
                "       page_type, status, summary, edit_source, editor_id, edited_at, created_at "
                "FROM wiki_page_revisions "
                "WHERE tenant_id = :t AND knowledge_base_id = :kb AND slug = :slug "
                "ORDER BY version DESC LIMIT :lim"
            ),
            {"t": int(kb["tenant_id"]), "kb": kb_id, "slug": slug, "lim": limit},
        )
    ).mappings().all()

    revisions = [
        {
            "id": r["id"],
            "tenant_id": int(r["tenant_id"]),
            "knowledge_base_id": r["knowledge_base_id"],
            "page_id": r["page_id"],
            "slug": r["slug"],
            "version": int(r["version"] or 0),
            "title": r["title"] or "",
            "page_type": r["page_type"] or "",
            "status": r["status"] or "",
            "summary": r["summary"] or "",
            "edit_source": r["edit_source"] or "",
            "editor_id": r["editor_id"] or "",
            "edited_at": go_time(r["edited_at"]),
            "created_at": go_time(r["created_at"]),
        }
        for r in rows
    ]
    return JSONResponse(status_code=200, content={"revisions": revisions})


@router.get("/{kb_id}/wiki/stats", summary="Wiki 统计", response_model=None)
async def get_wiki_stats(
    kb_id: str,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> JSONResponse:
    kb = await _require_wiki_read(session, principal, kb_id)
    tenant_id = int(kb["tenant_id"])

    row = (
        await session.execute(
            text(
                "SELECT count(*) AS total_pages, "
                "       count(*) FILTER (WHERE status = 'published') AS published, "
                "       count(*) FILTER (WHERE status = 'draft') AS draft, "
                "       count(*) FILTER (WHERE status = 'archived') AS archived, "
                "       COALESCE(sum(version), 0) AS total_versions "
                "FROM wiki_pages WHERE tenant_id = :t AND knowledge_base_id = :kb AND deleted_at IS NULL"
            ),
            {"t": tenant_id, "kb": kb_id},
        )
    ).mappings().first()

    folder_count = (
        await session.execute(
            text(
                "SELECT count(*) AS c FROM wiki_folders "
                "WHERE tenant_id = :t AND knowledge_base_id = :kb AND deleted_at IS NULL"
            ),
            {"t": tenant_id, "kb": kb_id},
        )
    ).mappings().first()["c"]

    open_issues = (
        await session.execute(
            text(
                "SELECT count(*) AS c FROM wiki_page_issues "
                "WHERE tenant_id = :t AND knowledge_base_id = :kb AND deleted_at IS NULL "
                "AND status = 'open'"
            ),
            {"t": tenant_id, "kb": kb_id},
        )
    ).mappings().first()["c"]

    return JSONResponse(
        status_code=200,
        content={
            "total_pages": int(row["total_pages"] or 0),
            "published_pages": int(row["published"] or 0),
            "draft_pages": int(row["draft"] or 0),
            "archived_pages": int(row["archived"] or 0),
            "total_versions": int(row["total_versions"] or 0),
            "total_folders": int(folder_count or 0),
            "open_issues": int(open_issues or 0),
        },
    )


@router.get("/{kb_id}/wiki/issues", summary="Wiki 质量问题列表", response_model=None)
async def list_wiki_issues(
    kb_id: str,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
    status: str = Query(default=""),
    limit: int = Query(default=100, ge=1, le=500),
) -> JSONResponse:
    kb = await _require_wiki_read(session, principal, kb_id)

    where = ["tenant_id = :t", "knowledge_base_id = :kb", "deleted_at IS NULL"]
    params: dict[str, Any] = {"t": int(kb["tenant_id"]), "kb": kb_id}
    if status:
        where.append("status = :st")
        params["st"] = status

    rows = (
        await session.execute(
            text(
                "SELECT id, slug, issue_type, description, suspected_knowledge_ids, status, "
                "       reported_by, created_at, updated_at FROM wiki_page_issues "
                f"WHERE {' AND '.join(where)} ORDER BY created_at DESC LIMIT :lim"
            ),
            {**params, "lim": limit},
        )
    ).mappings().all()

    issues = [
        {
            "id": r["id"],
            "slug": r["slug"] or "",
            "issue_type": r["issue_type"] or "",
            "description": r["description"] or "",
            "suspected_knowledge_ids": _json_list(r["suspected_knowledge_ids"]),
            "status": r["status"] or "",
            "reported_by": r["reported_by"] or "",
            "created_at": go_time(r["created_at"]),
            "updated_at": go_time(r["updated_at"]),
        }
        for r in rows
    ]
    return JSONResponse(status_code=200, content={"issues": issues})


@router.get("/{kb_id}/wiki/search", summary="Wiki 页面搜索", response_model=None)
async def search_wiki_pages(
    kb_id: str,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
    q: str = Query(default=""),
    limit: int = Query(default=20, ge=1, le=200),
) -> JSONResponse:
    kb = await _require_wiki_read(session, principal, kb_id)
    kw = (q or "").strip()
    if not kw:
        # Go：无关键词直接返回空结果集，而不是全量列表（避免误当"列全部"）
        return JSONResponse(status_code=200, content={"pages": [], "total": 0})

    pattern = f"%{kw}%"
    rows = (
        await session.execute(
            text(
                f"SELECT {_PAGE_COLUMNS} FROM wiki_pages "
                "WHERE tenant_id = :t AND knowledge_base_id = :kb AND deleted_at IS NULL "
                "AND (title ILIKE :kw OR summary ILIKE :kw OR slug ILIKE :kw) "
                "ORDER BY updated_at DESC LIMIT :lim"
            ),
            {"t": int(kb["tenant_id"]), "kb": kb_id, "kw": pattern, "lim": limit},
        )
    ).mappings().all()

    pages = [_page_payload(r) for r in rows]
    return JSONResponse(status_code=200, content={"pages": pages, "total": len(pages)})


__all__ = ["router"]
