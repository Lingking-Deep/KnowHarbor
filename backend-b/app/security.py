"""令牌校验（**只验签，不签发**）。

B 侧复用后端 A 签发的 Bearer JWT（HS256），claims 与 D1 一致：
`user_id / tenant_id / role / name / type=access / iat / exp / jti`。

校验顺序：
1. `Authorization: Bearer <token>` 形态；
2. HS256 验签 + `exp/iat/user_id` 必填 + `type == "access"`；
3. 由调用方继续查本包 `users` 表（见 `app/middleware.py`）——**令牌只是载体，不构成授权依据**。

注意：`X-User-Id` / `X-Role` 等旧 stub 头在这里没有任何入口，天然不构成身份。
"""

from __future__ import annotations

from typing import Any

import jwt

from app.errors import unauthorized
from app.settings import Settings

ACCESS_TOKEN_TYPE = "access"
BEARER_PREFIX = "Bearer "


def bearer_token(authorization: str | None) -> str | None:
    if not authorization or not authorization.startswith(BEARER_PREFIX):
        return None
    token = authorization[len(BEARER_PREFIX):].strip()
    return token or None


def decode_access_claims(settings: Settings, token: str) -> dict[str, Any]:
    """在可接受密钥集合上依次验签；全部失败统一 401（不泄露细节）。"""
    last_error: Exception | None = None
    for secret in settings.accepted_secrets:
        try:
            claims = jwt.decode(
                token,
                secret,
                algorithms=[settings.jwt_algorithm],
                options={"require": ["exp", "iat", "user_id"]},
            )
        except jwt.ExpiredSignatureError as exc:
            raise unauthorized("Unauthorized: token expired") from exc
        except jwt.InvalidTokenError as exc:
            last_error = exc
            continue
        if claims.get("type") != ACCESS_TOKEN_TYPE:
            raise unauthorized("Unauthorized: invalid token type")
        return claims
    raise unauthorized("Unauthorized: invalid token") from last_error


__all__ = ["ACCESS_TOKEN_TYPE", "BEARER_PREFIX", "bearer_token", "decode_access_claims"]
