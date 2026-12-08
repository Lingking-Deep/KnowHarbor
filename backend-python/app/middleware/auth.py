"""Python 侧认证中间件（仅用于 `auth_enabled` 时挂载的认证端点）。

复刻契约 契约定义 的行为：
- Bearer 解析：严格 `Authorization: Bearer <token>`（前缀大小写敏感）；
- 失败响应是**裸 `{"error": "..."}`**（不是统一信封）；
- 租户解析优先级：X-Tenant-ID 头 > JWT tenant_id > users.tenant_id > 首个 active 成员关系；
- 畸形 X-Tenant-ID → 400 裸 error；无权限 → 403；目标不存在 → 400；
- 无可用空间时，tenant-optional 路由放行（tenantless），其余 409 TENANT_REQUIRED。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.services import auth_service
from app.services.auth_service import ACTIVE_MEMBER_STATUS, AuthError

BEARER_PREFIX = "Bearer "
TENANT_REQUIRED_BODY = {"error": "Workspace required", "code": "TENANT_REQUIRED"}


class PlainHTTPError(Exception):
    """需要以 Go 中间件同款裸 JSON 返回的错误。"""

    def __init__(self, status_code: int, body: dict[str, Any]) -> None:
        super().__init__(str(body))
        self.status_code = status_code
        self.body = body


@dataclass
class AuthPrincipal:
    user: dict[str, Any]
    token: str
    tenant_id: int
    tenant: dict[str, Any] | None
    role: str | None


def _bearer_token(request: Request) -> str | None:
    header = request.headers.get("Authorization") or ""
    if not header.startswith(BEARER_PREFIX):
        return None
    return header[len(BEARER_PREFIX) :]


async def resolve_principal(
    request: Request,
    session: AsyncSession,
    settings: Settings,
    *,
    token: str,
    claims: dict[str, Any],
) -> AuthPrincipal:
    """在已验签 claims 基础上完成验库/用户状态/租户/角色解析。"""
    try:
        user, tenant_claim = await auth_service.validate_access_with_claims(session, settings, token, claims)
    except AuthError:
        raise PlainHTTPError(401, {"error": "Unauthorized: invalid or expired token"}) from None

    tenant_id, tenant, role = await _resolve_tenant_and_role(
        request, session, settings, user, tenant_claim
    )
    return AuthPrincipal(user=user, token=token, tenant_id=tenant_id, tenant=tenant, role=role)


async def require_auth(
    request: Request,
    session: AsyncSession,
    settings: Settings,
) -> AuthPrincipal:
    """兼容入口：先解析 Bearer 再走 resolve_principal（端点已改为读中间件 state）。"""
    token = _bearer_token(request)
    if token is None:
        raise PlainHTTPError(401, {"error": "Unauthorized: missing authentication"})
    try:
        claims = auth_service.decode_access_claims(settings, token)
    except AuthError:
        raise PlainHTTPError(401, {"error": "Unauthorized: invalid or expired token"}) from None
    return await resolve_principal(request, session, settings, token=token, claims=claims)


def get_principal(request: Request) -> AuthPrincipal:
    """端点依赖：读取 AuthGateMiddleware 写入的调用者上下文。"""
    principal = getattr(request.state, "auth_principal", None)
    if principal is None:  # pragma: no cover - 正常由中间件保证
        raise PlainHTTPError(401, {"error": "Unauthorized: missing authentication"}) from None
    return principal


async def _resolve_tenant_and_role(
    request: Request,
    session: AsyncSession,
    settings: Settings,
    user: dict[str, Any],
    tenant_claim: int,
) -> tuple[int, dict[str, Any] | None, str | None]:
    tenant_header = request.headers.get("X-Tenant-ID")

    if tenant_header:
        try:
            parsed = int(tenant_header)
        except ValueError:
            parsed = 0
        if parsed <= 0:
            raise PlainHTTPError(400, {"error": "Invalid X-Tenant-ID header"}) from None

        membership = await auth_service.user_repo.get_membership(session, user["id"], parsed)
        if not auth_service.is_tenant_accessible(user, parsed, membership):
            raise PlainHTTPError(
                403,
                {"error": "Forbidden: insufficient permissions to access target workspace"},
            ) from None
        target_tenant = await auth_service.user_repo.get_tenant_by_id(session, parsed)
        if target_tenant is None:
            raise PlainHTTPError(400, {"error": "Invalid target workspace ID"}) from None
        cross_switch = parsed != int(user.get("tenant_id") or 0)
        role = await auth_service.resolve_role(
            session,
            user,
            parsed,
            cross_tenant_switch=cross_switch,
            rbac_enforced=settings.auth_rbac_enforced,
        )
        if role is None:
            raise PlainHTTPError(
                403,
                {"error": "Forbidden: not a member of the target workspace"},
            ) from None
        return parsed, target_tenant, role

    target = tenant_claim or int(user.get("tenant_id") or 0)
    if target == 0:
        # 让 tenantless 会话在存在 active 成员关系时可用（Go resolveFirstMembershipTarget）
        memberships = await auth_service.user_repo.list_active_memberships(session, user["id"])
        for membership in memberships:
            tenant_id = int(membership.get("tenant_id") or 0)
            if tenant_id <= 0:
                continue
            tenant_row = await auth_service.user_repo.get_tenant_by_id(session, tenant_id)
            if tenant_row is not None:
                role = await auth_service.resolve_role(
                    session,
                    user,
                    tenant_id,
                    cross_tenant_switch=False,
                    rbac_enforced=settings.auth_rbac_enforced,
                )
                return tenant_id, tenant_row, role if role is not None else membership.get("role")
        # 认证端点均为 tenant-optional：允许 tenantless（tenant_required=true）
        return 0, None, None

    tenant_row = await auth_service.user_repo.get_tenant_by_id(session, target)
    if tenant_row is None:
        raise PlainHTTPError(401, {"error": "Unauthorized: invalid workspace"}) from None
    role = await auth_service.resolve_role(
        session,
        user,
        target,
        cross_tenant_switch=target != int(user.get("tenant_id") or 0),
        rbac_enforced=settings.auth_rbac_enforced,
    )
    if role is None:
        raise PlainHTTPError(
            403,
            {"error": "Forbidden: not a member of the target workspace"},
        ) from None
    return target, tenant_row, role