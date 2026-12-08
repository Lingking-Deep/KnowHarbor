"""OIDC 只读端点（阶段 B1）。

## 迁移范围

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | /api/v1/auth/oidc/config | 是否启用 OIDC + 展示名（前端据此显隐入口） |
| GET | /api/v1/auth/oidc/url    | 生成授权 URL（可带 redirect_uri） |
| GET | /api/v1/auth/oidc/start  | 生成授权 URL 并 302 跳转 |

`/auth/oidc/callback` 不在本模块：它要换 token、建号、签发会话，是写链，
按只读约束留给后续阶段（见 remaining-endpoints.md）。

## 契约对齐依据

- 契约定义：GetOIDCConfig / GetOIDCAuthorizationURL / OIDCStart；
- 数据类型契约：`OIDCConfigResponse{success,enabled,provider_display_name?}`；
- 契约定义 的 `noAuthAPI`：这三条都在白名单里 → **免认证**。

## 为什么免认证

这三条在 契约侧被明确列入 `noAuthAPI`：登录页在用户还没有 token 时就要知道
"要不要显示 OIDC 按钮"、要能拿到跳转 URL。给它们加认证会让未登录用户永远
登不上来。它们不返回任何密钥，`client_secret` 只留在服务端。
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse

from app.api.deps import get_app_settings
from app.core.config import Settings
from app.core.logging import get_logger
from app.core.responses import request_id_var
from app.services import oidc_service

logger = get_logger(__name__)

router = APIRouter(prefix="/auth/oidc", tags=["认证"])

OIDC_NONCE_COOKIE = "weknora_oidc_nonce"
OIDC_PKCE_COOKIE = "weknora_oidc_pkce"
COOKIE_MAX_AGE = 600


def _ok(payload: dict[str, Any]) -> dict[str, Any]:
    """auth 组沿用 Go 原契约：纯增量补 request_id（A4 要求）。"""
    if "request_id" not in payload:
        return {**payload, "request_id": request_id_var.get()}
    return payload


def _set_state_cookies(response, settings: Settings, payload: dict[str, Any], request: Request) -> None:
    """把 nonce / pkce_verifier 绑到当前浏览器（防重放）。

    对齐契约 setOIDCNonceCookie / `setOIDCPKCECookie`：HttpOnly + SameSite=Lax，
    HTTPS 时加 Secure。Cookie 是 state 校验的一半凭据，不能交给前端脚本。
    """
    secure = request.url.scheme == "https" or (
        request.headers.get("X-Forwarded-Proto", "").lower() == "https"
    )
    nonce = payload.get("nonce") or ""
    verifier = payload.get("pkce_verifier") or ""
    if nonce:
        response.set_cookie(
            OIDC_NONCE_COOKIE, nonce, max_age=COOKIE_MAX_AGE,
            path="/", httponly=True, samesite="lax", secure=secure,
        )
    if verifier:
        response.set_cookie(
            OIDC_PKCE_COOKIE, verifier, max_age=COOKIE_MAX_AGE,
            path="/", httponly=True, samesite="lax", secure=secure,
        )


def _callback_url(request: Request, settings: Settings) -> str:
    """推导绝对回调地址（对齐契约 oidcCallbackURL）。"""
    base = (settings.frontend_base_url or "").strip()
    if base:
        return f"{base.rstrip('/')}/api/v1/auth/oidc/callback"
    scheme = "https" if (
        request.url.scheme == "https" or request.headers.get("X-Forwarded-Proto", "").lower() == "https"
    ) else "http"
    return f"{scheme}://{request.headers.get('host', request.url.netloc)}/api/v1/auth/oidc/callback"


@router.get("/config", summary="OIDC 登录配置（公开）", response_model=None)
async def oidc_config(settings: Settings = Depends(get_app_settings)) -> dict[str, Any]:
    """对齐契约 GetOIDCConfig：只暴露"是否启用"与展示名，不含任何端点/密钥。"""
    payload: dict[str, Any] = {"success": True, "enabled": bool(settings.oidc_enabled)}
    display = (settings.oidc_provider_display_name or "").strip()
    # Go 用 omitempty：空展示名不出现。
    if display:
        payload["provider_display_name"] = display
    return _ok(payload)


@router.get("/url", summary="OIDC 授权 URL（公开）", response_model=None)
async def oidc_authorization_url(
    request: Request,
    redirect_uri: str = Query(default="", description="回调地址；为空时用本服务推导的回调"),
    settings: Settings = Depends(get_app_settings),
) -> JSONResponse:
    """对齐契约 GetOIDCAuthorizationURL。

    未启用/未配置完整时返回 403（Go：`OIDC authorization unavailable`），
    不返回一个"看起来能用但一定失败"的 URL。
    """
    target = (redirect_uri or "").strip() or _callback_url(request, settings)
    if not oidc_service.oidc_ready(settings) and not (settings.oidc_enabled and settings.oidc_discovery_url):
        logger.warning("oidc authorization url requested but OIDC is not usable")
        return JSONResponse(
            status_code=403,
            content={
                "success": False,
                "error": {
                    "code": 1002,
                    "message": "OIDC authorization unavailable",
                    "details": "OIDC is disabled or not configured",
                },
                "request_id": request_id_var.get(),
            },
        )

    payload = oidc_service.build_authorization_url(settings, redirect_uri=target)
    response = JSONResponse(status_code=200, content=_ok(payload))
    _set_state_cookies(response, settings, payload, request)
    return response


@router.get("/start", summary="发起 OIDC 登录（公开，302）", response_model=None)
async def oidc_start(
    request: Request,
    settings: Settings = Depends(get_app_settings),
) -> RedirectResponse | JSONResponse:
    """对齐契约 OIDCStart：不读 query，回调地址由请求 origin 推导，直接 302。"""
    target = _callback_url(request, settings)
    if not oidc_service.oidc_ready(settings) and not (settings.oidc_enabled and settings.oidc_discovery_url):
        logger.warning("oidc start requested but OIDC is not usable")
        return JSONResponse(
            status_code=403,
            content={
                "success": False,
                "error": {
                    "code": 1002,
                    "message": "OIDC authorization unavailable",
                    "details": "OIDC is disabled or not configured",
                },
                "request_id": request_id_var.get(),
            },
        )

    payload = oidc_service.build_authorization_url(settings, redirect_uri=target)
    response = RedirectResponse(url=payload["authorization_url"], status_code=302)
    _set_state_cookies(response, settings, payload, request)
    return response


__all__ = ["router"]
