"""知识库文档（knowledges）读侧端点 —— 阶段 B3。

## 迁移范围

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | /api/v1/knowledge-bases/{id}/knowledge | 文档列表（分页 + 多条件过滤） |
| GET | /api/v1/knowledge-bases/{id}/knowledge/folders | 文件夹聚合列表 |

写操作（POST /file、/manual、PUT /folders、DELETE 等）仍由 Go 处理，本模块只注册读路由。

## 契约对齐依据

对照 契约定义（ListKnowledge / ListKnowledgeFolders）、
数据类型契约（Knowledge struct）、路由契约：

- 门禁：`g.Viewer()` + `g.KBAccessRead("id")` —— 复用 `kb_authorization.resolve_kb_access`
  的 required_role="viewer"，与 契约层的 ResolveKB 语义一致（Owner 全访问 / 其余查 kb_members /
  任何异常 fail-closed 403）；
- 响应形态：**扁平分页**（不是统一信封里的 data.data）：
      {"success": true, "data": [...], "total": N, "page": P, "page_size": S}
  这是 Go 该端点的实际形态，前端按此解析，因此这里保持一致而非套用 ApiEnvelope；
- 分页默认值：Go types.Pagination 的默认 page=1、page_size=20；page_size 上限 100。
- 字段：完整对齐 Knowledge struct（含 folder_path / custom_metadata / channel /
  pending_subtasks_count / summary_status / profile / error_message 等）。

## 不实现的字段（显式说明）

- `tags`：Go 在查询时通过关联表 populating，本阶段返回空数组而不是省略字段，
  避免前端 `k.tags.length` 直接报错；标签的完整查询留待 B3 后续批次。
- `knowledge_base_name`：契约侧 gorm:"-" 的运行期填充字段；列表场景下前端并非必需，
  返回空串保持键存在。
- `last_activity_at` / `stall_state`：契约侧对 in-flight 行做额外探测（需解析进度表），
  本阶段省略（omitempty，契约侧无值时同样不输出）。

## 租户隔离

KB 授权已确保调用者可读该 KB；此后所有 knowledges 查询仍显式加
`tenant_id = KB 所属租户 AND knowledge_base_id = :kb` 双重过滤，
并过滤软删除。不依赖授权结果隐式传递条件。
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.gotime import go_time
from app.core.exceptions import bad_request
from app.core.logging import get_logger
from app.db.session import get_session
from app.middleware.auth import AuthPrincipal, get_principal
from app.services.kb_authorization import (
    KBAccessDenied,
    KBAccessNotFound,
    resolve_kb_access,
)

logger = get_logger(__name__)

router = APIRouter(prefix="/knowledge-bases", tags=["知识库"])

# 对齐契约 types.Pagination 的默认值与上限
DEFAULT_PAGE = 1
DEFAULT_PAGE_SIZE = 20
MAX_PAGE_SIZE = 100

# 对齐契约 KnowledgeListSortField.Valid()
_VALID_SORT_BY = {"updated_at", "created_at", "file_name"}
_VALID_SORT_ORDER = {"asc", "desc"}

_KNOWLEDGE_COLUMNS = """
    id, tenant_id, knowledge_base_id, type, title, description, source, channel,
    parse_status, pending_subtasks_count, summary_status, profile, enable_status,
    embedding_model_id, file_name, folder_path, file_type, file_size, file_hash,
    file_path, storage_size, metadata, custom_metadata, last_faq_import_result,
    created_at, updated_at, processed_at, error_message
