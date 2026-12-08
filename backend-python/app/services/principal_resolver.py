"""M2-01 统一 Principal 桥：AuthPrincipal (Go 租户) -> WorkspacePrincipal (M1 授权)。

原则（任务书 §二/§四）：
- 身份只来自可信认证链路（JWT 验签 + DB 校验，见 app/middleware/auth.py）。
- 本模块不信任任何客户端头/body/query 中的 user_id / role / workspace_id / member_id。
- 工作空间与成员字段一律来自 overlay DB（overlay_workspaces / overlay_workspace_members），
  角色与状态亦然；不得用 AuthPrincipal.role（tenant_members）直接替代 M1 角色。
- 默认拒绝：非成员 / 已禁用 / 工作空间不匹配 / 角色非法 -> BridgeError。
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.middleware.auth import AuthPrincipal
from app.models.permission import Workspace, WorkspaceMember
from app.services.authorization import WorkspacePrincipal, WorkspaceRole
from app.core.exceptions import AppError, ErrorCode


class PrincipalBridgeError(AppError):
    """桥接失败：语义见 M2_01_PRINCIPAL_CONTRACT.md。"""

    def __init__(self, http_status: int, message: str) -> None:
        code = ErrorCode.UNAUTHORIZED if http_status == 401 else ErrorCode.FORBIDDEN
        super().__init__(code, message, http_status=http_status)


async def build_workspace_principal(
    auth_principal: AuthPrincipal, session: AsyncSession
) -> WorkspacePrincipal:
    """将可信 AuthPrincipal（见 middleware/auth.py resolve_principal）构建为 M1 Principal。

    不信任 request headers/body；仅使用 auth_principal.user（DB 已取回）、
    auth_principal.tenant_id（已校验的租户），以及 overlay DB 成员关系。
    """
    user = auth_principal.user or {}
    user_id = user.get("id")
    if not user_id:
        raise PrincipalBridgeError(401, "Unauthorized: missing authentication")
    tenant_id = int(auth_principal.tenant_id or 0)

    # 1) 确定 workspace_id（优先租户映射 -> 单空间唯一成员回退，禁止多空间猜测）
    workspace_id: str | None = None
    ws_by_tenant: Workspace | None = None
    if tenant_id > 0:
        row = (await session.execute(select(Workspace).where(Workspace.tenant_id == tenant_id, Workspace.deleted_at.is_(None)))).scalar_one_or_none()
        if row is not None:
            ws_by_tenant = row
            workspace_id = row.id
    if workspace_id is None:
        # 仅当唯一活跃 overlay 成员时回退（仍须通过第 2 步成员校验）；多成员/无成员 -> 拒绝
        rows = list(
            (await session.execute(select(WorkspaceMember).where(WorkspaceMember.user_id == user_id, WorkspaceMember.deleted_at.is_(None)))).scalars().all()
        )
        active = [r for r in rows if (r.status == "active" or r.status is None)]
        # 仅当存在且唯一时才考虑回退；若存在多个活跃行，按租户优先或直接拒绝以防歧义
        if len(active) == 1:
            workspace_id = active[0].workspace_id
            # 若此时 ws_by_tenant 存在但与 active 不一致，优先租户映射（已在上方）；
            # 若上一步无租户映射但回退 workspace 的 tenant_id 非空且与本次 tenant 不一致，拒绝
            if tenant_id > 0:
                ws = await session.get(Workspace, workspace_id)
                if ws is not None and ws.tenant_id is not None and ws.tenant_id != tenant_id:
                    raise PrincipalBridgeError(403, "Forbidden: workspace mismatch")
        elif len(active) == 0:
            raise PrincipalBridgeError(403, "Forbidden: not a member of the target workspace")
        else:
            # 多活跃 membership 歧义：V1.0 单工作空间假设下拒绝（调用方应显式 workspace）
            raise PrincipalBridgeError(403, "Forbidden: ambiguous workspace")

    assert workspace_id is not None  # mypy 友好

    # 2) 加载成员行（已过滤 deleted_at）
    member = (await session.execute(select(WorkspaceMember).where(WorkspaceMember.workspace_id == workspace_id, WorkspaceMember.user_id == user_id, WorkspaceMember.deleted_at.is_(None)))).scalar_one_or_none()
    if member is None:
        raise PrincipalBridgeError(403, "Forbidden: not a member of the target workspace")

    # 3) 成员状态与角色（均来自 overlay DB，不来自 header）
    if (member.status or "active") != "active":
        raise PrincipalBridgeError(403, "Forbidden: member is not active")
    try:
        role = WorkspaceRole.from_value(str(member.role))
    except Exception:
        raise PrincipalBridgeError(403, "Forbidden: invalid role") from None

    is_active = bool(user.get("is_active", True))
    if not is_active:
        # users.is_active 已在 resolve_principal 校验（应已拒绝）；二次防御
        raise PrincipalBridgeError(401, "Unauthorized: invalid or expired token")

    ws2 = await session.get(Workspace, workspace_id)
    if ws2 is None or ws2.deleted_at is not None:
        raise PrincipalBridgeError(403, "Forbidden: workspace mismatch")

    return WorkspacePrincipal(
        user_id=str(user_id),
        workspace_id=workspace_id,
        role=role,
        status="active",  # 已校验为 active
        is_active=is_active,
    )
