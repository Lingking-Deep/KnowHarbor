"""用户与租户读取（认证所需的最小 SQL，全部参数化）。

所有查询严格对齐契约 仓储语义：
- `users` / `tenant_members` / `tenants` 均过滤 `deleted_at IS NULL`（GORM 软删除）；
- email 精确匹配（PG 默认区分大小写）；认证不修改 Schema。

R0.2 原则：
- **只做显式列查询**（无 SELECT *）；
- 按端点/函数拆分列集：只有登录需要 `password_hash`，`get_user_by_id` 不再读取它；
- 不再提供 `users` / `tenant_members` 的任何写函数（写权限未获批准），
  自愈语义见 `auth_service.py` 的纯内存解析。
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

# 登录专用（唯一需要 password_hash 的路径）
USER_AUTH_COLUMNS = (
    "id, username, email, password_hash, avatar, tenant_id, is_active, "
    "can_access_all_tenants, is_system_admin, preferences, created_at, updated_at"
)

# 非登录路径（refresh/validate/logout/me）：不读取 password_hash
USER_PROFILE_COLUMNS = (
    "id, username, email, avatar, tenant_id, is_active, "
    "can_access_all_tenants, is_system_admin, preferences, created_at, updated_at"
)

TENANT_COLUMNS = (
    "id, name, description, status, retriever_engines, business, storage_quota, storage_used, "
    "context_config, web_search_config, parser_engine_config, storage_engine_config, "
    "chat_history_config, retrieval_config, memory_config, assistant_config, credentials, "
    "created_at, updated_at, deleted_at"
)


async def get_user_by_email(session: AsyncSession, email: str) -> dict[str, Any] | None:
    result = await session.execute(
        text(f"SELECT {USER_AUTH_COLUMNS} FROM users WHERE email = :email AND deleted_at IS NULL LIMIT 1"),
        {"email": email},
    )
    row = result.mappings().one_or_none()
    return dict(row) if row else None


async def get_user_by_username(session: AsyncSession, username: str) -> dict[str, Any] | None:
    """按 username 取用户（简化账号规则：账号可以是纯用户名，13.docx 第 9 条）。"""
    result = await session.execute(
        text(
            f"SELECT {USER_AUTH_COLUMNS} FROM users "
            "WHERE lower(username) = lower(:username) AND deleted_at IS NULL LIMIT 1"
        ),
        {"username": username},
    )
    row = result.mappings().one_or_none()
    return dict(row) if row else None


async def get_user_by_id(session: AsyncSession, user_id: str) -> dict[str, Any] | None:
    result = await session.execute(
        text(f"SELECT {USER_PROFILE_COLUMNS} FROM users WHERE id = :user_id AND deleted_at IS NULL LIMIT 1"),
        {"user_id": user_id},
    )
    row = result.mappings().one_or_none()
    return dict(row) if row else None


async def get_tenant_by_id(session: AsyncSession, tenant_id: int) -> dict[str, Any] | None:
    result = await session.execute(
        text(f"SELECT {TENANT_COLUMNS} FROM tenants WHERE id = :tenant_id AND deleted_at IS NULL LIMIT 1"),
        {"tenant_id": tenant_id},
    )
    row = result.mappings().one_or_none()
    return dict(row) if row else None


async def get_membership(session: AsyncSession, user_id: str, tenant_id: int) -> dict[str, Any] | None:
    result = await session.execute(
        text(
            "SELECT id, user_id, tenant_id, role, status FROM tenant_members "
            "WHERE user_id = :user_id AND tenant_id = :tenant_id AND deleted_at IS NULL LIMIT 1"
        ),
        {"user_id": user_id, "tenant_id": tenant_id},
    )
    row = result.mappings().one_or_none()
    return dict(row) if row else None


async def list_active_memberships(session: AsyncSession, user_id: str) -> list[dict[str, Any]]:
    """active 成员关系 + 租户名；按 joined_at 稳定排序（对齐契约 ListByUser）。"""
    result = await session.execute(
        text(
            "SELECT m.tenant_id, m.role, t.name AS tenant_name "
            "FROM tenant_members m JOIN tenants t ON t.id = m.tenant_id AND t.deleted_at IS NULL "
            "WHERE m.user_id = :user_id AND m.status = 'active' AND m.deleted_at IS NULL "
            "ORDER BY m.joined_at ASC, m.id ASC"
        ),
        {"user_id": user_id},
    )
    return [dict(row) for row in result.mappings().all()]


async def get_system_setting(session: AsyncSession, key: str) -> Any:
    result = await session.execute(
        text("SELECT value FROM system_settings WHERE key = :key LIMIT 1"),
        {"key": key},
    )
    row = result.first()
    return row[0] if row else None