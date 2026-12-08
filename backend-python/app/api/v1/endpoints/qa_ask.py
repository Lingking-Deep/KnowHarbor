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

import json
import os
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
from app.services import settings_store as store

router = APIRouter(tags=["问答"])

logger = get_logger(__name__)

_DASHSCOPE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"
_ENV_MODEL = os.environ.get("KH_QA_MODEL") or "qwen-plus"
_MAX_CONTEXT_CHARS = 6000
_MAX_ATTACH_CHARS = 8000  # 附件上下文单独预算，避免把检索资料挤掉


def _sse(event: str, data: dict[str, Any]) -> str:
    return "event: {}\ndata: {}\n\n".format(event, json.dumps(data, ensure_ascii=False))


def _api_key() -> str:
    return (
        os.environ.get("DASHSCOPE_API_KEY")
        or os.environ.get("KH_DASHSCOPE_API_KEY")
        or ""
    ).strip()


async def _chat_target(session: AsyncSession) -> tuple[str, str]:
    """解析「默认对话模型」→ `(模型名, 接口地址)`。

    设置项优先（§3.4）：`settings.defaults.chat` 指向 models 表里的某条记录，
    取它的 `name`（上游模型 ID）与 `parameters.base_url`。
    取不到才回落环境变量 / `qwen-plus`，保证设置页没配模型时问答仍可用。
    """
    try:
        cfg = await store.merged(session, store.KEY_DEFAULTS, store.DEFAULTS_DEFAULT)
        chat_id = cfg.get("chat")
        if chat_id:
            row = (
                await session.execute(
                    text(
                        "SELECT name, parameters FROM models "
                        "WHERE id = :id AND deleted_at IS NULL LIMIT 1"
                    ),
                    {"id": str(chat_id)},
                )
            ).mappings().first()
            if row and row["name"]:
                params = row["parameters"] if isinstance(row["parameters"], dict) else {}
                base = str(params.get("base_url") or "").rstrip("/")
                url = f"{base}/chat/completions" if base else _DASHSCOPE_URL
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


async def _retrieve(
    session: AsyncSession, tid: int, space_ids: list[Any], question: str, top_k: int
) -> list[dict[str, Any]]:
    """空间内检索：向量可用走余弦排序，否则降级关键词；不抛异常、不返回 500。"""
    kids = [str(s) for s in space_ids if s]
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

    for c in candidates:
        c.pop("embedding", None)
        c.pop("_score", None)

    # 重排开启：先按 recall_top_n 召回，再由调用方截到 final_top_k
    return candidates[:limit]


def _build_prompt(
    question: str,
    chunks: list[dict[str, Any]],
    attachments: list[dict[str, Any]] | None = None,
) -> str:
    parts: list[str] = []
    budget = _MAX_CONTEXT_CHARS
    for i, c in enumerate(chunks, 1):
        body = (c.get("content") or "").strip()
        if not body:
            continue
        if budget - len(body) < 0:
            body = body[: max(0, budget)]
        budget -= len(body)
        parts.append("[{}]《{}》\n{}".format(i, c.get("doc_title") or "资料", body))
        if budget <= 0:
            break
    ctx = "\n\n".join(parts) if parts else "（本次未检索到资料）"

    # 附件上下文（12.docx 润色版 Page 3 图6）：用户在输入框上传的附件/图片，
    # 由 /qa/attach 解析成文本后随请求带上来，这里作为【附件】段落拼进 prompt。
    att_parts: list[str] = []
    att_budget = _MAX_ATTACH_CHARS
    for i, a in enumerate(attachments or [], 1):
        body = str((a or {}).get("text") or "").strip()
        if not body:
            continue
        if att_budget - len(body) < 0:
            body = body[: max(0, att_budget)]
        att_budget -= len(body)
        label = str((a or {}).get("name") or "附件")
        kind = str((a or {}).get("kind") or "text")
        prefix = "图片转录" if kind == "image" else "附件正文"
        att_parts.append("[附件{}·{}]《{}》\n{}".format(i, prefix, label, body))
        if att_budget <= 0:
            break
    att_ctx = "\n\n".join(att_parts)

    head = (
        "你是 KnowHarbor（知港）法律知识助手。请只依据下列资料回答问题：\n"
        "1) 不确定或资料未覆盖的内容，明确说明「资料中未提及」，不要编造；\n"
        "2) 引用资料时用 [序号] 标注；引用用户附件时用 [附件序号] 标注；\n"
        "3) 回答用简体中文，分点作答，简洁准确。\n\n"
        "【资料】\n{}\n\n".format(ctx)
    )
    if att_ctx:
        head += "【用户本次上传的附件（解析结果，视同用户提供的事实材料）】\n{}\n\n".format(att_ctx)
    return head + "【问题】{}\n".format(question)


