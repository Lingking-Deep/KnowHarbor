"""FAQ 条目端点 —— 阶段 C1 能力补齐。

## 为什么这组端点在 契约侧不可用（而不只是"未迁移"）

`coreOnly`（`KNOWHARBOR_SINGLE_WORKSPACE_MODE=true`）下 契约层的
`RegisterKnowledgeRoutes` 只注册 core 子集，**FAQ 路由整体不注册**。
实测 `GET /api/v1/knowledge-bases/{id}/faq/entries` 返回
`404 page not found`（gin 的裸 404，不是业务错误信封）。

因此这 9 条不是"从 Go 搬过来"，而是**能力补齐**：契约定义里存在实现但
当前部署形态下不可达。按任务书 §E1 口径，它们**不计入 A 口径**
（真实迁移端点数 / 312），只在 `remaining-endpoints.md` 里单列说明。

## 契约对齐依据

对照 契约定义、契约定义、
数据类型契约。

## 存储模型：FAQ 条目就是 chunks

FAQ 条目不是独立表，而是归属于一个 `type='faq'` 的 **knowledge** 行下的
`chunks` 行（`chunk_type='faq'`）。这意味着：

1. `entry.id` 实际是 `chunks.seq_id`（**不是** uuid 主键）。契约层的
   `FAQEntry.ID` 直接取 `chunk.SeqID`，前端拿这个数字做 `/faq/entries/{entry_id}`。
2. 若该 KB 下还没有 `type='faq'` 的 knowledge 行，`ListFAQEntries` 返回空页
   而不是 404（Go `if faqKnowledge == nil { return empty }`）。
3. `standard_question` / `similar_questions` / `answers` 都存在
   `chunks.metadata`（jsonb）里，键名是小写下划线；`chunks.content` 是
   由 `buildFAQChunkContent` 拼出来的可检索文本，**不是**权威数据源。

## 不实现的部分（显式 501，不静默降级）

- `POST /faq/entries`（批量导入）：需要走 Python 侧的任务队列跑异步导入 +
  内容安全校验 + 批次内/库内去重。`app/tasks/functions.py` 里没有对应执行器，
  投递到 Python 队列是假成功。改用同步路径 `POST /faq/entry`（单条创建）。
- `POST /faq/entries/{id}/similar-questions`：契约侧会调用模型生成相似问题，
  Python 没有 modelruntime 客户端。
- `GET /faq/entries/export`：导出格式依赖 契约层的 `FAQExportEntry` 组装规则与
  流式写出，且属读侧低优先级，留给 Go。
`/faq/search` 见文件末尾的实现说明。
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.endpoints.kb_knowledge import _KNOWLEDGE_COLUMNS, _iso, _json_col
from app.core.exceptions import AppError, bad_request, not_found
from app.core.logging import get_logger
from app.db.session import get_session, get_write_session
from app.middleware.auth import AuthPrincipal, get_principal
from app.services.kb_audit import record_kb_activity
from app.services.kb_authorization import (
    KBAccessDenied,
    KBAccessNotFound,
    resolve_kb_access,
    require_kb_role_access,
)

logger = get_logger(__name__)

router = APIRouter(prefix="/knowledge-bases", tags=["FAQ"])

# 对齐 types.Pagination 的 getter（page_size 缺省 20，上限 1000）
_PAGE_DEFAULT = 1
_PAGE_SIZE_DEFAULT = 20
_PAGE_SIZE_MAX = 1000

# ChunkFlagRecommended = 1 << 0
_FLAG_RECOMMENDED = 1

_VALID_SEARCH_FIELDS = {"standard_question", "similar_questions", "answers"}
_VALID_ANSWER_STRATEGY = {"all", "random"}

_FAQ_CHUNK_COLUMNS = (
    "id, tenant_id, knowledge_base_id, knowledge_id, content, is_enabled, "
    "chunk_type, metadata, tag_id, flags, seq_id, created_at, updated_at"
)

# 对齐契约 upload_limit 的 1 MiB body 上限（与 kb_extras / kb_tags 一致）
_FAQ_BODY_MAX_BYTES = 1 << 20


async def _read_body(request: Request) -> dict[str, Any]:
    """读取 JSON 对象请求体（2026-12-12 审查修复 H2：此前本模块调用了未定义的 _read_body）。

    与 kb_extras._read_body 行为一致：超限 / 非 JSON / 非对象一律 400。
    """
    body = await request.body()
    if len(body) > _FAQ_BODY_MAX_BYTES:
        raise bad_request("request body is too large")
    if not body:
        return {}
    try:
        decoded = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise bad_request("Invalid request parameters") from None
    if not isinstance(decoded, dict):
        raise bad_request("Invalid request parameters")
    return decoded


async def _get_write_session_dep(request: Request):
    """可写会话依赖。

    `get_app_settings` 是 `Depends()` 用的请求级读取器（`request.app.state.settings`），
    住在 `app/api/deps.py`；`app/core/config.py` 只有无参的 `get_settings()`。
    写成 `from app.core.config import get_app_settings` 会在容器里 ImportError，
    使所有走本依赖的 FAQ 写端点 500（单测注入自定义 session，覆盖不到这条路径）。
    """
    from app.api.deps import get_app_settings

    settings = get_app_settings(request)
    async for session in get_write_session(settings):
        yield session


def _paging(page: int, page_size: int) -> tuple[int, int]:
    """对齐 Pagination.GetPage / GetPageSize / Offset / Limit。"""
    p = page if page and page >= 1 else _PAGE_DEFAULT
    ps = page_size if page_size and page_size >= 1 else _PAGE_SIZE_DEFAULT
    if ps > _PAGE_SIZE_MAX:
        ps = _PAGE_SIZE_MAX
    return p, ps


async def _require_faq_kb(
    session: AsyncSession, principal: AuthPrincipal, kb_id: str, *, write: bool
) -> dict[str, Any]:
    """门禁 + 类型校验，复刻契约 validateFAQKnowledgeBase。

    Go 在 handler 层先过路由守卫（KBAccessRead / KBAccessWrite），
    再在 service 里做 `validateFAQKnowledgeBase`：
    - KB 不存在 -> 404「知识库不存在」
    - KB 类型不是 faq -> 400「仅 FAQ 知识库支持该操作」

    这里把两步合并，顺序保持一致（先授权后类型），因为先报 400 再报 403
    会把「这个 kb 存在且是 faq」这一信息泄露给无权调用者。
    """
    from app.core.exceptions import forbidden

    # 2026-12-12 H5-3：写路径换 require_kb_role_access(editor)（去掉旧门禁的归属层），
    # 工作空间 viewer 先拦；读路径保持原样。
    if write and (getattr(principal, "role", "") or "").lower() in ("viewer", "readonly", "read"):
        raise forbidden("查看权限账号不能执行写操作")
    try:
        kb = (
            await require_kb_role_access(session, principal, kb_id, "editor")
            if write
            else await resolve_kb_access(session, principal, kb_id, required_role="viewer")
        )
    except KBAccessNotFound:
        raise not_found("知识库不存在") from None
    except KBAccessDenied:
        raise forbidden("当前空间角色无权执行该操作" if write else "access denied") from None

    if str(kb.get("type") or "") != "faq":
        raise bad_request("仅 FAQ 知识库支持该操作")
    return kb


async def _find_faq_knowledge(
    session: AsyncSession, tenant_id: int, kb_id: str
) -> dict[str, Any] | None:
    """找该 KB 下 type='faq' 的 knowledge 行。

    对齐契约 findFAQKnowledge：按 `ListKnowledgeByKnowledgeBaseID` 顺序取
    第一个 faq 行。没有就返回 None（列表端点据此返回空页）。
    """
    return (
        (
            await session.execute(
                text(
                    f"SELECT {_KNOWLEDGE_COLUMNS} FROM knowledges "
                    "WHERE tenant_id = :tid AND knowledge_base_id = :kb_id "
                    "AND type = 'faq' AND deleted_at IS NULL "
                    "ORDER BY created_at ASC LIMIT 1"
                ),
                {"tid": tenant_id, "kb_id": kb_id},
            )
        )
        .mappings()
        .first()
    )


def _faq_metadata(row: Any) -> dict[str, Any]:
    """从 chunks.metadata 取 FAQ 元数据。

    Go `chunk.FAQMetadata()` 解析失败返回 error；这里退化为用 content 兜底，
    与 `chunkToFAQEntry` 的 `if meta == nil { meta = &{StandardQuestion: chunk.Content} }`
    一致 —— 元数据缺失的旧数据仍应能出现在列表里，而不是让整页 500。
    """
    raw = _json_col(row["metadata"])
    if isinstance(raw, dict) and raw.get("standard_question"):
        return raw
    return {"standard_question": row["content"] or ""}


def _to_faq_entry(row: Any, kb: dict[str, Any], tag_map: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """对齐 types.FAQEntry 的 JSON 形态（字段名、无 omitempty 的键）。

    `ID` 取 `seq_id`（entry_id 是 seq 号而非 uuid）；`TagID` 取标签的 `seq_id`。
    """
    meta = _faq_metadata(row)
    strategy = str(meta.get("answer_strategy") or "all")
    tag = tag_map.get(str(row["tag_id"] or ""))
    flags = int(row["flags"] or 0)
    faq_cfg = _json_col(kb.get("faq_config")) or {}
    index_mode = str(faq_cfg.get("index_mode") or "question_answer")

    return {
        "id": int(row["seq_id"] or 0),
        "chunk_id": row["id"],
        "knowledge_id": row["knowledge_id"],
        "knowledge_base_id": row["knowledge_base_id"],
        "tag_id": int(tag["seq_id"]) if tag else 0,
        "tag_name": str(tag["name"]) if tag else "",
        "is_enabled": bool(row["is_enabled"]),
        "is_recommended": bool(flags & _FLAG_RECOMMENDED),
        "standard_question": str(meta.get("standard_question") or ""),
        "similar_questions": list(meta.get("similar_questions") or []),
        "negative_questions": list(meta.get("negative_questions") or []),
        "answers": list(meta.get("answers") or []),
        "answer_strategy": strategy,
        "index_mode": index_mode,
        "updated_at": _iso(row["updated_at"]),
        "created_at": _iso(row["created_at"]),
        "chunk_type": row["chunk_type"],
    }


async def _load_tags_for(
    session: AsyncSession, tenant_id: int, tag_ids: list[str]
) -> dict[str, dict[str, Any]]:
    """批量取标签（id -> {name, seq_id}），对齐 契约层的 tagNameMap / tagSeqIDMap。"""
    if not tag_ids:
        return {}
    rows = (
        await session.execute(
            text(
                "SELECT id, name, seq_id FROM knowledge_tags "
                "WHERE tenant_id = :tid AND id = ANY(:ids)"
            ),
            {"tid": tenant_id, "ids": tag_ids},
        )
    ).mappings().all()
    return {str(r["id"]): {"name": r["name"], "seq_id": r["seq_id"]} for r in rows}


def _parse_bool_query(raw: str | None) -> bool | None:
    """对齐契约 parseOptionalFAQEnabled：区分"未传"与"显式 false"。"""
    if raw is None:
        return None
    value = raw.strip().lower()
    if value == "true":
        return True
    if value == "false":
        return False
    raise bad_request("is_enabled must be true or false")


@router.get("/{kb_id}/faq/entries", summary="FAQ 条目列表", response_model=None)
async def list_faq_entries(
    kb_id: str,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
    page: int = Query(1, ge=0),
    page_size: int = Query(20, ge=0),
    tag_id: int | None = Query(None),
    tag_ids: str | None = Query(None),
    keyword: str | None = Query(None),
    search_field: str | None = Query(None),
    sort_order: str | None = Query(None),
    is_enabled: str | None = Query(None),
) -> dict[str, Any]:
    """对齐契约 ListEntries。

    ## 为什么"没有 faq knowledge"返回空页而不是 404

    KB 是 faq 类型但还没导入任何条目时，契约层的 `findFAQKnowledge` 返回 nil，
    service 直接 `return NewPageResult(0, page, []*FAQEntry{})`。
    返回 404 会让前端把"空 FAQ 库"渲染成错误态。

    ## 标签过滤的双通道

    `tag_ids`（uuid，逗号分隔，OR 语义）与 `tag_id`（遗留的 seq 号）并存。
    契约层的优先级：`tag_ids` 非空时忽略 `tag_id`；只有 `tag_ids` 为空且
    `tag_id > 0` 时才把 seq 号翻译成 uuid。seq 号查不到 -> 404「标签不存在」。
    """
    kb = await _require_faq_kb(session, principal, kb_id, write=False)
    tenant_id = int(kb["tenant_id"])
    p, ps = _paging(page, page_size)

    tag_uuid_list = [t.strip() for t in (tag_ids or "").split(",") if t.strip()]
    if not tag_uuid_list and tag_id and tag_id > 0:
        tag_row = (
            await session.execute(
                text(
                    "SELECT id FROM knowledge_tags WHERE tenant_id = :tid AND seq_id = :sid "
                    "AND deleted_at IS NULL LIMIT 1"
                ),
                {"tid": tenant_id, "sid": tag_id},
            )
        ).mappings().first()
        if tag_row is None:
            raise not_found("标签不存在")
        tag_uuid_list = [str(tag_row["id"])]

    enabled_filter = _parse_bool_query(is_enabled)

    knowledge = await _find_faq_knowledge(session, tenant_id, kb_id)
    if knowledge is None:
        return {"success": True, "data": {"total": 0, "page": p, "page_size": ps, "data": []}}

    sf = (search_field or "").strip()
    if sf and sf not in _VALID_SEARCH_FIELDS:
        raise bad_request(f"search_field must be one of {sorted(_VALID_SEARCH_FIELDS)}")

    # 过滤条件拼装：全部用绑定参数，不用字符串插值
    wheres = [
        "tenant_id = :tid",
        "knowledge_id = :kid",
        "chunk_type = 'faq'",
        "deleted_at IS NULL",
    ]
    params: dict[str, Any] = {"tid": tenant_id, "kid": knowledge["id"]}

    if tag_uuid_list:
        wheres.append("tag_id = ANY(:tag_ids)")
        params["tag_ids"] = tag_uuid_list
    if enabled_filter is not None:
        wheres.append("is_enabled = :enabled")
        params["enabled"] = enabled_filter

    kw = (keyword or "").strip()
    if kw:
        like = f"%{kw}%"
        params["kw"] = like
        if sf == "standard_question":
            wheres.append("metadata->>'standard_question' ILIKE :kw")
        elif sf == "similar_questions":
            wheres.append("metadata->'similar_questions'::text ILIKE :kw")
        elif sf == "answers":
            wheres.append("metadata->'answers'::text ILIKE :kw")
        else:
            # 默认搜全部：标准问题 + 相似问题 + 答案
            wheres.append(
                "(metadata->>'standard_question' ILIKE :kw "
                "OR metadata->'similar_questions'::text ILIKE :kw "
                "OR metadata->'answers'::text ILIKE :kw)"
            )

    order = "updated_at DESC"
    if (sort_order or "").strip().lower() == "asc":
        order = "updated_at ASC"

    where_sql = " AND ".join(wheres)
    total = (
        await session.execute(
            text(f"SELECT count(*) FROM chunks WHERE {where_sql}"), params
        )
    ).scalar_one()

    rows = (
        await session.execute(
            text(
                f"SELECT {_FAQ_CHUNK_COLUMNS} FROM chunks WHERE {where_sql} "
                f"ORDER BY {order}, seq_id DESC LIMIT :lim OFFSET :off"
            ),
            {**params, "lim": ps, "off": (p - 1) * ps},
        )
    ).mappings().all()

    # 一次性取全部标签，避免 N+1（Go 也是先收集 tagIDs 再 GetByIDs）
    tag_map = await _load_tags_for(
        session, tenant_id, [str(r["tag_id"]) for r in rows if r["tag_id"]]
    )
    entries = [_to_faq_entry(r, kb, tag_map) for r in rows]

    return {"success": True, "data": {"total": int(total), "page": p, "page_size": ps, "data": entries}}



# 注册顺序约束（Starlette 按注册顺序匹配，路径宽度相同即抢占）：
# `/{kb_id}/faq/entries/export` 与 `/{kb_id}/faq/entries/{entry_id}` 同为 5 段，
# 若后者先注册，`export` 会被当作 entry_id 解析为 int 而返回 422
# （实测：GET .../faq/entries/export -> 422 int_parsing）。故导出必须前移。
# ---------------------------------------------------------------------------
# 导出（纯 DB 读，不依赖向量索引）
# ---------------------------------------------------------------------------

@router.get("/{kb_id}/faq/entries/export", summary="导出 FAQ 条目（CSV/JSON）", response_model=None)
async def export_faq_entries(
    kb_id: str,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
    format: str | None = Query(None),
) -> Any:
    """对齐契约 ExportEntries（`?format=json` 走 JSON，其余 CSV）。

    ## 为什么这个端点可以脱离 Go 独立成立

    导出只读 `chunks.metadata` 与标签表 —— 不查向量库、不调模型。
    契约层的 `ExportFAQEntries` 同样只是 `ListAllFAQChunksForExport` + 拼装。

    ## CSV 必须带 UTF-8 BOM

    Go 显式写了 `\xEF\xBB\xBF`。没有 BOM 时 Excel（简体中文 Windows 环境）
    会把 UTF-8 当成 GBK 打开，整列中文变乱码。这不是锦上添花 ——
    导出的主要消费者就是 Excel。

    ## 导出格式与导入格式兼容（JSON 分支）

    `FAQExportEntry` 的字段刻意为与 `FAQEntryPayload` 对齐（Go 注释：
    「便于导出 → 编辑 → 重新导入循环」），因此 `id`/`tag_name` 用 omitempty，
    而 `standard_question` / `is_enabled` / `is_recommended` 恒出现。
    """
    kb = await _require_faq_kb(session, principal, kb_id, write=False)
    tenant_id = int(kb["tenant_id"])

    knowledge = await _find_faq_knowledge(session, tenant_id, kb_id)
    rows: list[Any] = []
    if knowledge is not None:
        rows = list(
            (
                await session.execute(
                    text(
                        f"SELECT {_FAQ_CHUNK_COLUMNS} FROM chunks "
                        "WHERE tenant_id = :tid AND knowledge_id = :kid "
                        "AND chunk_type = 'faq' AND deleted_at IS NULL "
                        "ORDER BY seq_id ASC"
                    ),
                    {"tid": tenant_id, "kid": knowledge["id"]},
                )
            )
            .mappings()
            .all()
        )

    tag_map = await _load_tags_for(
        session, tenant_id, [str(r["tag_id"]) for r in rows if r["tag_id"]]
    )

    want_json = str(format or "").strip().lower() == "json"

    if want_json:
        export: list[dict[str, Any]] = []
        for r in rows:
            meta = _faq_metadata(r)
            tag = tag_map.get(str(r["tag_id"] or ""))
            entry: dict[str, Any] = {}
            seq = int(r["seq_id"] or 0)
            if seq:
                entry["id"] = seq
            if tag:
                entry["tag_name"] = str(tag["name"])
            entry["standard_question"] = str(meta.get("standard_question") or "")
            similar = list(meta.get("similar_questions") or [])
            if similar:
                entry["similar_questions"] = similar
            negative = list(meta.get("negative_questions") or [])
            if negative:
                entry["negative_questions"] = negative
            answers = list(meta.get("answers") or [])
            if answers:
                entry["answers"] = answers
            strategy = str(meta.get("answer_strategy") or "")
            if strategy:
                entry["answer_strategy"] = strategy
            entry["is_enabled"] = bool(r["is_enabled"])
            entry["is_recommended"] = bool(int(r["flags"] or 0) & _FLAG_RECOMMENDED)
            export.append(entry)

        return JSONResponse(
            status_code=200,
            content=export,
            headers={
                "Content-Type": "application/json; charset=utf-8",
                "Content-Disposition": 'attachment; filename="faq_export.json"',
            },
        )

    # CSV 分支：表头固定，按 Go buildFAQCSV 的列序
    import csv
    import io

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        ["standard_question", "similar_questions", "negative_questions", "answers",
         "answer_strategy", "tag_name", "is_enabled", "is_recommended"]
    )
    for r in rows:
        meta = _faq_metadata(r)
        tag = tag_map.get(str(r["tag_id"] or ""))
        writer.writerow(
            [
                str(meta.get("standard_question") or ""),
                " | ".join(str(x) for x in (meta.get("similar_questions") or [])),
                " | ".join(str(x) for x in (meta.get("negative_questions") or [])),
                " | ".join(str(x) for x in (meta.get("answers") or [])),
                str(meta.get("answer_strategy") or "all"),
                str(tag["name"]) if tag else "",
                "true" if r["is_enabled"] else "false",
                "true" if int(r["flags"] or 0) & _FLAG_RECOMMENDED else "false",
            ]
        )

    # UTF-8 BOM：Excel 不带 BOM 会按 GBK 解码，中文全乱码
    payload = ("\ufeff" + buf.getvalue()).encode("utf-8")
    return Response(
        content=payload,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="faq_export.csv"'},
    )


@router.get("/{kb_id}/faq/entries/{entry_id}", summary="FAQ 条目详情", response_model=None)
async def get_faq_entry(
    kb_id: str,
    entry_id: int,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """按 `seq_id` 取单条 FAQ 条目（对齐契约 GetEntry）。

    `entry_id` 是 chunks 的 `seq_id`，不是主键 uuid —— 前端标签/条目管理
    用的是 seq 号。用 uuid 查会恒 404。
    """
    kb = await _require_faq_kb(session, principal, kb_id, write=False)
    tenant_id = int(kb["tenant_id"])

    knowledge = await _find_faq_knowledge(session, tenant_id, kb_id)
    if knowledge is None:
        raise not_found("FAQ 条目不存在")

    row = (
        await session.execute(
            text(
                f"SELECT {_FAQ_CHUNK_COLUMNS} FROM chunks "
                "WHERE tenant_id = :tid AND knowledge_id = :kid AND seq_id = :sid "
                "AND chunk_type = 'faq' AND deleted_at IS NULL LIMIT 1"
            ),
            {"tid": tenant_id, "kid": knowledge["id"], "sid": entry_id},
        )
    ).mappings().first()
    if row is None:
        raise not_found("FAQ 条目不存在")

    tag_map = await _load_tags_for(session, tenant_id, [str(row["tag_id"])] if row["tag_id"] else [])
    return {"success": True, "data": _to_faq_entry(row, kb, tag_map)}


@router.put("/{kb_id}/faq/import/last-result/display", summary="更新导入结果横幅显示状态", response_model=None)
async def update_last_import_display(
    kb_id: str,
    request: Request,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(_get_write_session_dep),
) -> Any:
    """对齐契约 UpdateLastImportResultDisplayStatus（`display_status` 只接受 open/close）。

    ## 这个端点只改一个布尔式的展示态

    导入完成后前端弹一个结果横幅，"关闭"按钮需要一个地方记下"用户看过了"，
    否则刷新页面横幅会反复出现。它**不改**导入结果本身的数据。

    ## 没有导入记录是 404 而不是 200

    Go：`result == nil` → 404「no FAQ import result found」。
    返回 200 会让前端以为"已经标记看过"，但下次导入时横幅行为不可预期。
    """
    kb = await _require_faq_kb(session, principal, kb_id, write=True)
    tenant_id = int(kb["tenant_id"])

    body = await _read_body(request)
    display_status = str(body.get("display_status") or "").strip()
    if display_status not in ("open", "close"):
        raise bad_request("invalid display status, must be 'open' or 'close'")

    knowledge = await _find_faq_knowledge(session, tenant_id, kb_id)
    if knowledge is None:
        raise not_found("FAQ knowledge not found in this knowledge base")

    raw = _json_col(knowledge["last_faq_import_result"])
    if not isinstance(raw, dict):
        raise not_found("no FAQ import result found")

    raw["display_status"] = display_status

    try:
        await session.execute(
            text(
                "UPDATE knowledges SET last_faq_import_result = CAST(:payload AS jsonb), "
                "updated_at = now() WHERE id = :id"
            ),
            {"payload": json.dumps(raw, ensure_ascii=False), "id": knowledge["id"]},
        )
        await record_kb_activity(
            session,
            tenant_id=tenant_id,
            kb_id=kb_id,
            action="kb.updated",
            target_type="faq_import_result",
            target_id=str(knowledge["id"]),
            details={"display_status": display_status},
            actor_user_id=str((principal.user or {}).get("id") or ""),
            actor_role=str(getattr(principal, "role", "") or ""),
        )
        await session.commit()
    except AppError:
        await session.rollback()
        raise
    except Exception:
        await session.rollback()
        raise

    return {"success": True}


__all__ = ["router"]
