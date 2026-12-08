"""KB 成员仓储（M2-08 第 8 批：KB 成员管理 Python 化）。

直写 Go 主库 `kb_members`（**不是** overlay_* 影子表），语义 1:1 对齐契约
契约定义 与
契约定义。

表结构（迁移 000137 建，隔离库实证）：
    kb_members(
        id bigserial PK,
        kb_id varchar(36) NOT NULL,
        user_id varchar(36) NOT NULL,
        role varchar(20) NOT NULL DEFAULT 'viewer',   -- viewer|editor|manager
        created_at timestamptz NOT NULL DEFAULT now(),
        updated_at timestamptz NOT NULL DEFAULT now(),
        deleted_at timestamptz NULL                   -- 软删 = 撤销
    )
    部分唯一索引 uq_kb_members_kb_user UNIQUE (kb_id, user_id) WHERE deleted_at IS NULL
    查询索引 idx_kb_members_kb / idx_kb_members_user（均带 deleted_at IS NULL 谓词）

对齐点（**不得偏离**）：
1. 授予 = 「先查 live 行 → 有则 UPDATE role，无则 INSERT」的 upsert；软删行**不复活**，
   而是插入全新行（Go `Grant` 的 lookup-then-write 语义；复活会破坏审计时间线，
   且旧行 deleted_at 非空的唯一索引不冲突）；
2. 撤销 = 软删（置 deleted_at），不物理删除；
3. 列表按 created_at ASC（Go `ListByKB` 的 Order("created_at ASC")）；
4. 目标用户必须已存在且是工作空间的 active 成员（由 service 层判定）；
5. 任何 SQL 异常向上抛 KBMemberRepoError，由端点映射统一信封。

本模块只做数据访问，不含权限判定（见 app/services/kb_member_service.py）。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

# 对齐契约 types.KBMemberRole 的合法取值（viewer=1 / editor=2 / manager=3）
VALID_KB_ROLES: tuple[str, ...] = ("viewer", "editor", "manager")
KB_ROLE_LEVEL: dict[str, int] = {"viewer": 1, "editor": 2, "manager": 3}

_MEMBER_COLUMNS = "id, kb_id, user_id, role, created_at, updated_at"


class KBMemberRepoError(Exception):
    """KB 成员仓储异常（SQL 失败；上层映射 500，不泄露 SQL 细节）。"""


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def list_members(session: AsyncSession, kb_id: str) -> list[dict[str, Any]]:
    """列出某 KB 的 live 成员授权行（created_at ASC，对齐契约 ListByKB）。

    只返回 live 行（deleted_at IS NULL）。用户展示信息（email/username）由
    service 层批量补全，避免仓储层跨表 JOIN 造成 N+1 并为空用户留出容错。
    """
    try:
        rows = (
            await session.execute(
                text(
                    f"SELECT {_MEMBER_COLUMNS} FROM kb_members "
                    "WHERE kb_id = :kb_id AND deleted_at IS NULL "
                    "ORDER BY created_at ASC, id ASC"
                ),
                {"kb_id": kb_id},
            )
        ).mappings().all()
    except Exception as exc:  # noqa: BLE001 - 统一归类
        raise KBMemberRepoError("list kb members failed") from exc
    return [dict(r) for r in rows]


async def get_live_member(
    session: AsyncSession, kb_id: str, user_id: str
) -> dict[str, Any] | None:
    """取 (kb,user) 的 live 授权行；不存在返回 None。"""
    try:
        row = (
            await session.execute(
                text(
                    f"SELECT {_MEMBER_COLUMNS} FROM kb_members "
                    "WHERE kb_id = :kb_id AND user_id = :user_id AND deleted_at IS NULL "
                    "LIMIT 1"
                ),
                {"kb_id": kb_id, "user_id": user_id},
            )
        ).mappings().one_or_none()
    except Exception as exc:  # noqa: BLE001
        raise KBMemberRepoError("get kb member failed") from exc
    return dict(row) if row else None


async def upsert_member(
    session: AsyncSession,
    *,
    kb_id: str,
    user_id: str,
    role: str,
    updated_by: str | None = None,
) -> dict[str, Any]:
    """授予/更新 KB 角色（对齐契约 KBMemberService.Grant 的 lookup-then-write）。

    在**调用方的事务**内执行（不自行 commit），使"查成员资格 + 写授权"原子化。
    - live 行存在：UPDATE role + updated_at，返回该行；
    - 无 live 行（含仅有软删行）：INSERT 全新行（**不复活**软删行）。
    `updated_by` 仅用于审计日志，kb_members 表本身无该列。
    """
    existing = await get_live_member(session, kb_id, user_id)
    now = _now()
    if existing is not None:
        try:
            row = (
                await session.execute(
                    text(
                        "UPDATE kb_members SET role = :role, updated_at = :now "
                        "WHERE id = :id AND deleted_at IS NULL "
                        f"RETURNING {_MEMBER_COLUMNS}"
                    ),
                    {"role": role, "now": now, "id": existing["id"]},
                )
            ).mappings().one_or_none()
        except Exception as exc:  # noqa: BLE001
            raise KBMemberRepoError("update kb member failed") from exc
        if row is None:
            # 并发撤销抢先：live 行已消失，转为插入新行（下方逻辑）
            existing = None
        else:
            return dict(row)

    try:
        row = (
            await session.execute(
                text(
                    "INSERT INTO kb_members (kb_id, user_id, role, created_at, updated_at) "
                    "VALUES (:kb_id, :user_id, :role, :now, :now) "
                    f"RETURNING {_MEMBER_COLUMNS}"
                ),
                {"kb_id": kb_id, "user_id": user_id, "role": role, "now": now},
            )
        ).mappings().one()
    except Exception as exc:  # noqa: BLE001
        raise KBMemberRepoError("insert kb member failed") from exc
    return dict(row)


async def revoke_member(
    session: AsyncSession, kb_id: str, user_id: str
) -> dict[str, Any] | None:
    """撤销 KB 授权（软删）。返回被撤销行；无 live 行返回 None（幂等）。"""
    try:
        row = (
            await session.execute(
                text(
                    "UPDATE kb_members SET deleted_at = :now, updated_at = :now "
                    "WHERE kb_id = :kb_id AND user_id = :user_id AND deleted_at IS NULL "
                    f"RETURNING {_MEMBER_COLUMNS}, deleted_at"
                ),
                {"now": _now(), "kb_id": kb_id, "user_id": user_id},
            )
        ).mappings().one_or_none()
    except Exception as exc:  # noqa: BLE001
        raise KBMemberRepoError("revoke kb member failed") from exc
    return dict(row) if row else None


async def count_live_managers(session: AsyncSession, kb_id: str) -> int:
    """统计某 KB 的 live manager 数量（防"最后一个 manager 被移除"的护栏用）。"""
    try:
        value = (
            await session.execute(
                text(
                    "SELECT count(*) FROM kb_members "
                    "WHERE kb_id = :kb_id AND role = 'manager' AND deleted_at IS NULL"
                ),
                {"kb_id": kb_id},
            )
        ).scalar_one()
    except Exception as exc:  # noqa: BLE001
        raise KBMemberRepoError("count kb managers failed") from exc
    return int(value or 0)


# ---------------------------------------------------------------- 用户解析
async def get_user_by_email(
    session: AsyncSession, email: str
) -> dict[str, Any] | None:
    """按 email 取用户（软删过滤，对齐契约 userService.GetUserByEmail）。"""
    try:
        row = (
            await session.execute(
                text(
                    "SELECT id, email, username, tenant_id, is_active FROM users "
                    "WHERE lower(email) = lower(:email) AND deleted_at IS NULL LIMIT 1"
                ),
                {"email": email},
            )
        ).mappings().one_or_none()
    except Exception as exc:  # noqa: BLE001
        raise KBMemberRepoError("get user by email failed") from exc
    return dict(row) if row else None


async def get_users_by_ids(
    session: AsyncSession, user_ids: list[str]
) -> dict[str, dict[str, Any]]:
    """批量取用户（列表补全 email/username，避免 N+1）。"""
    if not user_ids:
        return {}
    try:
        rows = (
            await session.execute(
                text(
                    "SELECT id, email, username FROM users "
                    "WHERE id = ANY(:ids) AND deleted_at IS NULL"
                ),
                {"ids": list(user_ids)},
            )
        ).mappings().all()
    except Exception as exc:  # noqa: BLE001
        raise KBMemberRepoError("batch get users failed") from exc
    return {str(r["id"]): dict(r) for r in rows}


async def get_active_workspace_membership(
    session: AsyncSession, user_id: str, tenant_id: int
) -> dict[str, Any] | None:
    """取用户在指定工作空间的 active 成员资格（对齐契约 GetMembership + status 判定）。

    仅 status='active' 且未软删才算（Go handler 明确要求
    `member.Status == types.TenantMemberStatusActive`）。
    """
    try:
        row = (
            await session.execute(
                text(
                    "SELECT id, user_id, tenant_id, role, status FROM tenant_members "
                    "WHERE user_id = :user_id AND tenant_id = :tenant_id "
                    "AND status = 'active' AND deleted_at IS NULL LIMIT 1"
                ),
                {"user_id": user_id, "tenant_id": tenant_id},
            )
        ).mappings().one_or_none()
    except Exception as exc:  # noqa: BLE001
        raise KBMemberRepoError("get tenant membership failed") from exc
    return dict(row) if row else None
