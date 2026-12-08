"""业务任务注册 + B2b 测试任务样例。

真实业务任务（kb:delete 等）在迁移批次注册；本批（B2b）提供基础设施 + 若干
**测试任务**用于端到端验证（echo / fail_permanent / fail_retryable_once / slow）。

测试任务的任务类型统一使用 `py_test:*` 前缀，与契约22 类 `*:*` 业务任务
**严格命名空间隔离**，绝不误连 Go 队列或 Go handler。

业务任务（工作包 E）：
- `kb:delete`（`kb:delete:<kb_id>` 幂等键）：由 kb_delete_service.process_kb_delete
  执行删除主链；**与契约asynq 的 `kb:delete` 完全同型但独立命名空间**
  （Python 队列 `py:worker:default`），单写者切换后由 Python worker 消费。
"""

from __future__ import annotations

import asyncio
from typing import Any

from app.tasks.models import PyTaskRun
from app.tasks.service import PermanentFailure, RetryableFailure, register_task


# ---------------------------------------------------------------------------
# 测试任务 handler（函数签名对齐 TaskHandler）
# ---------------------------------------------------------------------------

async def _echo(payload: dict[str, Any], task: PyTaskRun) -> dict[str, Any]:
    """立即成功，返回 payload（用于验证入队->执行->成功全链）。"""
    return {"echo": payload, "task_id": task.task_id}


async def _fail_permanent(payload: dict[str, Any], task: PyTaskRun) -> None:
    """永久失败（不重试），用于验证 max attempts / fail-closed / 死信。"""
    raise PermanentFailure("permanent failure by design")


async def _fail_retryable_once(payload: dict[str, Any], task: PyTaskRun) -> None:
    """首次抛可重试失败，之后成功（用于验证 Retry -> 重投 -> 成功）。"""
    # attempt 已在 claim 阶段 +1；attempt==1 表示首次执行
    if task.attempt <= 1:
        raise RetryableFailure("transient failure by design", defer=1)
    # 后续（重投后）成功
    return None


async def _slow(payload: dict[str, Any], task: PyTaskRun) -> None:
    """睡眠指定秒数后成功（用于验证超时/租约/心跳）。"""
    seconds = float(payload.get("seconds", 2))
    await asyncio.sleep(seconds)
    return None


# ---------------------------------------------------------------------------
# 业务任务 handler（工作包 E：KB 删除原生 Python 化）
# ---------------------------------------------------------------------------

async def _kb_delete(payload: dict[str, Any], task: PyTaskRun) -> None:
    """kb:delete 业务 handler：对齐契约 ProcessKBDelete 的删除主链。

    payload 由 service 段构造：{tenant_id, knowledge_base_id, data_source_ids,
    effective_engines, vector_store_id}。

    会话模型：service.run 的 dispatch 打开的 session 只负责**台账状态转移**；
    handler 需用自己的 session 执行业务写（两者事务边界分离，互不干扰）。
    因此本 handler 从进程级 settings 获取 session_factory 开独立业务会话，
    业务写统一提交后返回；返回后 service.run 再写台账终态。
    """
    from app.core.config import get_settings
    from app.db.session import get_session_factory
    from app.services.kb_delete_service import process_kb_delete

    settings = get_settings()
    factory = get_session_factory(settings)
    if factory is None:
        raise RetryableFailure("database not configured", defer=10)

    kb_id = payload.get("knowledge_base_id") or (task.resource_id or "")
    tenant_id = int(payload.get("tenant_id") or task.tenant_id or 0)
    if not kb_id:
        raise PermanentFailure("kb:delete payload missing knowledge_base_id")

    async with factory() as session:
        outcome = await process_kb_delete(
            session,
            tenant_id=tenant_id,
            kb_id=kb_id,
            payload=payload,
        )
        await session.commit()
        return outcome


# ---------------------------------------------------------------------------
# 注册（进程导入即生效；worker 与测试共用同一注册表）
# ---------------------------------------------------------------------------

def register_builtin_test_tasks() -> None:
    """注册 B2b 测试任务。幂等（重复调用覆盖）。"""
    register_task("py_test:echo", _echo)
    register_task("py_test:fail_permanent", _fail_permanent)
    register_task("py_test:fail_retryable_once", _fail_retryable_once)
    register_task("py_test:slow", _slow)


def register_builtin_business_tasks() -> None:
    """注册工作包 E 业务任务（kb:delete）。幂等（重复调用覆盖）。"""
    register_task("kb:delete", _kb_delete)


def register_all_tasks() -> None:
    """注册全部内置任务（测试 + 业务）；worker on_startup 与测试共享。"""
    register_builtin_test_tasks()
    register_builtin_business_tasks()


__all__ = [
    "register_builtin_test_tasks",
    "register_builtin_business_tasks",
    "register_all_tasks",
    "PermanentFailure",
    "RetryableFailure",
]