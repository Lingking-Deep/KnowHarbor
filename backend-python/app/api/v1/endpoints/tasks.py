"""任务台账查询与管理端点（B2b 异步基础设施）。

提供：
- 任务历史查询（status/task_type 过滤 + 分页，**SQL 层**按调用人可访问资源过滤）；
- 单任务详情；
- 取消 / 重放；
- Prometheus 指标（`/tasks/_metrics` 兼容路径 + 顶层 `/metrics` 由 main 挂载）。

鉴权（M2-08 批次 1 分项 C / 13-A，OD-13 P0-1）
--------------------------------------------
- 认证：`AuthGateMiddleware` 保护 `/api/v1/tasks*`（匿名 -> 401，统一信封）；
- 主体：`app/api/deps.py` 的 `get_workspace_principal`（AuthPrincipal -> WorkspacePrincipal，
  默认拒绝非成员/已禁用/工作空间不匹配）；
- 读：可见性 = 调用人可访问资源集合（KB 任务 -> kb 授权 viewer+；系统任务 -> owner/admin），
  **列表 SQL 与详情判定同口径**；单任务无授权 -> 404 `task not found`（防探测，
  理由见 deps.py 模块注释）；
- 写（cancel/replay）：资源级写权限（KB -> editor+ / owner；系统任务 -> owner/admin），
  且**在同一事务内**先 `SELECT ... FOR UPDATE` 锁行、再授权、再变更（13-A-05 防 TOCTOU）；
- 指标：owner/admin（监控角色）门禁 + 与顶层 `/metrics` 共用的网络白名单（13-A 关联检查）。

13-A-01：列表**不再接受** `tenant_id` 查询参数。查询范围只能来自服务端
`TaskScope.tenant_id`（overlay 工作空间行）；客户端传 `tenant_id` 既不声明也不生效。

13-A-06：响应字段按角色分级（见 `deps.task_response`）：普通成员看不到
`tenant_id` / `idempotency_key` / `lease_holder` / `last_error` 等诊断字段。

指标契约（13-D）：指标名 ∈ `py_tasks_*` ∪ `kb_cleanup_*`；标签名 ∈
{task_type, status, cleanup_item_type, driver}；**禁止**出现
user_id / kb_id / knowledge_id / task_id / resource_id / request_id / tenant_id /
workspace_id / session_id / message_id / document_id 或任何 UUID 形态标签。
标签值必须落在**有界字符集**内（见 `_label_value`），越界值统一折叠为 `other`／`unknown`，
防止高基数与 Prometheus 文本格式被标签内容破坏。
"""

from __future__ import annotations

import re
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from sqlalchemy import func, select, text as sa_text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import (
    build_task_scope,
    get_app_settings,
    get_workspace_principal,
    require_monitoring_role,
    task_response,
)
from app.core.config import Settings
from app.core.exceptions import not_found
from app.core.exceptions import validation_error
from app.api.metrics_guard import client_allowed
from app.core.responses import success_body
from app.db.session import get_session
from app.services.authorization import WorkspacePrincipal
from app.services.task_authorization import TaskScope, assert_read, assert_write
from app.tasks.metrics import METRICS
from app.tasks.models import PyTaskRun
from app.tasks.repository import TaskRepository
from app.tasks.service import TaskService
from app.tasks.states import TaskStatus

router = APIRouter(prefix="/tasks", tags=["异步任务"])


async def _session(settings: Settings = Depends(get_app_settings)):
    async for s in get_session(settings):
        yield s


# ---------------------------------------------------------------------------
# 指标标签：有界值域（13-D / 13-A 关联检查）
# ---------------------------------------------------------------------------
# 允许的标签字符集：只放行 Prometheus label value 中"无需转义"的安全子集。
_LABEL_VALUE_RE = re.compile(r"^[a-z0-9][a-z0-9:_.\-]{0,63}$")
_STATUS_LABEL_RE = re.compile(r"^[a-z_]{1,40}$")
# UUID 形态一律禁止出现在标签值中（高基数风险，且不可能是合法 task_type）
_UUID_LABEL_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)
_CLEANUP_TYPE_ALLOWED = frozenset({"vector", "graph"})


def _label_value(value: Any, *, default: str = "other") -> str:
    """把任意标签取值折叠到有界安全集。

    越界（含引号/反斜杠/换行/空白/大写/超长/UUID/任意业务 ID）一律折叠为 `default`，
    既防高基数也防 Prometheus 文本格式被注入内容破坏。
    """
    text = str(value or "").strip().lower()
    if _UUID_LABEL_RE.match(text):
        return default
    if not _LABEL_VALUE_RE.match(text):
        return default
    return text


