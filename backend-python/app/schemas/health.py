"""健康检查相关响应模型。

语义分层（工作包 E：与契约解耦）：
- `HealthStatus`：存活（liveness），不依赖任何外部组件；
- `ReadinessStatus`：就绪（readiness），**只**包含 Python 自身必需的核心依赖
  （PostgreSQL、Redis）；任一核心依赖 `error` 则 503；
- `DependencyReport`：依赖全量视图（含 Go 兼容依赖），永远 200，供运维观察，
  不参与就绪判定——避免非核心兼容服务异常把 Python 判死。
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class HealthStatus(BaseModel):
    status: Literal["ok"] = "ok"
    service: str
    version: str
    environment: str


class DependencyStatus(BaseModel):
    """单个依赖状态。

    `required=True` 表示该依赖属于 Python 核心依赖（影响 readiness）；
    `required=False` 表示兼容/外部依赖（只暴露状态，不影响 readiness）。
    """

    name: str
    status: Literal["ok", "not_configured", "error"]
    required: bool = True
    latency_ms: float | None = None
    message: str | None = None


class ReadinessStatus(BaseModel):
    status: Literal["ready", "degraded"]
    service: str
    version: str
    dependencies: list[DependencyStatus] = Field(default_factory=list)


class DependencyReport(BaseModel):
    """依赖全量视图：核心依赖 + 兼容依赖（不影响 HTTP 状态码）。"""

    status: Literal["ok", "degraded"]
    service: str
    version: str
    # 核心依赖（与 readiness 同一组）
    core: list[DependencyStatus] = Field(default_factory=list)
    # 兼容/外部依赖（如 WeKnora Go）：异常只记录，不参与判定
    compat: list[DependencyStatus] = Field(default_factory=list)
