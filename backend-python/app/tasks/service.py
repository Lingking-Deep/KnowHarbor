"""任务编排服务（B2b 异步基础设施）。

职责：
- 入队（API 侧）：创建台账 + arq 投递 + CREATED->QUEUED（幂等 + fail-closed）；
- 执行调度（Worker 侧）：claim -> 执行业务 -> SUCCEEDED/RETRYING/FAILED 状态转移；
- 回收（定时）：过期 RUNNING -> UNKNOWN -> 判定重放/失败；
- 取消 / 重放 / 历史查询。

对齐 `M2_08_B2A_ASYNC_INFRASTRUCTURE_DESIGN.md` §5 幂等与一致性：
- 幂等键 = task_type:business_id（可选 :参数哈希）；DB 唯一索引防重复提交；
- CAS 抢占（claim）防双 worker 双投递重复执行；
- 「接口返回成功 ≠ 任务完成」，业务终态以 py_task_runs.status 为准；
- 破坏性任务不自动重试；可重试任务用指数退避。

与 arq 的重试分工：arq 的 `Retry` 负责把任务重新投递回队列，
Python 台账的 `max_attempts` 是权威上限；arq 的 `max_tries` 仅作兜底。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

import time

from app.core.config import Settings
from app.core.logging import get_logger
from app.tasks.metrics import METRICS
from app.tasks.models import PyTaskRun
from app.tasks.repository import TaskRepository
from app.tasks.states import TaskStatus

logger = get_logger(__name__)

# arq 重试在 service 内显式抛出；延迟类型允许 int(秒)/timedelta
RetryT = Any


class PermanentFailure(Exception):
    """任务永久失败（不重试）：例如目标已删除、参数非法、业务上不可重试。

    被捕获后 service 直接 mark_failed 并吞掉异常（不 raise Retry，
    避免 arq 因异常而再次调度）。
    """


class RetryableFailure(Exception):
    """任务临时失败（可重试）：被捕获后 service mark_retrying 并抛 arq Retry。

    可选携带 defer 秒数；缺省按 attempt 指数退避。
    """

    def __init__(self, message: str, *, defer: float | None = None) -> None:
        super().__init__(message)
        self.defer = defer


# 业务任务处理函数签名：async fn(payload: dict, task: PyTaskRun) -> Any
TaskHandler = Callable[[dict[str, Any], PyTaskRun], Awaitable[Any]]


@dataclass
class TaskOutcome:
    """业务 handler 可选返回的任务终态覆盖（M2-08 批次 1 分项 A §4.6 聚合）。

    - terminal_status=None：按默认 SUCCEEDED 处理（兼容既有 handler 返回 None/其他）；
    - terminal_status=SUCCEEDED_WITH_WARNINGS：清理项含 skipped（无 blocked）；
    - terminal_status=FAILED：清理项含 blocked。
    """

    terminal_status: TaskStatus | None = None

# 全局任务注册表：task_type -> handler（worker 进程启动时由 functions 模块填充）
_TASK_REGISTRY: dict[str, TaskHandler] = {}


def register_task(task_type: str, handler: TaskHandler) -> None:
    """注册业务任务 handler（幂等：重复注册覆盖）。"""
    _TASK_REGISTRY[task_type] = handler


def get_task_handler(task_type: str) -> TaskHandler | None:
    return _TASK_REGISTRY.get(task_type)


def build_idempotency_key(
    task_type: str,
    business_id: str,
    *,
    payload: dict[str, Any] | None = None,
    hash_payload: bool = False,
) -> str:
    """构造幂等键。默认 = `task_type:business_id`；hash_payload=True 时追加参数哈希。

    对齐 asynq TaskID 去重语义：同一 task_type + business_id 只运行一次
    （参数哈希用于同一业务对象的不同变体，如 `document:process:<doc>:<stage>`）。
    """
    key = f"{task_type}:{business_id}"
    if hash_payload and payload:
        digest = hashlib.sha256(
            json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str).encode()
        ).hexdigest()[:12]
        key = f"{key}:{digest}"
    return key


def _exponential_backoff(attempt: int, base: float = 10.0, cap: float = 60.0) -> float:
    """指数退避（对齐 asynq DefaultRetryDelayFunc ≈ 10s/40s/90s 的量级，封顶 60s）。"""
    return min(cap, base * (2 ** max(0, attempt - 1)))


class TaskService:
    """任务编排：入队（生产者侧）与执行状态机（消费侧）共用。"""

    def __init__(
        self,
        repo: TaskRepository,
        settings: Settings,
        *,
        lease_ttl_seconds: float = 300.0,
        worker_name: str = "py-worker",
    ) -> None:
        self.repo = repo
        self.settings = settings
        self.lease_ttl_seconds = lease_ttl_seconds
        self.worker_name = worker_name

    # ------------------------------------------------------------------ 入队

    async def enqueue(
        self,
        *,
        task_type: str,
        tenant_id: int | None,
        resource_id: str | None,
        payload: dict[str, Any] | None,
        idempotency_key: str,
        max_attempts: int = 1,
        scheduled_at: datetime | None = None,
        enqueue: Callable[[str, dict[str, Any]], Awaitable[Any]] | None = None,
        defer_by: float | None = None,
    ) -> tuple[PyTaskRun, bool]:
        """创建台账并投递到 arq。返回 (task, created)。

        - created=True：新任务，已入队（CREATED->QUEUED）。
        - created=False：idempotency_key 已存在，返回既有任务（不二次投递）。

        `enqueue` 是 arq 投递回调（缺省由 worker/service 提供），便于单测注入。
        投递失败 -> 标记 FAILED（fail-closed）并重抛，调用方必须感知。
        """
        task = PyTaskRun(
            task_type=task_type,
            tenant_id=tenant_id,
            resource_id=resource_id,
            payload=payload or {},
            idempotency_key=idempotency_key,
            max_attempts=max_attempts,
            status=TaskStatus.CREATED.value,
            attempt=0,
            scheduled_at=scheduled_at or datetime.now(timezone.utc),
        )
        existing, created = await self.repo.insert_if_absent(task=task)
        if not created:
            logger.info(
                "task already enqueued (idempotent)",
                extra={"idempotency_key": idempotency_key, "task_id": existing.task_id},
            )
            return existing, False

        if enqueue is None:
            raise RuntimeError("enqueue callback is required (arq pool not provided)")

        try:
            # arq _job_id = task_id：天然幂等（同 task_id 二次 enqueue 返回 None）
            await enqueue(task.task_id, {})
        except Exception as exc:  # noqa: BLE001 - 投递失败必须 fail-closed
            await self.repo.transition(
                task.task_id, TaskStatus.FAILED, error=f"enqueue failed: {type(exc).__name__}"
            )
            logger.error(
                "task enqueue failed (fail-closed)",
                extra={"task_id": task.task_id, "error": type(exc).__name__},
            )
            raise
        await self.repo.transition(task.task_id, TaskStatus.QUEUED)
        METRICS.inc("py_tasks_enqueued_total")
        logger.info(
            "task enqueued",
            extra={"task_id": task.task_id, "task_type": task_type, "tenant_id": tenant_id},
        )
        return task, True

    # ------------------------------------------------------------------ 执行

    async def run(self, task_id: str, *, job_try: int = 1) -> Any:
        """消费侧统一调度（arq dispatch 薄壳调用）。

        流程：claim -> attempt 上限判定 -> 执行业务 -> 状态转移。
        幂等保证：claim 失败（他人已抢占）直接返回，不执行业务。
        """
        task = await self.repo.get_by_id(task_id)
        if task is None:
            logger.warning("dispatch: task not found", extra={"task_id": task_id})
            return None

        # 终态幂等：已结束的任务不再执行（arq 重投时安全跳过）
        if task.status in {TaskStatus.SUCCEEDED.value, TaskStatus.FAILED.value,
                           TaskStatus.CANCELLED.value}:
            logger.info("dispatch: task already terminal, skip",
                        extra={"task_id": task_id, "status": task.status})
            return None

        claimed = await self.repo.claim(
            task_id, lease_holder=self.worker_name, lease_ttl_seconds=self.lease_ttl_seconds
        )
        if claimed is None:
            logger.info("dispatch: claim failed (already running), skip",
                        extra={"task_id": task_id})
            return None

        attempt = claimed.attempt
        started = time.perf_counter()
        logger.info("dispatch: claimed task",
                    extra={"task_id": task_id, "task_type": task.task_type, "attempt": attempt})

        # 达到最大尝试次数：直接失败（不再重试）
        if attempt >= claimed.max_attempts:
            await self.repo.mark_failed(task_id, f"max attempts reached ({attempt})")
            logger.warning("dispatch: max attempts reached",
                           extra={"task_id": task_id, "attempt": attempt})
            return None

        handler = get_task_handler(task.task_type)
        if handler is None:
            await self.repo.mark_failed(task_id, f"no handler for task_type {task.task_type!r}")
            logger.error("dispatch: unknown task_type",
                         extra={"task_id": task_id, "task_type": task.task_type})
            return None

        try:
            result = await handler(claimed.payload or {}, claimed)
            # M2-08 批次 1 分项 A §4.6：任务终态聚合覆盖
            terminal = TaskStatus.SUCCEEDED
            if isinstance(result, TaskOutcome) and result.terminal_status is not None:
                terminal = result.terminal_status
            if terminal is TaskStatus.SUCCEEDED_WITH_WARNINGS:
                await self.repo.mark_succeeded_with_warnings(task_id)
                METRICS.inc("py_tasks_succeeded_total")
                logger.info("dispatch: task succeeded with warnings",
                            extra={"task_id": task_id, "task_type": task.task_type})
            elif terminal is TaskStatus.FAILED:
                await self.repo.mark_failed(task_id, "cleanup aggregation => FAILED")
                METRICS.inc("py_tasks_failed_total")
                logger.warning("dispatch: task failed by cleanup aggregation",
                               extra={"task_id": task_id})
            else:
                await self.repo.mark_succeeded(task_id)
                METRICS.inc("py_tasks_succeeded_total")
            METRICS.observe_duration("py_task_duration_seconds", time.perf_counter() - started)
            logger.info("dispatch: task succeeded",
                        extra={"task_id": task_id, "task_type": task.task_type})
            return result
        except PermanentFailure as exc:
            # 永久失败：不重试，写入失败并吞掉（避免 arq 重投）
            await self.repo.mark_failed(task_id, str(exc))
            METRICS.inc("py_tasks_failed_total")
            METRICS.inc("py_tasks_dead_letter_total")
            METRICS.observe_duration("py_task_duration_seconds", time.perf_counter() - started)
            logger.warning("dispatch: task permanently failed",
                           extra={"task_id": task_id, "error": str(exc)})
            return None
        except RetryableFailure as exc:
            # 可重试：写 RETRYING（UNKNOWN 回收也依赖此状态），抛 arq Retry
            await self.repo.mark_retrying(task_id, str(exc))
            METRICS.inc("py_tasks_retried_total")
            delay = exc.defer if exc.defer is not None else _exponential_backoff(attempt)
            logger.info("dispatch: task retryable failure",
                        extra={"task_id": task_id, "defer": delay, "error": str(exc)})
            self._raise_retry(delay)
            return None  # unreachable
        except Exception as exc:  # noqa: BLE001 - 未知异常视为临时失败，可重试
            await self.repo.mark_retrying(task_id, f"{type(exc).__name__}: {exc}")
            METRICS.inc("py_tasks_retried_total")
            delay = _exponential_backoff(attempt)
            logger.warning("dispatch: task raised, retrying",
                           extra={"task_id": task_id, "error": type(exc).__name__,
                                  "defer": delay})
            self._raise_retry(delay)
            return None  # unreachable

    @staticmethod
    def _raise_retry(delay: float) -> None:
        """抛 arq.Retry（延迟延迟重试）；单测可 patch。"""
        from arq import Retry

        raise Retry(defer=delay)

    # ------------------------------------------------------------------ 回收

    async def recover_expired(self, *, now: datetime | None = None) -> dict[str, int]:
        """回收过期 RUNNING：标 UNKNOWN，再判定重放（requeue）或失败。

        返回 {"scanned": n, "requeued": n, "failed": n, "requeued_ids": [...]}。
        不能把所有 RUNNING 简单改 QUEUED：重放依赖幂等键安全性，
        此处对 max_attempts 未耗尽的重放，耗尽者置 FAILED。

        `requeued_ids` 供调用方（worker 的 recovery cron）**重新投递**：
        状态回到 QUEUED 并不会自动进入 arq 队列，缺了这一步任务会悬挂在台账里
        永不执行（工作包 B 真实部署验收暴露的一致性问题）。
        """
        expired = await self.repo.find_expired_running(now=now)
        result: dict[str, Any] = {"scanned": len(expired), "requeued": 0, "failed": 0, "requeued_ids": []}
        for task in expired:
            await self.repo.mark_unknown(
                task.task_id, f"lease expired (holder={task.lease_holder})"
            )
            if task.attempt < task.max_attempts:
                await self.repo.requeue(task.task_id)
                result["requeued"] += 1
                result["requeued_ids"].append(task.task_id)
                # 重放必须重新投递回 arq；由调用方（recovery cron）负责 re-enqueue
            else:
                await self.repo.transition(
                    task.task_id, TaskStatus.FAILED, error="lease expired and max attempts reached"
                )
                result["failed"] += 1
        return result

    # ------------------------------------------------------------------ 取消/重放

    async def cancel(self, task_id: str) -> PyTaskRun | None:
        """取消（仅允许对**已入队未启动**的活动任务：QUEUED / RETRYING）。

        RUNNING 中的取消另走 abort 令牌；CREATED 尚未入队，状态机不允许
        CREATED -> CANCELLED（见 `app.tasks.states.ALLOWED_TRANSITIONS`），
        因此这里**不把它当成可取消状态** —— 否则 `mark_cancelled` 会抛
        `TaskTransitionError`，接口变成 500 而不是幂等的"当前状态"返回。
        """
        task = await self.repo.get_by_id(task_id)
        if task is None or task.status not in {TaskStatus.QUEUED.value,
                                              TaskStatus.RETRYING.value}:
            return task
        return await self.repo.mark_cancelled(task_id)

    async def replay(self, task_id: str) -> PyTaskRun | None:
        """人工重放：把 FAILED / CANCELLED 任务重置回 QUEUED（保留 task_id + 幂等键）。

        SUCCEEDED 或已 QUEUED 的任务不做重放（成功者如需重跑须走新 task_id 复制）。
        """
        task = await self.repo.get_by_id(task_id)
        if task is None:
            return None
        if task.status in {TaskStatus.SUCCEEDED.value, TaskStatus.QUEUED.value,
                           TaskStatus.RUNNING.value, TaskStatus.RETRYING.value}:
            return task
        return await self.repo.reset_to_queued(task_id)