def _status_label(value: Any) -> str:
    text = str(value or "").strip().lower()
    if not _STATUS_LABEL_RE.match(text):
        return "unknown"
    return text


def _cleanup_type_label(value: Any) -> str:
    text = str(value or "").strip().lower()
    return text if text in _CLEANUP_TYPE_ALLOWED else "other"


def _escape_label(value: str) -> str:
    """Prometheus label value 转义（纵深防御：即使值域收紧仍按规范转义一次）。"""
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


# ---------------------------------------------------------------------------
# 13-D：指标渲染（注册顺序关键 —— 必须先于 `/{task_id}`）
# ---------------------------------------------------------------------------
async def _task_counts_by_type_status(session: AsyncSession) -> list[tuple[str, str, int]]:
    """任务计数（按 task_type × status）。"""
    stmt = (
        select(PyTaskRun.task_type, PyTaskRun.status, func.count())
        .group_by(PyTaskRun.task_type, PyTaskRun.status)
        .order_by(PyTaskRun.task_type, PyTaskRun.status)
    )
    rows = (await session.execute(stmt)).all()
    return [(str(t), str(s), int(n)) for t, s, n in rows]


_CLEANUP_STATE_TO_METRIC = {
    "done": "kb_cleanup_items_done",
    "skipped": "kb_cleanup_items_skipped",
    "blocked": "kb_cleanup_items_blocked",
}

# 清理项类型 -> driver 标签（有界枚举，绝不使用业务 ID）
_CLEANUP_DRIVER = {
    "vector": "postgres",
    "graph": "neo4j",
}


async def _cleanup_counts(session: AsyncSession) -> list[tuple[str, str, int]]:
    """清理项计数（cleanup_item_type × state）。表不存在时返回空（fail-soft）。"""
    try:
        rows = (
            await session.execute(
                sa_text(
                    "SELECT item_type, state, count(*) AS n FROM kb_delete_cleanup_items "
                    "GROUP BY item_type, state ORDER BY item_type, state"
                )
            )
        ).mappings().all()
    except Exception:  # noqa: BLE001 - 未迁移库：指标缺项但不报错
        return []
    return [(str(r["item_type"]), str(r["state"]), int(r["n"])) for r in rows]


def _render_metrics_text(
    *,
    task_rows: list[tuple[str, str, int]],
    cleanup_rows: list[tuple[str, str, int]],
) -> str:
    """生成 Prometheus text/plain 0.0.4（标签名/值域严格限定）。"""
    lines: list[str] = []

    # --- py_tasks_*：按 task_type / status 卷标（有界枚举） ---
    by_status: dict[str, int] = {}
    by_type: dict[str, int] = {}
    for raw_type, raw_status, n in task_rows:
        status = _status_label(raw_status)
        by_status[status] = by_status.get(status, 0) + n
        task_type = _label_value(raw_type)
        by_type[task_type] = by_type.get(task_type, 0) + n

    lines.append("# HELP py_tasks_total 任务台账计数（按 task_type 与 status 聚合）")
    lines.append("# TYPE py_tasks_total gauge")
    for task_type in sorted(by_type):
        lines.append(
            f'py_tasks{{task_type="{_escape_label(task_type)}"}} {by_type[task_type]}'
        )

    status_metrics = {
        "queued": "py_tasks_queued",
        "running": "py_tasks_running",
        "retrying": "py_tasks_retrying",
        "succeeded": "py_tasks_succeeded",
        "succeeded_with_warnings": "py_tasks_succeeded_with_warnings",
        "failed": "py_tasks_failed",
        "blocked": "py_tasks_blocked",
        "unknown": "py_tasks_unknown",
        "cancelled": "py_tasks_cancelled",
        "created": "py_tasks_created",
    }
    for status_key, metric in sorted(status_metrics.items()):
        lines.append(f"# TYPE {metric} gauge")
        # status 卷标固定为 status_key 本身（闭合枚举，不含业务数据）
        lines.append(f'{metric}{{status="{status_key}"}} {by_status.get(status_key, 0)}')

    # 兼容既有无标签形态（历史抓取规则依赖裸指标名）
    for status_key, metric in sorted(status_metrics.items()):
        lines.append(f"{metric}_total {by_status.get(status_key, 0)}")

    lines.append("# TYPE py_tasks_backlog gauge")
    lines.append(
        f'py_tasks_backlog {by_status.get("queued", 0) + by_status.get("retrying", 0)}'
    )

    # --- kb_cleanup_*：按 cleanup_item_type / driver 卷标 ---
    if cleanup_rows:
        total_by_type: dict[str, int] = {}
        state_rows: list[tuple[str, str, str, int]] = []
        for raw_type, state, n in cleanup_rows:
            item_type = _cleanup_type_label(raw_type)
            total_by_type[item_type] = total_by_type.get(item_type, 0) + n
            state_rows.append((item_type, state, _CLEANUP_DRIVER.get(item_type, "unknown"), n))

        lines.append("# TYPE kb_cleanup_items_total gauge")
        for item_type in sorted(total_by_type):
            driver = _CLEANUP_DRIVER.get(item_type, "unknown")
            lines.append(
                f'kb_cleanup_items_total{{cleanup_item_type="{_escape_label(item_type)}",'
                f'driver="{driver}"}} {total_by_type[item_type]}'
            )
        for item_type, state, driver, n in sorted(state_rows):
            metric = _CLEANUP_STATE_TO_METRIC.get(state)
            if metric is None:
                continue
            if not any(line.startswith(f"# TYPE {metric} ") for line in lines):
                lines.append(f"# TYPE {metric} gauge")
            lines.append(
                f'{metric}{{cleanup_item_type="{_escape_label(item_type)}",driver="{driver}"}} {n}'
            )

    # --- 进程级计数器（入队/成功/失败/重试/死信/回收；无标签，避免高基数） ---
    for name, value in sorted(METRICS._counters.items()):  # noqa: SLF001 - 同类内部访问
        if not (name.startswith("py_tasks_") or name.startswith("kb_cleanup_")):
            continue
        lines.append(f"# TYPE {name}_total counter")
        lines.append(f"{name}_total {int(value) if float(value).is_integer() else value}")

    return "\n".join(lines) + "\n"


