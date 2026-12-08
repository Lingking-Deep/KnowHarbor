"""WeKnora Go 服务客户端（阶段 2：只读连通性探测）。

约束：
- 只发 GET 请求：`/health`（无鉴权）与若干只读 API 的存在性探测；
- 不携带任何用户 token/API Key，不触发任何写操作；
- `trust_env=False`：容器/宿主机均可能残留 HTTP(S)_PROXY，必须绕开代理直连。
"""

from __future__ import annotations

import time
from typing import Any

import httpx

from app.core.config import Settings
from app.core.logging import get_logger

logger = get_logger(__name__)


def _client(settings: Settings) -> httpx.AsyncClient:
    assert settings.upstream_base_url is not None  # 调用方保证
    return httpx.AsyncClient(
        base_url=settings.upstream_base_url.rstrip("/"),
        timeout=settings.upstream_timeout_seconds,
        trust_env=False,
        follow_redirects=False,
    )


async def check_upstream(settings: Settings) -> dict[str, Any]:
    """只读健康探测：GET /health，200 且 body.status == ok 视为健康。"""
    if not settings.upstream_base_url:
        return {
            "name": "weknora_go",
            "status": "not_configured",
            "latency_ms": None,
            "message": "Go 服务地址未配置（PYBACKEND_UPSTREAM_BASE_URL）",
        }

    started = time.perf_counter()
    try:
        async with _client(settings) as client:
            response = await client.get("/health")
        latency_ms = round((time.perf_counter() - started) * 1000, 2)
        payload: dict[str, Any] = {}
        try:
            payload = response.json()
        except ValueError:
            payload = {}
        healthy = response.status_code == 200 and payload.get("status") == "ok"
        if healthy:
            logger.info("upstream health check ok", extra={"latency_ms": latency_ms})
            return {
                "name": "weknora_go",
                "status": "ok",
                "latency_ms": latency_ms,
                "message": None,
            }
        logger.warning(
            "upstream health check unexpected response",
            extra={"http_status": response.status_code},
        )
        return {
            "name": "weknora_go",
            "status": "error",
            "latency_ms": latency_ms,
            "message": "upstream health check failed",
        }
    except Exception as exc:  # noqa: BLE001 - 健康检查需要兜住所有异常
        logger.warning(
            "upstream health check error",
            extra={
                "exception_type": type(exc).__name__,
                "upstream_base_url": settings.upstream_base_url,
            },
        )
        return {
            "name": "weknora_go",
            "status": "error",
            "latency_ms": None,
            "message": "upstream connection failed",
        }


async def probe_upstream_api(settings: Settings) -> dict[str, Any]:
    """诊断用：记录若干只读端点的 HTTP 状态码（不跟随重定向、不带凭证）。

    返回示例：
        {"reachable": True, "probes": {"/health": {"status": 200, "body": {"status": "ok"}},
                                        "/api/v1/system/info": {"status": 401}}}
    """
    if not settings.upstream_base_url:
        return {"reachable": False, "reason": "not_configured", "probes": {}}

    probes: dict[str, Any] = {}
    reachable = False
    async with _client(settings) as client:
        for path in ("/health", "/api/v1/system/info"):
            try:
                response = await client.get(path)
                reachable = reachable or response.status_code < 500
                entry: dict[str, Any] = {"status": response.status_code}
                if path == "/health":
                    try:
                        entry["body"] = response.json()
                    except ValueError:
                        entry["body"] = None
                probes[path] = entry
            except Exception as exc:  # noqa: BLE001 - 诊断脚本需要逐项兜底
                probes[path] = {"status": None, "error": type(exc).__name__}
    return {"reachable": reachable, "probes": probes}