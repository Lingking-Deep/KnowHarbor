"""API 侧 ARQ 投递池（M2-08 工作包 E：KB 删除原生 Python 化）。

背景：B2b 异步基础设施的 `TaskService.enqueue` 需要 `enqueue` 回调（arq pool），
但 API 进程（uvicorn）与 worker 进程分离 —— 生产 API 端点投递任务时需要一个
进程级惰性 arq 池。这是 Python 后端首个「API -> arq 投递」真实业务路径。

设计：
- 模块级惰性单例（对齐 app.db.session / app.db.redis 的进程级模式）；
- 使用 arq 官方 client 连接（`arq.connections.create_pool`），与 worker 同队列
  `py:worker:default`，物理隔离 Go asynq；
- `enqueue_job("dispatch", task_id, _job_id=task_id, _queue_name=QUEUE_PREFIX)`：
  以 task_id 为 _job_id，天然幂等（重复 enqueue 同 id 返回 None）；
- 端点/服务在本进程内只持有该池的引用，池创建失败 fail-closed（501/503）；
- 进程关闭时由 `dispose_arq_pool()` 释放（挂在 FastAPI lifespan）。

线程/进程模型说明：uvicorn 单进程内共享模块级 pool 是安全的（arq 客户端
内部有连接池）；多 worker 进程各自持有独立 pool，任务由 py_task_runs
幂等键 + claim CAS 保证只执行一次，与 worker 池大小无关。
"""

from __future__ import annotations

import logging
from typing import Any

from app.core.config import Settings

logger = logging.getLogger(__name__)

_pool: Any | None = None


async def get_arq_pool(settings: Settings) -> Any:
    """进程级惰性 arq 投递池；未启用 Redis 时返回 None（调用方 fail-closed）。"""
    global _pool
    if not settings.redis_enabled:
        return None
    if _pool is None:
        from arq import create_pool

        from app.tasks.worker import QUEUE_PREFIX, build_arq_redis_settings

        # arq.Client 的默认队列参数名是 default_queue_name（不是 queue_name）；
        # 传错会 TypeError -> 端点 fail-closed 503，故此处按真实签名传参。
        _pool = await create_pool(
            build_arq_redis_settings(settings),
            default_queue_name=QUEUE_PREFIX,
        )
        logger.info("arq pool created (api side)", extra={"host": settings.redis_host})
    return _pool


async def dispose_arq_pool() -> None:
    """释放进程级投递池（FastAPI lifespan 关闭时调用）。"""
    global _pool
    if _pool is not None:
        try:
            await _pool.aclose()
        except Exception:  # noqa: BLE001 - 关闭失败不阻断退出
            pass
        logger.info("arq pool closed (api side)")
    _pool = None


async def enqueue_via_pool(pool: Any, task_id: str) -> None:
    """标准投递回调体：以 task_id 为 _job_id 入队 dispatch（幂等）。

    由端点/服务包装成 `enqueue` 回调传给 TaskService.enqueue。
    """
    from app.tasks.worker import QUEUE_PREFIX

    job = await pool.enqueue_job(
        "dispatch",
        task_id,
        _job_id=task_id,
        _queue_name=QUEUE_PREFIX,
    )
    if job is None:
        raise RuntimeError(f"arq enqueue returned None for task {task_id} (duplicate?)")


__all__ = ["get_arq_pool", "dispose_arq_pool", "enqueue_via_pool"]