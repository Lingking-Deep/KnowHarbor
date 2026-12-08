"""认证接口（阶段 3.2：仅实现并做影子验证，**未切流**）。

路径与契约完全一致（挂载在 `/api/v1` 下）：
- POST /auth/login
- POST /auth/refresh
- POST /auth/logout
- GET  /auth/validate
- GET  /auth/me
- GET  /auth/config

响应体逐字段复刻契约 的三种形态：
A. 统一错误信封 `{error:{code,message,details?}, success:false}`
B. 中间件裸 `{"error": "..."}`
C. 登录 DTO `{"success":false,"message":...,"memberships":null}`
"""

from __future__ import annotations

import re
from typing import Any, AsyncIterator

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_app_settings
from app.core.config import Settings
from app.core.exceptions import ErrorCode
from app.core.logging import get_logger
from app.db.session import get_session
from app.middleware.auth import AuthPrincipal, get_principal
from app.services import auth_service
from app.services.auth_service import AuthError

logger = get_logger(__name__)

router = APIRouter(prefix="/auth", tags=["认证"])

# Go gin binding `email` 校验的近似（只用于参数合法性判定，不用于账号存在性）
_EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
# 纯用户名（简化账号规则）：字母数字与 _ . - ，1..32 位
_USERNAME_PATTERN = re.compile(r"^[A-Za-z0-9_.-]{1,32}$")

LOGIN_VALIDATION_MESSAGE = "Invalid login parameters"
REFRESH_VALIDATION_MESSAGE = "Invalid refresh token request"


async def _session_dependency(settings: Settings = Depends(get_app_settings)) -> AsyncIterator[AsyncSession]:
    async for session in get_session(settings):
        yield session


def _json(status_code: int, payload: dict[str, Any]) -> JSONResponse:
    return JSONResponse(status_code=status_code, content=payload)


def _error_envelope(status_code: int, code: int, message: str, details: str | None = None) -> JSONResponse:
    error: dict[str, Any] = {"code": code, "message": message}
    if details is not None:
        error["details"] = details
    return _json(status_code, {"error": error, "success": False})


def _login_failure(message: str) -> JSONResponse:
    # Go dto.AuthLoginResponse：memberships 不带 omitempty → 失败时为 null
    return _json(401, {"success": False, "message": message, "memberships": None})


async def _parse_json_body(request: Request, validation_message: str) -> dict[str, Any] | JSONResponse:
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 - 非法 JSON
        return _error_envelope(400, int(ErrorCode.VALIDATION), validation_message, "invalid JSON body")
    if not isinstance(body, dict):
        return _error_envelope(400, int(ErrorCode.VALIDATION), validation_message, "body must be an object")
    return body


@router.post("/login", summary="登录", response_description="登录结果（401 DTO 或 200）")
async def login(
    request: Request,
    session: AsyncSession = Depends(_session_dependency),
    settings: Settings = Depends(get_app_settings),
) -> JSONResponse:
    parsed = await _parse_json_body(request, LOGIN_VALIDATION_MESSAGE)
    if isinstance(parsed, JSONResponse):
        return parsed

    email = parsed.get("email")
    password = parsed.get("password")
    if not isinstance(email, str) or not email or not isinstance(password, str) or not password:
        return _error_envelope(
            400, int(ErrorCode.VALIDATION), LOGIN_VALIDATION_MESSAGE, "email and password are required"
        )
    if len(password) < 6:
        return _error_envelope(
            400, int(ErrorCode.VALIDATION), LOGIN_VALIDATION_MESSAGE, "password must be at least 6 characters"
        )
    # 简化账号规则（13.docx 第 9 条）：账号允许是纯用户名。
    # 只要不是畸形（含空白/超长），就交给认证服务按「邮箱 → 用户名」两路查找；
    # 带 @ 的仍然必须是合法邮箱格式。
    if "@" in email:
        if not _EMAIL_PATTERN.match(email):
            return _error_envelope(
                400, int(ErrorCode.VALIDATION), LOGIN_VALIDATION_MESSAGE, "invalid email format"
            )
    elif not _USERNAME_PATTERN.match(email):
        return _error_envelope(
            400, int(ErrorCode.VALIDATION), LOGIN_VALIDATION_MESSAGE, "invalid account format"
        )

    try:
        payload = await auth_service.login(session, settings, email, password)
    except AuthError as exc:
        if exc.kind in ("invalid_credentials", "account_disabled"):
            return _login_failure(exc.message)
        # Go 在签发失败时也走 DTO 401（Message="Login failed"）
        logger.warning("auth login failed", extra={"error_kind": exc.kind})
        return _login_failure("Login failed")
    return _json(200, payload)


@router.post("/refresh", summary="刷新令牌")
async def refresh_token(
    request: Request,
    session: AsyncSession = Depends(_session_dependency),
    settings: Settings = Depends(get_app_settings),
) -> JSONResponse:
    parsed = await _parse_json_body(request, REFRESH_VALIDATION_MESSAGE)
    if isinstance(parsed, JSONResponse):
        return parsed
    refresh_value = parsed.get("refreshToken")
    if not isinstance(refresh_value, str) or not refresh_value:
        return _error_envelope(
            400, int(ErrorCode.VALIDATION), REFRESH_VALIDATION_MESSAGE, "refreshToken is required"
        )

    try:
        payload = await auth_service.refresh(session, settings, refresh_value)
    except AuthError as exc:
        # 契约层的 refresh handler 对所有失败统一返回 401 + 统一信封 code=1001
        return _error_envelope(401, int(ErrorCode.UNAUTHORIZED), "Token refresh failed", exc.details or exc.message)
    return _json(200, payload)


@router.post("/logout", summary="登出（吊销该用户全部 token）")
async def logout(
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(_session_dependency),
    settings: Settings = Depends(get_app_settings),
) -> JSONResponse:
    try:
        await auth_service.logout(session, settings, principal.token)
    except AuthError as exc:
        logger.warning("auth logout failed", extra={"error_kind": exc.kind})
        return _error_envelope(500, int(ErrorCode.INTERNAL_SERVER), "Logout failed", exc.details or exc.message)
    return _json(200, {"success": True, "message": "Logout successful"})


@router.get("/validate", summary="校验访问令牌")
async def validate_token(
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(_session_dependency),
    settings: Settings = Depends(get_app_settings),
) -> JSONResponse:
    return _json(
        200,
        {
            "success": True,
            "message": "Token is valid",
            "user": auth_service.user_info(principal.user),
        },
    )


@router.get("/me", summary="当前用户信息")
async def current_user(
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(_session_dependency),
    settings: Settings = Depends(get_app_settings),
) -> JSONResponse:
    payload = await auth_service.me_payload(session, principal.user, principal.tenant_id, principal.role)
    return _json(200, payload)


@router.get("/config", summary="认证配置（公开）")
async def auth_config(
    session: AsyncSession = Depends(_session_dependency),
    settings: Settings = Depends(get_app_settings),
) -> JSONResponse:
    return _json(200, await auth_service.config_payload(session, settings))


__all__ = ["router"]