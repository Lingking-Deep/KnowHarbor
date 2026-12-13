# -*- coding: utf-8 -*-
"""重排服务：调用**真实的** rerank 模型给候选重新打分排序。

## 为什么需要它

向量检索是双塔结构：query 与文档各自独立编码后再算余弦，天然丢失词与词的
交叉信息。法律条文措辞高度相似（"违约金过分高于损失"与"违约金低于损失"、
"单方解除"与"协商解除"），向量容易把语义相近但结论相反的条文排在一起。

重排模型是交叉编码器：把 query 与候选拼成一句送进模型，逐条给出相关性分数，
能分辨这种细粒度差异。典型做法是"召回取宽 → 重排取精"。

## 与设置页的关系

`settings.rerank = {enabled, model, recall_top_n, final_top_k}` 中的 `model`
对应 models 表里 `type='rerank'` 的一行，其 `parameters` 存着 provider /
base_url / api_key_env。本模块按这些参数拼请求，不再像此前那样只把开关当
"召回条数放大器"用。

## 失败策略

任何异常（无密钥、网络、限流、结构不符）都**不阻断问答**：调用方拿到空列表后
维持原有向量顺序截断，并把原因写日志。宁可没有重排，也不能让问答因为重排挂掉。
"""

from __future__ import annotations

import os
from typing import Any

import httpx

from app.services.model_endpoint_guard import is_allowed_url

TIMEOUT_SECONDS = 20

# 单条候选送模型前的截断：重排模型都有 token 上限，法律条文片段取 2000 字足够判断相关性
MAX_DOC_CHARS = 2000

# 与 embedding_service 同款：httpx 客户端在本机创建很慢，按事件循环懒加载单例。
# trust_env=False 是铁律：本机系统代理是坏的。
_client: Any = None
_client_loop: Any = None


async def _get_client() -> Any:
    global _client, _client_loop
    import asyncio as _asyncio

    loop = _asyncio.get_running_loop()
    if _client is None or _client_loop is not loop or getattr(_client, "is_closed", False):
        _client = httpx.AsyncClient(timeout=TIMEOUT_SECONDS, trust_env=False)
        _client_loop = loop
    return _client


def _read_key(env_name: str) -> str:
    """密钥只从环境变量读，绝不落库、绝不写日志。"""
    # 2026-12-12 审查修复 S1：只读 *_API_KEY 形态的变量名，
    # 防止 api_key_env 被改成 JWT 密钥 / 数据库密码等其它环境变量
    if env_name and env_name.strip().upper().endswith("_API_KEY"):
        v = (os.environ.get(env_name) or "").strip()
        if v:
            return v
    # 兜底：模型参数里没写 api_key_env 时按 DashScope 约定取
    return (
        os.environ.get("DASHSCOPE_API_KEY")
        or os.environ.get("KH_DASHSCOPE_API_KEY")
        or ""
    ).strip()


def _endpoint(provider: str, base_url: str) -> str:
    """按 provider 拼出重排端点。

    - dashscope：compatible-mode 这个前缀下**没有** rerank 端点，
      必须走原生 `.../api/v1/services/rerank/text-rerank/text-rerank`；
    - 其他（siliconflow 等 OpenAI 兼容服务）：`{base_url}/rerank`。
    """
    p = (provider or "").strip().lower()
    base = (base_url or "").rstrip("/")
    if p == "dashscope":
        if "/compatible-mode/" in base:
            return "https://dashscope.aliyuncs.com/api/v1/services/rerank/text-rerank/text-rerank"
        return base + "/services/rerank/text-rerank/text-rerank"
    return base + "/rerank"


def _shape(provider: str, model: str, query: str, documents: list[str], top_n: int) -> dict[str, Any]:
    """按 provider 拼请求体（DashScope 原生与 OpenAI 兼容两种形态不同）。"""
    p = (provider or "").strip().lower()
    if p == "dashscope":
        return {
            "model": model,
            "input": {"query": query, "documents": documents},
            "parameters": {"return_documents": False, "top_n": top_n},
        }
    return {
        "model": model,
        "query": query,
        "documents": documents,
        "top_n": top_n,
        "return_documents": False,
    }


def _parse(body: Any) -> list[dict[str, Any]]:
    """兼容两种响应结构，统一成 [{index, relevance_score}]（按分数降序）。"""
    if not isinstance(body, dict):
        return []
    results = None
    out = body.get("output")
    if isinstance(out, dict):
        results = out.get("results")
    if results is None:
        results = body.get("results")
    if not isinstance(results, list):
        return []
    parsed: list[dict[str, Any]] = []
    for r in results:
        if not isinstance(r, dict):
            continue
        try:
            idx = int(r.get("index"))
        except (TypeError, ValueError):
            continue
        try:
            score = float(r.get("relevance_score"))
        except (TypeError, ValueError):
            score = 0.0
        parsed.append({"index": idx, "relevance_score": score})
    parsed.sort(key=lambda x: x["relevance_score"], reverse=True)
    return parsed


async def rerank(
    query: str,
    documents: list[str],
    *,
    model: str,
    provider: str = "dashscope",
    base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1",
    api_key_env: str = "DASHSCOPE_API_KEY",
    top_n: int | None = None,
) -> list[dict[str, Any]]:
    """给候选重新打分。

    返回 `[{"index": 原始下标, "relevance_score": 分数}]`，按分数降序；
    任何失败都返回空列表（调用方据此维持原顺序），**不抛异常**。
    """
    docs = [(str(d or "")[:MAX_DOC_CHARS]) for d in (documents or [])]
    if not query or not docs:
        return []
    key = _read_key(api_key_env)
    if not key:
        return []
    url = _endpoint(provider, base_url)
    if not is_allowed_url(url):
        # 2026-12-12 审查修复 S1：密钥只发往白名单主机
        import logging

        logging.getLogger(__name__).warning("rerank host not allowed", extra={"model": model})
        return []
    payload = _shape(provider, model, query, docs, int(top_n or len(docs)))
    try:
        client = await _get_client()
        resp = await client.post(
            url,
            json=payload,
            headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
        )
        if resp.status_code >= 400:
            import logging

            logging.getLogger(__name__).warning(
                "rerank http error", extra={"status": resp.status_code, "body": resp.text[:200]}
            )
            return []
        return _parse(resp.json())
    except Exception:  # noqa: BLE001 - 重排失败绝不影响问答
        import logging

        logging.getLogger(__name__).exception("rerank failed", extra={"model": model})
        return []
