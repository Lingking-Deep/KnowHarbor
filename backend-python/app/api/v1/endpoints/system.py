"""系统信息接口：服务元数据 + Python/Go 职责清单。"""

from __future__ import annotations

import platform
import sys
from datetime import datetime, timezone

from fastapi import APIRouter, Depends

from app.api.deps import get_app_settings, get_started_at
from app.core.config import Settings
from app.core.ownership import CAPABILITIES
from app.core.responses import success_body
from app.db.session import database_descriptor
from app.schemas.common import ApiEnvelope
from app.schemas.system import CapabilityInfo, SystemInfo

router = APIRouter(prefix="/system", tags=["系统"])


@router.get(
    "/info",
    response_model=ApiEnvelope[SystemInfo],
    summary="系统信息与职责清单",
    description=(
        "返回 Python 服务自身信息，以及 Python/契约层的职责划分状态："
        "implemented_python（已由 Python 实现）、planned_python（计划由 Python 实现）、"
        "depends_on_go（当前仍由 Go 提供）、not_implemented（两边都还没有）。"
        "不返回任何密钥或完整连接串。"
    ),
)
async def system_info(
    settings: Settings = Depends(get_app_settings),
    started_at: datetime = Depends(get_started_at),
) -> dict:
    now = datetime.now(timezone.utc)
    uptime_seconds = max((now - started_at).total_seconds(), 0.0)
    capabilities = [CapabilityInfo(**item) for item in CAPABILITIES]

    db_descriptor = database_descriptor(settings)
    database_target = (
        f"{db_descriptor['host']}:{db_descriptor['port']}/{db_descriptor['database']}"
        if db_descriptor["configured"]
        else None
    )

    payload = SystemInfo(
        service=settings.app_name,
        version=settings.app_version,
        environment=settings.environment,
        python_version=sys.version.split()[0],
        platform=f"{platform.system()}-{platform.machine()}",
        started_at=started_at.isoformat(),
        uptime_seconds=round(uptime_seconds, 3),
        api_prefix=settings.api_v1_prefix,
        docs_url=f"/docs" if settings.docs_enabled else None,
        openapi_url="/openapi.json",
        database_configured=settings.database_configured,
        redis_configured=settings.redis_configured,
        upstream_configured=settings.upstream_configured,
        database_target=database_target,
        upstream_base_url=settings.upstream_base_url,
        capabilities=capabilities,
    )
    return success_body(payload.model_dump())