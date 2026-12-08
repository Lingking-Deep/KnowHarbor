"""认证安全原语：JWT（HS256）与 bcrypt 密码校验。

兼容性约束（对应 Go 契约定义）：
- JWT 使用 `JWT_SECRET` 的**原始字符串字节**作为 HMAC 密钥（不是 hex 解码）；
- access claims: user_id/email/tenant_id/iat/exp/type="access"；
- refresh claims: user_id/iat/exp/type="refresh"；
- 算法仅接受 HS256；
- bcrypt 校验兼容库内 `$2a$`/`$2b$` 哈希。

安全约束：任何函数都不会记录或返回 token/密码/密钥明文。
"""

from __future__ import annotations

import time
import uuid
from datetime import datetime, timezone
from typing import Any, Literal

import bcrypt
import jwt
from jwt import (
    ExpiredSignatureError,
    InvalidSignatureError,
    InvalidTokenError,
)

from app.core.config import Settings
from app.core.exceptions import service_unavailable

JWT_ALGORITHM = "HS256"
ACCESS_TOKEN_TYPE = "access"
REFRESH_TOKEN_TYPE = "refresh"

TokenKind = Literal["invalid", "expired", "wrong_type", "malformed"]

# 契约侧 auth_tokens.token_type 的取值
ACCESS_TOKEN_DB_TYPE = "access_token"
REFRESH_TOKEN_DB_TYPE = "refresh_token"


class TokenError(Exception):
    """JWT 校验失败（不包含敏感信息的通用归类）。"""

    def __init__(self, kind: TokenKind, detail: str) -> None:
        super().__init__(detail)
        self.kind: TokenKind = kind
        self.detail = detail


def _secret_bytes(settings: Settings) -> bytes:
    secret = settings.jwt_secret_value
    if not secret:
        # auth_enabled 时启动已拦截；这里是防御式报错，不暴露细节。
        raise service_unavailable("认证未配置：缺少 JWT_SECRET")
    return secret.encode("utf-8")


def now_ts() -> int:
    return int(time.time())


def access_expires_at(settings: Settings, issued_at: int | None = None) -> datetime:
    base = issued_at if issued_at is not None else now_ts()
    return datetime.fromtimestamp(base + settings.access_token_ttl_seconds, tz=timezone.utc)


def refresh_expires_at(settings: Settings, issued_at: int | None = None) -> datetime:
    base = issued_at if issued_at is not None else now_ts()
    return datetime.fromtimestamp(base + settings.refresh_token_ttl_seconds, tz=timezone.utc)


def create_access_token(
    settings: Settings,
    *,
    user_id: str,
    email: str,
    tenant_id: int,
) -> tuple[str, int]:
    """返回 (token, exp_ts)。claims 与契约完全一致，不额外添加。"""
    issued = now_ts()
    expires = issued + settings.access_token_ttl_seconds
    claims: dict[str, Any] = {
        "user_id": user_id,
        "email": email,
        "tenant_id": tenant_id,
        "exp": expires,
        "iat": issued,
        "type": ACCESS_TOKEN_TYPE,
        # jti：Go 忽略未知 claim，但可确保同一秒内多次签发也不会得到相同 token 字符串，
        # 避免 auth_tokens 中出现同值行导致「吊销/重放」判定歧义。
        "jti": str(uuid.uuid4()),
    }
    token = jwt.encode(claims, _secret_bytes(settings), algorithm=JWT_ALGORITHM)
    return token, expires


def create_refresh_token(settings: Settings, *, user_id: str) -> tuple[str, int]:
    issued = now_ts()
    expires = issued + settings.refresh_token_ttl_seconds
    claims: dict[str, Any] = {
        "user_id": user_id,
        "exp": expires,
        "iat": issued,
        "type": REFRESH_TOKEN_TYPE,
        "jti": str(uuid.uuid4()),
    }
    token = jwt.encode(claims, _secret_bytes(settings), algorithm=JWT_ALGORITHM)
    return token, expires


def decode_token(
    settings: Settings,
    token: str,
    *,
    expected_type: str | None = None,
    verify_exp: bool = True,
) -> dict[str, Any]:
    """验签并返回 claims。

    - 仅接受 HS256（拒绝 none/RS256 等）；
    - verify_exp=False 仅用于 logout（Go 允许过期 token 登出）；
    - expected_type 用于 access/refresh 类型隔离。
    """
    if not token or not token.strip():
        raise TokenError("malformed", "empty token")
    try:
        claims = jwt.decode(
            token,
            _secret_bytes(settings),
            algorithms=[JWT_ALGORITHM],
            options={
                "verify_exp": verify_exp,
                "verify_iat": False,
                "require": ["user_id"],
            },
        )
    except ExpiredSignatureError as exc:
        raise TokenError("expired", "token expired") from exc
    except InvalidSignatureError as exc:
        raise TokenError("invalid", "invalid signature") from exc
    except InvalidTokenError as exc:
        raise TokenError("invalid", "invalid token") from exc
    except Exception as exc:  # noqa: BLE001 - 统一归类，避免泄露底层细节
        raise TokenError("invalid", "invalid token") from exc

    if not isinstance(claims, dict) or not isinstance(claims.get("user_id"), str):
        raise TokenError("invalid", "invalid user_id claim")

    token_type = claims.get("type")
    if expected_type is not None and token_type != expected_type:
        # refresh 当 access 用 / access 当 refresh 用
        raise TokenError("wrong_type", f"unexpected token type: {token_type!r}")
    if token_type not in (ACCESS_TOKEN_TYPE, REFRESH_TOKEN_TYPE):
        raise TokenError("wrong_type", "unsupported token type")

    return claims


def verify_password(password: str, password_hash: str) -> bool:
    """bcrypt 校验；兼容 Go bcrypt.DefaultCost 生成的 `$2a$` 哈希。"""
    if not password or not password_hash:
        return False
    try:
        return bcrypt.checkpw(password.encode("utf-8"), password_hash.encode("utf-8"))
    except (ValueError, TypeError):
        # 非法哈希格式：按校验失败处理，不抛出、不记录哈希内容
        return False


def hash_password(password: str, rounds: int = 10) -> str:
    """仅用于受控测试数据初始化；运行时不签发密码哈希。"""
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt(rounds=rounds)).decode("utf-8")


def go_time(value: datetime | None) -> str | None:
    """把 datetime 序列化成 Go `time.Time` 的 RFC3339Nano 风格（UTC，去尾零）。

    Go 示例：2026-11-23T09:23:07.838145Z / 2026-11-23T09:23:07Z
    """
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    value = value.astimezone(timezone.utc)
    base = value.strftime("%Y-%m-%dT%H:%M:%S")
    if value.microsecond:
        fraction = f"{value.microsecond:06d}".rstrip("0")
        return f"{base}.{fraction}Z"
    return f"{base}Z"


def new_token_id() -> str:
    """auth_tokens.id 与契约一致：UUID 字符串。"""
    return str(uuid.uuid4())