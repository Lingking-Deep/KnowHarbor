# -*- coding: utf-8 -*-
"""向量化服务（SETTINGS_FULL_TASK §3.7.1 / §3.6）。

约定
----
- 模型：DashScope `text-embedding-v3`（OpenAI 兼容协议），可由设置项覆盖。
- 密钥：**只从环境变量读**（`DASHSCOPE_API_KEY` / `KH_DASHSCOPE_API_KEY`），
  不入库、不入代码、不回显（铁律 8）。
- 网络：`httpx.AsyncClient(trust_env=False)` —— 本机系统代理是坏的（铁律 9）。
- 失败**不抛**：向量化是增强项，失败时该分片 `embedding` 为 NULL，
  检索自动降级为关键词匹配，绝不让上传或问答 500。
"""

from __future__ import annotations

import math
import os
from typing import Any

import httpx

from app.core.logging import get_logger

logger = get_logger(__name__)

# 两种后端：
#   dashscope（默认）—— 走 DashScope 兼容接口，一次往返约 1.1s
#   ollama          —— 本机 Ollama，`/api/embed`，CPU 上 50–150ms
# 切换方式：KH_EMBEDDING_PROVIDER=ollama（可配 KH_EMBEDDING_BASE_URL / KH_EMBEDDING_MODEL）
DEFAULT_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"
OLLAMA_BASE_URL = "http://127.0.0.1:11434"
OLLAMA_MODEL = "bge-m3"
OLLAMA_DIM = 1024
DEFAULT_MODEL = "text-embedding-v3"
DEFAULT_DIM = 1024
# DashScope 兼容模式单次批量上限较保守，这里取 10 保证稳
BATCH_SIZE = 10
TIMEOUT_SECONDS = 30


# httpx.AsyncClient 在本机**创建一次要 ~828ms**（实测），逐次 new 会把每次调用都拖到 1s 级。
# 这里做成按事件循环懒加载的单例；ollama 走 urllib 分支完全不碰 httpx。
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


def api_key() -> str:
    return (os.environ.get("DASHSCOPE_API_KEY") or os.environ.get("KH_DASHSCOPE_API_KEY") or "").strip()


def provider() -> str:
    """向量后端：`ollama` 或 `dashscope`（默认）。"""
    return (os.environ.get("KH_EMBEDDING_PROVIDER") or "dashscope").strip().lower()


def base_url() -> str:
    default = OLLAMA_BASE_URL if provider() == "ollama" else DEFAULT_BASE_URL
    return (os.environ.get("KH_EMBEDDING_BASE_URL") or default).rstrip("/")


def model_name() -> str:
    """后端默认模型：本地 bge-m3（1024 维）或云端 text-embedding-v3。"""
    if os.environ.get("KH_EMBEDDING_MODEL"):
        return os.environ["KH_EMBEDDING_MODEL"].strip()
    return OLLAMA_MODEL if provider() == "ollama" else DEFAULT_MODEL


def available() -> bool:
    """向量能力是否可用：ollama 只看服务在不在，dashscope 看密钥。"""
    if provider() == "ollama":
        return True
    return bool(api_key())


