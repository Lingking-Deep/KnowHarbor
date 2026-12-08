"""任务生命周期状态机（B2b 异步基础设施）。

对齐 `M2_08_B2A_ASYNC_INFRASTRUCTURE_DESIGN.md` §4 定义的状态集合与转移条件。

状态集合（8 个，仅存 PostgreSQL `py_task_runs.status`，**不用 Redis 瞬时状态作为长期历史**）：
    CREATED / QUEUED / RUNNING / RETRYING / SUCCEEDED / FAILED / CANCELLED / UNKNOWN

转移规则（单写者：py_task_runs 台账是权威，Redis 只是投递加速）：
    CREATED   -> QUEUED       (入队成功)
    CREATED   -> FAILED       (入队失败 fail-closed)
    QUEUED    -> RUNNING      (worker CAS 抢占成功)
    QUEUED    -> CANCELLED    (尚未开始，取消)
    RUNNING   -> SUCCEEDED    (执行成功)
    RUNNING   -> FAILED       (执行失败且达 max_attempts)
    RUNNING   -> RETRYING     (执行失败但可重试)
    RUNNING   -> UNKNOWN      (租约过期 / worker 崩溃)
    RETRYING  -> QUEUED       (退避到期，重新投递)
    RETRYING  -> FAILED       (重试耗尽)
    UNKNOWN   -> QUEUED       (回收器判定可安全重放；幂等键防重复副作用)
    UNKNOWN   -> FAILED       (回收器判定不可重放 / 业务永久失败)

纪律：任何"接口返回成功"不等于"任务完成"；业务终态一律以本状态机的 SUCCEEDED/FAILED 为准。
"""

from __future__ import annotations

from enum import StrEnum


class TaskStatus(StrEnum):
    """任务状态枚举（值即入库字符串，禁止新增别名到持久层之外）。

    M2-08 批次 1 分项 A：新增 SUCCEEDED_WITH_WARNINGS 终态（§4.6 / A-T7），
    用于「清理项含 skipped 且无 blocked」的任务级聚合终态（不得伪装 done/SUCCEEDED）。
    """

    CREATED = "created"
    QUEUED = "queued"
    RUNNING = "running"
    RETRYING = "retrying"
    SUCCEEDED = "succeeded"
    SUCCEEDED_WITH_WARNINGS = "succeeded_with_warnings"
    FAILED = "failed"
    CANCELLED = "cancelled"
    UNKNOWN = "unknown"


# 终态（不可再转移）
TERMINAL_STATES: frozenset[TaskStatus] = frozenset(
    {
        TaskStatus.SUCCEEDED,
        TaskStatus.SUCCEEDED_WITH_WARNINGS,
        TaskStatus.FAILED,
        TaskStatus.CANCELLED,
    }
)

# 允许的下一状态（状态机转移表）
ALLOWED_TRANSITIONS: dict[TaskStatus, frozenset[TaskStatus]] = {
    TaskStatus.CREATED: frozenset({TaskStatus.QUEUED, TaskStatus.FAILED}),
    TaskStatus.QUEUED: frozenset({TaskStatus.RUNNING, TaskStatus.CANCELLED}),
    TaskStatus.RUNNING: frozenset(
        {
            TaskStatus.SUCCEEDED,
            TaskStatus.SUCCEEDED_WITH_WARNINGS,
            TaskStatus.FAILED,
            TaskStatus.RETRYING,
            TaskStatus.UNKNOWN,
        }
    ),
    TaskStatus.RETRYING: frozenset({TaskStatus.QUEUED, TaskStatus.FAILED}),
    TaskStatus.SUCCEEDED: frozenset(),
    TaskStatus.SUCCEEDED_WITH_WARNINGS: frozenset(),
    TaskStatus.FAILED: frozenset(),
    TaskStatus.CANCELLED: frozenset(),
    TaskStatus.UNKNOWN: frozenset({TaskStatus.QUEUED, TaskStatus.FAILED}),
}


def can_transition(current: TaskStatus, target: TaskStatus) -> bool:
    """校验状态转移是否合法（不合法返回 False，不抛异常）。"""
    return target in ALLOWED_TRANSITIONS.get(current, frozenset())


def is_terminal(status: TaskStatus) -> bool:
    return status in TERMINAL_STATES


def is_active(status: TaskStatus) -> bool:
    """活跃状态 = 尚未到达终态（用于回收器扫描与积压统计）。"""
    return not is_terminal(status)