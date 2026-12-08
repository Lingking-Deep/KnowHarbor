"""健康检查接口（工作包 E：Python 自身健康与兼容依赖解耦）。

三层语义，互不越界：

1. `GET /health`（liveness）：进程存活即 200。**不访问**数据库/Redis/Go——
   依赖故障不得被误判为进程死亡（容器 restart / K8s liveness 依赖此语义）。
2. `GET /health/ready`（readiness）：只探测 **Python 自身必需的核心依赖**
   （PostgreSQL 只读 `SELECT 1`；Redis 仅在 `redis_enabled` 时探测）。
   核心依赖 `error` -> 503 degraded；`not_configured` 视为「未启用」，不判失败。
   **不再包含 Go**：Go 是否存活与本进程能否提供已迁移业务无关。
3. `GET /health/dependencies`：依赖全量视图（core + compat），**永远 200**。
   - `core[]`：与 readiness 同组（`required=true`）；
   - `compat[]`：外部兼容依赖（`required=false`，当前为 WeKnora Go）。
   Go 异常只体现为 compat 的 `error`，不改变 readiness，也不掩盖核心依赖故障。

未迁移业务（检索/RAG/文档解析等）仍由 Go 提供，因此 **Go 不可用时 Python 的既有
KB 删除/成员业务仍可用，但整体产品功能不完整**——该事实由 `compat` 段显式暴露，
不得用"readiness 200"掩盖。
"""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Depends, Response

from app.api.deps import get_app_settings
from app.clients.knowharbor_go import check_upstream
from app.core.config import Settings
from app.core.responses import success_body
from app.db.redis import check_redis
from app.db.session import check_database
from app.schemas.common import ApiEnvelope, ErrorEnvelope
from app.schemas.health import (
    DependencyReport,
    DependencyStatus,
    HealthStatus,
    ReadinessStatus,
)

router = APIRouter(prefix="/health", tags=["健康检查"])

# `ok` 与 `not_configured` 均视为「未失败」：后者表示该依赖未启用（如 Redis 关闭）
_HEALTHY_STATUSES = ("ok", "not_configured")


async def _core_checks(settings: Settings) -> list[dict[str, Any]]:
    """核心依赖探测（readiness 的唯一输入源）。"""
    results = await asyncio.gather(check_database(settings), check_redis(settings))
    return [dict(item) for item in results]


def _is_healthy(items: list[dict[str, Any]]) -> bool:
    return all(item.get("status") in _HEALTHY_STATUSES for item in items)


@router.get(
    "",
    response_model=ApiEnvelope[HealthStatus],
    summary="存活检查（liveness）",
    description="进程存活即返回 200。不访问数据库/Redis/Go，避免把依赖故障误判为进程死亡。",
)
async def liveness(settings: Settings = Depends(get_app_settings)) -> dict:
    payload = HealthStatus(
        status="ok",
        service=settings.app_name,
        version=settings.app_version,
        environment=settings.environment,
    )
    return success_body(payload.model_dump())


@router.get(
    "/ready",
    response_model=ApiEnvelope[ReadinessStatus],
    responses={503: {"model": ErrorEnvelope, "description": "核心依赖不可用（degraded）"}},
    summary="就绪检查（readiness）",
    description=(
        "只探测 Python 自身必需的核心依赖：PostgreSQL（只读 SELECT 1）、"
        "Redis（仅 redis_enabled 时只读 PING）。**不探测 Go**。"
        "核心依赖 error -> 503 degraded；not_configured 表示该依赖未启用，不判失败。"
    ),
)
async def readiness(
    response: Response,
    settings: Settings = Depends(get_app_settings),
) -> dict:
    core_items = await _core_checks(settings)
    dependencies = [DependencyStatus(required=True, **item) for item in core_items]

    healthy = _is_healthy(core_items)
    if not healthy:
        response.status_code = 503

    payload = ReadinessStatus(
        status="ready" if healthy else "degraded",
        service=settings.app_name,
        version=settings.app_version,
        dependencies=dependencies,
    )
    return success_body(payload.model_dump())


@router.get(
    "/dependencies",
    response_model=ApiEnvelope[DependencyReport],
    summary="依赖全量视图（含兼容依赖，永远 200）",
    description=(
        "返回 core（PostgreSQL/Redis，required=true）与 compat（WeKnora Go，required=false）。"
        "该端点为观测用途，不返回 503：非核心兼容服务异常不得把 Python 判死，"
        "核心依赖异常在 status 字段体现为 degraded。"
    ),
)
async def dependencies(
    settings: Settings = Depends(get_app_settings),
) -> dict:
    core_raw, compat_raw = await asyncio.gather(
        _core_checks(settings),
        _compat_checks(settings),
    )
    core = [DependencyStatus(required=True, **item) for item in core_raw]
    compat = [DependencyStatus(required=False, **item) for item in compat_raw]

    payload = DependencyReport(
        status="ok" if _is_healthy(core_raw) else "degraded",
        service=settings.app_name,
        version=settings.app_version,
        core=core,
        compat=compat,
    )
    return success_body(payload.model_dump())


async def _compat_checks(settings: Settings) -> list[dict[str, Any]]:
    """兼容依赖探测（当前：WeKnora Go）。异常只影响 compat 段。"""
    raw = await check_upstream(settings)
    item = dict(raw)
    message = item.get("message")
    if item.get("status") != "ok":
        item["message"] = (
            f"compat dependency unavailable: {message}" if message else "compat dependency unavailable"
        )
    return [item]
