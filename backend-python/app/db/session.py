"""数据库连接（阶段 2：只读探测；不建表、不迁移、不写数据）。

连接串解析顺序：
1. `PYBACKEND_DATABASE_URL`（完整 URL，可含百分号编码）；
2. 离散字段 `PYBACKEND_DATABASE_HOST/PORT/USER/PASSWORD/NAME` ——
   使用 SQLAlchemy `URL.create()` 组装，自动对含 `@`/`#` 等特殊字符的密码做转义，
   避免把密码直接拼进 URL 造成解析错误。

任何日志只输出 `***` 或“是否配置”，不输出密码。
"""

from __future__ import annotations

import time
from typing import Any, AsyncIterator

from fastapi import Depends
from sqlalchemy import text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import Settings, get_settings
from app.core.logging import get_logger

logger = get_logger(__name__)

_engine: AsyncEngine | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None


def resolve_database_url(settings: Settings) -> URL | None:
    """按优先级解析连接串；未配置返回 None。"""
    if settings.database_url:
        return make_url(settings.database_url)
    if settings.database_password is None:
        return None
    return URL.create(
        drivername="postgresql+psycopg",
        username=settings.database_user,
        password=settings.database_password.get_secret_value(),
        host=settings.database_host,
        port=settings.database_port,
        database=settings.database_name,
    )


def mask_database_url(url: URL | None) -> str | None:
    """仅用于日志/诊断展示（密码替换为 ***）。"""
    if url is None:
        return None
    return url.render_as_string(hide_password=True)


def database_descriptor(settings: Settings) -> dict[str, Any]:
    """非敏感连接信息，供 /health/ready 与诊断脚本使用。"""
    url = resolve_database_url(settings)
    if url is None:
        return {"configured": False, "host": None, "port": None, "database": None, "user": None}
    return {
        "configured": True,
        "host": url.host,
        "port": url.port,
        "database": url.database,
        "user": url.username,
    }


def _create_engine(settings: Settings, url: URL) -> AsyncEngine:
    return create_async_engine(
        url,
        pool_size=settings.database_pool_size,
        max_overflow=settings.database_max_overflow,
        pool_pre_ping=True,
        pool_recycle=1800,
        connect_args={"connect_timeout": int(settings.database_connect_timeout)},
        echo=False,
        # R0.3：异常/堆栈中不得出现 SQL 参数（可能含 token 原文、密码哈希等）
        hide_parameters=True,
    )


def get_engine(settings: Settings) -> AsyncEngine | None:
    """惰性创建进程级 Engine；未配置数据库时返回 None。"""
    global _engine
    url = resolve_database_url(settings)
    if url is None:
        return None
    if _engine is None:
        _engine = _create_engine(settings, url)
        logger.info("database engine created", extra={"database_url": mask_database_url(url)})
    return _engine


def get_session_factory(settings: Settings) -> async_sessionmaker[AsyncSession] | None:
    global _session_factory
    engine = get_engine(settings)
    if engine is None:
        return None
    if _session_factory is None:
        _session_factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    return _session_factory


async def check_database(settings: Settings) -> dict[str, Any]:
    """只读连通性探测（`SELECT 1`），返回可直接放入 /health/ready 的结构。

    失败时只返回通用错误信息，详细异常写日志（异常文本可能含连接参数）。
    """
    url = resolve_database_url(settings)
    if url is None:
        return {
            "name": "postgresql",
            "status": "not_configured",
            "latency_ms": None,
            "message": "数据库未配置（需 PYBACKEND_DATABASE_URL 或离散字段）",
        }

    engine = get_engine(settings)
    if engine is None:  # pragma: no cover - 与上面分支等价，防御式
        return {"name": "postgresql", "status": "not_configured", "latency_ms": None}

    started = time.perf_counter()
    try:
        async with engine.connect() as connection:
            await connection.execute(text("SELECT 1"))
        latency_ms = round((time.perf_counter() - started) * 1000, 2)
        logger.info("database health check ok", extra={"latency_ms": latency_ms})
        return {"name": "postgresql", "status": "ok", "latency_ms": latency_ms, "message": None}
    except Exception as exc:  # noqa: BLE001 - 健康检查需要兜住所有异常
        logger.warning(
            "database health check failed",
            extra={
                "exception_type": type(exc).__name__,
                "database_url": mask_database_url(url),
            },
        )
        return {
            "name": "postgresql",
            "status": "error",
            "latency_ms": None,
            "message": "database connection failed",
        }


async def get_session(
    settings: Settings = Depends(get_settings),
) -> AsyncIterator[AsyncSession]:
    """FastAPI 依赖：阶段 3 起使用；未配置数据库时明确报错而非静默失败。

    2026-12-07 冒烟修复：原来签名是 `get_session(settings)`，被 FastAPI 当作
    "需要从请求体解析 Settings" 的依赖，导致 44 个使用 `Depends(get_session)`
    的端点一律返回 422（body Field required）。
    这里给 settings 一个默认依赖 `get_settings`（无参、lru_cache 单例），
    既保留 `get_session(settings)` 的手动调用形式，又能被 FastAPI 正确注入。
    """
    from app.core.exceptions import service_unavailable

    factory = get_session_factory(settings)
    if factory is None:
        raise service_unavailable("数据库未配置，无法提供数据访问能力")
    async with factory() as session:
        yield session


async def dispose_engine() -> None:
    """应用关闭时释放连接池。"""
    global _engine, _session_factory
    if _engine is not None:
        await _engine.dispose()
        logger.info("database engine disposed")
    _engine = None
    _session_factory = None

async def get_write_session(settings: Settings) -> AsyncIterator[AsyncSession]:
    """可写会话依赖（兼容别名）。

    历史背景：迁移期曾把数据库做成"全局只读 + auth_tokens 走独立可写源"，
    因此演进出了 `get_write_session` 这个独立入口。当前部署不再强制只读
    （数据库以可写方式连接），读写共用同一会话工厂。

    保留此函数是为了不改动 8 个业务端点的 import，语义与 `get_session` 完全一致。
    """
    async for session in get_session(settings):
        yield session
