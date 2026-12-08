"""auth_tokens 读写（认证运行时）。

设计要点：
- 签发：access+refresh 两行在同一事务内写入；
- 刷新：用 `UPDATE ... WHERE token=... AND is_revoked=false RETURNING` 做**原子**旧 token 吊销，
  并发刷新时只有一个请求能成功（比 契约层的 check-then-act 更严格，见 AUTH_MIGRATION 文档）；
- 登出：一条 UPDATE 吊销该用户全部未吊销 token（幂等）；
- 不提供 DELETE：运行时角色没有 DELETE 权限。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import ACCESS_TOKEN_DB_TYPE, REFRESH_TOKEN_DB_TYPE, new_token_id


def _access_type() -> str:
    return ACCESS_TOKEN_DB_TYPE


async def create_token_pair(
    session: AsyncSession,
    *,
    user_id: str,
    access_token: str,
    refresh_token: str,
    access_expires_at: datetime,
    refresh_expires_at: datetime,
) -> None:
    """在同一事务内写入两行（调用方负责提交）。"""
    await session.execute(
        text(
            "INSERT INTO auth_tokens (id, user_id, token, token_type, expires_at, is_revoked, created_at, updated_at) "
            "VALUES (:id, :user_id, :token, :token_type, :expires_at, false, now(), now())"
        ),
        [
            {
                "id": new_token_id(),
                "user_id": user_id,
                "token": access_token,
                "token_type": ACCESS_TOKEN_DB_TYPE,
                "expires_at": access_expires_at,
            },
            {
                "id": new_token_id(),
                "user_id": user_id,
                "token": refresh_token,
                "token_type": REFRESH_TOKEN_DB_TYPE,
                "expires_at": refresh_expires_at,
            },
        ],
    )


async def get_token(session: AsyncSession, token: str) -> dict[str, Any] | None:
    result = await session.execute(
        text(
            "SELECT id, user_id, token_type, expires_at, is_revoked "
            "FROM auth_tokens WHERE token = :token LIMIT 1"
        ),
        {"token": token},
    )
    row = result.mappings().one_or_none()
    return dict(row) if row else None


async def revoke_refresh_atomic(session: AsyncSession, token: str) -> str | None:
    """原子吊销 refresh token；成功返回 user_id，失败（已吊销/不存在/类型不符）返回 None。"""
    result = await session.execute(
        text(
            "UPDATE auth_tokens SET is_revoked = true, updated_at = now() "
            "WHERE token = :token AND token_type = 'refresh_token' AND is_revoked = false "
            "RETURNING user_id"
        ),
        {"token": token},
    )
    row = result.first()
    return row[0] if row else None


async def revoke_all_for_user(session: AsyncSession, user_id: str) -> int:
    """吊销该用户全部未吊销 token（access + refresh），返回受影响行数。"""
    result = await session.execute(
        text(
            "UPDATE auth_tokens SET is_revoked = true, updated_at = now() "
            "WHERE user_id = :user_id AND is_revoked = false"
        ),
        {"user_id": user_id},
    )
    return int(result.rowcount or 0)