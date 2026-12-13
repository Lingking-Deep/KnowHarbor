# -*- coding: utf-8 -*-
"""A-09 知识检索（`POST /api/v1/retrieval/search`）。

为什么补这个文件（2026-12-07）
------------------------------
前端 `api/search.ts` 一直打 `POST /v1/retrieval/search`，但后端只有
`GET /knowledge/search`（文档级）与问答内部检索，**没有 A-09 端点** ——
「法律检索」页点检索就 404（用户实测：所有功能都会报错）。

实现口径（与前端 `SearchData` 契约逐字段对齐）
-----------------------------------------------
    request : {query, space_ids?, top_k?, doc_types?}
    response: {query, scope{space_ids}, top_k, total_candidates, items[], empty, took_ms}
    item    : {chunk_id, document_id, document_name, doc_type, space_id, seq, score, snippet, locator}

检索策略与 `qa_ask._retrieve` 保持一致：向量可用则全量候选 + 余弦排序，
否则关键词命中优先；`doc_types` 是**字段过滤**（命中不到的取值返回 422）。
"""

from __future__ import annotations

import json
import os
import time
from typing import Any

from fastapi import APIRouter, Depends
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.endpoints.qa_ask import _retrieval_config
from app.core.exceptions import bad_request
from app.core.logging import get_logger
from app.core.responses import success_body
from app.db.session import get_session
from app.middleware.auth import AuthPrincipal, get_principal
from app.services import embedding_service
from app.services.space_visibility import narrow_space_ids, space_grants

logger = get_logger(__name__)

try:  # 用 numpy 把"逐条 cosine"换成一次矩阵乘法（771×1024 从 ~150ms 降到 ~5ms）
    import numpy as _np
except Exception:  # noqa: BLE001
    _np = None

router = APIRouter(tags=["知识检索"])

# 契约口径的 9 类（前端 DOC_TYPE_OPTIONS 与之同源）
ALLOWED_DOC_TYPES = {
    "法规",
    "合同",
    "案例",
    "文书",
    "观点",
    "法讯",
    "行政处罚",
    "检察文书",
    "其他",
}
MAX_TOP_K = 50
SNIPPET_CHARS = 220

# 2026-12-10 修复「检索没有相似度阈值」：此前只要用了向量，哪怕所有分数都是 0.001
# 也照样返回前 top_k —— 即「凑数式召回」，用户搜"如何养猫"也能拿到 6 条法律条文。
#
# 阈值依据本机 bge-m3 的实测分布（2026-12-10）：
#   强相关「违约金过高」0.575-0.714 / 相关「合同解除」0.559-0.581
#   弱相关「人工智能算法歧视」0.486-0.515 / **完全无关「如何养猫」0.424-0.438**
# 取 0.45 可滤掉无关、同时保住法律语料里确实存在的弱相关命中。
# bge-m3 的中文余弦基线偏高（无关查询也有 0.4+），阈值别照搬英文语料的 0.7-0.8。
# 可用环境变量覆盖，便于按实际语料微调。
MIN_VECTOR_SCORE = float(os.environ.get("KH_SEARCH_MIN_SCORE") or 0.45)

# 进程内缓存（演示规模足够）：分片向量解析一次就够，查询向量同一问题复用
_EMB_CACHE: dict[str, list[float]] = {}
_QUERY_CACHE: dict[str, list[float]] = {}
_QUERY_CACHE_MAX = 32
# 2026-12-10 修复「分片向量缓存无上限」：此前 _EMB_CACHE 只写不删，
# 每条约 8-10KB（1024 维浮点），960 条约 10MB 尚可，涨到 10 万条约 1GB，
# 会直接把进程内存吃满。这里给一个容量上限，超限按最早写入的顺序淘汰（FIFO），
# 保证内存有界；缓存本就是加速手段，淘汰只影响下一次的加载耗时。
_EMB_CACHE_MAX = 5000


