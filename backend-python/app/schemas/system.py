"""系统信息与职责清单模型。"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from app.core.ownership import CapabilityStatus


class CapabilityInfo(BaseModel):
    key: str
    status: CapabilityStatus
    owner: Literal["python", "go", "none"]
    note: str


class SystemInfo(BaseModel):
    service: str
    version: str
    environment: str
    python_version: str
    platform: str
    started_at: str
    uptime_seconds: float
    api_prefix: str
    docs_url: str | None
    openapi_url: str
    database_configured: bool
    redis_configured: bool = False
    upstream_configured: bool
    database_target: str | None = None
    upstream_base_url: str | None = None
    capabilities: list[CapabilityInfo] = Field(default_factory=list)