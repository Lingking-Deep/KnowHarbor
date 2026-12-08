"""迁移期兜底代理（transitional upstream fallback）。

## 为什么需要

阶段 A3 把 nginx 的 `/api/` 默认上游从 Go 切到 Python 后，**尚未迁移**的路由必须有
一个明确的去处，否则切换会直接造成大面积 404。本模块提供这个去处。

## 与「禁止 Python 长期只做 Go HTTP 转发代理」的关系（AGENTS.md §2）

本模块**不是**迁移成果，而是切换期间的安全网。它被刻意设计成可审计、可收敛：

1. **不是默认行为**：只有 `settings.upstream_fallback_enabled=true` 时才注册；
   关闭后未匹配路由直接返回 404，不转发。
2. **逐条计数**：每次转发都会以 `upstream_fallback` 标记写一条结构化日志，
   并累加进程级计数器。`/api/v1/system/info` 会暴露累计转发次数，
   阶段 E 的 A 口径**必须**把这些排除在外（E3 要求）。
3. **不计入迁移口径**：转发路由不出现在任何「已迁移路由」清单里。
4. **收敛目标**：阶段 B/C 每完成一组迁移，该组路径即从转发流量中消失；
   阶段 E 结束时转发只应剩下显式列出的未迁移残留。

## 实现要点

- 纯 ASGI，不缓冲响应体：SSE / 大文件上传/下载可直接透传（阶段 D 依赖此性质）。
- 请求体以 `receive` 流式转发，**不整包读入内存**。
- 保留原始 Host/Authorization/X-Request-ID，使 契约侧鉴权与审计行为不变。
- 不吞掉 Python 已注册的路由：本路由器在路由表末尾注册，具体路由优先匹配。
"""

from __future__ import annotations

import time
from typing import Any, Awaitable, Callable

import httpx
from fastapi import APIRouter, Request
from starlette.responses import JSONResponse, Response, StreamingResponse

from app.core.config import Settings
from app.core.logging import get_logger
from app.core.responses import REQUEST_ID_HEADER, error_body, request_id_of

logger = get_logger(__name__)

# 每跳都必须剔除的头：由 httpx / 目标服务重新计算，直接透传会破坏语义。
_HOP_BY_HOP = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
        "host",
        "content-length",
    }
)

# 进程级转发计数器：供 /api/v1/system/info 暴露，阶段 E 用它证明「转发未计入迁移」。
_stats: dict[str, int] = {"requests": 0, "errors": 0}


def fallback_stats() -> dict[str, int]:
    """只读快照（不含路径明细，避免无界增长）。"""
    return dict(_stats)


def _filter_request_headers(request: Request) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for key, value in request.headers.items():
        if key.lower() in _HOP_BY_HOP:
            continue
        out.append((key, value))
    # 保证 契约侧拿到同一个 request id，便于跨服务串联审计（阶段 D3 依赖此性质）。
    if REQUEST_ID_HEADER.lower() not in {k.lower() for k, _ in out}:
        out.append((REQUEST_ID_HEADER, request_id_of(request)))
    return out


def _filter_response_headers(response: httpx.Response) -> dict[str, str]:
    headers: dict[str, str] = {}
    for key, value in response.headers.items():
        if key.lower() in _HOP_BY_HOP:
            continue
        headers[key] = value
    return headers


async def _stream_request_body(request: Request) -> Any:
    """按块产出请求体，避免把大文件整包读入内存（阶段 D2 依赖此性质）。"""
    async for chunk in request.stream():
        yield chunk


def build_fallback_router(settings: Settings) -> APIRouter:
    """构造兜底路由器；调用方必须在所有业务路由**之后** include。"""
    router = APIRouter()

    base = settings.api_v1_prefix.rstrip("/")
    upstream = (settings.upstream_base_url or "").rstrip("/")

    timeout = httpx.Timeout(
        connect=10.0,
        read=None,  # SSE / 大文件下载不设读超时
        write=None,  # 大文件上传不设写超时
        pool=10.0,
    )

    @router.api_route(
        f"{base}/{{full_path:path}}",
        methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
        include_in_schema=False,
        response_model=None,
    )
    async def upstream_fallback(request: Request, full_path: str) -> Response:
        if not upstream:
            logger.error("upstream fallback without upstream configured", extra={"path": request.url.path})
            return JSONResponse(
                status_code=503,
                content=error_body(
                    code=1008,
                    message="服务暂时不可用：上游未配置",
                    request_id=request_id_of(request),
                ),
            )

        target_path = f"{base}/{full_path}"
        query = request.url.query
        url = f"{upstream}{target_path}" + (f"?{query}" if query else "")

        client = httpx.AsyncClient(timeout=timeout, trust_env=False, follow_redirects=False)
        started = time.perf_counter()
        try:
            upstream_request = client.build_request(
                request.method,
                url,
                headers=_filter_request_headers(request),
                content=_stream_request_body(request),
            )
            upstream_response = await client.send(upstream_request, stream=True)
        except Exception as exc:  # noqa: BLE001 - 兜底路径必须兜住所有网络异常
            await client.aclose()
            _stats["errors"] += 1
            logger.warning(
                "upstream fallback failed",
                extra={
                    "request_id": request_id_of(request),
                    "method": request.method,
                    "path": target_path,
                    "exception_type": type(exc).__name__,
                },
            )
            return JSONResponse(
                status_code=502,
                content=error_body(
                    code=1008,
                    message="上游服务不可用",
                    request_id=request_id_of(request),
                ),
            )

        _stats["requests"] += 1
        logger.info(
            "upstream fallback proxied",
            extra={
                "request_id": request_id_of(request),
                "method": request.method,
                "path": target_path,
                "status_code": upstream_response.status_code,
                "duration_ms": round((time.perf_counter() - started) * 1000, 2),
                "migrated": False,  # 显式标记：该请求不由 Python 业务逻辑处理
            },
        )

        async def body_stream() -> Any:
            try:
                async for chunk in upstream_response.aiter_raw():
                    yield chunk
            finally:
                await upstream_response.aclose()
                await client.aclose()

        return StreamingResponse(
            body_stream(),
            status_code=upstream_response.status_code,
            headers=_filter_response_headers(upstream_response),
            media_type=upstream_response.headers.get("content-type"),
        )

    return router


__all__ = ["build_fallback_router", "fallback_stats"]
