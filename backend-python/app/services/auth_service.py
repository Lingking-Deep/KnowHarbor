"""认证业务服务：登录 / 刷新 / 登出 / 校验 / 当前用户 / 配置。

严格对齐契约 契约定义 的语义（见 docs/AUTH_MIGRATION.md）：
- JWT claims/TTL/type 与契约完全一致；
- 校验 = 验签 + auth_tokens 未吊销 + 类型 + 用户 active；
- refresh 一次性轮换（原子 UPDATE 抢占，旧 token 吊销 + 新 token 对同事务写入）；
- logout 吊销该用户全部 token；
- 登录租户解析复刻契约 的「last_active_tenant / home / 首个成员关系」逻辑（含修复写入）；
- 响应字段出现/缺失与契约一致。

本模块不记录 token/密码/密钥。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.logging import get_logger
from app.core.security import (
    ACCESS_TOKEN_DB_TYPE,
    ACCESS_TOKEN_TYPE,
    REFRESH_TOKEN_DB_TYPE,
    REFRESH_TOKEN_TYPE,
    TokenError,
    access_expires_at,
    create_access_token,
    create_refresh_token,
    decode_token,
    go_time,
    refresh_expires_at,
    verify_password,
)
from app.repositories import token_repo, user_repo
from app.services import settings_store

logger = get_logger(__name__)

DEFAULT_BROWSER_SEARCH_INSTRUCTIONS = (
    "Default search engine: Bing.\nSearch URL: https://www.bing.com/search?q={query}"
)

# 契约侧 system_settings / env 的键名
SETTING_REGISTRATION_MODE = "auth.registration_mode"
SETTING_COMPLEX_PASSWORD = "auth.complex_password_enabled"
ENV_COMPLEX_PASSWORD = "WEKNORA_AUTH_COMPLEX_PASSWORD_ENABLED"
SETTING_SELF_SERVICE_CREATION = "tenant.self_service_creation_enabled"
ENV_SELF_SERVICE_CREATION = "WEKNORA_TENANT_SELF_SERVICE_CREATION_ENABLED"
SETTING_AUTO_ACCEPT_INVITATION = "tenant.auto_accept_invitation"
ENV_AUTO_ACCEPT_INVITATION = "WEKNORA_TENANT_AUTO_ACCEPT_INVITATION"

ROLE_OWNER, ROLE_ADMIN, ROLE_CONTRIBUTOR, ROLE_VIEWER = "owner", "admin", "contributor", "viewer"
ROLE_LEVEL = {ROLE_OWNER: 40, ROLE_ADMIN: 30, ROLE_CONTRIBUTOR: 20, ROLE_VIEWER: 10}
ACTIVE_MEMBER_STATUS = "active"

AuthErrorKind = Literal[
    "invalid_credentials",
    "account_disabled",
    "refresh_failed",
    "token_invalid",
    "token_expired",
    "token_wrong_type",
    "user_inactive",
    "user_not_found",
    "db_error",
]


class AuthError(Exception):
    """认证失败：仅携带可安全返回给客户端的通用信息。"""

    def __init__(self, kind: AuthErrorKind, message: str, *, details: str | None = None) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.details = details


# ---------------------------------------------------------------------------
# 配置解析（DB system_settings > env > app config > 默认）
# ---------------------------------------------------------------------------

def _setting_bool(value: Any) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, dict) and "value" in value:
        return _setting_bool(value["value"])
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("true", "1", "yes", "on"):
            return True
        if lowered in ("false", "0", "no", "off"):
            return False
    return None


def _setting_str(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, dict) and "value" in value:
        return _setting_str(value["value"])
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _env_bool(name: str) -> bool | None:
    import os

    raw = os.getenv(name)
    if raw is None:
        return None
    return _setting_bool(raw)


async def get_registration_mode(session: AsyncSession, settings: Settings) -> str:
    db_value = _setting_str(await user_repo.get_system_setting(session, SETTING_REGISTRATION_MODE))
    return db_value or settings.auth_registration_mode or "self_serve"


async def get_complex_password_enabled(session: AsyncSession, settings: Settings) -> bool:
    db_value = _setting_bool(await user_repo.get_system_setting(session, SETTING_COMPLEX_PASSWORD))
    if db_value is not None:
        return db_value
    env_value = _env_bool(ENV_COMPLEX_PASSWORD)
    if env_value is not None:
        return env_value
    return settings.auth_complex_password_enabled


async def _self_service_creation_enabled(session: AsyncSession) -> bool:
    db_value = _setting_bool(await user_repo.get_system_setting(session, SETTING_SELF_SERVICE_CREATION))
    if db_value is not None:
        return db_value
    env_value = _env_bool(ENV_SELF_SERVICE_CREATION)
    if env_value is not None:
        return env_value
    return True  # Go 默认 true


async def _auto_accept_invitation(session: AsyncSession) -> bool:
    db_value = _setting_bool(await user_repo.get_system_setting(session, SETTING_AUTO_ACCEPT_INVITATION))
    if db_value is not None:
        return db_value
    return bool(_env_bool(ENV_AUTO_ACCEPT_INVITATION))


# ---------------------------------------------------------------------------
# 响应投影（与契约dto 字段一致）
# ---------------------------------------------------------------------------

def user_info(user: dict[str, Any]) -> dict[str, Any]:
    preferences = user.get("preferences") or {}
    return {
        "id": user["id"],
        # 2026-12-07 冒烟修复：前端 httpA.getStoredUser() 以 'user_id' 判断登录态，
        # 后端原先只给 'id'，导致登录成功但刷新页面判为"未登录"。纯增量别名。
        "user_id": user["id"],
        "username": user["username"],
        # 2026-12-07 冒烟修复：前端 auth store 的 displayName 读 `user.name`，
        # 后端只给 `username`，导致登录后顶部仍显示"未登录"。纯增量别名。
        "name": user["username"],
        "email": user["email"],
        "avatar": user.get("avatar") or "",
        "tenant_id": int(user.get("tenant_id") or 0),
        "is_active": bool(user.get("is_active")),
        "can_access_all_tenants": bool(user.get("can_access_all_tenants")),
        "is_system_admin": bool(user.get("is_system_admin")),
        "preferences": preferences,
        "created_at": go_time(user.get("created_at")),
        "updated_at": go_time(user.get("updated_at")),
    }


def tenant_response(tenant: dict[str, Any] | None, role: str | None) -> dict[str, Any] | None:
    if tenant is None:
        return None
    include_secrets = bool(role) and ROLE_LEVEL.get(role, 0) >= ROLE_LEVEL[ROLE_ADMIN]
    retriever_engines = tenant.get("retriever_engines")
    if not isinstance(retriever_engines, dict) or not retriever_engines:
        retriever_engines = {"engines": []}
    payload: dict[str, Any] = {
        "id": int(tenant["id"]),
        "name": tenant.get("name") or "",
        "description": tenant.get("description") or "",
        "status": tenant.get("status") or "",
        "retriever_engines": retriever_engines,
        "business": tenant.get("business") or "",
        "storage_quota": int(tenant.get("storage_quota") or 0),
        "storage_used": int(tenant.get("storage_used") or 0),
        "created_at": go_time(tenant.get("created_at")),
        "updated_at": go_time(tenant.get("updated_at")),
        "deleted_at": go_time(tenant.get("deleted_at")),
    }
    # 可空配置：Go 用 omitempty，NULL 时不出现
    for key in (
        "context_config",
        "web_search_config",
        "parser_engine_config",
        "storage_engine_config",
        "chat_history_config",
        "retrieval_config",
        "memory_config",
        "assistant_config",
    ):
        value = tenant.get(key)
        if value is not None:
            payload[key] = value
    if include_secrets:
        credentials = tenant.get("credentials")
        if credentials is not None:
            payload["credentials"] = credentials
    return payload


# ---------------------------------------------------------------------------
# 租户解析 / 角色解析（对齐契约 user.go + middleware/auth.go）
# ---------------------------------------------------------------------------

def _prefs(user: dict[str, Any]) -> dict[str, Any]:
    prefs = user.get("preferences")
    return dict(prefs) if isinstance(prefs, dict) else {}


# ---------------------------------------------------------------------------
# R0.2：租户解析的 best-effort 语义（不写 users / tenant_members）
#
# 设计决议（用户已批准写权限范围）：
# - 不授予 users.tenant_id / users.preferences UPDATE；
# - 不授予 tenant_members INSERT 及序列。
# 因此登录/刷新/当前用户链路中的"悬空 home 清理、失效偏好清理、首个成员归属修复、
# 孤儿空间 owner 自愈"一律只在内存中修正，不尝试写库、不伪造持久化状态。
# 任何真实数据库错误（读取或 auth_tokens 写入）都不会被 catch-all 吞掉。
# ---------------------------------------------------------------------------

def _clear_last_active_preference(user: dict[str, Any]) -> None:
    """失效 last_active 偏好：仅内存清理，不写 users.preferences（无该权限）。"""
    prefs = _prefs(user)
    if "last_active_tenant_id" in prefs:
        prefs.pop("last_active_tenant_id", None)
        user["preferences"] = prefs


def _clear_stale_home(user: dict[str, Any]) -> None:
    """悬空 home：仅内存置 0，不写 users.tenant_id（无该权限；写 0 还会违反 FK）。"""
    stale = int(user.get("tenant_id") or 0)
    user["tenant_id"] = 0
    prefs = _prefs(user)
    if prefs.get("last_active_tenant_id") == stale:
        prefs.pop("last_active_tenant_id", None)
        user["preferences"] = prefs


async def _resolve_first_membership_tenant(session: AsyncSession, user: dict[str, Any]) -> int:
    """tenantless 用户解析首个 active 成员关系；只读 + 内存归属，不持久化。"""
    memberships = await user_repo.list_active_memberships(session, user["id"])
    for membership in memberships:
        tenant_id = int(membership["tenant_id"])
        if tenant_id <= 0:
            continue
        tenant = await user_repo.get_tenant_by_id(session, tenant_id)
        if tenant is None:
            continue
        user["tenant_id"] = tenant_id
        return tenant_id
    return 0


async def _home_or_first_membership_tenant(session: AsyncSession, user: dict[str, Any]) -> int:
    home = int(user.get("tenant_id") or 0)
    if home == 0:
        return await _resolve_first_membership_tenant(session, user)
    if user.get("can_access_all_tenants"):
        return home
    membership = await user_repo.get_membership(session, user["id"], home)
    if membership is not None and membership.get("status") == ACTIVE_MEMBER_STATUS:
        return home
    logger.warning("auth: home tenant membership missing; resolving first membership in-memory (no persistence)")
    _clear_stale_home(user)
    return await _resolve_first_membership_tenant(session, user)


async def resolve_login_tenant_id(session: AsyncSession, user: dict[str, Any]) -> int:
    prefs = _prefs(user)
    preferred = prefs.get("last_active_tenant_id")
    home = int(user.get("tenant_id") or 0)
    if preferred in (None, 0) or preferred == home:
        return await _home_or_first_membership_tenant(session, user)
    preferred_id = int(preferred)
    if await user_repo.get_tenant_by_id(session, preferred_id) is None:
        _clear_last_active_preference(user)
        return await _home_or_first_membership_tenant(session, user)
    if not user.get("can_access_all_tenants"):
        membership = await user_repo.get_membership(session, user["id"], preferred_id)
        if membership is None or membership.get("status") != ACTIVE_MEMBER_STATUS:
            _clear_last_active_preference(user)
            return await _home_or_first_membership_tenant(session, user)
    return preferred_id


def is_tenant_accessible(
    user: dict[str, Any],
    target_tenant_id: int,
    membership: dict[str, Any] | None,
) -> bool:
    if int(user.get("tenant_id") or 0) == target_tenant_id:
        return True
    if user.get("can_access_all_tenants"):
        return True
    return membership is not None and membership.get("status") == ACTIVE_MEMBER_STATUS


async def resolve_role(
    session: AsyncSession,
    user: dict[str, Any],
    target_tenant_id: int,
    *,
    cross_tenant_switch: bool,
    rbac_enforced: bool,
) -> str | None:
    membership = await user_repo.get_membership(session, user["id"], target_tenant_id)
    if membership is not None and membership.get("status") == ACTIVE_MEMBER_STATUS:
        return str(membership.get("role") or "")
    if cross_tenant_switch and user.get("can_access_all_tenants"):
        return ROLE_ADMIN
    is_home = (not cross_tenant_switch) and target_tenant_id == int(user.get("tenant_id") or 0)
    if is_home:
        # 孤儿空间"兼容性兜底"：仅当用户 home tenant 且该空间没有任何 active 成员时，
        # 返回内存 owner。R0.2 明确：
        #   - 不写 tenant_members（无 INSERT 权限，也不伪造持久化 membership）；
        #   - 不返回/注入 synthetic membership 行；memberships 仍严格来自数据库；
        #   - 仅用于请求期角色兼容，下一次由 Go（仍持 postgres 权限）在真实请求中持久化。
        from sqlalchemy import text

        result = await session.execute(
            text(
                "SELECT EXISTS(SELECT 1 FROM tenant_members WHERE tenant_id = :tid "
                "AND status = 'active' AND deleted_at IS NULL)"
            ),
            {"tid": target_tenant_id},
        )
        has_any = bool(result.scalar_one())
        if not has_any:
            logger.warning(
                "auth: orphan home tenant detected; returning in-memory owner (no persistence, R0.2)"
            )
            return ROLE_OWNER
    if rbac_enforced:
        return None
    return ROLE_ADMIN


def build_memberships(
    user: dict[str, Any],
    memberships: list[dict[str, Any]],
    active_tenant: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    if not memberships:
        return []
    active_id = int(active_tenant["id"]) if active_tenant else 0
    active_name = (active_tenant or {}).get("name") or ""
    out: list[dict[str, Any]] = []
    for membership in memberships:
        tenant_id = int(membership["tenant_id"])
        name = active_name if tenant_id == active_id else (membership.get("tenant_name") or "")
        if not name.strip():
            continue
        out.append(
            {
                "tenant_id": tenant_id,
                "tenant_name": name,
                "role": str(membership.get("role") or ""),
            }
        )
    return out


def _role_for_tenant(memberships: list[dict[str, Any]], tenant_id: int) -> str | None:
    for membership in memberships:
        if int(membership["tenant_id"]) == tenant_id and membership.get("role"):
            return str(membership["role"])
    return None


# ---------------------------------------------------------------------------
# 登录
# ---------------------------------------------------------------------------

async def login(session: AsyncSession, settings: Settings, email: str, password: str) -> dict[str, Any]:
    # 简化账号规则（13.docx 第 9 条）：账号既可以是邮箱，也可以是纯用户名。
    # 先按邮箱查（含 @），否则按 username 查。
    user = await user_repo.get_user_by_email(session, email)
    if user is None:
        user = await user_repo.get_user_by_username(session, email)
    if user is None:
        raise AuthError("invalid_credentials", "Invalid email or password")
    if not verify_password(password, user.get("password_hash") or ""):
        raise AuthError("invalid_credentials", "Invalid email or password")
    if not user.get("is_active"):
        raise AuthError("account_disabled", "Account is disabled")

    tenant_id = await resolve_login_tenant_id(session, user)
    access_token, access_exp = create_access_token(
        settings,
        user_id=user["id"],
        email=user["email"],
        tenant_id=tenant_id,
    )
    refresh_token, refresh_exp = create_refresh_token(settings, user_id=user["id"])

    try:
        await token_repo.create_token_pair(
            session,
            user_id=user["id"],
            access_token=access_token,
            refresh_token=refresh_token,
            access_expires_at=access_expires_at(settings),
            refresh_expires_at=refresh_expires_at(settings),
        )
        await session.commit()
    except Exception:
        await session.rollback()
        raise AuthError("db_error", "Login failed")

    active_tenant = await user_repo.get_tenant_by_id(session, tenant_id) if tenant_id > 0 else None
    memberships_raw = await user_repo.list_active_memberships(session, user["id"])
    memberships = build_memberships(user, memberships_raw, active_tenant)
    active_role = _role_for_tenant(memberships, tenant_id) if tenant_id > 0 else None

    return {
        "success": True,
        "message": "Login successful",
        "user": user_info(user),
        "active_tenant": tenant_response(active_tenant, active_role),
        "memberships": memberships,
        "token": access_token,
        # 2026-12-07 冒烟修复：前端 frontend-vue/src/api/auth.ts 的 loginAndStore
        # 读的是 `data.access_token`（合并契约字段名），后端此前只给 `token`，
        # 于是登录 200 但前端存不到令牌、不跳转。这里补纯增量别名，不改既有字段。
        "access_token": access_token,
        "refresh_token": refresh_token,
        # 2026-12-09 补齐：前端 LoginData 契约里有 token_type / expires_in，
        # 后端此前没给，前端拿不到过期时间、无法做"临期主动续期"。
        # 纯增量字段，不影响任何既有消费方。
        "token_type": "Bearer",
        "expires_in": int(settings.access_token_ttl_seconds),
        "refresh_expires_in": int(settings.refresh_token_ttl_seconds),
    }


# ---------------------------------------------------------------------------
# 刷新（一次性轮换，原子抢占）
# ---------------------------------------------------------------------------

async def refresh(session: AsyncSession, settings: Settings, refresh_token_string: str) -> dict[str, Any]:
    try:
        claims = decode_token(settings, refresh_token_string, expected_type=REFRESH_TOKEN_TYPE)
    except TokenError as exc:
        raise AuthError("refresh_failed", "invalid refresh token", details=exc.detail) from exc

    token_row = await token_repo.get_token(session, refresh_token_string)
    if token_row is None:
        raise AuthError("refresh_failed", "refresh token is revoked")
    if token_row["is_revoked"]:
        raise AuthError("refresh_failed", "refresh token is revoked")
    if token_row["token_type"] != REFRESH_TOKEN_DB_TYPE:
        raise AuthError("refresh_failed", "not a refresh token")

    user = await user_repo.get_user_by_id(session, claims["user_id"])
    if user is None:
        raise AuthError("refresh_failed", "user not found")

    # 租户解析可能写库，放在轮换事务之外
    tenant_id = await resolve_login_tenant_id(session, user)

    access_token, _ = create_access_token(
        settings,
        user_id=user["id"],
        email=user["email"],
        tenant_id=tenant_id,
    )
    new_refresh_token, _ = create_refresh_token(settings, user_id=user["id"])

    try:
        revoked_user_id = await token_repo.revoke_refresh_atomic(session, refresh_token_string)
        if revoked_user_id is None:
            # 并发刷新：另一个请求已经完成轮换
            await session.rollback()
            raise AuthError("refresh_failed", "refresh token is revoked")
        await token_repo.create_token_pair(
            session,
            user_id=user["id"],
            access_token=access_token,
            refresh_token=new_refresh_token,
            access_expires_at=access_expires_at(settings),
            refresh_expires_at=refresh_expires_at(settings),
        )
        await session.commit()
    except AuthError:
        raise
    except Exception:
        await session.rollback()
        raise AuthError("db_error", "failed to rotate refresh token")

    return {
        "success": True,
        "message": "Token refreshed successfully",
        "access_token": access_token,
        "refresh_token": new_refresh_token,
        # 2026-12-09 补齐：与 login 同构，给前端续期后刷新本地过期时间。
        "token_type": "Bearer",
        "expires_in": int(settings.access_token_ttl_seconds),
        "refresh_expires_in": int(settings.refresh_token_ttl_seconds),
    }


# ---------------------------------------------------------------------------
# 登出 / 校验 / 当前用户
# ---------------------------------------------------------------------------

async def logout(session: AsyncSession, settings: Settings, token_string: str) -> int:
    try:
        claims = decode_token(settings, token_string, verify_exp=False)
    except TokenError as exc:
        raise AuthError("token_invalid", "invalid token", details=exc.detail) from exc
    user_id = claims["user_id"]
    try:
        revoked = await token_repo.revoke_all_for_user(session, user_id)
        await session.commit()
    except Exception:
        await session.rollback()
        raise AuthError("db_error", "Logout failed")
    return revoked


async def validate_access_token(
    session: AsyncSession,
    settings: Settings,
    token_string: str,
) -> tuple[dict[str, Any], int]:
    """验签 + 验库 + 类型 + 用户状态；返回 (user, tenant_id_claim)。"""
    claims = decode_access_claims(settings, token_string)
    return await validate_access_with_claims(session, settings, token_string, claims)


def decode_access_claims(settings: Settings, token_string: str) -> dict[str, Any]:
    """只做验签/类型校验（不查库），供认证中间件先快速拒绝非法 token。"""
    try:
        return decode_token(settings, token_string, expected_type=ACCESS_TOKEN_TYPE)
    except TokenError as exc:
        raise AuthError("token_invalid", "invalid token", details=exc.detail) from exc


async def validate_access_with_claims(
    session: AsyncSession,
    settings: Settings,
    token_string: str,
    claims: dict[str, Any],
) -> tuple[dict[str, Any], int]:
    """在已验签 claims 基础上完成验库/类型/用户状态检查。"""
    token_row = await token_repo.get_token(session, token_string)
    if token_row is None or token_row["is_revoked"]:
        raise AuthError("token_invalid", "token is revoked")
    if token_row["token_type"] == REFRESH_TOKEN_DB_TYPE:
        raise AuthError("token_invalid", "refresh token cannot be used as access token")

    user = await user_repo.get_user_by_id(session, claims["user_id"])
    if user is None:
        raise AuthError("token_invalid", "user not found")
    if not user.get("is_active"):
        raise AuthError("user_inactive", "account is disabled")

    tenant_claim = int(claims.get("tenant_id") or 0) or int(user.get("tenant_id") or 0)
    return user, tenant_claim


async def me_payload(
    session: AsyncSession,
    user: dict[str, Any],
    tenant_id: int,
    role: str | None,
) -> dict[str, Any]:
    tenant = await user_repo.get_tenant_by_id(session, tenant_id) if tenant_id > 0 else None
    memberships_raw = await user_repo.list_active_memberships(session, user["id"])
    memberships = build_memberships(user, memberships_raw, tenant)
    if tenant is not None and role is None:
        role = _role_for_tenant(memberships, tenant_id)
    can_create_tenant = bool(user.get("can_access_all_tenants")) or await _self_service_creation_enabled(session)
    user_payload = user_info(user)
    return {
        "success": True,
        "data": {
            "user": user_payload,
            "preference_defaults": {"browser_search_instructions": DEFAULT_BROWSER_SEARCH_INSTRUCTIONS},
            "tenant": tenant_response(tenant, role),
            "memberships": memberships,
            "tenant_required": tenant is None,
            "capabilities": {
                "can_create_tenant": can_create_tenant,
                "auto_accept_invitation": await _auto_accept_invitation(session),
            },
        },
    }


async def config_payload(session: AsyncSession, settings: Settings) -> dict[str, Any]:
    # 注册默认空间策略：从 settings.system 读，让这个设置项有真实消费方
    # （注册/邀请流程按它决定是否自动建空间），而不是页面上一个死下拉。
    strategy = "create_personal"
    try:
        merged = await settings_store.merged(
            session, settings_store.KEY_SYSTEM, settings_store.SYSTEM_DEFAULT
        )
        raw = str(merged.get("space_strategy") or "").strip()
        if raw in settings_store.SPACE_STRATEGIES:
            strategy = raw
    except Exception:  # noqa: BLE001 - 读不到就回落默认，不阻断登录页
        pass
    return {
        "success": True,
        "registration_mode": await get_registration_mode(session, settings),
        "complex_password_enabled": await get_complex_password_enabled(session, settings),
        "space_strategy": strategy,
    }