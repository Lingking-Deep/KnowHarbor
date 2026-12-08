"""任务台账资源级授权策略（M2-08 批次 1 分项 C / 13-A 修正版）。

本模块是任务接口**唯一**的权限判定来源：列表、详情、取消、重试、指标五个入口
共用同一套规则，避免"列表过滤一套、详情另一套"的漂移。

产品方向（不引入多租户）
------------------------
KnowHarbor 为**单企业 · 单工作空间 · 多成员**部署：
- 身份只来自可信认证链路（`AuthGateMiddleware` 写入的 `request.state.auth_principal`，
  经 `principal_resolver.build_workspace_principal` 转为 `WorkspacePrincipal`）；
- **绝不**从 Query / Body / Header 读取 user_id、role、tenant_id 作为授权依据；
- 查询范围（tenant）取自**服务端**解析出的工作空间行（`overlay_workspaces.tenant_id`），
  不存在客户端可指定的租户参数；
- 不设计跨租户路由/隔离/配额/计费维度。

资源归属
--------
`py_task_runs` 有两类任务：
- **KB 资源型**：`task_type LIKE 'kb:%' AND resource_id IS NOT NULL`，归属 = 调用人对该
  KB 的可访问性（复用既有 `kb_members` 授权语义，不新增概念）；
- **系统型**：其余（如 `py_test:*`、无 resource_id 的任务），按**角色**门禁。

权限矩阵（冻结）
----------------
| 角色 | KB 任务 · 读 | KB 任务 · 写 | 系统任务 · 读 | 系统任务 · 写 | 指标 |
|---|---|---|---|---|---|
| Owner           | 全部                      | 全部            | 允许 | 允许 | 允许 |
| Admin           | 全部（管理范围）          | 全部            | 允许 | 允许 | 允许 |
| Member(Contributor) | 有 viewer+ 授权的 KB  | 有 editor+ 授权的 KB | 否   | 否   | 否   |
| Viewer          | 有 viewer+ 授权的 KB      | 否              | 否   | 否   | 否   |

说明：
- Admin 视为「监控/管理角色」（M1 矩阵中 `AUDIT_VIEW` 仅 Owner/Admin 持有），
  因此对系统任务**读与写均允许**，且列表与详情**完全一致**（13-A-02 的核心修正）。
- Member 对 KB 任务的写权限要求 `editor`（与既有 `kb_role_satisfies(role, "editor")` 一致）。
- **租户边界（13-A-01）**：任务行 `tenant_id` 必须等于服务端解析出的工作空间 tenant；
  不相等 -> 不可见；`tenant_id IS NULL` 的历史/系统行按"仅监控角色"处理。该判定在
  内存态（`in_tenant`）与列表 SQL（`TaskRepository._scope_conditions`）同口径实现，
  客户端无法通过任何请求参数改写。
- 越权读取 KB 任务 -> **404 task not found**（防探测，与 `AuthorizationService.check`
  及 `kb_authorization` 的既有防枚举约定一致）；
  越权写 KB 任务但**有**读权限 -> **403**（有读无权写，语义明确）；连读都没有 -> 404。
- 系统任务角色不足 -> **403**（角色策略拒绝，不是资源存在性探测）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import text as sa_text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import forbidden, not_found
from app.core.logging import get_logger
from app.services.authorization import WorkspacePrincipal, WorkspaceRole

logger = get_logger(__name__)

# 监控/管理角色（可读系统任务 + 指标）
MONITORING_ROLES: frozenset[WorkspaceRole] = frozenset({WorkspaceRole.OWNER, WorkspaceRole.ADMIN})

# KB 任务识别前缀（与既有 task_type 命名一致：kb:delete / kb:update ...）
KB_TASK_PREFIX = "kb:"

# KB 级权限所需角色名（对齐 kb_access_repo.KB_ROLE_LEVEL）
KB_READ_ROLE = "viewer"
KB_WRITE_ROLE = "editor"


@dataclass(frozen=True)
class TaskScope:
    """调用人的任务可见范围（**服务端**计算，客户端不可指定）。

    字段：
      - tenant_id：工作空间所属 tenant（来自 overlay_workspaces 行；None 表示无法确定，
        此时一律只允许监控角色看到与自己工作空间相关的记录——本部署单工作空间，
        实际总能取到）；
      - allowed_kb_ids：可读 KB id 集合；None = 不限（Owner/Admin）；
      - writable_kb_ids：可写 KB id 集合；None = 不限（Owner/Admin）；
      - include_system：是否可见系统型任务（仅监控角色 True）；
      - privileged：是否可看诊断字段（lease_holder / last_error / idempotency_key 等）。
    """

    tenant_id: int | None
    allowed_kb_ids: frozenset[str] | None = None
    writable_kb_ids: frozenset[str] | None = None
    include_system: bool = False
    privileged: bool = False
    role: WorkspaceRole | None = None
    workspace_id: str | None = None

    @property
    def restricts_kb(self) -> bool:
        return self.allowed_kb_ids is not None


def is_kb_scoped(task: Any) -> bool:
    """KB 资源型任务判定（列表 SQL 与内存判定必须同口径）。"""
    task_type = str(getattr(task, "task_type", "") or "")
    resource_id = getattr(task, "resource_id", None)
    return bool(resource_id) and task_type.startswith(KB_TASK_PREFIX)


def is_monitoring(principal: WorkspacePrincipal) -> bool:
    return principal.role in MONITORING_ROLES


async def _kb_roles(session: AsyncSession, user_id: str) -> dict[str, str]:
    """调用人的 KB 角色映射（fail-closed：查询失败返回空）。"""
    from app.repositories.kb_access_repo import list_kb_roles_by_user

    try:
        return await list_kb_roles_by_user(session, user_id)
    except Exception:  # noqa: BLE001 - 授权查询失败绝不放大可见范围
        logger.warning("kb roles lookup failed (fail-closed empty)")
        return {}


async def _workspace_tenant_id(session: AsyncSession, workspace_id: str) -> int | None:
    """服务端查询工作空间所属 tenant（**不接受客户端提供的 tenant**）。"""
    try:
        row = await session.execute(
            # 直接 SQL 以避免 ORM 会话脏状态影响；表为 M1 overlay 表
            sa_text("SELECT tenant_id FROM overlay_workspaces WHERE id = :w LIMIT 1"),
            {"w": workspace_id},
        )
        first = row.first()
        return int(first[0]) if first and first[0] is not None else None
    except Exception:  # noqa: BLE001
        logger.warning("workspace tenant lookup failed")
        return None


async def build_scope(session: AsyncSession, principal: WorkspacePrincipal) -> TaskScope:
    """构建调用人的任务可见/可写范围（服务端权威）。"""
    from app.repositories.kb_access_repo import kb_role_satisfies

    tenant_id = await _workspace_tenant_id(session, principal.workspace_id)

    if principal.is_owner or is_monitoring(principal):
        # Owner/Admin：不限制 KB，且可见系统任务；诊断字段可见
        return TaskScope(
            tenant_id=tenant_id,
            allowed_kb_ids=None,
            writable_kb_ids=None,
            include_system=True,
            privileged=True,
            role=principal.role,
            workspace_id=principal.workspace_id,
        )

    roles = await _kb_roles(session, principal.user_id)
    readable = frozenset(
        kb for kb, role in roles.items() if kb_role_satisfies(role, KB_READ_ROLE)
    )
    writable = frozenset(
        kb for kb, role in roles.items() if kb_role_satisfies(role, KB_WRITE_ROLE)
    )
    return TaskScope(
        tenant_id=tenant_id,
        allowed_kb_ids=readable,
        writable_kb_ids=writable,
        include_system=False,
        privileged=False,
        role=principal.role,
        workspace_id=principal.workspace_id,
    )


# ---------------------------------------------------------------------------
# 判定（内存态；列表 SQL 使用同一口径，见 repository.list_tasks_scoped）
# ---------------------------------------------------------------------------
def in_tenant(scope: TaskScope, task: Any) -> bool:
    """任务行是否落在调用人的工作空间租户边界内（13-A-01 的服务端强制点）。

    - `scope.tenant_id is None`：无法确定边界 -> fail-closed（一律不可见）；
    - `task.tenant_id is None`：历史/无归属行 -> 仅监控角色可见（系统任务口径）；
    - 其余：必须与工作空间 tenant 严格相等。客户端没有任何参数能改变该判定。
    """
    if scope.tenant_id is None:
        return False
    task_tenant = getattr(task, "tenant_id", None)
    if task_tenant is None:
        return scope.include_system
    try:
        return int(task_tenant) == int(scope.tenant_id)
    except (TypeError, ValueError):
        return False


def can_read(scope: TaskScope, task: Any) -> bool:
    if not in_tenant(scope, task):
        return False
    if is_kb_scoped(task):
        if scope.allowed_kb_ids is None:
            return True
        return str(getattr(task, "resource_id", "")) in scope.allowed_kb_ids
    # 系统型任务：仅监控角色（Owner/Admin）
    return scope.include_system


def can_write(scope: TaskScope, task: Any) -> bool:
    if not in_tenant(scope, task):
        return False
    if is_kb_scoped(task):
        if scope.writable_kb_ids is None:
            return True
        return str(getattr(task, "resource_id", "")) in scope.writable_kb_ids
    return scope.include_system


def assert_read(scope: TaskScope, task: Any) -> None:
    """读授权：KB 越权 -> 404（防探测）；系统任务角色不足 -> 403。"""
    if is_kb_scoped(task):
        if not can_read(scope, task):
            raise not_found("task not found")
        return
    if not can_read(scope, task):
        raise forbidden("Forbidden: insufficient role for system tasks")


def assert_write(scope: TaskScope, task: Any) -> None:
    """写授权（cancel/replay）。

    KB 任务：
      - 连读权限都没有 -> 404（不暴露资源存在性）；
      - 有读但无写 -> 403（明确"有读无权写"）；
      - 有写 -> 放行。
    系统任务：仅监控角色，否则 403。
    """
    if is_kb_scoped(task):
        if not can_read(scope, task):
            raise not_found("task not found")
        if not can_write(scope, task):
            raise forbidden("Forbidden: insufficient permission to modify this task resource")
        return
    if not can_write(scope, task):
        raise forbidden("Forbidden: insufficient role for system task operations")


__all__ = [
    "KB_READ_ROLE",
    "KB_TASK_PREFIX",
    "KB_WRITE_ROLE",
    "MONITORING_ROLES",
    "TaskScope",
    "assert_read",
    "assert_write",
    "build_scope",
    "can_read",
    "can_write",
    "in_tenant",
    "is_kb_scoped",
    "is_monitoring",
]