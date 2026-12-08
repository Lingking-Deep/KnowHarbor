"""ARQ Worker 装配（B2b 异步基础设施）。

定义 ARQ 的 `WorkerSettings`：Redis 连接、任务注册、启动/关闭钩子、定时回收。
由 `arq app.tasks.worker.WorkerSettings` 启动。

关键设计（对齐 B2a §2）：
- arq 的 `functions` 只注册**一个**统一薄壳 `dispatch`（`_job_id = task_id` 天然去重），
  业务任务类型由 py_task_runs 台账 + 注册表动态分发；
- 实际重试上限由 py_task_runs.max_attempts 权威控制，arq 的 max_tries 仅作兜底（设大）；
- 定时回收器 `recover_expired_cron` 周期性重放过期 RUNNING 任务（worker 崩溃恢复）。

命名空间隔离：arq 队列名使用 `py:worker` 前缀，与 契约层的 asynq 队列
（`asynq:*` / `default`/`low`/`wiki` 等）**物理隔离**，单写者原则不违反。
"""

from __future__ import annotations

from typing import Any

from arq.cron import cron
from arq.worker import func

from app.core.config import Settings, get_settings
from app.core.logging import get_logger
from app.db.redis import _build_client  # noqa: F401  (复用 redis 连接构建，仅类型参考)
from app.tasks.functions import register_all_tasks
from app.tasks.repository import TaskRepository
from app.tasks.service import TaskService

logger = get_logger(__name__)

# arq 队列名（Python 独立命名空间；与契约asynq 队列物理隔离）
QUEUE_PREFIX = "py:worker:default"
# 兜底最大重试（实际以 py_task_runs.max_attempts 为准，此处设大避免 arq 提前放弃）
ARQ_MAX_TRIES_BACKSTOP = 100
# 租约 TTL（秒）：RUNNING 任务心跳租约，超时未续则由回收器重放
LEASE_TTL_SECONDS = 300.0
# 单任务执行超时（秒）：工作包 E 的 kb:delete 有独立 2min wiki 清理预算，
# 且对齐契约 常量 kbDeleteTaskTimeout=2h —— 全局统一上界取 2h
# （必须 >= LEASE_TTL_SECONDS，否则任务被超时杀后租约仍在，回收时延被放大）。
ARQ_JOB_TIMEOUT_SECONDS = 7200.0
# 回收器 cron：每 2 分钟扫描一次过期 RUNNING
RECOVER_CRON_INTERVAL_SECONDS = 120


def build_arq_redis_settings(settings: Settings) -> Any:
    """从 Settings 构建 arq RedisSettings（密码来自 SecretStr，不拼 URL）。"""
    from arq.connections import RedisSettings as ArqRedisSettings

    kwargs: dict[str, Any] = {
        "host": settings.redis_host,
        "port": settings.redis_port,
        "database": settings.redis_db,
    }
    if settings.redis_password is not None:
        kwargs["password"] = settings.redis_password.get_secret_value()
    return ArqRedisSettings(**kwargs)


async def on_startup(ctx: dict) -> None:
    """Worker 启动钩子：注入 settings + session_factory，注册内置测试任务。"""
    settings = get_settings()
    ctx["settings"] = settings
    from app.db.session import get_session_factory

    ctx["session_factory"] = get_session_factory(settings)
    register_all_tasks()
    logger.info(
        "arq worker startup",
        extra={"queue": QUEUE_PREFIX, "redis_host": settings.redis_host},
    )


async def on_shutdown(ctx: dict) -> None:
    """Worker 关闭钩子。"""
    logger.info("arq worker shutdown")
    from app.db.session import dispose_engine

    await dispose_engine()


async def dispatch(ctx: dict, task_id: str) -> Any:
    """统一任务薄壳：从台账读任务、claim、执行业务、写结局。

    arq 以 `_job_id = task_id` 入队，天然唯一（重复入队返回 None）。
    实际本次调用的尝试序号从 ctx['job_try'] 取，供日志/退避使用。
    """
    settings: Settings = ctx["settings"]
    factory = ctx["session_factory"]
    async with factory() as session:
        repo = TaskRepository(session)
        service = TaskService(
            repo,
            settings,
            lease_ttl_seconds=LEASE_TTL_SECONDS,
            worker_name="py-worker",
        )
        return await service.run(task_id, job_try=int(ctx.get("job_try", 1)))


async def recover_expired_cron(ctx: dict) -> None:
    """定时回收器：扫描过期 RUNNING -> UNKNOWN -> 重放（重新投递）或失败。

    关键点（工作包 B 真实部署暴露）：台账回到 QUEUED **不等于** 任务回到队列。
    必须显式 re-enqueue（`_job_id=task_id` 幂等），否则回收后的任务会永久悬挂。
    """
    settings: Settings = ctx["settings"]
    factory = ctx["session_factory"]
    async with factory() as session:
        repo = TaskRepository(session)
        service = TaskService(repo, settings, lease_ttl_seconds=LEASE_TTL_SECONDS)
        result = await service.recover_expired()
        if result["scanned"]:
            logger.warning("recovered expired running tasks", extra=result)
        await repo.session.commit()

    requeued_ids = result.get("requeued_ids") or []
    arq_redis = ctx.get("redis")
    if requeued_ids and arq_redis is not None:
        for task_id in requeued_ids:
            try:
                await arq_redis.enqueue_job(
                    "dispatch", task_id, _job_id=task_id, _queue_name=QUEUE_PREFIX
                )
                logger.info("requeued expired task", extra={"task_id": task_id})
            except Exception as exc:  # noqa: BLE001 - 投递失败留待下一轮重试
                logger.error(
                    "requeue delivery failed (will retry next cycle)",
                    extra={"task_id": task_id, "error": type(exc).__name__},
                )


# ARQ WorkerSettings：`arq app.tasks.worker.WorkerSettings`
settings = get_settings()


class WorkerSettings:
    functions = [func(dispatch, name="dispatch", max_tries=ARQ_MAX_TRIES_BACKSTOP)]
    cron_jobs = [cron(recover_expired_cron, second=0, minute={i for i in range(0, 60, 2)})]
    on_startup = on_startup
    on_shutdown = on_shutdown
    redis_settings = build_arq_redis_settings(settings)
    queue_name = QUEUE_PREFIX  # 独立队列，与契约asynq 物理隔离
    max_jobs = 8  # 对齐契约 core 池默认并发
    job_timeout = ARQ_JOB_TIMEOUT_SECONDS  # 2h 上界（覆盖 kb:delete 2min wiki 预算）
    keep_result = 0  # 结果不长期保留（台账是权威，arq result 仅瞬时）
    health_check_interval = 10  # arq 健康检查写入 Redis（配合 `arq --check`）


__all__ = ["WorkerSettings", "dispatch", "on_startup", "on_shutdown",
           "recover_expired_cron", "build_arq_redis_settings", "QUEUE_PREFIX"]