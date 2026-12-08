"""请求上下文中间件：request id 注入 + 访问日志。

实现为纯 ASGI 中间件（不是 BaseHTTPMiddleware）：
- 不缓冲响应体，后续 SSE 流式输出可直接复用；
- 异常处理器抛出的响应仍会经过本中间件的 send 包装，保证响应头带 X-Request-ID。
"""

from __future__ import annotations

import re
import time
import uuid
from typing import Any

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.logging import get_logger, request_id_var
from app.core.responses import REQUEST_ID_HEADER

logger = get_logger("app.access")

_REQUEST_ID_PATTERN = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


def normalize_request_id(candidate: str | None) -> str:
    """只接受安全字符集；不合法则生成新的 UUID4 hex。"""
    if candidate and _REQUEST_ID_PATTERN.match(candidate):
        return candidate
    return uuid.uuid4().hex


class RequestContextMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = dict(scope.get("headers") or [])
        incoming = headers.get(REQUEST_ID_HEADER.lower().encode())
        candidate = incoming.decode("latin-1") if incoming else None
        request_id = normalize_request_id(candidate)

        state: dict[str, Any] = scope.setdefault("state", {})
        state["request_id"] = request_id

        token = request_id_var.set(request_id)
        started = time.perf_counter()
        status_code = 500
        response_started = False

        async def send_wrapper(message: Message) -> None:
            nonlocal status_code, response_started
            if message["type"] == "http.response.start":
                response_started = True
                status_code = int(message["status"])
                mutable = MutableHeaders(scope=message)
                mutable[REQUEST_ID_HEADER] = request_id
            await send(message)

        method = scope.get("method", "-")
        path = scope.get("path", "-")
        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            duration_ms = round((time.perf_counter() - started) * 1000, 2)
            logger.info(
                "http request",
                extra={
                    "request_id": request_id,
                    "method": method,
                    "path": path,
                    "status_code": status_code,
                    "duration_ms": duration_ms,
                    "client": (scope.get("client") or ("-", 0))[0],
                    "response_started": response_started,
                },
            )
            request_id_var.reset(token)