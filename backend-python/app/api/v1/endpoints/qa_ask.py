# -*- coding: utf-8 -*-
"""A-10 问答 SSE（`POST /api/v1/qa/ask`）。

背景（2026-12-07 冒烟修复）
--------------------------
禁 Go 之后，问答主链路在 Python 侧完全没有实现（`app/rag/` 只有 1 行），
前端 `/qa` 一问就 404。本模块补上最小可用闭环：

    提问 → 从 chunks 检索（按空间过滤）→ 拼上下文 → 调 DashScope
    （OpenAI 兼容协议，流式）→ 逐 delta 推送 → 附引用 → done

SSE 事件严格对齐前端 `frontend-vue/src/api/qa.ts` 的 QaStreamEvent：
    event: meta      {conversation_id, message_id, retrieved, citations_enabled}
    event: delta     {text}
    event: citations {conversation_id, message_id, count, items[]}
    event: done      {conversation_id, message_id, finish_reason}
    event: error     {code, message}

检索采用「空间内全量 + 关键词命中优先」的朴素策略（演示规模足够）；
不伪造引用：只有真实命中的 chunk 才会进 citations。
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import uuid
from typing import Any, AsyncIterator

import httpx
from fastapi import APIRouter, Depends
from fastapi.responses import StreamingResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_session
from app.core.config import get_settings
from app.core.logging import get_logger
from app.middleware.auth import AuthPrincipal, get_principal
# 为设置项「默认对话模型 / 重排 / 向量引擎」生效而改（SETTINGS_FULL_TASK §3.4 §3.6）
from app.services import embedding_service
from app.services import rerank_service
from app.services import settings_store as store
from app.services.model_endpoint_guard import is_allowed_url
from app.services.space_visibility import narrow_space_ids, space_grants

router = APIRouter(tags=["问答"])

logger = get_logger(__name__)

_DASHSCOPE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"
_ENV_MODEL = os.environ.get("KH_QA_MODEL") or "qwen-plus"
# 上下文预算（单位：字符）。2026-12-10 探到模型真实上限后按"最大可用"设定：
#
#   默认对话模型 qwen-plus 的上下文窗口 128K tokens = 131072。
#   实测（DashScope 兼容模式，temperature=0）：
#     10 万字 →  58364 tokens /  8.4s
#     15 万字 →  87521 tokens / 12.0s
#     18 万字 → 105021 tokens / 17.0s
#     20 万字 → 116689 tokens / 20.0s
#     22 万字 → 128355 tokens /  4.7s  ← 已贴着 131072 窗口边界
#   换算约 1.72 字符/token，22 万字符就是天花板。
#
#   本轮取「附件 18 万 + 资料 1.2 万 + 指令问题约 1 千」≈ 19.3 万字符
#   ≈ 11.2 万 tokens，给输出和系统指令留出约 1.8 万 tokens 余量。
#   再往上加就会顶到窗口，问答会直接报错 —— 18 万是"最大值且不炸"的临界。
#
#   代价（如实说明）：首字延迟随长度线性上升（18 万字符约 17s），
#   token 成本同步增长。若某次问答明显变慢，把这两个值调小即可。
_MAX_CONTEXT_CHARS = 12000
_MAX_ATTACH_CHARS = 180000  # 附件上下文单独预算，避免把检索资料挤掉

# 问答检索的相似度下限（2026-12-10）。与检索页 A-09 取同一默认值 0.45，
# 也可用 KH_QA_MIN_SCORE 单独覆盖。只作用于向量路径，关键词快路径不过滤。
_QA_MIN_SCORE = float(
    os.environ.get("KH_QA_MIN_SCORE") or os.environ.get("KH_SEARCH_MIN_SCORE") or 0.45
)

# 附件正文并入检索查询词时取多少字（2026-12-11）。
# 用户问「找找这个在哪里」这类元问题时，问句本身没有内容线索，
# 只拿它检索要么 0 条、要么召回一堆同样"沾边"的无关文档。
# 取附件开头 400 字：通常已含标题与首条正文，足以定位到目标文档，
# 又不会把查询向量稀释成"什么都没说"。
_ATT_QUERY_CHARS = 400

# 各对话模型的输入窗口（tokens）。2026-12-10 实测：
#   qwen-plus 131072（22 万字符贴边可用）
#   qwen-max  **30720**（6 万字就被拒绝：Range of input length should be [1, 30720]）
# 因此附件预算不能写死 —— 用户一旦把默认模型切成 qwen-max，
# 18 万字的 prompt 会直接 400。这里按模型取窗口，再折算成字符预算。
# 未收录的模型一律按 32768 这个保守值处理，宁可少喂也不报错。
_MODEL_CONTEXT_TOKENS: dict[str, int] = {
    "qwen-plus": 131072,
    "qwen-plus-latest": 131072,
    "qwen-turbo": 131072,
    "qwen-max": 30720,
    "qwen-max-latest": 30720,
    "deepseek-ai/deepseek-v3.2": 131072,
}
_DEFAULT_CONTEXT_TOKENS = 32768
# 实测约 1.72 个中文字符/token；0.85 是给"输出 + 系统指令"留的余量
_CHARS_PER_TOKEN = 1.72
_BUDGET_SAFETY = 0.85


def _attach_budget_for_model(chat_model: str) -> int:
    """按当前对话模型的窗口，算出本轮附件能占多少字符预算。

    上限仍是 _MAX_ATTACH_CHARS；窗口小的模型会被自动收紧，
    避免"配置很大、一切模型就 400"的坑。
    """
    tokens = _MODEL_CONTEXT_TOKENS.get(
        str(chat_model or "").strip().lower(), _DEFAULT_CONTEXT_TOKENS
    )
    prompt_chars = int(tokens * _CHARS_PER_TOKEN * _BUDGET_SAFETY)
    room = prompt_chars - _MAX_CONTEXT_CHARS - 1200  # 1200 给系统指令与问题
    return max(2000, min(_MAX_ATTACH_CHARS, room))


def _sse(event: str, data: dict[str, Any]) -> str:
    return "event: {}\ndata: {}\n\n".format(event, json.dumps(data, ensure_ascii=False))


def _api_key() -> str:
    return (
        os.environ.get("DASHSCOPE_API_KEY")
        or os.environ.get("KH_DASHSCOPE_API_KEY")
        or ""
    ).strip()


async def _chat_target(session: AsyncSession, tid: int) -> tuple[str, str]:
    """解析「默认对话模型」→ `(模型名, 接口地址)`。

    设置项优先（§3.4）：`settings.defaults.chat` 指向 models 表里的某条记录，
    取它的 `name`（上游模型 ID）与 `parameters.base_url`。
    取不到才回落环境变量 / `qwen-plus`，保证设置页没配模型时问答仍可用。
    """
    try:
        cfg = await store.merged(session, store.KEY_DEFAULTS, store.DEFAULTS_DEFAULT)
        chat_id = cfg.get("chat")
        if chat_id:
            # 2026-12-12 审查修复 S2：默认模型设置是全平台的，
            # 只认本租户自建或内置模型，不跨租户取别人的配置
            row = (
                await session.execute(
                    text(
                        "SELECT name, parameters FROM models "
                        "WHERE id = :id AND deleted_at IS NULL "
                        "  AND (tenant_id = :tid OR is_builtin = true) LIMIT 1"
                    ),
                    {"id": str(chat_id), "tid": int(tid)},
                )
            ).mappings().first()
            if row and row["name"]:
                params = row["parameters"] if isinstance(row["parameters"], dict) else {}
                base = str(params.get("base_url") or "").rstrip("/")
                url = f"{base}/chat/completions" if base else _DASHSCOPE_URL
                if not is_allowed_url(url):
                    # 2026-12-12 审查修复 S1：修复前写入的任意地址不再带密钥发送
                    logger.warning(
                        "default chat model host not allowed; fall back to env default",
                        extra={"model": str(row["name"])},
                    )
                    return _ENV_MODEL, _DASHSCOPE_URL
                return str(row["name"]), url
    except Exception:
        pass
    return _ENV_MODEL, _DASHSCOPE_URL


async def _retrieval_config(session: AsyncSession) -> dict[str, Any]:
    """重排 / 召回参数（§3.6）。默认值保守：不重排、只取 top_k。"""
    try:
        rerank = await store.merged(session, store.KEY_RERANK, store.RERANK_DEFAULT)
    except Exception:
        rerank = dict(store.RERANK_DEFAULT)
    try:
        vector = await store.merged(session, store.KEY_VECTOR, store.VECTOR_DEFAULT)
    except Exception:
        vector = dict(store.VECTOR_DEFAULT)
    return {"rerank": rerank, "vector": vector}


async def _rerank_target(
    session: AsyncSession, cfg: dict[str, Any], tid: int
) -> dict[str, Any] | None:
    """解析当前生效的重排模型。

    设置里的 `model` 有值就按名字取；为空则退到 models 表里第一个可用的
    `type='rerank'` 行（本部署有 gte-rerank-v2 / bge-reranker-v2-m3 两个）。
    模型参数（provider / base_url / 密钥环境变量名）都存在该行的 parameters 里。
    """
    wanted = str(cfg.get("model") or "").strip()
    row = (
        await session.execute(
            text(
                "SELECT name, parameters FROM models "
                "WHERE type = 'rerank' AND deleted_at IS NULL "
                "  AND (:wanted = '' OR name = :wanted) "
                # 2026-12-12 审查修复 S2：只认本租户或内置的重排模型
                "  AND (tenant_id = :tid OR is_builtin = true) "
                "ORDER BY is_builtin DESC, updated_at DESC LIMIT 1"
            ),
            {"wanted": wanted, "tid": int(tid)},
        )
    ).mappings().first()
    if row is None:
        return None
    params: Any = row["parameters"] or {}
    if isinstance(params, str):
        try:
            params = json.loads(params)
        except ValueError:
            params = {}
    if not isinstance(params, dict):
        params = {}
    return {
        "model": str(row["name"]),
        "provider": str(params.get("provider") or "dashscope"),
        "base_url": str(params.get("base_url") or ""),
        "api_key_env": str(params.get("api_key_env") or "DASHSCOPE_API_KEY"),
    }


async def _apply_rerank(
    session: AsyncSession,
    question: str,
    chunks: list[dict[str, Any]],
    final_k: int,
    cfg: dict[str, Any],
    tid: int,
) -> list[dict[str, Any]]:
    """把候选正文送进重排模型重新打分排序，取前 final_k 条。

    2026-12-10：此前"重排开启"只被当成召回数量的放大器（5→10 再截回 5），
    **没有任何模型调用**。这里补上真实重排。

    任何失败（没有模型行 / 没有密钥 / 网络或限流 / 结构不符）都降级为
    原有的向量顺序截断，绝不让问答因重排而失败。
    """
    if len(chunks) <= 1:
        return chunks[:final_k]
    target = await _rerank_target(session, cfg, tid)
    if target is None:
        logger.warning("rerank enabled but no rerank model configured; fall back to vector order")
        return chunks[:final_k]

    docs = [str(c.get("content") or "") for c in chunks]
    scored = await rerank_service.rerank(
        question,
        docs,
        model=target["model"],
        provider=target["provider"],
        base_url=target["base_url"],
        api_key_env=target["api_key_env"],
        top_n=final_k,
    )
    if not scored:
        logger.warning(
            "rerank returned no result; fall back to vector order",
            extra={"model": target["model"]},
        )
        return chunks[:final_k]

    ordered: list[dict[str, Any]] = []
    for item in scored:
        idx = item.get("index")
        if isinstance(idx, int) and 0 <= idx < len(chunks):
            c = dict(chunks[idx])
            c["rerank_score"] = item.get("relevance_score")
            ordered.append(c)
    if not ordered:
        return chunks[:final_k]
    logger.info(
        "rerank applied",
        extra={
            "model": target["model"],
            "candidates": len(chunks),
            "kept": len(ordered[:final_k]),
        },
    )
    return ordered[:final_k]


async def _retrieve(
    session: AsyncSession,
    tid: int,
    space_ids: list[Any],
    question: str,
    top_k: int,
    *,
    restricted: bool = False,
) -> list[dict[str, Any]]:
    """空间内检索：向量可用走余弦排序，否则降级关键词；不抛异常、不返回 500。"""
    kids = [str(s) for s in space_ids if s]
    if restricted and not kids:
        # 2026-12-12 审查修复 H4：受限调用者没有可检索空间时直接返回空，
        # 绝不能因 kids=[] 退化成全租户扫描（问答侧越权根因）
        return []
    cfg = await _retrieval_config(session)
    rerank_on = bool(cfg["rerank"].get("enabled"))
    recall_n = int(cfg["rerank"].get("recall_top_n") or 10) if rerank_on else int(top_k)
    limit = max(1, recall_n)

    base_cols = (
        "c.id, left(c.content, 600) AS content, c.knowledge_id, c.knowledge_base_id, "
        "coalesce(k.title, '') AS doc_title, c.chunk_index, c.embedding"
    )
    where = "WHERE c.tenant_id = :tid AND c.deleted_at IS NULL AND c.is_enabled = true "
    # 候选上限：走向量就必须拿全量候选。
    # 向量存在 jsonb、排序在应用层完成，而下面的 ORDER BY 是"关键词命中优先 + 按
    # knowledge_id 字典序"——一旦语料变多，字典序靠后的文档（如 kn_demo_*）会在 SQL
    # 层就被 LIMIT 切掉，语义最近的分片根本进不了排序。这不是调参问题，是取数范围问题。
    # 2000 的来由：演示规模上限（当前实测数百条），同时作为防爆阀——超过就在下面告警，
    # 提示该迁 pgvector 了。无密钥时行为完全不变（40 条 + 关键词优先）。
    vector_ready = embedding_service.available()
    params: dict[str, Any] = {"tid": tid, "lim": 2000 if vector_ready else max(limit * 4, 40)}

    # 关键词兜底用的粗匹配（与旧实现一致）
    params["kw"] = "%" + (question[:6] or "　") + "%"

    sql = f"SELECT {base_cols} FROM chunks c LEFT JOIN knowledges k ON k.id = c.knowledge_id {where}"
    if kids:
        sql += "AND c.knowledge_base_id = ANY(:kids) "
        params["kids"] = kids
    sql += (
        "ORDER BY (CASE WHEN c.content ILIKE :kw THEN 0 ELSE 1 END), c.knowledge_id, c.chunk_index "
        "LIMIT :lim"
    )

    try:
        rows = (await session.execute(text(sql), params)).mappings().all()
    except Exception:
        try:
            await session.rollback()
        except Exception:
            pass
        return []

    candidates = [dict(r) for r in rows]
    if not candidates:
        return []

    # 防爆阀：候选已经顶到上限，说明还有分片没进排序 —— 不许静默
    if vector_ready and len(candidates) >= int(params["lim"]):
        logger.warning(
            "检索候选触达防爆阀 %s 条，可能存在截断；规模再涨需迁 pgvector",
            len(candidates),
        )

    # 向量排序：只有"查询向量成功 + 候选里有向量"时才生效，否则保持关键词顺序
    #
    # 注意：jsonb 列经 psycopg 取回时**可能是 str 而不是 list**（取决于适配器与 SQL 形态），
    # 原来的 `isinstance(v, (list, tuple))` 判断会因此全部为 False，于是静默跳过向量排序、
    # 退回 SQL 的 (knowledge_id, chunk_index) 顺序 —— 表现为 citations 里 score 全是 None、
    # 首位永远是同一篇文档。这里统一解析成 list 再判断。
    def _as_vec(raw: Any) -> list[float] | None:
        if isinstance(raw, (list, tuple)):
            return list(raw) or None
        if isinstance(raw, str) and raw.strip():
            try:
                parsed = json.loads(raw)
                return list(parsed) if isinstance(parsed, list) and parsed else None
            except Exception:  # noqa: BLE001
                return None
        return None

    vectors = [_as_vec(c.get("embedding")) for c in candidates]
    if any(v for v in vectors):
        # 为设置项「默认 Embedding」生效而改（WORKBUDDY_NEXT_R2 P2）：
        # 查询向量必须与入库时同一个模型/维度，否则余弦相似度没有意义。
        emb_model, emb_dim, _src = await store.embedding_target(session)
        query_vec = (
            await embedding_service.embed_texts([question], model=emb_model, dim=emb_dim)
        )[:1]
        query = query_vec[0] if query_vec else None
        if query:
            for c in candidates:
                c["_score"] = embedding_service.cosine(query, _as_vec(c.get("embedding")))
            candidates.sort(key=lambda c: (c["_score"], -int(c.get("chunk_index") or 0)), reverse=True)

            # 2026-12-10：补上相似度下限，与检索页（A-09）保持一致。
            # 此前问答这条路径没有任何阈值：用户问「wushuichuli」这类资料里根本没有的内容，
            # 也会召回 5 条接近 0 分的片段 —— 模型只能答「资料中未提及」，
            # 而界面还把这些片段列成「引用来源」，逻辑自相矛盾。
            # 阈值只作用于向量路径；关键词快路径是精确匹配，不过滤。
            kept = [c for c in candidates if float(c.get("_score") or 0.0) >= _QA_MIN_SCORE]
            if len(kept) < len(candidates):
                logger.info(
                    "问答检索低于相似度阈值被丢弃 count=%s threshold=%s",
                    len(candidates) - len(kept),
                    _QA_MIN_SCORE,
                )
            candidates = kept

    for c in candidates:
        c.pop("embedding", None)
        c.pop("_score", None)

    # 重排开启：先按 recall_top_n 召回，再由调用方截到 final_top_k
    return candidates[:limit]


def _soft_truncate(text: str, limit: int) -> str:
    """按预算截断，尽量切在句子边界，避免把一句话拦腰砍断。

    2026-12-10 修复「上下文硬切」：原实现是 `body[:budget]` 纯字符级截断，
    截断点常常落在半句话中间，模型看到的是残缺句子。现在从预算末尾往回找
    最近的句号/分号/换行，最多回退 120 字（不超过预算的 1/8），找不到再硬切。

    说明：演示规模（960 分片 × 500 字 = 48 万字，取前 5 条约 2500 字）远未触及
    6000 字预算，所以这个缺陷此前不会暴露；但它确实存在于代码里，属低成本修正。
    """
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    head = text[:limit]
    floor = max(0, limit - min(120, max(20, limit // 8)))
    for i in range(len(head) - 1, floor - 1, -1):
        if head[i] in "。！？；\n.!?;":
            return head[: i + 1]
    return head


_CITE_MARK = re.compile(r"\[(\d+)\]")

# 范围指代不是逐条引用（2026-12-11）。
# 模型常写「资料中所有条文（[1]-[5]）」「[1]–[3]」来表示"这一批资料"，
# 旧实现会把 [1]-[5] 拆成「引用了第 1 条和第 5 条」，cited 变 true，
# 前端于是把它当真实引用、在「引用来源」里全量列出 —— 即使答案正文明确写着
# 「资料中未提及可支撑的内容」。这类无关引用会误导评审（以为答非所问）。
# 所以在统计引用前，先把范围写法整体抹掉。
_CITE_RANGE = re.compile(r"\[\d+\]\s*(?:[-–—~﹣－至到]|\.{2,})\s*\[\d+\]")


def _filter_cited_items(
    items: list[dict[str, Any]], answer: str
) -> list[dict[str, Any]]:
    """只保留答案里真正引用过的资料条目（2026-12-10）。

    修复「回答与引用来源不匹配」：此前 citations 无条件推送检索到的 top-k 片段，
    与模型是否真的用过它们毫无关系。用户上传附件问「总结一下」时，回答完全基于
    附件（标注 [附件1]），引用区却展示被向量召回的无关文档，看上去像答非所问。

    规则：解析答案里的 `[n]` 标记（`[附件1]` 不会被误配，括号里不是纯数字），
    只保留 index 被引用到的条目；一条资料都没引用时返回空列表，
    前端据此显示「未引用知识库资料」，而不是拿检索结果凑数。
    """
    if not items or not answer:
        return []
    # 先抹掉范围写法，再统计逐条引用
    used = {int(m) for m in _CITE_MARK.findall(_CITE_RANGE.sub(" ", answer))}
    if not used:
        return []
    return [it for it in items if int(it.get("index") or 0) in used]


_TITLE_NOISE = re.compile(r"[^\u4e00-\u9fffA-Za-z0-9]+")
_TITLE_TAIL = re.compile(r"^(.*?)(?:\d{8})?[a-z]*$")


def _norm_title(text: str) -> str:
    """归一化标题：去掉书名号/空格/下划线/扩展名等噪声，便于做包含匹配。"""
    return _TITLE_NOISE.sub("", text or "").lower()


def _title_cited_indexes(items: list[dict[str, Any]], answer: str) -> set[int]:
    """答案正文里点名了某份资料的标题 → 视为已引用（2026-12-11）。

    起因：用户把已入库的文档当附件传上来问「找找这个在哪里」，模型回答里
    明确写了「出自《国务院关于修改〈住房公积金管理条例〉的决定》」，
    却没有打 `[n]` 序号标记 —— 按纯标记口径算「零引用」，界面于是显示
    「未检索到可引用的资料」，而那份文档明明被召回、也明明被答案引用了。

    规则：归一化后，资料标题（去掉末尾日期与扩展名）长度 ≥ 8 且出现在答案里，
    即认定该条被引用。标题足够长，误判概率很低；答案不提某份资料就不会命中。
    """
    if not answer:
        return set()
    norm_answer = _norm_title(answer)
    if not norm_answer:
        return set()
    hit: set[int] = set()
    for it in items:
        core = _norm_title(str(it.get("document_name") or ""))
        m = _TITLE_TAIL.match(core)
        if m:
            core = m.group(1)
        if len(core) >= 8 and core in norm_answer:
            hit.add(int(it.get("index") or 0))
    return hit


def _mark_cited_items(
    items: list[dict[str, Any]], answer: str
) -> list[dict[str, Any]]:
    """保留全部召回条目，并逐条标注「答案是否真的引用了它」（2026-12-10）。

    背景：上一版为了让引用准确，只展示被引用到的条目；结果用户看到
    「原来 5 个召回片段，现在只剩 1 个」，以为召回出了问题。

    **召回条数和引用条数是两个概念**：检索永远按 top_k 返回，答案可能只用到其中一条。
    正确做法是两者都保留——召回全部列出（可考察检索质量），并标明哪条被答案真正引用。

    2026-12-11：引用判定 = `[n]` 序号标记 ∪ 答案点名资料标题。只用前者会漏掉
    「只写标题不打序号」的答案（见 `_title_cited_indexes` 的说明）。
    """
    cited = {int(it.get("index") or 0) for it in _filter_cited_items(items, answer)}
    cited |= _title_cited_indexes(items, answer)
    marked: list[dict[str, Any]] = []
    for it in items:
        row = dict(it)
        row["cited"] = int(it.get("index") or 0) in cited
        marked.append(row)
    return marked


def _build_prompt(
    question: str,
    chunks: list[dict[str, Any]],
    attachments: list[dict[str, Any]] | None = None,
    att_budget_chars: int | None = None,
) -> str:
    parts: list[str] = []
    budget = _MAX_CONTEXT_CHARS
    for i, c in enumerate(chunks, 1):
        body = (c.get("content") or "").strip()
        if not body:
            continue
        if budget - len(body) < 0:
            body = _soft_truncate(body, max(0, budget))
        budget -= len(body)
        parts.append("[{}]《{}》\n{}".format(i, c.get("doc_title") or "资料", body))
        if budget <= 0:
            break
    ctx = "\n\n".join(parts) if parts else "（本次未检索到资料）"

    # 附件上下文（12.docx 润色版 Page 3 图6）：用户在输入框上传的附件/图片，
    # 由 /qa/attach 解析成文本后随请求带上来，这里作为【附件】段落拼进 prompt。
    att_parts: list[str] = []
    att_budget = int(att_budget_chars) if att_budget_chars else _MAX_ATTACH_CHARS
    for i, a in enumerate(attachments or [], 1):
        body = str((a or {}).get("text") or "").strip()
        if not body:
            continue
        if att_budget - len(body) < 0:
            body = _soft_truncate(body, max(0, att_budget))
        att_budget -= len(body)
        label = str((a or {}).get("name") or "附件")
        kind = str((a or {}).get("kind") or "text")
        prefix = "图片转录" if kind == "image" else "附件正文"
        att_parts.append("[附件{}·{}]《{}》\n{}".format(i, prefix, label, body))
        if att_budget <= 0:
            break
    att_ctx = "\n\n".join(att_parts)

    head = ""
    if att_ctx:
        # 2026-12-10 修复「总结的内容和上传的图对不上」：
        # 原实现只有一个固定指令「请只依据下列资料回答问题」，且【资料】排在【附件】之前、
        # 体量大得多。用户上传图片后问「总结下」这类泛化问题时，模型会优先概括检索到的
        # 法律条文，只在末尾补一句附件，表现为「答的和图内容完全不是一回事」。
        # 有附件时改为：附件是本轮回答的主体，资料退居补充；并把附件段落提到【资料】之前。
        head = (
            "你是 KnowHarbor（知港）法律知识助手。本轮用户在输入框上传了附件，按下列规则作答：\n"
            "1) 当用户的要求是「总结 / 分析 / 概括 / 这张图讲了什么 / 这段内容是什么」这类针对附件的请求时，"
            "回答必须**以【用户本次上传的附件】内容为唯一主体**，逐条概括附件实际表达的内容；"
            "严禁用【资料】里的条文替换或代替对附件的总结；\n"
            "2) 【资料】仅在附件内容直接涉及、确需补充依据时才引用，并明确说明是补充；"
            "不得因为资料里有别的内容而转移话题；\n"
            "3) 不确定或资料未覆盖的内容，明确说明「资料中未提及」，不要编造；\n"
            "4) 引用资料时用 [序号] 标注；引用用户附件时用 [附件序号] 标注；\n"
            "5) 回答用简体中文，分点作答，简洁准确。\n\n"
            "【用户本次上传的附件（解析结果，视同用户提供的事实材料，本轮回答的主体）】\n{}\n\n"
            "【资料】（仅供补充佐证，不是本次问题的主体）\n{}\n\n"
        ).format(att_ctx, ctx)
    else:
        head = (
            "你是 KnowHarbor（知港）法律知识助手。请只依据下列资料回答问题：\n"
            "1) 不确定或资料未覆盖的内容，明确说明「资料中未提及」，不要编造；\n"
            "2) 引用资料时用 [序号] 标注；引用用户附件时用 [附件序号] 标注；\n"
            "3) 回答用简体中文，分点作答，简洁准确。\n\n"
            "【资料】\n{}\n\n".format(ctx)
        )
    return head + "【问题】{}\n".format(question)


async def _llm_stream(prompt: str, model: str, url: str) -> AsyncIterator[str]:
    """OpenAI 兼容流式；产出增量文本。

    `model` / `url` 由调用方按「默认对话模型」设置传入（§3.4），不再写死。
    """
    key = _api_key()
    if not key:
        raise RuntimeError("未配置 DASHSCOPE_API_KEY，无法调用模型")
    # 2026-12-12 审查修复 S1：密钥只发往白名单主机（兜底，上游已校验）
    if not is_allowed_url(url):
        raise RuntimeError("模型接口地址不在允许列表内，已拒绝调用")
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": "你是严谨的法律知识助手。"},
            {"role": "user", "content": prompt},
        ],
        "stream": True,
        "temperature": 0.3,
    }
    headers = {"Authorization": "Bearer " + key, "Content-Type": "application/json"}
    # trust_env=False：本机系统代理不可靠（曾出现畸形代理串 -> Invalid port ':1]'），
    # 调模型必须直连，避免被系统代理劫持。
    async with httpx.AsyncClient(timeout=120, trust_env=False) as client:
        async with client.stream("POST", url, json=payload, headers=headers) as resp:
            if resp.status_code != 200:
                detail = (await resp.aread()).decode("utf-8", "replace")[:200]
                raise RuntimeError("模型接口 {}: {}".format(resp.status_code, detail))
            async for line in resp.aiter_lines():
                if not line or not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    obj = json.loads(data)
                except Exception:
                    continue
                choices = obj.get("choices") or []
                if not choices:
                    continue
                delta = choices[0].get("delta") or {}
                piece = delta.get("content")
                if piece:
                    yield piece



async def _persist_turn(
    session: AsyncSession,
    *,
    tenant_id: int,
    user_id: str,
    conversation_id: str,
    message_id: str,
    question: str,
    answer: str | None,
    citations: list[dict[str, Any]] | None,
    model_id: str,
    space_ids: list[Any],
    attachments: list[dict[str, Any]] | None = None,
) -> None:
    """把一轮问答写入 sessions / messages（失败只记日志，不打断 SSE）。

    - 首轮（session 不存在）建 session，标题取问题前 40 字；
    - 每轮写 1 条 user + 1 条 assistant（answer 为空说明流被中断，则只写 user）；
    - 引用列表写进 messages.knowledge_references，供「查看原文」回查；
    - 本轮附件元信息写进 messages.attachments（列与历史接口输出早已就绪，
      只是此前从未写入，导致前端历史回放里看不到发过的图片/附件）。
      这里只存 name / kind / chars，**不存解析出的正文**：正文可能有上万字，
      且属于本轮 prompt 上下文，不必在历史里重复落盘。
    """
    try:
        exists = (
            await session.execute(
                text("SELECT 1 FROM sessions WHERE id = :sid AND deleted_at IS NULL"),
                {"sid": conversation_id},
            )
        ).first()
        if not exists:
            await session.execute(
                text(
                    """
                    INSERT INTO sessions (
                        id, tenant_id, title, description, knowledge_base_id, max_rounds,
                        enable_rewrite, fallback_strategy, fallback_response, keyword_threshold,
                        vector_threshold, embedding_top_k, rerank_top_k, rerank_threshold,
                        summary_parameters, user_id, is_pinned, sandbox_config_tenant_id,
                        kind, owner_auth_source, created_at, updated_at
                    ) VALUES (
                        :sid, :tid, :title, '', :kb, 10,
                        false, 'none', '', 0.3,
                        0.7, 10, 10, 0.0,
                        cast('{}' as jsonb), :uid, false, 0,
                        '', 'password', now(), now()
                    )
                    """
                ),
                {
                    "sid": conversation_id,
                    "tid": tenant_id,
                    "title": (question[:40] or "新对话"),
                    "kb": (str(space_ids[0]) if space_ids else None),
                    "uid": user_id,
                },
            )
        else:
            await session.execute(
                text("UPDATE sessions SET updated_at = now() WHERE id = :sid"),
                {"sid": conversation_id},
            )

        refs = json.dumps(citations or [], ensure_ascii=False)
        # 附件元信息（不含正文）：kind/name/chars，供历史回放还原「附件消息」
        atts_payload: list[dict[str, Any]] = []
        for a in (attachments or []):
            if not isinstance(a, dict):
                continue
            atts_payload.append(
                {
                    "name": str(a.get("name") or "附件"),
                    "kind": "image" if str(a.get("kind") or "") == "image" else "text",
                    "chars": int(len(str(a.get("text") or ""))),
                }
            )
        atts = json.dumps(atts_payload, ensure_ascii=False)
        # user 消息
        await session.execute(
            text(
                """
                INSERT INTO messages (
                    id, request_id, session_id, role, content, knowledge_references,
                    attachments, is_completed, created_at, updated_at, channel,
                    rendered_content, agent_id, agent_tenant_id, model_id,
                    execution_context, run_state
                ) VALUES (
                    :mid, :mid, :sid, 'user', :content, cast(:refs as jsonb),
                    cast(:atts as jsonb), true, now(), now(), 'qa', :content,
                    '', :tid, :model, cast('{}' as jsonb), 'done'
                )
                """
            ),
            {
                "mid": message_id + "_u",
                "sid": conversation_id,
                "content": question,
                "refs": "[]",
                "atts": atts,
                "tid": tenant_id,
                "model": model_id,
            },
        )
        if answer:
            await session.execute(
                text(
                    """
                    INSERT INTO messages (
                        id, request_id, session_id, role, content, knowledge_references,
                        is_completed, created_at, updated_at, channel, rendered_content,
                        agent_id, agent_tenant_id, model_id, execution_context, run_state
                    ) VALUES (
                        :mid, :mid, :sid, 'assistant', :content, cast(:refs as jsonb),
                        true, now(), now(), 'qa', :content,
                        '', :tid, :model, cast('{}' as jsonb), 'done'
                    )
                    """
                ),
                {
                    "mid": message_id + "_a",
                    "sid": conversation_id,
                    "content": answer,
                    "refs": refs,
                    "tid": tenant_id,
                    "model": model_id,
                },
            )
        await session.commit()
    except Exception:  # noqa: BLE001 - 会话落库失败不影响回答
        try:
            await session.rollback()
        except Exception:  # noqa: BLE001
            pass
        logger.exception("persist qa turn failed", extra={"conversation_id": conversation_id})


@router.post("/qa/ask", summary="提问（SSE 流式，A-10）")
async def qa_ask(
    payload: dict[str, Any],
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> StreamingResponse:
    question = str(payload.get("question") or "").strip()
    space_ids = payload.get("space_ids") or []
    top_k = int(payload.get("top_k") or 5)
    citations_enabled = bool(payload.get("citations_enabled", True))
    persist = bool(payload.get("persist", True))
    conversation_id = str(payload.get("conversation_id") or ("conv_" + uuid.uuid4().hex[:16]))
    message_id = "msg_" + uuid.uuid4().hex[:16]
    tid = int(principal.tenant_id)

    # 2026-12-12 审查修复 H4：检索范围 = 请求空间 ∩ 调用者可见空间。
    # 请求为空时用可见集合（不再等同全租户）；丢弃的 id 只记日志，不抛异常、不打断 SSE。
    requested_ids = space_ids if isinstance(space_ids, list) else []
    grants = await space_grants(session, principal)
    kept_ids, dropped_ids = narrow_space_ids(
        requested_ids, None if grants is None else grants.keys()
    )
    if dropped_ids:
        logger.warning("qa space_ids dropped (no access)", extra={"dropped": dropped_ids[:20]})
        dropped_set = set(dropped_ids)
        space_ids = [s for s in requested_ids if str(s).strip() not in dropped_set]
    retrieve_ids: list[Any] = kept_ids or []
    retrieve_restricted = grants is not None

    # 附件（/qa/attach 的解析结果）随请求带上来 —— 必须先解析，检索兜底要用到它。
    attachments_raw = payload.get("attachments") or []
    attachments: list[dict[str, Any]] = []
    if isinstance(attachments_raw, list):
        for a in attachments_raw[:10]:
            if isinstance(a, dict) and str(a.get("text") or "").strip():
                attachments.append(
                    {
                        "name": str(a.get("name") or "附件"),
                        "kind": str(a.get("kind") or "text"),
                        "text": str(a.get("text") or ""),
                    }
                )

    # 检索查询词：有附件时把附件正文并入（2026-12-11）。
    #
    # 用户传附件后常问「找找这个在哪里」「帮我看看」这类元问题，查询词本身
    # 没有任何内容线索。只拿它检索会撞上两种坏结果：
    #   ① 全部候选都低于相似度阈值 → 0 条，回答只能写「资料中未提及」；
    #   ② 召回一批"同样沾边"的无关文档 → 实测问住房公积金第十八条，
    #      却召回《监察法实施条例》《网络名誉权侵权》，引用区全是错的。
    # 附件正文才是真正的检索意图，因此只要有附件就把它并入查询词，
    # 而不是等问句检索失败后再兜底 —— 情况 ② 下问句"有结果"，兜底永远不会触发。
    # 取附件开头 400 字：通常已含标题与首条正文，足以把目标文档召回，
    # 又不会把查询向量稀释成"什么都没说"。
    retrieval_query = question
    if attachments:
        att_text = re.sub(r"\s+", " ", " ".join(a["text"] for a in attachments)).strip()
        if att_text:
            retrieval_query = (question + " " + att_text[:_ATT_QUERY_CHARS]).strip()
            logger.info(
                "问答检索：附件正文并入查询词 q=%s att_chars=%s",
                question[:20],
                min(len(att_text), _ATT_QUERY_CHARS),
            )

    chunks = (
        await _retrieve(
            session, tid, retrieve_ids, retrieval_query, top_k, restricted=retrieve_restricted
        )
        if retrieval_query
        else []
    )
    # 为设置项「重排 / 最终条数」生效而改（SETTINGS_FULL_TASK §3.6）：
    # 重排开启 → 召回 recall_top_n 条 → **送重排模型重新打分** → 截到 final_top_k；
    # 关闭 → 只用向量顺序取 top_k。
    cfg = await _retrieval_config(session)
    if cfg["rerank"].get("enabled"):
        final_k = max(1, int(cfg["rerank"].get("final_top_k") or 5))
        chunks = await _apply_rerank(session, question, chunks, final_k, cfg["rerank"], tid)
    else:
        final_k = max(1, int(top_k))
        chunks = chunks[:final_k]
    # §3.4：默认对话模型在这里解析完成，流式阶段不再碰数据库（会话可能已随响应关闭）。
    # 必须放在 _build_prompt 之前 —— 附件预算要按这个模型的窗口来算。
    chat_model, chat_url = await _chat_target(session, tid)

    # 附件预算按「当前对话模型的窗口」动态收放：qwen-plus 可到 18 万字，
    # qwen-max 只有 30720 tokens（约 5.3 万字符），写死会直接 400。
    prompt = _build_prompt(
        question, chunks, attachments, att_budget_chars=_attach_budget_for_model(chat_model)
    )

    # 落库用独立 Session：SSE 流会在请求返回后才跑，原 session 可能已关闭
    try:
        from app.db.session import get_session_factory

        _factory = get_session_factory(get_settings())
        persist_session = _factory()
    except Exception:  # noqa: BLE001
        persist_session = session

    items: list[dict[str, Any]] = []
    for i, c in enumerate(chunks, 1):
        items.append({
            "index": i,
            "document_id": c.get("knowledge_id"),
            "document_name": c.get("doc_title") or "资料",
            "chunk_id": c.get("id"),
            "seq": c.get("chunk_index"),
            # 2026-12-10：不再截断到 220 字。引用弹层直接展示这个字段，
            # 截断会让片段在句子中间戛然而止（用户反馈"县级"之后断掉）。
            # 分片本身是 500 字量级，5 条全量也就 3KB 左右，没有体积压力。
            "snippet": c.get("content") or "",
            "locator_ok": True,
            "locator": {"space_id": c.get("knowledge_base_id")},
            # 2026-12-10：重排开启时透出相关性分数，便于前端/排查判断排序依据；
            # 关闭重排时该键不存在（不伪造分数）。
            **({"rerank_score": c["rerank_score"]} if c.get("rerank_score") is not None else {}),
        })

    async def gen() -> AsyncIterator[str]:
        answer_parts: list[str] = []
        persisted = False

        async def _persist_round() -> None:
            await _persist_turn(
                persist_session,
                tenant_id=tid,
                user_id=str((principal.user or {}).get("id") or ""),
                conversation_id=conversation_id,
                message_id=message_id,
                question=question,
                answer="".join(answer_parts) or None,
                # 落库保留全部召回并带 cited 标记，与前端引用区保持一致，
                # 历史回放时也能区分「已引用」与「仅召回」。
                citations=_mark_cited_items(items, "".join(answer_parts)),
                model_id=chat_model,
                space_ids=list(space_ids),
                attachments=attachments,
            )

        async def _flush_persist() -> None:
            """把本轮问答落库（幂等，只写一次）。

            2026-12-10 修复「流中断不落库」：此前落库只在正常结尾调用，
            一旦流内抛异常，异常分支只推 error 事件，用户的问句连同部分答案
            全部丢失 —— 历史里查不到自己问过什么。现在异常/中断两条路径都落库。
            """
            nonlocal persisted
            if persisted or not persist:
                return
            persisted = True
            try:
                await _persist_round()
            except Exception:  # noqa: BLE001 - 落库失败不该影响已推送的流
                logger.exception("persist turn failed", extra={"message_id": message_id})

        yield _sse("meta", {
            "conversation_id": conversation_id,
            "message_id": message_id,
            "retrieved": len(chunks),
            "citations_enabled": citations_enabled,
        })
        try:
            async for piece in _llm_stream(prompt, chat_model, chat_url):
                answer_parts.append(piece)
                yield _sse("delta", {"text": piece})
            if citations_enabled:
                # 全部召回 + 逐条标注是否被引用（不再只保留被引用的条目）
                marked_items = _mark_cited_items(items, "".join(answer_parts))
                yield _sse("citations", {
                    "conversation_id": conversation_id,
                    "message_id": message_id,
                    "count": len(marked_items),
                    "cited_count": sum(1 for it in marked_items if it.get("cited")),
                    "items": marked_items,
                })
            yield _sse("done", {
                "conversation_id": conversation_id,
                "message_id": message_id,
                "finish_reason": "stop",
            })
            # 流结束后落库：会话列表与「查看原文」依赖这两张表。
            # 自检/探针可传 persist=false，避免测试轮次污染会话列表（前端默认 true，行为不变）。
            await _flush_persist()
        except asyncio.CancelledError:
            # 用户点「停止生成」或客户端断开：把已生成的部分单独落库后再抛出取消。
            # 取消信号会让当前协程立即结束，所以这里派一个独立任务去写，不阻塞、不改语义。
            if persist and not persisted:
                persisted = True
                try:
                    asyncio.get_running_loop().create_task(_persist_round())
                except Exception:  # noqa: BLE001
                    logger.exception("persist on cancel failed", extra={"message_id": message_id})
            raise
        except Exception as exc:  # noqa: BLE001
            # 流内异常（模型报错 / 网络中断等）：先落库再推错误事件
            await _flush_persist()
            yield _sse("error", {"code": 1007, "message": str(exc)[:300]})

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


__all__ = ["router"]