async def _llm_stream(prompt: str, model: str, url: str) -> AsyncIterator[str]:
    """OpenAI 兼容流式；产出增量文本。

    `model` / `url` 由调用方按「默认对话模型」设置传入（§3.4），不再写死。
    """
    key = _api_key()
    if not key:
        raise RuntimeError("未配置 DASHSCOPE_API_KEY，无法调用模型")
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
) -> None:
    """把一轮问答写入 sessions / messages（失败只记日志，不打断 SSE）。

    - 首轮（session 不存在）建 session，标题取问题前 40 字；
    - 每轮写 1 条 user + 1 条 assistant（answer 为空说明流被中断，则只写 user）；
    - 引用列表写进 messages.knowledge_references，供「查看原文」回查。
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
        # user 消息
        await session.execute(
            text(
                """
                INSERT INTO messages (
                    id, request_id, session_id, role, content, knowledge_references,
                    is_completed, created_at, updated_at, channel, rendered_content,
                    agent_id, agent_tenant_id, model_id, execution_context, run_state
                ) VALUES (
                    :mid, :mid, :sid, 'user', :content, cast(:refs as jsonb),
                    true, now(), now(), 'qa', :content,
                    '', :tid, :model, cast('{}' as jsonb), 'done'
                )
                """
            ),
            {
                "mid": message_id + "_u",
                "sid": conversation_id,
                "content": question,
                "refs": "[]",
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

    chunks = await _retrieve(session, tid, space_ids, question, top_k) if question else []
    # 为设置项「重排 / 最终条数」生效而改（SETTINGS_FULL_TASK §3.6）：
    # 重排开启 → 召回 recall_top_n 条后再截到 final_top_k；关闭 → 只用向量 top_k。
    cfg = await _retrieval_config(session)
    if cfg["rerank"].get("enabled"):
        final_k = max(1, int(cfg["rerank"].get("final_top_k") or 5))
    else:
        final_k = max(1, int(top_k))
    chunks = chunks[:final_k]
    # 附件（/qa/attach 的解析结果）随请求带上来，拼进 prompt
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
    prompt = _build_prompt(question, chunks, attachments)
    # §3.4：默认对话模型在这里解析完成，流式阶段不再碰数据库（会话可能已随响应关闭）
    chat_model, chat_url = await _chat_target(session)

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
            "snippet": (c.get("content") or "")[:220],
            "locator_ok": True,
            "locator": {"space_id": c.get("knowledge_base_id")},
        })

    async def gen() -> AsyncIterator[str]:
        answer_parts: list[str] = []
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
                yield _sse("citations", {
                    "conversation_id": conversation_id,
                    "message_id": message_id,
                    "count": len(items),
                    "items": items,
                })
            yield _sse("done", {
                "conversation_id": conversation_id,
                "message_id": message_id,
                "finish_reason": "stop",
            })
            # 流结束后落库：会话列表与「查看原文」依赖这两张表。
            # 自检/探针可传 persist=false，避免测试轮次污染会话列表（前端默认 true，行为不变）。
            if persist:
                await _persist_turn(
                    persist_session,
                    tenant_id=tid,
                    user_id=str((principal.user or {}).get("id") or ""),
                    conversation_id=conversation_id,
                    message_id=message_id,
                    question=question,
                    answer="".join(answer_parts) or None,
                    citations=items,
                    model_id=chat_model,
                    space_ids=list(space_ids),
                )
        except Exception as exc:  # noqa: BLE001
            yield _sse("error", {"code": 1007, "message": str(exc)[:300]})

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


__all__ = ["router"]