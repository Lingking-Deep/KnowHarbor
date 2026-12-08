"""阶段 2 依赖连通性诊断（**只读**，不写任何数据）。

在容器内运行：
    docker exec WeKnora-backend-python python scripts/diag_dependencies.py

在宿主机 venv 运行（未配置依赖时各项显示 not_configured）：
    .venv\\Scripts\\python.exe scripts\\diag_dependencies.py

只读保证：
- PostgreSQL：仅 SELECT / SHOW（版本、库名、schema、表数量、扩展列表）；
- Redis：仅 PING / INFO / DBSIZE（不写、不删、不建队列）；
- Go 服务：仅 GET /health 与 1 个只读 API 的状态码探测（不带凭证）。
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from sqlalchemy import text  # noqa: E402

from app.clients.knowharbor_go import probe_upstream_api  # noqa: E402
from app.core.config import Settings, get_settings  # noqa: E402
from app.db.redis import dispose_redis, get_redis  # noqa: E402
from app.db.session import (  # noqa: E402
    database_descriptor,
    dispose_engine,
    get_engine,
    mask_database_url,
    resolve_database_url,
)


async def _probe_postgres(settings: Settings) -> dict[str, Any]:
    url = resolve_database_url(settings)
    if url is None:
        return {"status": "not_configured"}
    engine = get_engine(settings)
    assert engine is not None  # url 非空时必有 engine
    result: dict[str, Any] = {
        "status": "ok",
        "target": database_descriptor(settings),
        "masked_url": mask_database_url(url),
    }
    async with engine.connect() as connection:
        version = (await connection.execute(text("SELECT version()"))).scalar_one()
        database = (await connection.execute(text("SELECT current_database()"))).scalar_one()
        schema = (await connection.execute(text("SELECT current_schema()"))).scalar_one()
        table_count = (
            await connection.execute(
                text(
                    "SELECT count(*) FROM information_schema.tables "
                    "WHERE table_schema = 'public' AND table_type = 'BASE TABLE'"
                )
            )
        ).scalar_one()
        extensions = (
            await connection.execute(
                text("SELECT extname, extversion FROM pg_extension ORDER BY extname")
            )
        ).all()
        # 只读：确认关键表存在（不读业务数据内容）
        key_tables = (
            await connection.execute(
                text("SELECT to_regclass('public.users'), to_regclass('public.knowledge_bases'), "
                "to_regclass('public.chunks'), to_regclass('public.embeddings'), "
                "to_regclass('public.sessions'), to_regclass('public.messages'), "
                "to_regclass('public.models')")
            )
        ).one()
    result.update(
        {
            "server_version": str(version).split(",")[0],
            "current_database": database,
            "current_schema": schema,
            "public_table_count": int(table_count),
            "extensions": {name: ver for name, ver in extensions},
            "key_tables_present": {
                "users": key_tables[0] is not None,
                "knowledge_bases": key_tables[1] is not None,
                "chunks": key_tables[2] is not None,
                "embeddings": key_tables[3] is not None,
                "sessions": key_tables[4] is not None,
                "messages": key_tables[5] is not None,
                "models": key_tables[6] is not None,
            },
        }
    )
    return result


async def _probe_redis(settings: Settings) -> dict[str, Any]:
    if not settings.redis_configured:
        return {"status": "not_configured"}
    client = get_redis(settings)
    if client is None:  # pragma: no cover
        return {"status": "not_configured"}
    pong = await client.ping()
    info = await client.info(section="server")
    dbsize = await client.dbsize()
    return {
        "status": "ok" if pong else "error",
        "ping": bool(pong),
        "target": {"host": settings.redis_host, "port": settings.redis_port, "db": settings.redis_db},
        "redis_version": info.get("redis_version"),
        "dbsize": int(dbsize),
    }


async def main() -> int:
    settings = get_settings()
    report: dict[str, Any] = {
        "service": settings.app_name,
        "version": settings.app_version,
        "environment": settings.environment,
        "config": {
            "database_configured": settings.database_configured,
            "redis_configured": settings.redis_configured,
            "upstream_configured": settings.upstream_configured,
            "database_target": database_descriptor(settings),
            "upstream_base_url": settings.upstream_base_url,
        },
        "postgres": {},
        "redis": {},
        "weknora_go": {},
    }
    try:
        report["postgres"] = await _probe_postgres(settings)
    except Exception as exc:  # noqa: BLE001
        report["postgres"] = {"status": "error", "error": type(exc).__name__}
    try:
        report["redis"] = await _probe_redis(settings)
    except Exception as exc:  # noqa: BLE001
        report["redis"] = {"status": "error", "error": type(exc).__name__}
    try:
        report["weknora_go"] = await probe_upstream_api(settings)
    except Exception as exc:  # noqa: BLE001
        report["weknora_go"] = {"reachable": False, "error": type(exc).__name__}

    await dispose_engine()
    await dispose_redis()
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))