"""认证主体与依赖注入（身份只来自 `request.state.principal`）。

三条红线与后端 A 一致：

1. 身份只来自中间件验签 + 验库写入的 `principal`，
   **绝不**读 query / body / header 里的 user_id / role / tenant_id 作为授权依据；
2. 所有业务查询按 `principal.tenant_id` 过滤，跨租户一律 404（防枚举）；
3. 写操作要求 editor 及以上（viewer 有读无写 → 403）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from fastapi import Request

from app.db import Database
from app.errors import forbidden, unauthorized

ROLE_LEVEL: dict[str, int] = {"owner": 4, "admin": 3, "editor": 2, "viewer": 1}
WRITE_ROLE = "editor"


def role_satisfies(role: str | None, required: str) -> bool:
    return ROLE_LEVEL.get(role or "", 0) >= ROLE_LEVEL.get(required, 99)


@dataclass(frozen=True)
class Principal:
    """认证主体（中间件写入 request.state.principal）。"""

    user_id: int
    tenant_id: int
    role: str
    name: str
    email: str

    @property
    def can_write(self) -> bool:
        return role_satisfies(self.role, WRITE_ROLE)


def get_db(request: Request) -> Database:
    return request.app.state.db


def get_settings_dep(request: Request):  # noqa: ANN201 - 返回 app.state.settings
    return request.app.state.settings


def get_principal(request: Request) -> Principal:
    principal = getattr(request.state, "principal", None)
    if principal is None:
        raise unauthorized("Unauthorized: missing authentication")
    return principal


def get_access_token(request: Request) -> str:
    """调用方原始 Bearer 令牌（归档到 A 时透传，不新签）。"""
    token = getattr(request.state, "raw_access_token", None)
    if not token:
        raise unauthorized("Unauthorized: missing authentication")
    return token


def require_write(principal: Principal) -> None:
    if not principal.can_write:
        raise forbidden("Forbidden: insufficient role (editor required)")


def get_archive_service(request: Request) -> Any:
    return request.app.state.archive


__all__ = [
    "Principal",
    "ROLE_LEVEL",
    "WRITE_ROLE",
    "get_access_token",
    "get_archive_service",
    "get_db",
    "get_principal",
    "get_settings_dep",
    "require_write",
    "role_satisfies",
]
