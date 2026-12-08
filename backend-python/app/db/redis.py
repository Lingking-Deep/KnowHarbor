"""Redis 连接（阶段 2：只读 PING 探测）。

约束：
- 只执行 `PING`（以及诊断脚本里的 `INFO`），**不执行任何写命令**
  （不 SET/DEL/EXPIRE/FLUSH，不创建队列，不改现有 Redis 数据）。
- 密码来自 `PYBACKEND_REDIS_PASSWORD`（SecretStr），不拼 URL、不写日志。
- 密码含 `@`/`#` 等特殊字符时，redis-py 的 keyword 参数方式不受影响。
"""

from __future__ import annotations

import time
from typing import Any

import redis.asyncio as redis

from app.core.config import Settings
from app.core.logging import get_logger

logger = get_logger(__name__)

_client: redis.Redis | None = None


def _build_client(settings: Settings) -> redis.Redis:
    common_kwargs: dict[str, Any] = {
        "socket_connect_timeout": settings.redis_socket_timeout,
        "socket_timeout": settings.redis_socket_timeout,
        "decode_responses": True,
    }
    if settings.redis_url:
        return redis.from_url(settings.redis_url, **common_kwargs)
    return redis.Redis(
        host=settings.redis_host,
        port=settings.redis_port,
        db=settings.redis_db,
        password=settings.redis_password.get_secret_value() if settings.redis_password else None,
        **common_kwargs,
    )


def get_redis(settings: Settings) -> redis.Redis | None:
    """惰性创建进程级客户端；未配置时返回 None。"""
    global _client
    if not settings.redis_configured:
        return None
    if _client is None:
        _client = _build_client(settings)
        logger.info(
            "redis client created",
            extra={
                "redis_host": settings.redis_host,
                "redis_port": settings.redis_port,
                "redis_db": settings.redis_db,
                "password_set": settings.redis_password is not None,
                "via_url": bool(settings.redis_url),
            },
        )
    return _client


async def check_redis(settings: Settings) -> dict[str, Any]:
    """只读 PING 探测，返回 /health/ready 可用的结构。"""
    if not settings.redis_configured:
        return {
            "name": "redis",
            "status": "not_configured",
            "latency_ms": None,
            "message": "Redis 未配置（需 PYBACKEND_REDIS_ENABLED 或 REDIS_URL/PASSWORD）",
        }
    client = get_redis(settings)
    if client is None:  # pragma: no cover - 防御式
        return {"name": "redis", "status": "not_configured", "latency_ms": None}

    started = time.perf_counter()
    try:
        pong = await client.ping()
        latency_ms = round((time.perf_counter() - started) * 1000, 2)
        if not pong:  # pragma: no cover - ping 通常返回 True 或抛异常
            raise ConnectionError("PING returned false")
        logger.info("redis health check ok", extra={"latency_ms": latency_ms})
        return {"name": "redis", "status": "ok", "latency_ms": latency_ms, "message": None}
    except Exception as exc:  # noqa: BLE001 - 健康检查需要兜住所有异常
        logger.warning(
            "redis health check failed",
            extra={"exception_type": type(exc).__name__, "redis_host": settings.redis_host},
        )
        return {
            "name": "redis",
            "status": "error",
            "latency_ms": None,
            "message": "redis connection failed",
        }


async def dispose_redis() -> None:
    """应用关闭时关闭客户端连接池。"""
    global _client
    if _client is not None:
        await _client.aclose()
        logger.info("redis client closed")
    _client = None