def _cache_embedding(cid: str, vec: list[float]) -> None:
    """写入分片向量缓存，超出容量上限时淘汰最早的条目。"""
    if not cid or not vec:
        return
    if cid not in _EMB_CACHE and len(_EMB_CACHE) >= _EMB_CACHE_MAX:
        for stale in list(_EMB_CACHE.keys())[: max(1, _EMB_CACHE_MAX // 10)]:
            _EMB_CACHE.pop(stale, None)
    _EMB_CACHE[cid] = vec


# ---------------------------------------------------------------------------
# 检索作用域（13.docx 第 10 条）
#
#   法律检索（公开）→ 只允许检索「法律文献」来源的空间（knowledge_bases.type = 'law'）
#   案件管理（私有）→ 只允许检索「案件库」来源的空间（knowledge_bases.type = 'case'）
#
# 两类范围**严格划分，不得混合**：由服务端强制，不依赖前端传什么。
# ---------------------------------------------------------------------------
SCOPE_PUBLIC = "public"
SCOPE_CASE = "case"
SCOPE_ANY = "any"
_SCOPE_TO_TYPES: dict[str, tuple[str, ...]] = {
    SCOPE_PUBLIC: ("law",),
    SCOPE_CASE: ("case",),
}


async def _scope_space_ids(session: AsyncSession, tid: int, scope: str) -> list[str]:
    """按作用域取允许的空间 id 列表（空列表 = 该作用域下没有空间）。"""
    types = _SCOPE_TO_TYPES.get(scope)
    if not types:
        return []
    # 作用域标记落在 profile_config.source_scope（type 列被创建接口限定为
    # document/faq/wiki，不能再塞 law/case）。profile_config 在本库是 text 列，
    # 需要显式转 jsonb 才能用 ->> 运算符。
    rows = (
        await session.execute(
            text(
                "SELECT id FROM knowledge_bases "
                "WHERE tenant_id = :tid AND deleted_at IS NULL "
                "  AND (cast(profile_config as jsonb) ->> 'source_scope') = ANY(:types)"
            ),
            {"tid": tid, "types": list(types)},
        )
    ).all()
    return [str(r[0]) for r in rows]


def _norm_space_ids(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    return [str(x) for x in raw if x is not None and str(x).strip()]


@router.post("/retrieval/search", summary="知识检索（A-09）")
async def retrieval_search(
    payload: dict[str, Any],
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    started = time.monotonic()
    query = str((payload or {}).get("query") or "").strip()
    if not query:
        raise bad_request("query 不能为空")

    top_k = int((payload or {}).get("top_k") or 10)
    top_k = max(1, min(top_k, MAX_TOP_K))

    doc_types_raw = (payload or {}).get("doc_types") or []
    if not isinstance(doc_types_raw, list):
        raise bad_request("doc_types 必须是字符串数组")
    doc_types = [str(x) for x in doc_types_raw if str(x).strip()]
    illegal = [t for t in doc_types if t not in ALLOWED_DOC_TYPES]
    if illegal:
        raise bad_request(
            "doc_types 含非法取值：" + "、".join(illegal),
            details={"allowed": sorted(ALLOWED_DOC_TYPES)},
        )

    space_ids = _norm_space_ids((payload or {}).get("space_ids"))
    tid = int(principal.tenant_id)

    # 作用域强约束：前端请求的 space_ids 只能在允许集合里取交集，
    # 越界的空间 id 一律丢弃（不是报错，避免 UI 传全量时整页失败）。
    scope = str((payload or {}).get("scope") or SCOPE_PUBLIC).strip().lower()
    if scope not in (SCOPE_PUBLIC, SCOPE_CASE, SCOPE_ANY):
        raise bad_request("scope 只能是 public / case / any")
    allowed_ids: list[str] | None = None
    if scope in _SCOPE_TO_TYPES:
        allowed_ids = await _scope_space_ids(session, tid, scope)
    # 2026-12-12 审查修复 H4：检索范围 = 请求空间 ∩ 作用域空间 ∩ 调用者可见空间。
    # owner 的可见集合为 None（不限）；scope=any 同样要过可见性过滤。
    grants = await space_grants(session, principal)
    kept_ids, dropped_ids = narrow_space_ids(
        space_ids, allowed_ids, None if grants is None else grants.keys()
    )
    if dropped_ids:
        logger.warning(
            "retrieval space_ids dropped (out of scope or no access)",
            extra={"dropped": dropped_ids[:20], "scope": scope},
        )
    restricted = allowed_ids is not None or grants is not None
    space_ids = kept_ids or []
    if restricted and not space_ids:
        # 作用域 / 可见范围内没有空间：返回空结果，不把另一类内容当兜底，也不退化成全租户
        return {
            "success": True,
            "data": {
                "query": query,
                "scope": {"space_ids": [], "kind": scope},
                "top_k": top_k,
                "total_candidates": 0,
                "items": [],
                "empty": True,
                "took_ms": int((time.monotonic() - started) * 1000),
            },
        }

    # ---- 候选集：空间内全量（向量排序在应用层，不能被 SQL 预截断） ----
    where = ["c.tenant_id = :tid", "c.deleted_at IS NULL", "c.is_enabled = true"]
    params: dict[str, Any] = {"tid": tid}
    if space_ids:
        where.append("c.knowledge_base_id = ANY(:kids)")
        params["kids"] = space_ids
    if doc_types:
        where.append("coalesce(k.type, '') = ANY(:dts)")
        params["dts"] = doc_types

    sql = (
        "SELECT c.id, left(c.content, 400) AS content, c.knowledge_id, c.knowledge_base_id, c.chunk_index, "
        "       coalesce(k.title, '') AS doc_title, coalesce(k.type, '') AS doc_type "
        "FROM chunks c LEFT JOIN knowledges k ON k.id = c.knowledge_id "
        "WHERE " + " AND ".join(where) +
        " ORDER BY c.knowledge_id, c.chunk_index LIMIT 4000"
    )
    rows = (await session.execute(text(sql), params)).mappings().all()
    candidates = [dict(r) for r in rows]

    # ---- 打分 ----
    cfg = await _retrieval_config(session)
    recall_n = int(cfg["rerank"].get("recall_top_n") or 10) if cfg["rerank"].get("enabled") else top_k
    lowered = query.lower()

    # 快路径（性能）：关键词能凑够候选就不打向量接口。
    # 实测一次 embed_texts 往返 ~1.2s，而本地 ILIKE 命中只要 ~20ms；
    # 只有关键词凑不够时才升级到向量排序（语义兜底）。
    kw_hits = [c for c in candidates if lowered and lowered in (c.get("content") or "").lower()]
    if len(kw_hits) >= max(top_k, 5):
        for c in candidates:
            body = (c.get("content") or "").lower()
            c["_score"] = float(body.count(lowered)) if lowered else 0.0
        candidates.sort(key=lambda c: (c["_score"], -int(c.get("chunk_index") or 0)), reverse=True)
        picked = [c for c in candidates if c["_score"] > 0][: max(recall_n, top_k)]
        items: list[dict[str, Any]] = []
        for c in picked[:top_k]:
            body = str(c.get("content") or "").replace("\r", " ").replace("\n", " ")
            items.append(
                {
                    "chunk_id": c.get("id"),
                    "document_id": c.get("knowledge_id"),
                    "document_name": c.get("doc_title") or "资料",
                    "doc_type": c.get("doc_type") or "",
                    "space_id": c.get("knowledge_base_id"),
                    "seq": int(c.get("chunk_index") or 0),
                    "score": round(float(c.get("_score") or 0.0), 6),
                    "snippet": body[:SNIPPET_CHARS],
                    "locator": {"page": None, "line_start": None, "line_end": None},
                }
            )
        took_ms = int((time.monotonic() - started) * 1000)
        return success_body(
            {
                "query": query,
                "scope": {"space_ids": space_ids, "kind": scope},
                "top_k": top_k,
                "total_candidates": len(candidates),
                "items": items,
                "empty": len(items) == 0,
                "took_ms": took_ms,
                "strategy": "keyword",
            }
        )

    vectors_used = False
    missing = [str(c.get("id")) for c in candidates if str(c.get("id")) not in _EMB_CACHE]
    if missing and embedding_service.available():
        # 只把缺向量的那几条单独取一次（首次 771 条，之后通常 0 条）
        try:
            rows_vec = (
                await session.execute(
                    text("SELECT id, embedding FROM chunks WHERE id = ANY(:ids)"),
                    {"ids": missing},
                )
            ).mappings().all()
            for r in rows_vec:
                raw = r.get("embedding")
                if isinstance(raw, str):
                    try:
                        raw = json.loads(raw)
                    except Exception:  # noqa: BLE001
                        raw = None
                if isinstance(raw, (list, tuple)) and raw:
                    _cache_embedding(str(r.get("id")), list(raw))
        except Exception:  # noqa: BLE001
            pass

    if candidates and embedding_service.available() and any(
        _EMB_CACHE.get(str(c.get("id") or "")) for c in candidates
    ):
        qv = _QUERY_CACHE.get(query)
        if qv is None:
            query_vec = (await embedding_service.embed_texts([query]))[:1]
            qv = query_vec[0] if query_vec else None
            if qv:
                if len(_QUERY_CACHE) >= _QUERY_CACHE_MAX:
                    _QUERY_CACHE.clear()
                _QUERY_CACHE[query] = qv
        if qv:
            scored: list[tuple[float, dict[str, Any]]] = []
            if _np is not None:
                # 批量路径：只对"有向量"的分片堆矩阵，缺向量的按 0 分排最后
                dim = len(qv)
                rows: list[dict[str, Any]] = []
                vecs: list[Any] = []
                for c in candidates:
                    cid = str(c.get("id") or "")
                    vec = _EMB_CACHE.get(cid)
                    if not vec or len(vec) != dim:
                        scored.append((0.0, c))
                        continue
                    rows.append(c)
                    vecs.append(vec)
                if rows:
                    # 一次成矩阵（原实现逐行 vstack 是 O(n²) 拷贝，771 行会多花 ~100ms）
                    mat = _np.asarray(vecs, dtype=_np.float32)
                    q = _np.asarray(qv, dtype=_np.float32)
                    qn = float(_np.linalg.norm(q)) or 1.0
                    norms = _np.linalg.norm(mat, axis=1)
                    norms[norms == 0] = 1.0
                    sims = (mat @ q) / (norms * qn)
                    scored.extend(zip(sims.tolist(), rows))
                scored.sort(key=lambda t: (t[0], -int(t[1].get("chunk_index") or 0)), reverse=True)
                for score, c in scored:
                    c["_score"] = float(score)
            else:
                for c in candidates:
                    cid = str(c.get("id") or "")
                    vec = _EMB_CACHE.get(str(c.get("id") or ""))
                    c["_score"] = embedding_service.cosine(qv, vec or None)
            vectors_used = True

    if not vectors_used:
        # 关键词降级：命中越多分越高（片段内出现次数）
        for c in candidates:
            body = (c.get("content") or "").lower()
            hits = body.count(lowered) if lowered else 0
            c["_score"] = float(hits)

    # 关键：numpy 分支只把分数写进 c["_score"]，候选列表仍是 SQL 顺序（knowledge_id, chunk_index）。
    # 少了这一步，"语义检索"每次都会按 chunk_index 顺序取前 5 条 → 永远同一个文档（本 bug 已修）。
    candidates.sort(key=lambda c: (c["_score"], -int(c.get("chunk_index") or 0)), reverse=True)
    window = candidates[: max(recall_n, top_k)]
    if vectors_used:
        # 向量策略：低于绝对阈值的候选视为不相关，宁可不返回也不拿低分凑数
        picked = [c for c in window if float(c.get("_score") or 0.0) >= MIN_VECTOR_SCORE]
    else:
        # 关键词降级：分数是命中次数，>=1 才算命中
        picked = [c for c in window if c["_score"] > 0]

    items: list[dict[str, Any]] = []
    for c in picked[:top_k]:
        body = str(c.get("content") or "").replace("\r", " ").replace("\n", " ")
        items.append(
            {
                "chunk_id": c.get("id"),
                "document_id": c.get("knowledge_id"),
                "document_name": c.get("doc_title") or "资料",
                "doc_type": c.get("doc_type") or "",
                "space_id": c.get("knowledge_base_id"),
                "seq": int(c.get("chunk_index") or 0),
                "score": round(float(c.get("_score") or 0.0), 6),
                "snippet": body[:SNIPPET_CHARS],
                "locator": {"page": None, "line_start": None, "line_end": None},
            }
        )

    took_ms = int((time.monotonic() - started) * 1000)
    return success_body(
        {
            "query": query,
            "scope": {"space_ids": space_ids, "kind": scope},
            "top_k": top_k,
            "total_candidates": len(candidates),
            "items": items,
            "empty": len(items) == 0,
            "took_ms": took_ms,
            "strategy": "vector" if vectors_used else "keyword-fallback",
            "accelerator": ("numpy" if (_np is not None and vectors_used) else "python"),
        }
    )


__all__ = ["router"]