"""


def _iso(value: Any) -> str | None:
    """Go RFC3339Nano 对齐（时区偏移 + 裁尾零），见 app/core/gotime.py。"""
    return go_time(value)


def _json_col(value: Any) -> Any:
    """jsonb 列：psycopg 已反序列化为 dict/list；字符串则按 JSON 解析。"""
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


def _to_knowledge(row: Any, *, tags: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """对齐 types.Knowledge 的 JSON 形态（字段名与出现条件）。

    ## `tags` 为什么必须区分 None 与 []

    `types.Knowledge.Tags` 是 `[]*KnowledgeTag json:"tags"`（**没有** omitempty），
    但 service 层只在 `tagMap` 里**命中该 id** 时才赋值：

        if tags, ok := tagMap[k.ID]; ok {
            k.Tags = tags
        }

    也就是说，没有标签的文档 `Tags` 保持 `nil`，JSON 序列化为 `null`；
    只有真的查到行的文档才是 `[]` 或非空数组。
    实测 Go `/knowledge/batch` 返回 `"tags": null`。

    这里用 `None` 表示"未命中"，序列化为 `null`；传 `[]` 表示"查到了但为空"。
    早期版本用 `tags or []` 把所有 null 变成 `[]`，与契约不一致 ——
    前端若用 `tags === null` 判断"标签未加载"就会失效。

    ## 其余字段

    `deleted_at` / `knowledge_base_name` 在 契约侧是 `json:"deleted_at"` /
    `json:"knowledge_base_name"`（无 omitempty），nil 时输出 `null` / `""`。
    """
    payload: dict[str, Any] = {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "knowledge_base_id": row["knowledge_base_id"],
        "tags": tags,
        "type": row["type"],
        "title": row["title"],
        "description": row["description"] or "",
        "source": row["source"],
        "channel": row["channel"],
        "parse_status": row["parse_status"],
        "pending_subtasks_count": row["pending_subtasks_count"],
        "summary_status": row["summary_status"],
        "enable_status": row["enable_status"],
        "embedding_model_id": row["embedding_model_id"] or "",
        "file_name": row["file_name"] or "",
        "folder_path": row["folder_path"] or "",
        "file_type": row["file_type"] or "",
        "file_size": row["file_size"] or 0,
        "file_hash": row["file_hash"] or "",
        "file_path": row["file_path"] or "",
        "storage_size": row["storage_size"] or 0,
        "metadata": _json_col(row["metadata"]),
        "custom_metadata": _json_col(row["custom_metadata"]) or {},
        "last_faq_import_result": _json_col(row["last_faq_import_result"]),
        "created_at": _iso(row["created_at"]),
        "updated_at": _iso(row["updated_at"]),
        "processed_at": _iso(row["processed_at"]),
        "error_message": row["error_message"] or "",
        "deleted_at": None,
        "knowledge_base_name": "",
    }
    # Go: Profile *KnowledgeProfile `json:"profile,omitempty"` —— nil 时不输出
    profile = _json_col(row["profile"])
    if profile is not None:
        payload["profile"] = profile
    return payload


def _normalize_folder_path(raw: str) -> str:
    """对齐 types.NormalizeKnowledgeFolderPath：去首尾斜杠、折叠多余分隔符。"""
    cleaned = "/".join(part for part in raw.strip().split("/") if part)
    return cleaned


async def _require_kb_read(
    session: AsyncSession, principal: AuthPrincipal, kb_id: str
) -> dict[str, Any]:
    """KB 读授权门禁，把 契约层的 403/404 语义映射为统一异常。"""
    try:
        return await resolve_kb_access(session, principal, kb_id, required_role="viewer")
    except KBAccessNotFound:
        from app.core.exceptions import not_found

        raise not_found("knowledge base not found") from None
    except KBAccessDenied:
        from app.core.exceptions import forbidden

        raise forbidden("access denied") from None


@router.get(
    "/{kb_id}/knowledge",
    summary="知识库文档列表（分页 + 过滤）",
    response_model=None,
)
async def list_knowledge(
    kb_id: str,
    request: Request,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
    page: int = Query(default=DEFAULT_PAGE, ge=1),
    page_size: int = Query(default=DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE),
    keyword: str | None = Query(default=None),
    file_type: str | None = Query(default=None),
    parse_status: str | None = Query(default=None),
    source: str | None = Query(default=None),
    sort_by: str = Query(default="created_at"),
    sort_order: str = Query(default="desc"),
    folder_path: str | None = Query(default=None),
    folder_recursive: bool = Query(default=False),
) -> dict[str, Any]:
    """与契约ListKnowledge 行为对齐；返回扁平分页结构。"""
    kb = await _require_kb_read(session, principal, kb_id)

    if sort_by not in _VALID_SORT_BY:
        raise bad_request("invalid sort_by: must be updated_at, created_at, or file_name")
    if sort_order not in _VALID_SORT_ORDER:
        raise bad_request("invalid sort_order: must be asc or desc")

    tenant_id = int(kb["tenant_id"])
    where = [
        "tenant_id = :tenant_id",
        "knowledge_base_id = :kb_id",
        "deleted_at IS NULL",
    ]
    params: dict[str, Any] = {"tenant_id": tenant_id, "kb_id": kb_id}

    if keyword:
        where.append("(title ILIKE :kw OR file_name ILIKE :kw OR description ILIKE :kw)")
        params["kw"] = f"%{keyword}%"
    if file_type:
        where.append("file_type = :file_type")
        params["file_type"] = file_type
    if parse_status:
        where.append("parse_status = :parse_status")
        params["parse_status"] = parse_status
    if source:
        where.append("source = :source")
        params["source"] = source
    # folder 维度按参数「是否出现」区分：传入空串表示根目录，是有效过滤条件
    if folder_path is not None:
        normalized = _normalize_folder_path(folder_path)
        if folder_recursive:
            where.append("(folder_path = :folder OR folder_path LIKE :folder_prefix)")
            params["folder"] = normalized
            params["folder_prefix"] = f"{normalized}/%" if normalized else "%"
        else:
            where.append("folder_path = :folder")
            params["folder"] = normalized

    where_sql = " AND ".join(where)
    # sort_by / sort_order 走白名单校验，不直接拼接用户输入
    order_sql = f"ORDER BY {sort_by} {sort_order.upper()}, id ASC"

    total = (
        await session.execute(
            text(f"SELECT count(*) FROM knowledges WHERE {where_sql}"), params
        )
    ).scalar_one()

    rows = (
        await session.execute(
            text(
                f"SELECT {_KNOWLEDGE_COLUMNS} FROM knowledges WHERE {where_sql} "
                f"{order_sql} LIMIT :limit OFFSET :offset"
            ),
            {**params, "limit": page_size, "offset": (page - 1) * page_size},
        )
    ).mappings().all()

    logger.info(
        "knowledge list served",
        extra={
            "kb_id": kb_id,
            "tenant_id": tenant_id,
            "total": int(total),
            "page": page,
            "page_size": page_size,
        },
    )

    # 列表同样批量填充标签（契约层的 repo.GetKnowledgeTags 支持传多个 id），
    # 一次 IN 查询避免 N+1。
    # 注意传 tag_map.get(id) 而非 .get(id, []) —— 未命中在 Go 里是 nil→null。
    tag_map = await _load_tags(session, [r["id"] for r in rows])

    return {
        "success": True,
        "data": [
            _to_knowledge(r, tags=tag_map.get(r["id"])) for r in rows
        ],
        "total": int(total),
        "page": page,
        "page_size": page_size,
    }


async def _load_tags(
    session: AsyncSession, knowledge_ids: list[str]
) -> dict[str, list[dict[str, Any]]]:
    """批量取知识的标签，对齐 repo.GetKnowledgeTags 的返回形态。

    SQL 侧一次查完（IN 列表），避免列表接口 N+1。契约层的 repo 也是按
    `knowledge_id IN (...)` 批量查后按 knowledge_id 分组。
    """
    if not knowledge_ids:
        return {}
    rows = (
        await session.execute(
            text(
                "SELECT ktr.knowledge_id, t.id, t.seq_id, t.tenant_id, "
                "t.knowledge_base_id, t.name, t.color, t.sort_order, "
                "t.created_at, t.updated_at "
                "FROM knowledge_tag_relations ktr "
                "JOIN knowledge_tags t ON t.id = ktr.tag_id AND t.deleted_at IS NULL "
                "WHERE ktr.knowledge_id = ANY(:ids) "
                "ORDER BY t.sort_order ASC, t.name ASC"
            ),
            {"ids": knowledge_ids},
        )
    ).mappings().all()

    grouped: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        grouped.setdefault(r["knowledge_id"], []).append(
            {
                "id": r["id"],
                "seq_id": int(r["seq_id"] or 0),
                "tenant_id": int(r["tenant_id"]),
                "knowledge_base_id": r["knowledge_base_id"],
                "name": r["name"],
                "color": r["color"] or "",
                "sort_order": int(r["sort_order"] or 0),
                "created_at": _iso(r["created_at"]),
                "updated_at": _iso(r["updated_at"]),
            }
        )
    return grouped


@router.get(
    "/{kb_id}/knowledge/folders",
    summary="知识库文件夹树",
    response_model=None,
)
async def list_knowledge_folders(
    kb_id: str,
    request: Request,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """对齐契约 ListKnowledgeFolders：返回嵌套树 `{root_document_count, total_document_count, folders[]}`。

    对齐 `types.BuildKnowledgeFolderTree` 的语义：
    - `document_count`：folder_path 恰好等于该路径的文档数；
    - `total_count`：该路径及其所有子孙目录的文档数之和；
    - 只有子目录、自身无文档的中间目录也要实体化（`ensure` 逐级补齐祖先），
      否则前端树会断开；
    - `folders` 为顶层目录，按名称排序；`children` 为空时不输出（omitempty）。
    """
    kb = await _require_kb_read(session, principal, kb_id)
    tenant_id = int(kb["tenant_id"])

    rows = (
        await session.execute(
            text(
                "SELECT folder_path, count(*) AS cnt FROM knowledges "
                "WHERE tenant_id = :tenant_id AND knowledge_base_id = :kb_id "
                "AND deleted_at IS NULL "
                "GROUP BY folder_path"
            ),
            {"tenant_id": tenant_id, "kb_id": kb_id},
        )
    ).mappings().all()

    direct: dict[str, int] = {}
    root_docs = 0
    total_docs = 0
    for row in rows:
        path = row["folder_path"] or ""
        count = int(row["cnt"])
        total_docs += count
        if not path:
            root_docs += count
            continue
        direct[path] = direct.get(path, 0) + count

    # 实体化全部祖先路径（含自身），用于挂接子节点
    nodes: dict[str, dict[str, Any]] = {}

    def ensure(path: str) -> dict[str, Any]:
        node = nodes.get(path)
        if node is not None:
            return node
        node = {
            "path": path,
            "name": path.split("/")[-1],
            "document_count": direct.get(path, 0),
            "total_count": 0,  # 稍后自底向上累加
            "children": [],
        }
        nodes[path] = node
        if "/" in path:
            parent_path = path.rsplit("/", 1)[0]
            ensure(parent_path)["children"].append(node)
        return node

    # 先实体化全部 direct 路径（ensure 会递归补齐祖先）
    for path in sorted(direct):
        ensure(path)

    # 顶层 = 路径中不含分隔符的节点。不能只取 `direct` 的顶层键：
    # 像 "a/b/c" 这种深层路径的祖先 "a" 自身可能没有任何 direct 文档，
    # 但必须作为顶层节点出现，否则整棵子树会从响应里消失。
    top_level = [node for path, node in nodes.items() if "/" not in path]
    top_level.sort(key=lambda n: n["name"])

    # 自底向上累加 total_count：自身 + 全部后代
    def accumulate(node: dict[str, Any]) -> int:
        subtotal = node["document_count"]
        for child in node["children"]:
            subtotal += accumulate(child)
        node["total_count"] = subtotal
        return subtotal

    for node in top_level:
        accumulate(node)

    # 递归排序并清理空 children（对齐 omitempty）
    def finalize(node: dict[str, Any]) -> dict[str, Any]:
        node["children"].sort(key=lambda c: c["name"])
        if node["children"]:
            node["children"] = [finalize(c) for c in node["children"]]
        else:
            node.pop("children")
        return node

    top_level.sort(key=lambda n: n["name"])
    tree = {
        "root_document_count": root_docs,
        "total_document_count": total_docs,
        "folders": [finalize(n) for n in top_level],
    }

    return {"success": True, "data": tree}


@router.get(
    "/{kb_id}/tags",
    summary="知识库标签列表（含引用统计）",
    response_model=None,
)
async def list_kb_tags(
    kb_id: str,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=1000),
    keyword: str = Query(default=""),
) -> dict[str, Any]:
    """对齐契约 TagHandler.ListTags + knowledgeTagService.ListTags。

    注意响应形态：Go 是 `{"success": true, "data": <PageResult>}`，
    即 **data 里再嵌 `{total, page, page_size, data[]}`**，不是扁平分页。
    这里按原样复刻，不"顺手"改成扁平结构，否则前端取 data.data 会拿到 undefined。

    `knowledge_count` / `chunk_count` 是运行期统计（Go 用 BatchCountReferences
    两条聚合 SQL 批量算，避免 2N 查询）；这里同样用两条聚合查询。
    """
    kb = await _require_kb_read(session, principal, kb_id)
    tenant_id = int(kb["tenant_id"])

    where = ["tenant_id = :tenant_id", "knowledge_base_id = :kb_id", "deleted_at IS NULL"]
    params: dict[str, Any] = {"tenant_id": tenant_id, "kb_id": kb_id}
    kw = (keyword or "").strip()
    if kw:
        # 与契约一致：转义 LIKE 通配符，避免用户输入的 % / _ 变成通配
        escaped = kw.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        where.append("name LIKE :kw ESCAPE '\\'")
        params["kw"] = f"%{escaped}%"

    where_sql = " AND ".join(where)
    total = (
        await session.execute(
            text(f"SELECT count(*) FROM knowledge_tags WHERE {where_sql}"), params
        )
    ).scalar_one()

    rows = (
        await session.execute(
            text(
                "SELECT id, seq_id, tenant_id, knowledge_base_id, name, color, "
                "sort_order, created_at, updated_at FROM knowledge_tags "
                f"WHERE {where_sql} "
                # 与契约一致：sort_order ASC, created_at DESC, seq_id DESC
                "ORDER BY sort_order ASC, created_at DESC, seq_id DESC "
                "LIMIT :limit OFFSET :offset"
            ),
            {**params, "limit": page_size, "offset": (page - 1) * page_size},
        )
    ).mappings().all()

    tag_ids = [r["id"] for r in rows]
    knowledge_counts: dict[str, int] = {}
    chunk_counts: dict[str, int] = {}
    if tag_ids:
        for r in (
            await session.execute(
                text(
                    "SELECT ktr.tag_id, count(*) AS cnt FROM knowledge_tag_relations ktr "
                    "JOIN knowledges k ON k.id = ktr.knowledge_id "
                    "AND k.deleted_at IS NULL AND k.tenant_id = :tenant_id "
                    "AND k.knowledge_base_id = :kb_id "
                    "WHERE ktr.tag_id = ANY(:ids) GROUP BY ktr.tag_id"
                ),
                {"tenant_id": tenant_id, "kb_id": kb_id, "ids": tag_ids},
            )
        ).mappings().all():
            knowledge_counts[r["tag_id"]] = int(r["cnt"])

        for r in (
            await session.execute(
                text(
                    "SELECT tag_id, count(*) AS cnt FROM chunks "
                    "WHERE tenant_id = :tenant_id AND knowledge_base_id = :kb_id "
                    "AND tag_id = ANY(:ids) AND deleted_at IS NULL GROUP BY tag_id"
                ),
                {"tenant_id": tenant_id, "kb_id": kb_id, "ids": tag_ids},
            )
        ).mappings().all():
            chunk_counts[r["tag_id"]] = int(r["cnt"])

    items = [
        {
            "id": r["id"],
            "seq_id": int(r["seq_id"] or 0),
            "tenant_id": int(r["tenant_id"]),
            "knowledge_base_id": r["knowledge_base_id"],
            "name": r["name"],
            "color": r["color"] or "",
            "sort_order": int(r["sort_order"] or 0),
            "created_at": _iso(r["created_at"]),
            "updated_at": _iso(r["updated_at"]),
            "knowledge_count": knowledge_counts.get(r["id"], 0),
            "chunk_count": chunk_counts.get(r["id"], 0),
        }
        for r in rows
    ]

    return {
        "success": True,
        "data": {
            "total": int(total),
            "page": page,
            "page_size": page_size,
            "data": items,
        },
    }


# 注意注册顺序：`/{kb_id}/knowledge/{knowledge_id}` 必须放在
# `/{kb_id}/knowledge/folders` **之后**。Starlette 按注册顺序匹配，
# 若详情路由先注册，`folders` 会被当成 knowledge_id 吞掉，
# 导致文件夹树端点恒返回 404。该顺序问题在首轮联调中已踩过一次。
@router.get(
    "/{kb_id}/knowledge/{knowledge_id}",
    summary="知识文档详情",
    response_model=None,
)
async def get_knowledge(
    kb_id: str,
    knowledge_id: str,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """对齐契约 GetKnowledge：KB 读授权 + 租户过滤 + 填充标签。"""
    kb = await _require_kb_read(session, principal, kb_id)
    tenant_id = int(kb["tenant_id"])

    row = (
        await session.execute(
            text(
                f"SELECT {_KNOWLEDGE_COLUMNS} FROM knowledges "
                "WHERE id = :id AND tenant_id = :tenant_id "
                "AND knowledge_base_id = :kb_id AND deleted_at IS NULL LIMIT 1"
            ),
            {"id": knowledge_id, "tenant_id": tenant_id, "kb_id": kb_id},
        )
    ).mappings().first()

    if row is None:
        from app.core.exceptions import not_found

        raise not_found("Knowledge not found")

    # 未命中传 None（→ null），与契约attachTagsToKnowledge 的 `if ok` 分支一致
    tags = (await _load_tags(session, [knowledge_id])).get(knowledge_id)
    return {"success": True, "data": _to_knowledge(row, tags=tags)}


__all__ = ["router"]