async def render_metrics(session: AsyncSession) -> str:
    """统一指标渲染入口（顶层 `/metrics` 与本路由 `_metrics` 共用）。"""
    return _render_metrics_text(
        task_rows=await _task_counts_by_type_status(session),
        cleanup_rows=await _cleanup_counts(session),
    )


@router.get("/_metrics", summary="Prometheus 指标（文本格式；监控角色门禁）")
async def metrics(
    request: Request,
    session: AsyncSession = Depends(_session),
    settings: Settings = Depends(get_app_settings),
    principal: WorkspacePrincipal = Depends(get_workspace_principal),
) -> Any:
    """渲染任务/清理项指标。

    13-A：与顶层 `/metrics` **一致的两道门**：
      ① 网络白名单（`metrics_allowed_networks`，公网来源 -> 404，不返回内容）；
      ② 监控角色门禁（owner/admin），非监控角色 -> 403。
    顶层 `/metrics` 的第二道门是可选 Bearer `<metrics_token>`（Prometheus 抓取场景），
    身份模型不同但网络策略同源（`app/api/metrics_guard.py`）。
    13-D：本路由**必须在 `/{task_id}` 之前注册**（见文件末尾注册顺序说明）。
    """
    client_host = request.client.host if request.client else None
    if not client_allowed(settings, client_host):
        # 与顶层 /metrics 的拒绝形态一致：公网来源 -> 404（不暴露路由/内容）
        return JSONResponse(
            status_code=404,
            content={"success": False, "error": {"code": 1003, "message": "Not Found"}},
        )
    require_monitoring_role(principal)
    body = await render_metrics(session)
    return PlainTextResponse(body, media_type="text/plain; version=0.0.4")


# ---------------------------------------------------------------------------
# 集合/单任务端点
# ---------------------------------------------------------------------------
def _parse_status(status: str | None) -> TaskStatus | None:
    """状态过滤参数校验：非法值 -> 422（明确 4xx，而非 500）。"""
    if status is None or status == "":
        return None
    try:
        return TaskStatus(status)
    except ValueError:
        allowed = ", ".join(s.value for s in TaskStatus)
        raise validation_error(
            f"invalid status: {status!r} (allowed: {allowed})",
            details={"parameter": "status", "allowed": [s.value for s in TaskStatus]},
        ) from None


