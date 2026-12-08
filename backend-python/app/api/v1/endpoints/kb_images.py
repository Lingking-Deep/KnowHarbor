"""知识库图片资产端点 —— 阶段 C1（GET / POST `/knowledge-bases/{id}/images`）。

## 为什么由 Python 独立承担

`coreOnly` 部署下这两条路由 契约侧**未注册**（裸 `404 page not found`），
属能力补齐，按任务书 §E1 口径**不计入 A 口径**。

## 边界：为什么这不算越过 AGENTS.md §2

图片资产列表读的是 `chunk_images` —— 一张由数据库触发器从 `chunks.image_info`
投影出来的**物化视图表**（`migrations/versioned/000113`）。
它已经是 PostgreSQL 里的普通行，不需要重建向量索引、不读对象存储、
不调用 DocReader。因此属于「Python 承担业务管理」的合法范围。

反例（明确**不**承接）：`POST /knowledge-bases/{id}/rebuild-index`、
`GET /knowledge/{id}/download` —— 前者要重建检索索引，后者要对象存储客户端。

## 契约对齐依据

- 路由：`路由契约:178-185`
  （`g.Viewer()` + `g.KBAccessRead("id")`）
- Handler：`契约定义:1215`（ListImages）/
  `:1396`（ListImagesPost）
- Gallery 契约解析：`数据类型契约:114`（ResolveGalleryConfig）
- 属性源注册：数据类型契约（builtin）/
  数据类型契约（system）
- SQL：契约定义
- 分页：`数据类型契约:311`（Pagination）

## 「同图多副本只列一次」

一张图可能被多个 chunk 引用（同一份文档的相邻分块都带它）。`winnerClause`
只保留「更新时间最新的那个 chunk 上的副本」，平局按 chunk_id、image_index
升序。照抄该子查询，否则同一个 image_key 会在列表里出现多次。
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends, Request
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import bad_request, forbidden, not_found
from app.core.gotime import go_time
from app.core.logging import get_logger
from app.core.responses import request_id_of
from app.db.session import get_session
from app.middleware.auth import AuthPrincipal, get_principal
from app.services.kb_authorization import (
    KBAccessDenied,
    KBAccessNotFound,
    resolve_kb_access,
)

logger = get_logger(__name__)

router = APIRouter(prefix="/knowledge-bases", tags=["知识库"])

# `maxKnowledgeIDFilter`（GET，受 URL 长度约束）/ `maxKnowledgeIDFilterBody`（POST）
_MAX_KNOWLEDGE_IDS_GET = 50
_MAX_KNOWLEDGE_IDS_POST = 1000

# LIKE 模式里需要转义的字符（对齐 `escapeLikeKeyword`）
_LIKE_ESCAPE_CHARS = (("\\", "\\\\"), ("%", "\\%"), ("_", "\\_"))


# ---------------------------------------------------------------------------
# Gallery 属性源（只复刻「参与 eligibility 判定」所需的部分）
# ---------------------------------------------------------------------------
#
# 这里不复制 Label / Description / Values —— 那些只在 `GET /images/config`
# 里出现，而本模块只负责列表。eligibility 只依赖每个属性的 ID 与三个 usage
# 标志，因此下面这张表是「契约的最小充分集」。
#
# 注册顺序即优先级（对齐 `RegisterGalleryAttrSource` 的注释）：
#   builtin 先（gallery_builtin_source.go 按文件名先于 image_attrs_gallery.go 编译），
#   system 后。名字冲突时用命名空间前缀区分，互不覆盖。

# (属性名, 默认 usage)
_BUILTIN_ATTRS: list[tuple[str, dict[str, bool]]] = [
    ("caption", {"in_filter": False, "in_searchfield": True, "in_sortfield": True}),
    ("ocr_text", {"in_filter": False, "in_searchfield": True, "in_sortfield": False}),
    ("created_at", {"in_filter": False, "in_searchfield": False, "in_sortfield": True}),
    ("updated_at", {"in_filter": False, "in_searchfield": False, "in_sortfield": True}),
    ("is_enabled", {"in_filter": True, "in_searchfield": False, "in_sortfield": False}),
]

# 对齐 `ImageAttrRegistry`（`数据类型契约:109`）的四个属性。
# Internal 的属性（layout.*）**不**进 filter 面：它们描述的是流水线自身的调度
# 输入，不是库内容的特征，给运营当筛选条件只会增加噪音。
_SYSTEM_ATTRS: list[tuple[str, dict[str, bool]]] = [
    ("contain.text", {"in_filter": True, "in_searchfield": False, "in_sortfield": False}),
    ("contain.data_visual", {"in_filter": True, "in_searchfield": False, "in_sortfield": False}),
    ("layout.margin", {"in_filter": False, "in_searchfield": False, "in_sortfield": False}),
    ("layout.upright", {"in_filter": False, "in_searchfield": False, "in_sortfield": False}),
]

# 默认搜索字段（对齐 `galleryDefaultSearchFields`）
_DEFAULT_SEARCH_FIELDS = ("builtin:caption", "builtin:ocr_text")


def _default_usage() -> dict[str, dict[str, bool]]:
    """返回 {namespaced_id: usage}，按注册顺序插入（Python 3.7+ dict 有序）。"""
    usage: dict[str, dict[str, bool]] = {}
    for name, flags in _BUILTIN_ATTRS:
        usage[f"builtin:{name}"] = dict(flags)
    for name, flags in _SYSTEM_ATTRS:
        usage[f"system:{name}"] = dict(flags)
    return usage


def _apply_tier(usage: dict[str, dict[str, bool]], tier: dict[str, Any] | None) -> None:
    """对齐 `galleryApplyTier`：按字段覆盖，nil 字段不改。

    tier.overrides 形如 `{"builtin:caption": {"in_filter": true}}`；
    未知 key（不是已注册属性）直接忽略 —— 与契约一致（它只遍历已注册属性）。
    """
    if not isinstance(tier, dict):
        return
    overrides = tier.get("overrides")
    if not isinstance(overrides, dict):
        return
    for attr_id, override in overrides.items():
        if attr_id not in usage or not isinstance(override, dict):
            continue
        target = usage[attr_id]
        for field in ("in_filter", "in_searchfield", "in_sortfield"):
            value = override.get(field)
            if isinstance(value, bool):
                target[field] = value


def _source_enabled(source_id: str, tiers: list[dict[str, Any] | None]) -> bool:
    """对齐 `gallerySourceEnabled`：user > kb > system，无人提及则默认启用。"""
    for tier in reversed(tiers):
        if not isinstance(tier, dict):
            continue
        sources = tier.get("sources")
        if isinstance(sources, dict) and source_id in sources:
            return bool(sources[source_id])
    return True


def _eligibility(
    tiers: list[dict[str, Any] | None],
) -> tuple[dict[str, bool], dict[str, bool], dict[str, bool]]:
    """对齐 `ResolveGalleryConfig` + `galleryEligibility`。

    返回 (filterable, searchable, sortable) 三个 id 集合。
    被 `sources` 关掉的源，其属性整体退出三个集合（因为 `AttrSources` 不包含
    该源时，`ResolveGalleryConfig` 根本不会把它的属性放进 Attributes）。
    """
    usage = _default_usage()
    for tier in tiers:
        _apply_tier(usage, tier)

    filterable: dict[str, bool] = {}
    searchable: dict[str, bool] = {}
    sortable: dict[str, bool] = {}

    for attr_id, flags in usage.items():
        source_id = attr_id.split(":", 1)[0]
        if not _source_enabled(source_id, tiers):
            continue
        if flags["in_filter"]:
            filterable[attr_id] = True
        if flags["in_searchfield"]:
            searchable[attr_id] = True
        if flags["in_sortfield"]:
            sortable[attr_id] = True
    return filterable, searchable, sortable


async def _resolve_gallery_tiers(
    session: AsyncSession, principal: AuthPrincipal
) -> list[dict[str, Any] | None]:
    """读 system 层与 user 层（KB 层尚未接线，对齐 契约层的注释）。

    ## system 层必须是「value_type='string' 且 value 是 JSON 字符串」

    契约层的 `resolveGalleryConfig` 调 `row.AsString()`，而 `AsString`
    （`数据类型契约:102`）先查 `ValueType == "string"`，
    再把 `Value`（jsonb）反序列化成 **契约层的 string**。也就是说：

        value_type = 'string'
        value      = "\"{\\\"overrides\\\":{...}}\""   ← jsonb 里的 JSON 字符串

    若直接把这个字符串再 `json.Unmarshal` 成 `GalleryPolicyTier`（第二次解析）。
    写成 jsonb object 反而会 `AsString` 失败 → 静默降级「无 overrides」。
    早期实现把 object 当配置吃进去，会让「系统层策略」这条路径在真实部署里
    表现为「配了但不生效」—— 比不实现更难排查。这里逐条照抄契约。

    ## user 层来自 users.preferences->'gallery'

    只有 user 层携带 mode / status（搜索字段开关是个人状态）。
    """
    tiers: list[dict[str, Any] | None] = [None, None, None]

    row = (
        await session.execute(
            text("SELECT value, value_type FROM system_settings WHERE key = 'gallery.policy' LIMIT 1"),
            {},
        )
    ).mappings().first()
    if row is not None and str(row["value_type"] or "") == "string":
        raw = row["value"]
        if isinstance(raw, str) and raw.strip():
            try:
                inner = json.loads(raw)
            except ValueError:
                inner = None
            if isinstance(inner, dict):
                tiers[0] = inner
            else:
                logger.warning("gallery.policy is not valid JSON; ignoring")

    user_id = str((principal.user or {}).get("id") or "")
    if user_id:
        prefs = (
            await session.execute(
                text("SELECT preferences FROM users WHERE id = :uid AND deleted_at IS NULL LIMIT 1"),
                {"uid": user_id},
            )
        ).scalar()
        if isinstance(prefs, dict):
            gallery = prefs.get("gallery")
            if isinstance(gallery, dict):
                tiers[2] = gallery
    return tiers


# ---------------------------------------------------------------------------
# 过滤条件构造（对齐 `buildImageAssetQuery` + `imageAssetDialect`）
# ---------------------------------------------------------------------------

def _escape_like(kw: str) -> str:
    for raw, escaped in _LIKE_ESCAPE_CHARS:
        kw = kw.replace(raw, escaped)
    return kw


def _field_expr(attr_id: str) -> tuple[str, str] | None:
    """把 namespaced attr id 映射为 (SQL 表达式, 类别)。

    类别：`column`（直接列）、`case`（布尔转文本）、`attr`（jsonb 取值）。
    对齐 `imageAssetDialect.value`：
    - builtin 的 caption / ocr_text → 直接列；
    - builtin 的 is_enabled → CASE WHEN ... 'true'/'false'；
    - builtin 的 created_at / updated_at → **不可**用于搜索/过滤（返回 None）；
    - 其它源的属性 → `attrs->>'name'`。
    属性名里若含引号/反斜杠直接拒绝（防 JSON path 逃逸，对齐 契约层的同名检查）。
    """
    if ":" not in attr_id:
        return None
    source, name = attr_id.split(":", 1)
    if not name:
        return None
    if source == "builtin":
        if name in ("caption", "ocr_text"):
            return f"i.{name}", "column"
        if name == "is_enabled":
            return "(CASE WHEN i.is_enabled THEN 'true' ELSE 'false' END)", "case"
        return None
    if any(ch in name for ch in ('"', "'", "\\")):
        return None
    return f"(i.attrs->>'{name}')", "attr"


def _sort_expr(attr_id: str) -> str:
    """排序表达式（对齐 `imageAssetDialect.sortKey`）。

    内置时间/布尔列直接排序；其余按「取不到值当空串」的大小写无关文本排序。
    """
    if ":" not in attr_id:
        return "i.created_at"
    source, name = attr_id.split(":", 1)
    if source == "builtin" and name in ("created_at", "updated_at", "is_enabled"):
        return f"i.{name}"
    resolved = _field_expr(attr_id)
    if resolved is None:
        return "i.created_at"
    return f"LOWER(COALESCE({resolved[0]}, ''))"


class _Filter:
    """一次列表请求的归一化筛选条件（对齐 `types.ImageAssetQuery`）。"""

    def __init__(self) -> None:
        self.keyword = ""
        self.search_fields: list[str] = []
        self.sort_by = ""
        self.sort_desc = True
        self.is_enabled: bool | None = None
        self.knowledge_ids: list[str] = []
        self.attr_filters: list[tuple[str, list[str]]] = []
        self.attr_rules_on: list[tuple[str, list[str]]] = []
        self.attr_rules_off: list[tuple[str, list[str]]] = []


def _sorted_items(mapping: dict[str, Any]) -> list[tuple[str, Any]]:
    """按 key 排序遍历 dict（对齐 `sortedKeys`：同一请求永远生成同一句 SQL）。"""
    return sorted(mapping.items(), key=lambda kv: kv[0])


def _constrain(
    flt: _Filter,
    filterable: dict[str, bool],
    searchable: dict[str, bool],
    sortable: dict[str, bool],
) -> None:
    """对齐 `constrainGalleryFilter`：把客户端传的字段裁到契约允许的范围。

    为什么必须裁：老客户端或手写调用方可能仍在传「这个部署已经不再提供」的
    字段。直接透传会让 SQL 里出现配置不承认的 JSON path，语义上等于让客户端
    定义契约。裁掉的字段静默忽略（不报错），因为契约收缩不应该让旧页面白屏。
    """
    flt.attr_filters = [(i, v) for i, v in flt.attr_filters if filterable.get(i) and v]
    flt.attr_rules_on = [(i, v) for i, v in flt.attr_rules_on if filterable.get(i) and v]
    flt.attr_rules_off = [(i, v) for i, v in flt.attr_rules_off if filterable.get(i) and v]
    if flt.search_fields:
        flt.search_fields = [i for i in flt.search_fields if searchable.get(i)]
        # 裁空 = 回落到服务端默认（caption + ocr_text），与契约注释一致
    if flt.sort_by and not sortable.get(flt.sort_by):
        flt.sort_by = ""


def _build_where(tenant_id: int, kb_id: str, flt: _Filter) -> tuple[str, list[Any], bool]:
    """构造 WHERE 子句、参数与「是否含 KB 范围之外的过滤」标志。

    逐条对齐 `imageAssetDialect.where`。参数顺序与 契约层的拼接顺序严格一致，
    因为参数是按位置绑定的：
        1. kb_id, tenant_id
        2. is_enabled（可选）
        3. knowledge_ids（可选）
        4. keyword 的每个 search field（可选）
        5. attr_filters 的每个值集（可选）
        6. on 规则的值集 → off 规则的值集（可选）
        7. knowledge_ids（scoped winner 再绑一次，可选）
    """
    clauses: list[str] = ["i.knowledge_base_id = :kb_id", "i.tenant_id = :tenant_id"]
    params: dict[str, Any] = {"kb_id": kb_id, "tenant_id": tenant_id}
    idx = 0

    def bind(value: Any) -> str:
        nonlocal idx
        key = f"p{idx}"
        idx += 1
        params[key] = value
        return f":{key}"

    def bind_list(values: list[Any]) -> str:
        return "(" + ", ".join(bind(v) for v in values) + ")"

    if flt.is_enabled is not None:
        clauses.append(f"i.is_enabled = {bind(bool(flt.is_enabled))}")
    if flt.knowledge_ids:
        clauses.append(f"i.knowledge_id IN {bind_list(list(flt.knowledge_ids))}")

    if flt.keyword:
        pattern = "%" + _escape_like(flt.keyword) + "%"
        matches: list[str] = []
        for attr_id in flt.search_fields:
            resolved = _field_expr(attr_id)
            if resolved is None:
                continue
            # 默认 backslash 转义的 ILIKE —— caption / ocr_text 上的 trigram 索引可服务它
            matches.append(f"{resolved[0]} ILIKE {bind(pattern)}")
        if not matches:
            matches = ["1 = 0"]
        clauses.append("(" + " OR ".join(matches) + ")")

    for attr_id, values in flt.attr_filters:
        resolved = _field_expr(attr_id)
        if resolved is None or not values:
            continue
        expr = resolved[0]
        # 从未被观测到的图片不受该属性约束：缺席是沉默，不是不匹配
        clauses.append(f"({expr} IS NULL OR {expr} IN {bind_list(list(values))})")

    if flt.attr_rules_off:
        off_parts: list[str] = []
        for attr_id, values in flt.attr_rules_off:
            resolved = _field_expr(attr_id)
            if resolved is None or not values:
                continue
            expr = resolved[0]
            off_parts.append(f"({expr} IS NOT NULL AND {expr} IN {bind_list(list(values))})")
        if off_parts:
            on_parts: list[str] = []
            for attr_id, values in flt.attr_rules_on:
                resolved = _field_expr(attr_id)
                if resolved is None or not values:
                    continue
                expr = resolved[0]
                on_parts.append(f"({expr} IS NOT NULL AND {expr} IN {bind_list(list(values))})")
            on_sql = " OR ".join(on_parts) if on_parts else "1 = 0"
            off_sql = " OR ".join(off_parts)
            # 「on」压过「off」：强制的显示优先于强制的隐藏
            clauses.append(f"(({on_sql}) OR NOT ({off_sql}))")

    filtered = len(clauses) > 2

    # winner 子查询：同一 image_key 只保留一份
    if flt.knowledge_ids:
        winner = (
            "NOT EXISTS (SELECT 1 FROM chunk_images o "
            "WHERE o.knowledge_base_id = i.knowledge_base_id AND o.tenant_id = i.tenant_id "
            "AND o.image_key = i.image_key "
            f"AND o.knowledge_id IN {bind_list(list(flt.knowledge_ids))} "
            "AND (o.updated_at > i.updated_at "
            "OR (o.updated_at = i.updated_at AND (o.chunk_id < i.chunk_id "
            "OR (o.chunk_id = i.chunk_id AND o.image_index < i.image_index)))))"
        )
    else:
        winner = (
            "NOT EXISTS (SELECT 1 FROM chunk_images o "
            "WHERE o.knowledge_base_id = i.knowledge_base_id AND o.tenant_id = i.tenant_id "
            "AND o.image_key = i.image_key AND (o.updated_at > i.updated_at "
            "OR (o.updated_at = i.updated_at AND (o.chunk_id < i.chunk_id "
            "OR (o.chunk_id = i.chunk_id AND o.image_index < i.image_index)))))"
        )
    clauses.append(winner)
    return " AND ".join(clauses), params, filtered


# ---------------------------------------------------------------------------
# 公共流程
# ---------------------------------------------------------------------------

async def _require_kb_read(
    session: AsyncSession, principal: AuthPrincipal, kb_id: str
) -> None:
    try:
        await resolve_kb_access(session, principal, kb_id, required_role="viewer")
    except KBAccessNotFound:
        raise not_found("knowledge base not found") from None
    except KBAccessDenied:
        raise forbidden("access denied") from None


async def _list_images(
    session: AsyncSession,
    principal: AuthPrincipal,
    kb_id: str,
    flt: _Filter,
    page: int,
    page_size: int,
    request: Request,
) -> Any:
    await _require_kb_read(session, principal, kb_id)

    kb_row = (
        await session.execute(
            text(
                "SELECT id, tenant_id FROM knowledge_bases "
                "WHERE id = :id AND deleted_at IS NULL LIMIT 1"
            ),
            {"id": kb_id},
        )
    ).mappings().first()
    if kb_row is None:
        raise not_found("knowledge base not found")
    tenant_id = int(kb_row["tenant_id"])

    tiers = await _resolve_gallery_tiers(session, principal)
    filterable, searchable, sortable = _eligibility(tiers)
    _constrain(flt, filterable, searchable, sortable)

    where_sql, params, filtered = _build_where(tenant_id, kb_id, flt)

    if filtered:
        count_sql = f"SELECT COUNT(*) FROM chunk_images i WHERE {where_sql}"
        total = int((await session.execute(text(count_sql), params)).scalar() or 0)
    else:
        # 无过滤时「总数 = 不同图片数」：DISTINCT 放在子查询里而不是
        # COUNT(DISTINCT ...)，因为后者在 PG 上必然排序，而前者能沿
        # copies 索引有序走一遍（Go 注释原话）。
        count_sql = (
            "SELECT COUNT(*) FROM (SELECT DISTINCT i.image_key FROM chunk_images i "
            "WHERE i.knowledge_base_id = :kb_id AND i.tenant_id = :tenant_id) d"
        )
        total = int(
            (
                await session.execute(
                    text(count_sql), {"kb_id": kb_id, "tenant_id": tenant_id}
                )
            ).scalar()
            or 0
        )

    direction = "ASC" if not flt.sort_desc else "DESC"
    order = f"{_sort_expr(flt.sort_by)} {direction}, i.chunk_id {direction}, i.image_index {direction}"

    page_params = dict(params)
    page_params["limit"] = page_size
    page_params["offset"] = (page - 1) * page_size

    rows = (
        await session.execute(
            text(
                "SELECT i.chunk_id, i.knowledge_id, i.chunk_type, i.is_enabled, i.status, "
                "i.created_at, i.updated_at, i.image_index, i.url, i.original_url, "
                "i.caption, i.ocr_text, i.attrs::text AS attrs_json "
                f"FROM chunk_images i WHERE {where_sql} ORDER BY {order} "
                "LIMIT :limit OFFSET :offset"
            ),
            page_params,
        )
    ).mappings().all()

    # 批量解析来源文档名（对齐 resolveImageAssetSourceNames）：一次 IN 查询，
    # 不做 N+1；文档已删则留空名，前端回落到 knowledge_id。
    knowledge_ids = sorted({str(r["knowledge_id"]) for r in rows if r["knowledge_id"]})
    source_names: dict[str, str] = {}
    if knowledge_ids:
        name_rows = (
            await session.execute(
                text(
                    "SELECT id, title FROM knowledges "
                    "WHERE tenant_id = :tid AND id = ANY(:ids)"
                ),
                {"tid": tenant_id, "ids": knowledge_ids},
            )
        ).mappings().all()
        source_names = {str(r["id"]): str(r["title"] or "") for r in name_rows}

    assets: list[dict[str, Any]] = []
    for r in rows:
        attrs: Any = {}
        raw_attrs = r["attrs_json"]
        if raw_attrs:
            try:
                decoded = json.loads(raw_attrs)
                if isinstance(decoded, dict):
                    attrs = decoded
            except ValueError:
                attrs = {}
        assets.append(
            {
                "id": f"{r['chunk_id']}#{r['image_index']}",
                "chunk_id": r["chunk_id"],
                "knowledge_id": r["knowledge_id"],
                "source_name": source_names.get(str(r["knowledge_id"]), ""),
                "chunk_type": r["chunk_type"] or "",
                "url": r["url"] or "",
                "original_url": r["original_url"] or "",
                "caption": r["caption"] or "",
                "ocr_text": r["ocr_text"] or "",
                "attrs": attrs,
                "is_enabled": bool(r["is_enabled"]),
                "status": int(r["status"] or 0),
                "created_at": go_time(r["created_at"]),
                "updated_at": go_time(r["updated_at"]),
            }
        )

    return {
        "success": True,
        "data": assets,
        "total": total,
        "page": page,
        "page_size": page_size,
        "request_id": request_id_of(request),
    }


def _read_pagination(page_raw: Any, size_raw: Any) -> tuple[int, int]:
    """对齐 `Pagination.GetPage` / `GetPageSize`：默认 1 / 20，上限 1000。"""
    try:
        page = int(page_raw)
    except (TypeError, ValueError):
        page = 0
    try:
        size = int(size_raw)
    except (TypeError, ValueError):
        size = 0
    if page < 1:
        page = 1
    if size < 1:
        size = 20
    if size > 1000:
        size = 1000
    return page, size


def _clean_ids(raw: Any, cap: int) -> list[str]:
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for item in raw:
        value = str(item).strip()
        if not value:
            continue
        out.append(value)
        if len(out) >= cap:
            break
    return out


# ---------------------------------------------------------------------------
# GET /knowledge-bases/{id}/images
# ---------------------------------------------------------------------------

@router.get("/{kb_id}/images", summary="知识库图片资产分页列表（query 参数版）", response_model=None)
async def list_kb_images(
    kb_id: str,
    request: Request,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> Any:
    """对齐契约 ListImages。

    ## knowledge_ids 在 GET 上有 50 的上限

    契约层的理由：URL 长度有实际限制，而「按来源文档筛选」的多选在 GET 上会
    无限膨胀。超长选择走 POST 版（上限 1000）。这里逐条照抄 —— 不是随手
    加的限制，而是 GET / POST 两个变体分工的契约。

    ## attr_filters / attr_rules 是 JSON 字符串

    它们是 query 参数，值本身是 JSON 文本（`{"builtin:is_enabled":["true"]}`）。
    解析失败时**静默忽略**（对齐契约：`if err := json.Unmarshal(...); err == nil`），
    因为一个坏掉的筛选值不该让整个图库空白。
    """
    query = request.query_params
    page, page_size = _read_pagination(query.get("page"), query.get("page_size"))

    flt = _Filter()
    flt.keyword = (query.get("keyword") or "").strip()
    flt.sort_by = (query.get("sort_by") or "").strip()
    sort_order = query.get("sort_order")
    flt.sort_desc = (sort_order or "desc") != "asc"
    if query.get("is_enabled") is not None:
        flt.is_enabled = query.get("is_enabled") == "true"

    raw_ids = query.get("knowledge_ids")
    if raw_ids:
        ids: list[str] = []
        for part in raw_ids.split(","):
            value = part.strip()
            if not value:
                continue
            ids.append(value)
            if len(ids) >= _MAX_KNOWLEDGE_IDS_GET:
                break
        flt.knowledge_ids = ids

    raw_search_in = query.get("search_in")
    if raw_search_in:
        flt.search_fields = [p.strip() for p in raw_search_in.split(",") if p.strip()]
    if not flt.search_fields:
        flt.search_fields = list(_DEFAULT_SEARCH_FIELDS)

    raw_filters = query.get("attr_filters")
    if raw_filters:
        try:
            parsed = json.loads(raw_filters)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            for attr_id, values in _sorted_items(parsed):
                if isinstance(values, list):
                    cleaned = [str(v).strip() for v in values if str(v).strip()]
                    if cleaned:
                        flt.attr_filters.append((str(attr_id), cleaned))

    raw_rules = query.get("attr_rules")
    if raw_rules:
        try:
            parsed_rules = json.loads(raw_rules)
        except ValueError:
            parsed_rules = None
        if isinstance(parsed_rules, dict):
            for attr_id, verdicts in _sorted_items(parsed_rules):
                if not isinstance(verdicts, dict):
                    continue
                on_values: list[str] = []
                off_values: list[str] = []
                for value, verdict in _sorted_items(verdicts):
                    if verdict == "on":
                        on_values.append(str(value))
                    elif verdict == "off":
                        off_values.append(str(value))
                if on_values:
                    flt.attr_rules_on.append((str(attr_id), on_values))
                if off_values:
                    flt.attr_rules_off.append((str(attr_id), off_values))

    return await _list_images(session, principal, kb_id, flt, page, page_size, request)


# ---------------------------------------------------------------------------
# POST /knowledge-bases/{id}/images
# ---------------------------------------------------------------------------

@router.post("/{kb_id}/images", summary="知识库图片资产分页列表（body 版）", response_model=None)
async def list_kb_images_post(
    kb_id: str,
    request: Request,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> Any:
    """对齐契约 ListImagesPost。

    ## 为什么需要这个 body 变体

    来源文档的「全选」会一次性提交整库的 knowledge_id。GET 版受 URL 长度
    限制只能带 50 个，于是需要一个把筛选条件放进 body 的通道，上限放宽到 1000。
    除此之外与 GET 完全同义 —— 因此两者共用 `_list_images`。

    ## 空 body 是合法的

    Go 用 `c.ShouldBindJSON(&body)` 并对 `io.EOF` 放行：不传 body 等价于
    「用默认筛选条件列第一页」。这里照抄 —— 不接受空 body 会让「无筛选刷新」
    这个最常用的调用直接 400。
    """
    body_raw = await request.body()
    payload: dict[str, Any] = {}
    if body_raw:
        try:
            decoded = json.loads(body_raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise bad_request("Invalid request parameters") from None
        if not isinstance(decoded, dict):
            raise bad_request("Invalid request parameters")
        payload = decoded

    page, page_size = _read_pagination(payload.get("page"), payload.get("page_size"))

    raw_ids = payload.get("knowledge_ids")
    if isinstance(raw_ids, list) and len(raw_ids) > _MAX_KNOWLEDGE_IDS_POST:
        raise bad_request(f"knowledge_ids exceeds the cap of {_MAX_KNOWLEDGE_IDS_POST}")

    flt = _Filter()
    flt.keyword = str(payload.get("keyword") or "").strip()
    flt.sort_by = str(payload.get("sort_by") or "").strip()
    flt.sort_desc = str(payload.get("sort_order") or "desc") != "asc"
    if isinstance(payload.get("is_enabled"), bool):
        flt.is_enabled = bool(payload["is_enabled"])
    flt.knowledge_ids = _clean_ids(raw_ids, _MAX_KNOWLEDGE_IDS_POST)

    raw_search_in = payload.get("search_in")
    if isinstance(raw_search_in, list):
        flt.search_fields = [str(p).strip() for p in raw_search_in if str(p).strip()]
    if not flt.search_fields:
        flt.search_fields = list(_DEFAULT_SEARCH_FIELDS)

    raw_filters = payload.get("attr_filters")
    if isinstance(raw_filters, dict):
        for attr_id, values in _sorted_items(raw_filters):
            if isinstance(values, list):
                cleaned = [str(v).strip() for v in values if str(v).strip()]
                if cleaned:
                    flt.attr_filters.append((str(attr_id), cleaned))

    raw_rules = payload.get("attr_rules")
    if isinstance(raw_rules, dict):
        for attr_id, verdicts in _sorted_items(raw_rules):
            if not isinstance(verdicts, dict):
                continue
            on_values: list[str] = []
            off_values: list[str] = []
            for value, verdict in _sorted_items(verdicts):
                if verdict == "on":
                    on_values.append(str(value))
                elif verdict == "off":
                    off_values.append(str(value))
            if on_values:
                flt.attr_rules_on.append((str(attr_id), on_values))
            if off_values:
                flt.attr_rules_off.append((str(attr_id), off_values))

    return await _list_images(session, principal, kb_id, flt, page, page_size, request)


__all__ = ["router"]
