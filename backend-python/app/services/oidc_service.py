"""OIDC 只读端点服务（阶段 B1）。

## 为什么只做"只读三件套"

契约层的 OIDC 面共有 4 条路由：

| 方法 | 路径 | 本模块 |
|---|---|---|
| GET | /auth/oidc/config   | ✅ 纯读配置 |
| GET | /auth/oidc/url      | ✅ 生成授权 URL（无状态，不写库） |
| GET | /auth/oidc/start    | ✅ 同上 + 302 |
| GET | /auth/oidc/callback | ❌ 需换取 token、建号、签发会话（写链） |

`callback` 会走 `LoginWithOIDC`：用授权码换 token、按 email 建用户/租户、
写 `auth_tokens`，属写链，按只读约束不在 B 阶段接管（见 remaining-endpoints）。
本模块只实现前三条，且**不伪造**任何 callback 语义。

## state 签名：与契约互操作是硬要求

`/auth/oidc/url` 签出的 state 会被 契约层的 `/auth/oidc/callback` 验签。若 Python
用另一套算法，用户在 Python 发起的 OIDC 登录在回调时必然失败。因此这里逐字
照抄 契约定义：

- 载荷 `{"nonce","redirect_uri","iat","pkce"?}` 紧凑 JSON（**键序必须一致**，
  因为签名是对字节做 HMAC，不是对解析后的结构）；
- `base64url(payload) + "." + base64url(HMAC-SHA256(payload, JWT_SECRET))`；
- `iat` 为秒级 Unix 时间，契约侧容忍 ±10 分钟。

Python 的 `json.dumps` 在 `sort_keys=False` 时按插入序输出，与契约struct 的
字段声明序一致；`separators` 需去掉空格，否则字节不同、签名不匹配。
`omitempty` 语义（`redirect_uri`/`pkce` 为空时不出现在 JSON 里）也要复刻。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from typing import Any
from urllib.parse import urlencode, urlparse

from app.core.config import Settings

OIDC_STATE_MAX_AGE_SECONDS = 10 * 60


def _b64url(raw: bytes) -> str:
    """base64url 无填充（对应 契约层的 base64.RawURLEncoding）。"""
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def state_signing_key(settings: Settings) -> bytes:
    """OIDC state 的 HMAC 密钥。

    Go 用 `JWT_SECRET` 环境变量；本服务已把它读进 `settings.jwt_secret`
    （同一变量名）。两者同一来源才能互验 —— 不可另生成随机密钥。
    """
    secret = settings.jwt_secret
    if secret is None:
        raise RuntimeError("JWT_SECRET is required for OIDC state signing")
    return secret.get_secret_value().encode("utf-8")


def sign_oidc_state(settings: Settings, *, nonce: str, redirect_uri: str, pkce: bool) -> str:
    """与契约`utils.SignOIDCState` 字节级一致。"""
    payload: dict[str, Any] = {"nonce": nonce}
    # 契约层的 `json:"redirect_uri,omitempty"`：空串不出现；本函数要求非空，故恒出现。
    payload["redirect_uri"] = redirect_uri
    payload["iat"] = int(time.time())
    # `json:"pkce,omitempty"`：false 不出现。
    if pkce:
        payload["pkce"] = True

    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    mac = hmac.new(state_signing_key(settings), raw, hashlib.sha256).digest()
    return f"{_b64url(raw)}.{_b64url(mac)}"


def authorization_endpoint(settings: Settings) -> str:
    """授权端点。

    优先显式 `OIDC_AUTH_AUTHORIZATION_ENDPOINT`；未配置时，Go 走 discovery
    （拉 `/.well-known/openid-configuration`）。Python 在只读阶段不做网络发现，
    此时如实返回空串并由调用方报 403（"OIDC authorization unavailable"），
    与契约在"OIDC 未正确配置"时的失败语义一致 —— 不猜端点。
    """
    return (settings.oidc_authorization_endpoint or "").strip()


def oidc_ready(settings: Settings) -> bool:
    """是否具备签发授权 URL 的条件（启用 + 有 client_id + 有授权端点）。"""
    return bool(settings.oidc_enabled and (settings.oidc_client_id or "").strip() and authorization_endpoint(settings))


def build_authorization_url(settings: Settings, *, redirect_uri: str) -> dict[str, Any]:
    """对齐契约 GetOIDCAuthorizationURL 的返回结构 `types.OIDCAuthURLResponse`。

    返回 `{"authorization_url", "state", "nonce", "pkce_verifier"?}`。
    `nonce` / `pkce_verifier` 由 handler 写入 HttpOnly Cookie，不进响应体吗？
    —— Go 是返回给 handler 后由 handler 设 Cookie 并 `c.JSON(resp)`，
    即 resp 本身包含这些字段。这里同样返回，由端点决定如何下发。
    """
    nonce = secrets.token_urlsafe(24)
    pkce_verifier = secrets.token_urlsafe(32) if settings.oidc_pkce_enabled else ""
    state = sign_oidc_state(
        settings, nonce=nonce, redirect_uri=redirect_uri, pkce=settings.oidc_pkce_enabled
    )

    query: dict[str, str] = {
        "response_type": "code",
        "client_id": (settings.oidc_client_id or "").strip(),
        "redirect_uri": redirect_uri,
        "scope": (settings.oidc_scopes or "openid profile email").strip(),
        "state": state,
    }
    if settings.oidc_pkce_enabled:
        challenge = _b64url(hashlib.sha256(pkce_verifier.encode("ascii")).digest())
        query["code_challenge"] = challenge
        query["code_challenge_method"] = "S256"

    endpoint = authorization_endpoint(settings)
    sep = "&" if urlparse(endpoint).query else "?"
    payload: dict[str, Any] = {
        "authorization_url": f"{endpoint}{sep}{urlencode(query)}",
        "state": state,
        "nonce": nonce,
    }
    if pkce_verifier:
        payload["pkce_verifier"] = pkce_verifier
    return payload