@router.get("", summary="任务历史查询")
async def list_tasks(
    session: AsyncSession = Depends(_session),
    settings: Settings = Depends(get_app_settings),
    principal: WorkspacePrincipal = Depends(get_workspace_principal),
    status: str | None = Query(default=None, description="任务状态过滤（TaskStatus 枚举值）"),
    task_type: str | None = Query(
        default=None,
        max_length=64,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9:_.\-]{0,63}$",
        description="任务类型过滤（精确匹配，如 kb:delete / py_test:echo）",
    ),
    limit: int = Query(default=100, ge=1, le=500, description="分页大小（1-500）"),
    offset: int = Query(default=0, ge=0, description="分页偏移（>=0）"),
) -> dict:
    """任务历史查询（可见性、计数与分页在**同一 SQL** 中完成）。

    13-A-01：**没有** `tenant_id` 查询参数；查询范围只来自服务端 `TaskScope`。
    13-A-02：可见性规则与详情/取消/重试同源（`TaskScope`）。
    13-A-04：先过滤 -> 再计数 -> 再分页，`total` 只统计当前调用人可见任务。
    """
    scope: TaskScope = await build_task_scope(session, principal)
    status_enum = _parse_status(status)

    repo = TaskRepository(session)
    rows, total = await repo.list_tasks_scoped(
        tenant_id=scope.tenant_id,
        allowed_kb_ids=scope.allowed_kb_ids,
        include_system=scope.include_system,
        status=status_enum,
        task_type=task_type,
        limit=limit,
        offset=offset,
    )
    items = [task_response(t, scope=scope) for t in rows]
    return success_body(
        {
            "items": items,
            "count": len(items),
            "total": total,
            "limit": limit,
            "offset": offset,
            "has_more": (offset + len(items)) < total,
        }
    )


@router.get("/{task_id}", summary="单任务详情")
async def get_task(
    task_id: str,
    session: AsyncSession = Depends(_session),
    settings: Settings = Depends(get_app_settings),
    principal: WorkspacePrincipal = Depends(get_workspace_principal),
) -> dict:
    repo = TaskRepository(session)
    scope = await build_task_scope(session, principal)
    task = await repo.get_by_id(task_id)
    if task is None:
        raise not_found("task not found")
    # 13-A-02：与列表同口径（同一 TaskScope / 同一 assert_read）
    assert_read(scope, task)
    return success_body(task_response(task, scope=scope))


async def _locked_task_or_none(repo: TaskRepository, task_id: str) -> PyTaskRun | None:
    """在当前事务内锁定任务行（`SELECT ... FOR UPDATE`）。"""
    return await repo.get_by_id_for_update(task_id)


async def _commit_if_open(session: AsyncSession) -> None:
    """提交当前事务（同时释放 FOR UPDATE 行锁）；服务层已提交时为空操作。"""
    if session.in_transaction():
        await session.commit()


@router.post("/{task_id}/cancel", summary="取消任务（仅未启动）")
async def cancel_task(
    task_id: str,
    session: AsyncSession = Depends(_session),
    settings: Settings = Depends(get_app_settings),
    principal: WorkspacePrincipal = Depends(get_workspace_principal),
) -> dict:
    """取消任务。

    13-A-05：`锁行 -> 授权 -> 变更 -> 提交` 全部在同一事务内完成：
    - `SELECT ... FOR UPDATE` 阻止并发修改 `resource_id` / 归属；
    - 授权基于**锁定后**的行（不是请求开始时的旧读），撤销的 KB 授权立即生效；
    - 服务层状态机校验在同一事务内进行，非法转移不会静默改写台账。
    """
    repo = TaskRepository(session)
    service = TaskService(repo, settings)

    task = await _locked_task_or_none(repo, task_id)
    if task is None:
        raise not_found("task not found")
    # 授权上下文在**锁定之后**构建：成员/KB 授权的撤销若已提交，此处即可见。
    scope = await build_task_scope(session, principal)
    assert_write(scope, task)

    updated = await service.cancel(task_id)
    await _commit_if_open(session)
    if updated is None:
        raise not_found("task not found")
    return success_body(task_response(updated, scope=scope))


@router.post("/{task_id}/replay", summary="人工重放（终态任务重入队）")
async def replay_task(
    task_id: str,
    session: AsyncSession = Depends(_session),
    settings: Settings = Depends(get_app_settings),
    principal: WorkspacePrincipal = Depends(get_workspace_principal),
) -> dict:
    """人工重放（13-A-05：与 cancel 同款「锁行 -> 授权 -> 变更」时序）。"""
    repo = TaskRepository(session)
    service = TaskService(repo, settings)

    task = await _locked_task_or_none(repo, task_id)
    if task is None:
        raise not_found("task not found")
    scope = await build_task_scope(session, principal)
    assert_write(scope, task)

    updated = await service.replay(task_id)
    await _commit_if_open(session)
    if updated is None:
        raise not_found("task not found")
    return success_body(task_response(updated, scope=scope))


# ---------------------------------------------------------------------------
# 路由注册顺序（13-D 阻断项修复，勿调整）
# ---------------------------------------------------------------------------
# FastAPI/Starlette 按**注册顺序**匹配；`/{task_id}` 是路径参数，会吞掉静态
# 子路径 `/_metrics`。因此 `_metrics` 必须先于 `/{task_id}` 注册 —— 上面
# `@router.get("/_metrics")` 已位于 `@router.get("/{task_id}")` 之前。
# 该顺序由 tests/integration/e2e_batch1_C_od13.py::C-T4 做注册序断言 + curl 实测。