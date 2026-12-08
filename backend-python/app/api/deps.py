"""API 层公共依赖（运行时配置从 `app.state` 取，便于测试注入）。

M2-08 批次 1 分项 C / 13-A（OD-13 P0-1）：任务台账端点的 `principal` 依赖与
**任务资源授权**依赖集中在本模块；端点只表达"意图"，判定规则集中在
`app/services/task_authorization.py`（列表 SQL 与详情/写操作同口径，13-A-02）。

设计约束（任务书 §6.1.1）
------------------------
- **单工作空间 · 多成员**：不引入多租户路由/隔离/配额；`py_task_runs.tenant_id`
  仅作资源归属标识（本部署恒为同一值），查询范围由**服务端**从 overlay 工作空间行
  （`overlay_workspaces.tenant_id`）取得，客户端不可指定。
- **身份只取可信来源**：一律读 `AuthGateMiddleware` 写入的 `request.state.auth_principal`
  （JWT 验签 + DB 验库），**绝不**从 query / body / header 读取 user_id / role / tenant_id
  作为授权依据（防伪造，对齐 `knowledge_bases.py` 红线）。
  `X-Tenant-ID` 若出现，只用于在调用人**已有 active 成员关系**的租户之间切换上下文，
  由 `app/middleware/auth.py` 对照 DB 校验，不构成授权依据，也不扩大任务可见范围。
- **授权判定**：
  1. 认证：匿名 -> 401（中间件先拦；本模块兜底同码）；
  2. 成员：无 active 工作空间成员关系 -> 403（`build_workspace_principal` 默认拒绝）；
  3. 读：任务可见性 = 调用人可访问资源集合（KB 任务 -> kb 授权；系统任务 -> 管理角色）；
  4. 写（cancel/replay）：额外要求资源级写权限（KB -> editor+ / owner；系统任务 -> 管理角色）；
  5. 监控（`/tasks/_metrics`）：管理/监控角色（owner/admin）门禁 + 网络白名单。
- **租户边界（13-A-01）**：任务行 `tenant_id` 必须等于服务端解析出的工作空间 tenant，
  不等 -> 不可见（KB 任务 404 / 系统任务 403）；`tenant_id IS NULL` 的历史/系统行按
  "仅管理角色"处理。客户端不存在可指定 tenant 的参数。

冻结的拒绝形态（§6.1.3 第 3 项"二选一并记录理由"）
--------------------------------------------------
  KB 资源型任务在"成员但无该 KB 授权"时返回 **404 `task not found`**（防探测），
  理由：与既有 `AuthorizationService.check`（kb_id 直连场景 -> `not_found`）及
  `app/services/kb_authorization.py`（KB 不存在/无授权 -> 403 但对外统一"不可见"）的
  防枚举约定保持一致；避免以状态码差异枚举他人 task_id / KB 归属。
  非 KB（系统级）任务的角色不足则返回 **403**（角色策略拒绝，不是资源存在性探测）。

响应字段暴露（13-A-06）
-----------------------
普通成员只拿到任务运行态字段；`tenant_id` / `idempotency_key` / `lease_holder` /
`last_error` 属诊断字段，仅管理/监控角色可见，且 `last_error` 仍经过脱敏（连接串、
token、密码类片段一律替换）与长度截断。
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.exceptions import ErrorCode, forbidden, unauthorized
from app.core.logging import get_logger
from app.middleware.auth import AuthPrincipal
from app.services.authorization import WorkspacePrincipal
from app.services.task_authorization import (
    MONITORING_ROLES,
    TaskScope,
    assert_read,
    assert_write,
    build_scope,
    can_read,
    can_write,
    is_kb_scoped,
    is_monitoring,
)

logger = get_logger(__name__)


def get_app_settings(request: Request) -> Settings:
    """服务端配置的唯一注入源（`request.app.state.settings`）。

    **13-A-03**：任何依赖都不得把 `Settings` 声明成带默认值的普通参数
    （`settings: Settings = None`），否则 FastAPI 会将其解释为请求参数/请求体，
    使客户端数据有机会影响 `auth_enabled`、会话工厂与权限判定。
    """
    return request.app.state.settings


def get_started_at(request: Request) -> datetime:
    started_at = getattr(request.app.state, "started_at", None)
    return started_at or datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# 13-A：principal 依赖
# ---------------------------------------------------------------------------
def get_task_principal(request: Request) -> AuthPrincipal:
    """读取中间件写入的可信认证主体；缺失 -> 401（统一信封）。

    注意：仅当 `settings.auth_enabled` 时中间件才写 state；未启用认证的部署
    （本批隔离默认）走"无主体"分支，端点按 fail-closed 处理（见 get_workspace_principal）。
    """
    principal = getattr(request.state, "auth_principal", None)
    if principal is None:
        raise unauthorized("Unauthorized: missing authentication")
    return principal


async def get_workspace_principal(
    request: Request,
    settings: Settings = Depends(get_app_settings),
) -> WorkspacePrincipal:
    """把 AuthPrincipal 桥接为 M1 WorkspacePrincipal（成员/角色/状态来自 overlay DB）。

    **13-A-03**：`settings` 通过 `Depends(get_app_settings)` 从
    `request.app.state.settings` 显式注入（服务端可信来源），不再使用
    `settings: Settings = None` 这种未声明依赖的默认值 —— 未声明 `Depends` 的复合类型
    参数会被 FastAPI 当作**请求参数/请求体**处理，存在被客户端数据影响的风险
    （认证开关、会话工厂、权限判定都可能被干扰）。

    默认拒绝：非成员 / 已禁用 / 工作空间不匹配 / 角色非法 -> 401 或 403（由桥接层抛出）。
    认证未启用（auth_enabled=False）时同样 fail-closed 401，避免"无认证部署"意外
    变成"无授权放行"。
    """
    if not getattr(settings, "auth_enabled", False):
        raise unauthorized("Unauthorized: authentication is disabled")
    principal = getattr(request.state, "auth_principal", None)
    if principal is None:
        raise unauthorized("Unauthorized: missing authentication")

    cached = getattr(request.state, "workspace_principal", None)
    if cached is not None:
        return cached

    from app.db.session import get_session_factory
    from app.services.principal_resolver import build_workspace_principal

    factory = get_session_factory(settings)
    if factory is None:
        from app.core.exceptions import service_unavailable

        raise service_unavailable("服务暂时不可用")
    async with factory() as session:
        ws = await build_workspace_principal(principal, session)
    return ws


def require_workspace_member(principal: WorkspacePrincipal) -> None:
    """成员必须 active（overlay 成员状态）；否则 403。"""
    if not principal.member_active:
        raise forbidden("Forbidden: member is not active")


def require_monitoring_role(principal: WorkspacePrincipal) -> None:
    """监控端点门禁：owner/admin（对齐 M1 AUDIT_VIEW 持有者）。"""
    require_workspace_member(principal)
    if principal.role not in MONITORING_ROLES:
        raise forbidden("Forbidden: insufficient role for monitoring endpoints")


# ---------------------------------------------------------------------------
# 13-A：任务资源授权（**统一委派** app/services/task_authorization）
# ---------------------------------------------------------------------------
# 说明：判定规则集中在 task_authorization（列表 SQL 与详情/写操作同口径）。
# 本层只做依赖注入与"调用意图 -> 策略函数"的映射，不再各自实现一套规则
# （13-A-02 修正：避免列表过滤与详情判定漂移）。
KB_TASK_TYPE_PREFIX = "kb:"


async def build_task_scope(
    session: AsyncSession, principal: WorkspacePrincipal
) -> TaskScope:
    """服务端构建调用人的任务范围（tenant 来自工作空间行，客户端不可指定）。"""
    require_workspace_member(principal)
    return await build_scope(session, principal)


is_kb_scoped_task = is_kb_scoped


async def readable_task_filter(
    session: AsyncSession, principal: WorkspacePrincipal
) -> set[str] | None:
    """[兼容保留] 可读 KB 集合：None 表示不限（监控角色）。

    新代码请直接使用 `build_task_scope()` + `TaskScope`（本函数仅为既有调用点保留）。
    """
    scope = await build_task_scope(session, principal)
    return set(scope.allowed_kb_ids) if scope.allowed_kb_ids is not None else None


async def assert_task_readable(
    session: AsyncSession, principal: WorkspacePrincipal, task: Any
) -> None:
    """单任务读授权（委派策略模块；KB 越权 -> 404，系统任务角色不足 -> 403）。"""
    scope = await build_task_scope(session, principal)
    assert_read(scope, task)


async def assert_task_writable(
    session: AsyncSession, principal: WorkspacePrincipal, task: Any
) -> None:
    """单任务写授权（委派策略模块；有读无权写 -> 403，无读 -> 404）。"""
    scope = await build_task_scope(session, principal)
    assert_write(scope, task)


# ---------------------------------------------------------------------------
# 13-A-06：响应字段暴露矩阵
# ---------------------------------------------------------------------------
# 普通成员（owner/admin 之外）可见字段：任务运行态，不含任何诊断/内部标识。
MEMBER_TASK_FIELDS: tuple[str, ...] = (
    "task_id",
    "task_type",
    "status",
    "attempt",
    "max_attempts",
    "resource_id",
    "scheduled_at",
    "started_at",
    "finished_at",
    "created_at",
    "updated_at",
    "has_error",
)

# 仅管理/监控角色可见的诊断字段（last_error 仍脱敏 + 截断）。
PRIVILEGED_TASK_FIELDS: tuple[str, ...] = (
    "tenant_id",
    "idempotency_key",
    "lease_holder",
    "last_error",
)

# 内部运行细节里可能夹带连接串/凭证的片段 -> 一律替换
_REDACT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\b(?:password|passwd|pwd|secret|token|api[_-]?key|credential)\s*[=:]\s*\S+"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-+/=]+"),
    re.compile(r"(?i)\b(?:postgres(?:ql)?(?:\+\w+)?|mysql|redis|amqp|mongodb)://\S+"),
    re.compile(r"(?i)\b[A-Za-z0-9._\-]{2,}:[^\s@/]{3,}@[A-Za-z0-9.\-]+"),
)

_MAX_ERROR_CHARS = 400


def redact_task_error(text: str | None) -> str | None:
    """诊断字段脱敏：替换凭证类片段，压平换行，截断到 400 字符。"""
    if not text:
        return None
    out = str(text)
    for pattern in _REDACT_PATTERNS:
        out = pattern.sub("***", out)
    out = " ".join(out.split())
    if len(out) > _MAX_ERROR_CHARS:
        out = out[:_MAX_ERROR_CHARS] + "…"
    return out


def _iso(value: Any) -> str | None:
    return value.isoformat() if isinstance(value, datetime) else None


def task_response(task: Any, *, scope: TaskScope) -> dict[str, Any]:
    """任务响应序列化（唯一入口：列表 / 详情 / cancel / replay 共用）。

    - 普通成员：`MEMBER_TASK_FIELDS`，`last_error` 只以布尔 `has_error` 呈现；
    - owner/admin（监控角色）：追加 `PRIVILEGED_TASK_FIELDS`，`last_error` 脱敏后返回。
    """
    privileged = bool(scope.privileged)
    payload: dict[str, Any] = {
        "task_id": task.task_id,
        "task_type": task.task_type,
        "status": task.status,
        "attempt": task.attempt,
        "max_attempts": task.max_attempts,
        "resource_id": task.resource_id,
        "scheduled_at": _iso(task.scheduled_at),
        "started_at": _iso(task.started_at),
        "finished_at": _iso(task.finished_at),
        "created_at": _iso(task.created_at),
        "updated_at": _iso(task.updated_at),
        "has_error": bool(getattr(task, "last_error", None)),
    }
    if privileged:
        payload["tenant_id"] = task.tenant_id
        payload["idempotency_key"] = task.idempotency_key
        payload["lease_holder"] = task.lease_holder
        payload["last_error"] = redact_task_error(getattr(task, "last_error", None))
    return payload


__all__ = [
    "KB_TASK_TYPE_PREFIX",
    "MEMBER_TASK_FIELDS",
    "MONITORING_ROLES",
    "PRIVILEGED_TASK_FIELDS",
    "TaskScope",
    "assert_task_readable",
    "assert_task_writable",
    "build_task_scope",
    "can_read",
    "can_write",
    "get_app_settings",
    "get_started_at",
    "get_task_principal",
    "get_workspace_principal",
    "is_kb_scoped_task",
    "is_monitoring",
    "readable_task_filter",
    "redact_task_error",
    "require_monitoring_role",
    "require_workspace_member",
    "task_response",
    "ErrorCode",
]