async def _embed_batch(client: httpx.AsyncClient, batch: list[str], model: str, dim: int) -> list[list[float]]:
    if provider() == "ollama":
        # Ollama 原生接口：POST /api/embed {model, input:[...]} → {"embeddings":[[...], ...]}
        #
        # ⚠️ 为什么这里不用 httpx：本机实测 httpx 调 127.0.0.1:11434 稳定 ~900ms，
        #    而 urllib 只要 ~47ms（httpx/httpcore 在本机的连接建立异常慢）。
        #    这是"任意新句子语义查询要 1.1s"的真正原因，换成 urllib 后整链 ~100ms。
        import asyncio as _asyncio
        import json as _json
        import urllib.request as _urlreq

        # 本机模型由 KH_EMBEDDING_MODEL 决定；调用方传进来的可能是云端记录名（text-embedding-v3），
        # 那个名字在 ollama 里不存在 → 会 404 → 查询向量变 None → 静默退回关键词顺序（曾因此丢过 577 首位）。
        local_model = model_name()
        payload = _json.dumps({"model": local_model, "input": batch}).encode("utf-8")

        def _post() -> dict[str, Any]:
            req = _urlreq.Request(
                f"{base_url()}/api/embed",
                data=payload,
                headers={"Content-Type": "application/json"},
            )
            with _urlreq.urlopen(req, timeout=TIMEOUT_SECONDS) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"ollama embed {resp.status}: {resp.read()[:200]!r}")
                return _json.loads(resp.read())

        body = await _asyncio.to_thread(_post)
        embs = body.get("embeddings") or []
        if len(embs) != len(batch):
            raise RuntimeError("ollama embedding 返回条数与输入不一致")
        return [list(v) for v in embs]

    payload: dict[str, Any] = {"model": model, "input": batch, "encoding_format": "float"}
    if dim:
        payload["dimensions"] = dim
    resp = await client.post(
        f"{base_url()}/embeddings",
        json=payload,
        headers={"Authorization": "Bearer " + api_key(), "Content-Type": "application/json"},
    )
    if resp.status_code != 200:
        detail = resp.text[:200]
        raise RuntimeError(f"embedding 接口 {resp.status_code}: {detail}")
    body = resp.json()
    data = body.get("data") or []
    if len(data) != len(batch):
        raise RuntimeError("embedding 返回条数与输入不一致")
    # 兼容乱序：按 index 归位
    data = sorted(data, key=lambda d: d.get("index", 0))
    return [list(item.get("embedding") or []) for item in data]


async def embed_texts(
    texts: list[str], *, model: str | None = None, dim: int | None = None
) -> list[list[float] | None]:
    """批量向量化；失败整体降级为 None（不抛），调用方照常写 chunk。"""
    if not texts:
        return []
    if not available():
        logger.warning("embedding skipped: DASHSCOPE_API_KEY 未配置")
        return [None for _ in texts]

    use_model = model or model_name()
    use_dim = int(dim or DEFAULT_DIM)
    batch_size = 32 if provider() == "ollama" else BATCH_SIZE
    # 让「默认 Embedding 模型」这个设置项在日志里可核对（R2 P2 验收靠它）
    logger.info("embedding model=%s dim=%s count=%d", use_model, use_dim, len(texts))
    out: list[list[float] | None] = []

    try:
        if provider() == "ollama":
            # 本机 Ollama：走 urllib（见 _embed_batch），不需要 httpx client
            for start in range(0, len(texts), batch_size):
                batch = [t[:2000] for t in texts[start : start + batch_size]]
                out.extend(await _embed_batch(None, batch, use_model, use_dim))
        else:
            client = await _get_client()
            for start in range(0, len(texts), batch_size):
                batch = [t[:2000] for t in texts[start : start + batch_size]]
                out.extend(await _embed_batch(client, batch, use_model, use_dim))
    except Exception as exc:  # noqa: BLE001 - 向量化失败必须降级而不是中断上传
        logger.warning("embedding failed: %s", str(exc)[:200])
        return [None for _ in texts]

    while len(out) < len(texts):
        out.append(None)
    return out


def cosine(a: list[float] | None, b: list[float] | None) -> float:
    """余弦相似度；任一为空 / 维度不一致返回 0（用于排序降级，不报错）。"""
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = 0.0
    na = 0.0
    nb = 0.0
    for x, y in zip(a, b):
        dot += x * y
        na += x * x
        nb += y * y
    if na <= 0 or nb <= 0:
        return 0.0
    return dot / (math.sqrt(na) * math.sqrt(nb))


__all__ = [
    "DEFAULT_MODEL",
    "DEFAULT_DIM",
    "OLLAMA_MODEL",
    "OLLAMA_DIM",
    "provider",
    "model_name",
    "api_key",
    "available",
    "embed_texts",
    "cosine",
]
