"""中间件：请求上下文（X-Request-ID）+ 认证门禁（复用 A 签发的 JWT）。

与后端 A 的 `app/middleware.py` 同构：

1. `RequestContextMiddleware` 生成/透传 `request_id`，并回写响应头 `X-Request-ID`；
2. `AuthGateMiddleware` 在 `/api/v1` 下先验签再查 `users` 表，失败直接 401 统一信封；
3. **旧 stub 头（`X-User-Id` / `X-Role` / `X-Tenant-ID`）在这里没有任何入口**，
   没有 Bearer 令牌就是 401 —— 这是 auth_stub 被真实鉴权替换的直接证据。
"""

from __future__ import annotations

import time
import uuid
from typing import Any

from starlette.datastructures import MutableHeaders
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.deps import Principal
from app.errors import ErrorCode, error_body
from app.security import bearer_token, decode_access_claims

STATE_PRINCIPAL = "principal"
STATE_REQUEST_ID = "request_id"
STATE_RAW_TOKEN = "raw_access_token"

PUBLIC_PATHS: frozenset[str] = frozenset(
    {"/", "/health", "/docs", "/redoc", "/openapi.json", "/favicon.ico"}
)


class RequestContextMiddleware:
    """为每个请求生成/透传 request_id，并回写响应头。"""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = dict(scope.get("headers") or [])
        incoming = headers.get(b"x-request-id", b"").decode("latin-1").strip()
        request_id = incoming or f"req_{uuid.uuid4().hex[:16]}"
        state = scope.setdefault("state", {})
        state[STATE_REQUEST_ID] = request_id
        started = time.perf_counter()

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                mutable = MutableHeaders(scope=message)
                # 幂等写入：异常处理器可能已经自己带了 X-Request-ID，
                # 避免同一个头出现两次（`append` 会拼成 "req_x, req_x"）。
                if "x-request-id" not in mutable:
                    mutable.append("X-Request-ID", request_id)
            await send(message)

        state["request_started_at"] = started
        await self.app(scope, receive, send_wrapper)


class AuthGateMiddleware:
    """路由级认证：验签（A 签发）→ 查 users 表 → 写 `request.state.principal`。"""

    def __init__(self, app: ASGIApp, *, prefix: str = "/api/v1") -> None:
        self.app = app
        self.prefix = prefix

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        if not path.startswith(self.prefix) or path in PUBLIC_PATHS:
            await self.app(scope, receive, send)
            return

        request = Request(scope)
        token = bearer_token(request.headers.get("authorization"))
        if token is None:
            await _unauthorized(scope, receive, send, "Unauthorized: missing authentication")
            return

        app_state: Any = scope.get("app").state
        settings = app_state.settings
        db = app_state.db
        try:
            claims = decode_access_claims(settings, token)
        except Exception:
            await _unauthorized(scope, receive, send, "Unauthorized: invalid or expired token")
            return

        # 账号来源兼容：A 侧 users.id 是 UUID，B 侧 users.id 是自增整数。
        # 两边以 email 对齐（seed.py 的演示账号与 A 同 email），
        # 因此优先按 JWT 里的 email 查；只有令牌缺 email 时才回退整数 id。
        try:
            _email = claims.get("email")
            if _email:
                user = await db.fetch_one(
                    "SELECT id, email, name, tenant_id, role, status FROM users WHERE email = :email",
                    {"email": str(_email)},
                )
            else:
                user = await db.fetch_one(
                    "SELECT id, email, name, tenant_id, role, status FROM users WHERE id = :id",
                    {"id": int(claims.get("user_id") or 0)},
                )
        except Exception:
            await _unauthorized(scope, receive, send, "Unauthorized: user lookup failed")
            return
        if user is None or str(user["status"]) != "active":
            await _unauthorized(scope, receive, send, "Unauthorized: user is not active")
            return

        # 角色与租户一律以数据库为准（令牌只是载体，不构成授权依据）
        principal = Principal(
            user_id=int(user["id"]),
            tenant_id=int(user["tenant_id"]),
            role=str(user["role"]),
            name=str(user["name"]),
            email=str(user["email"]),
        )
        state = scope.setdefault("state", {})
        state[STATE_PRINCIPAL] = principal
        state[STATE_RAW_TOKEN] = token
        await self.app(scope, receive, send)


async def _unauthorized(scope: Scope, receive: Receive, send: Send, message: str) -> None:
    request_id = (scope.get("state") or {}).get(STATE_REQUEST_ID)
    body = error_body(code=int(ErrorCode.UNAUTHORIZED), message=message, request_id=request_id)
    response = JSONResponse(status_code=401, content=body)
    await response(scope, receive, send)


__all__ = [
    "AuthGateMiddleware",
    "PUBLIC_PATHS",
    "RequestContextMiddleware",
    "STATE_PRINCIPAL",
    "STATE_RAW_TOKEN",
    "STATE_REQUEST_ID",
]
