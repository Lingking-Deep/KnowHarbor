"""KB 授权仓储 —— 直读 Go 主库（M2-07 kb_members / knowledge_bases）。

M2-08 迁移目标：把 Go 契约定义 的 KB 授权
判定语义平移到 Python，且**数据源保持为 Go 主库**（不是 overlay_* 影子表）。

表：
- `kb_members`   ：迁移 000137 新增，M2-07 实测矩阵的权威数据源。
                   列：kb_id VARCHAR(36) / user_id VARCHAR(36) /
                       role VARCHAR(20) [viewer|editor|manager] /
                       created_at / updated_at / deleted_at（软删即撤销）。
- `knowledge_bases`：Go 主库知识库表，主键 id VARCHAR(36)，tenant_id 为工作空间 id，
                    软删 deleted_at。owner 按 workspace 角色（tenant_members.role=owner）判定。

语义对齐点（严禁偏离，见 M2_08_MIGRATION_SCOPE.md §权限不变量）：
1. Owner（工作空间角色 owner）-> 全部 KB 访问权，不查 kb_members；
2. 其余成员 -> 必须持 kb_members 行，且 role 满足所需级别；
3. 授权撤销（deleted_at 置位）-> 立即失效；
4. 查询/DB 失败 -> fail-closed（拒绝访问，绝不放行）。

本模块只读；不提供写函数（写仍由 Go 完成，与 M2-08 迁移范围一致）。
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

# kb_members.role 的单调级别（对齐契约 types.KBMemberRole：viewer=1/editor=2/manager=3）
KB_ROLE_LEVEL = {"viewer": 1, "editor": 2, "manager": 3}

# 只读取知识库列表/详情所需的显式列（不 SELECT *，对齐现有仓储风格）
KB_LIST_COLUMNS = (
    "id, name, type, description, tenant_id, creator_id, embedding_model_id, "
    "summary_model_id, vector_store_id, chunking_config, extract_config, "
    "profile_config, generated_profile, indexing_strategy, created_at, updated_at"
)


class KBAccessLookupError(Exception):
    """KB 授权查询失败（上层应 fail-closed 拒绝，不向外泄露内部细节）。"""

    def __init__(self, message: str = "kb access lookup failed") -> None:
        super().__init__(message)
        self.message = message


async def list_kb_roles_by_user(
    session: AsyncSession, user_id: str
) -> dict[str, str]:
    """对齐契约 KBMemberRepository.ListByUser / access.KBMemberLookup。

    返回 {kb_id: role}，仅含 live（deleted_at IS NULL）行。
    失败抛 KBAccessLookupError —— 调用方必须 fail-closed。
    """
    try:
        result = await session.execute(
            text(
                "SELECT kb_id, role FROM kb_members "
                "WHERE user_id = :user_id AND deleted_at IS NULL"
            ),
            {"user_id": user_id},
        )
        rows = result.mappings().all()
    except Exception as exc:  # noqa: BLE001 - 统一归类，防 SQL 细节泄露
        raise KBAccessLookupError() from exc
    return {str(row["kb_id"]): str(row["role"]) for row in rows}


async def get_kb_member_role(
    session: AsyncSession, kb_id: str, user_id: str
) -> tuple[str, bool]:
    """对齐契约 KBMemberLookup.GetKBMemberRole。

    返回 (role, True) 表示存在 live 授权；不存在返回 ("", False)。
    失败抛 KBAccessLookupError（fail-closed）。
    """
    try:
        result = await session.execute(
            text(
                "SELECT role FROM kb_members "
                "WHERE kb_id = :kb_id AND user_id = :user_id AND deleted_at IS NULL "
                "LIMIT 1"
            ),
            {"kb_id": kb_id, "user_id": user_id},
        )
        row = result.mappings().one_or_none()
    except Exception as exc:  # noqa: BLE001
        raise KBAccessLookupError() from exc
    if row is None:
        return "", False
    return str(row["role"]), True


def kb_role_satisfies(role: str | None, required: str) -> bool:
    """对齐契约 KBMemberRole.HasPermission：级别 >= 所需级别。"""
    return KB_ROLE_LEVEL.get(role or "", 0) >= KB_ROLE_LEVEL.get(required, 0)


async def list_knowledge_bases(
    session: AsyncSession, tenant_id: int
) -> list[dict[str, Any]]:
    """Go 主库工作空间全部 KB（软删过滤）。供列表过滤 + 详情读取。"""
    try:
        result = await session.execute(
            text(
                f"SELECT {KB_LIST_COLUMNS} FROM knowledge_bases "
                "WHERE tenant_id = :tenant_id AND deleted_at IS NULL "
                "ORDER BY created_at DESC, id"
            ),
            {"tenant_id": tenant_id},
        )
        rows = result.mappings().all()
    except Exception as exc:  # noqa: BLE001
        raise KBAccessLookupError() from exc
    return [dict(row) for row in rows]


async def get_knowledge_base(
    session: AsyncSession, kb_id: str, tenant_id: int
) -> dict[str, Any] | None:
    """按 id + tenant 取单 KB；软删过滤。不存在返回 None。"""
    try:
        result = await session.execute(
            text(
                f"SELECT {KB_LIST_COLUMNS} FROM knowledge_bases "
                "WHERE id = :kb_id AND tenant_id = :tenant_id AND deleted_at IS NULL "
                "LIMIT 1"
            ),
            {"kb_id": kb_id, "tenant_id": tenant_id},
        )
        row = result.mappings().one_or_none()
    except Exception as exc:  # noqa: BLE001
        raise KBAccessLookupError() from exc
    return dict(row) if row else None