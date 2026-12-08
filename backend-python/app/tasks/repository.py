"""py_task_runs 任务台账仓储（B2b 异步基础设施）。

职责：
- 幂等创建（idempotency_key 唯一，重复提交返回已存在行，不产生二次副作用）；
- CAS 抢占（QUEUED/RETRYING -> RUNNING，原子条件更新，双 worker 双投递只一个成功）；
- 带合法性校验的状态转移（复用 app.tasks.states 状态机）；
- 终态写入（SUCCEEDED/FAILED/CANCELLED）；
- 回收扫描（过期 RUNNING -> UNKNOWN）；
- 历史查询。

与契约`task_pending_ops` / `task_dead_letters` 严格区分：本表是 Python 侧唯一台账，
不覆盖、不改写 Go 表。所有写入由 service 层在事务内调用本仓储；redis 状态丢失可据此重建。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Sequence

from sqlalchemy import and_, false, func, not_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.tasks.models import PyTaskRun
from app.tasks.states import TaskStatus, can_transition, is_active, is_terminal

# KB 资源型任务前缀（与 app/services/task_authorization.KB_TASK_PREFIX 同口径；
# 此处重复声明仅为避免 repository 依赖 service 层造成循环 import，测试断言两者相等）
KB_TASK_PREFIX = "kb:"


class TaskTransitionError(Exception):
    """非法状态转移（当前状态不允许进入目标状态）。"""

    def __init__(self, task_id: str, current: str, target: str) -> None:
        super().__init__(
            f"illegal task transition {current} -> {target} for task {task_id}"
        )
        self.task_id = task_id
        self.current = current
        self.target = target


def _now() -> datetime:
    return datetime.now(timezone.utc)


class TaskRepository:
    """py_task_runs 的数据访问层（只做持久化，不做业务裁决）。"""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    # ------------------------------------------------------------------ 创建

    async def insert_if_absent(self, *, task: PyTaskRun) -> tuple[PyTaskRun, bool]:
        """幂等插入：idempotency_key 已存在则返回既有行 + created=False。

        依赖 `uq_py_task_runs_idempotency` 唯一索引。重复提交不抛错、不覆盖。
        调用方必须处理 created=False（返回已有任务，语义=「该动作已提交过」）。
        单条 INSERT 独立提交（后续 CREATED->QUEUED 是另一个原子转移）。
        """
        existing = await self.get_by_idempotency_key(task.idempotency_key)
        if existing is not None:
            return existing, False
        self.session.add(task)
        await self.session.commit()
        await self.session.refresh(task)
        return task, True

    # ------------------------------------------------------------------ 查询

    async def get_by_id(self, task_id: str) -> PyTaskRun | None:
        return await self.session.get(PyTaskRun, task_id)

    async def get_by_id_for_update(self, task_id: str) -> PyTaskRun | None:
        """在当前事务内 `SELECT ... FOR UPDATE` 锁定任务行（13-A-05）。

        用途：cancel/replay 的「读取 -> 授权 -> 变更」必须在**同一事务**内完成，
        否则授权与变更之间存在 TOCTOU 竞态（resource_id 被改 / 权限被撤销）。
        调用方必须持有事务（未 commit），并在变更后由调用方 commit。
        """
        stmt = select(PyTaskRun).where(PyTaskRun.task_id == task_id).with_for_update()
        return (await self.session.execute(stmt)).scalar_one_or_none()

    async def get_by_idempotency_key(self, key: str) -> PyTaskRun | None:
        result = await self.session.execute(
            select(PyTaskRun).where(PyTaskRun.idempotency_key == key).limit(1)
        )
        return result.scalar_one_or_none()

    # ------------------------------------------------------------------ 权限过滤查询
    @staticmethod
    def _scope_conditions(
        *,
        tenant_id: int | None,
        allowed_kb_ids: frozenset[str] | set[str] | None,
        include_system: bool,
        status: TaskStatus | None = None,
        task_type: str | None = None,
    ) -> list:
        """把 TaskScope 翻译为 SQL 条件（**过滤发生在分页与计数之前**）。

        口径必须与 `app/services/task_authorization` 完全一致：
          KB 任务  := task_type LIKE 'kb:%' AND resource_id IS NOT NULL
          系统任务 := NOT (KB 任务)
          租户边界 := tenant_id = scope.tenant_id（scope 为 None -> fail-closed 空集；
                      监控角色的 NULL 租户历史行按系统任务口径可见）

        13-A-01：`tenant_id` 只能来自服务端 `TaskScope`（工作空间行），
        本函数的调用方禁止把客户端请求参数直接透传进来。
        """
        conds: list = []
        if tenant_id is None:
            # 无法确定工作空间租户边界 -> 不返回任何任务（fail-closed）
            conds.append(false())
        elif include_system:
            conds.append(
                or_(PyTaskRun.tenant_id == tenant_id, PyTaskRun.tenant_id.is_(None))
            )
        else:
            conds.append(PyTaskRun.tenant_id == tenant_id)
        if status is not None:
            conds.append(PyTaskRun.status == status.value)
        if task_type is not None:
            conds.append(PyTaskRun.task_type == task_type)

        kb_scoped = and_(
            PyTaskRun.task_type.like(f"{KB_TASK_PREFIX}%"),
            PyTaskRun.resource_id.is_not(None),
        )
        if allowed_kb_ids is None:
            # 不限 KB：监控角色 -> 全部任务
            pass
        elif include_system:
            # 理论上不出现（include_system 仅监控角色 True），保守处理为并集
            ids = list(allowed_kb_ids)
            conds.append(or_(and_(kb_scoped, PyTaskRun.resource_id.in_(ids)),
                             not_(kb_scoped)))
        else:
            ids = list(allowed_kb_ids)
            if not ids:
                # 无任何 KB 授权 -> fail-closed（不返回任何 KB 任务；系统任务对
                # 非监控角色同样不可见）-> 整体空集
                conds.append(false())
            else:
                conds.append(and_(kb_scoped, PyTaskRun.resource_id.in_(ids)))
        return conds

    async def list_tasks_scoped(
        self,
        *,
        tenant_id: int | None,
        allowed_kb_ids: frozenset[str] | set[str] | None,
        include_system: bool,
        status: TaskStatus | None = None,
        task_type: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[Sequence[PyTaskRun], int]:
        """权限过滤 -> 计数 -> 分页（顺序即正确性）。

        返回 (rows, total)：`total` 是**当前调用人可见**的任务总数，
        与分页无关；不同用户/不同页看到的分页语义因此一致（13-A-04）。
        """
        conds = self._scope_conditions(
            tenant_id=tenant_id,
            allowed_kb_ids=allowed_kb_ids,
            include_system=include_system,
            status=status,
            task_type=task_type,
        )
        base = select(PyTaskRun)
        count_stmt = select(func.count()).select_from(PyTaskRun)
        for c in conds:
            base = base.where(c)
            count_stmt = count_stmt.where(c)

        total = int((await self.session.execute(count_stmt)).scalar_one() or 0)
        stmt = (
            base.order_by(PyTaskRun.created_at.desc(), PyTaskRun.task_id.asc())
            .limit(limit)
            .offset(offset)
        )
        rows = (await self.session.execute(stmt)).scalars().all()
        return rows, total

    async def list_tasks(
        self,
        *,
        tenant_id: int | None = None,
        status: TaskStatus | None = None,
        task_type: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> Sequence[PyTaskRun]:
        """无授权的原始查询（**仅供内部/测试使用**；API 层必须走 list_tasks_scoped）。"""
        stmt = select(PyTaskRun)
        if tenant_id is not None:
            stmt = stmt.where(PyTaskRun.tenant_id == tenant_id)
        if status is not None:
            stmt = stmt.where(PyTaskRun.status == status.value)
        if task_type is not None:
            stmt = stmt.where(PyTaskRun.task_type == task_type)
        stmt = stmt.order_by(PyTaskRun.created_at.desc()).limit(limit).offset(offset)
        result = await self.session.execute(stmt)
        return result.scalars().all()

    # ------------------------------------------------------------------ 抢占

    async def claim(
        self,
        task_id: str,
        *,
        lease_holder: str,
        lease_ttl_seconds: float,
    ) -> PyTaskRun | None:
        """CAS 抢占：仅当状态 ∈ {QUEUED, RETRYING} 时原子翻转为 RUNNING。

        返回翻转后的行；返回 None 表示该任务已被其他 worker 抢占（幂等跳过，
        不得再执行业务副作用）。依赖单条条件 UPDATE 的原子性（Postgres）。
        """
        now = _now()
        result = await self.session.execute(
            update(PyTaskRun)
            .where(
                PyTaskRun.task_id == task_id,
                PyTaskRun.status.in_([TaskStatus.QUEUED.value, TaskStatus.RETRYING.value]),
            )
            .values(
                status=TaskStatus.RUNNING.value,
                attempt=PyTaskRun.attempt + 1,
                started_at=now,
                lease_holder=lease_holder,
                lease_expires_at=datetime.now(timezone.utc).fromtimestamp(
                    now.timestamp() + lease_ttl_seconds, tz=timezone.utc
                ),
                updated_at=now,
            )
            .returning(PyTaskRun)
        )
        row = result.scalar_one_or_none()
        if row is not None:
            await self.session.commit()
            await self.session.refresh(row)
        return row

    # ------------------------------------------------------------------ 转移

    async def transition(
        self,
        task_id: str,
        target: TaskStatus,
        *,
        error: str | None = None,
        **extra: Any,
    ) -> PyTaskRun | None:
        """带合法性校验的状态转移。目标为终态时写 finished_at；失败写 last_error。

        非法转移抛 TaskTransitionError（不静默吞掉，便于暴露状态机违反）。
        """
        task = await self.get_by_id(task_id)
        if task is None:
            return None
        current = TaskStatus(task.status)
        if not can_transition(current, target):
            raise TaskTransitionError(task_id, current.value, target.value)

        values: dict[str, Any] = {
            "status": target.value,
            "updated_at": _now(),
        }
        if is_terminal(target):
            values["finished_at"] = _now()
            values["lease_holder"] = None
            values["lease_expires_at"] = None
            if target is TaskStatus.SUCCEEDED:
                # 成功终态清空历史错误：回收重放成功后不应继续带着 lease expired 文案
                values["last_error"] = None
        if error is not None:
            values["last_error"] = error[:4000]  # 防超长；脱敏由 service 保证
        if extra:
            values.update(extra)

        result = await self.session.execute(
            update(PyTaskRun)
            .where(PyTaskRun.task_id == task_id)
            .values(**values)
            .returning(PyTaskRun)
        )
        row = result.scalar_one_or_none()
        if row is not None:
            await self.session.commit()
            await self.session.refresh(row)
        return row

    async def mark_succeeded(self, task_id: str) -> PyTaskRun | None:
        return await self.transition(task_id, TaskStatus.SUCCEEDED)

    async def mark_succeeded_with_warnings(self, task_id: str) -> PyTaskRun | None:
        """RUNNING -> SUCCEEDED_WITH_WARNINGS（清理项含 skipped 无 blocked，§4.6/A-T7）。"""
        return await self.transition(task_id, TaskStatus.SUCCEEDED_WITH_WARNINGS)

    async def mark_failed(self, task_id: str, error: str | None = None) -> PyTaskRun | None:
        return await self.transition(task_id, TaskStatus.FAILED, error=error)

    async def mark_cancelled(self, task_id: str) -> PyTaskRun | None:
        return await self.transition(task_id, TaskStatus.CANCELLED)

    async def mark_retrying(self, task_id: str, error: str | None = None) -> PyTaskRun | None:
        """RUNNING -> RETRYING（业务失败但可重试；随后由 arq 重新投递进入 QUEUED）。"""
        return await self.transition(task_id, TaskStatus.RETRYING, error=error)

    async def mark_unknown(self, task_id: str, error: str | None = None) -> PyTaskRun | None:
        """RUNNING -> UNKNOWN（租约过期 / worker 崩溃，待回收）。"""
        return await self.transition(task_id, TaskStatus.UNKNOWN, error=error)

    async def requeue(self, task_id: str) -> PyTaskRun | None:
        """UNKNOWN -> QUEUED（回收器判定可安全重放）。

        重放时必须同时清空租约：原 worker 已失联（租约过期），残留
        lease_holder/lease_expires_at 会让台账与真实持有者不一致
        （claim 虽会覆盖，但事前状态不可读、监控误判）。
        """
        return await self.transition(
            task_id,
            TaskStatus.QUEUED,
            lease_holder=None,
            lease_expires_at=None,
        )

    async def reset_to_queued(self, task_id: str) -> PyTaskRun | None:
        """人工重放：把终态任务（FAILED / CANCELLED）重置回 QUEUED 允许重新执行。

        这是**人工干预**操作，绕过标准状态机（终态不可转移）：
        - 重置 attempt=0、清空 finished_at / last_error / started_at / lease；
        - 保留 task_id 与 idempotency_key（重放仍受幂等键约束，重复副作用由 claim CAS 防护）。
        SUCCEEDED 任务**不可**重放（已成功；如需重跑须复制新 task_id，见 service.replay）。
        """
        from sqlalchemy import update as _update

        now = _now()
        result = await self.session.execute(
            _update(PyTaskRun)
            .where(
                PyTaskRun.task_id == task_id,
                PyTaskRun.status.in_([TaskStatus.FAILED.value, TaskStatus.CANCELLED.value]),
            )
            .values(
                status=TaskStatus.QUEUED.value,
                attempt=0,
                started_at=None,
                finished_at=None,
                last_error=None,
                lease_holder=None,
                lease_expires_at=None,
                updated_at=now,
            )
            .returning(PyTaskRun)
        )
        row = result.scalar_one_or_none()
        if row is not None:
            await self.session.commit()
            await self.session.refresh(row)
        return row

    # ------------------------------------------------------------------ 回收

    async def find_expired_running(self, *, now: datetime | None = None, limit: int = 500) -> list[PyTaskRun]:
        """扫描租约过期但仍为 RUNNING 的任务（worker 崩溃遗留）。"""
        now = now or _now()
        result = await self.session.execute(
            select(PyTaskRun)
            .where(
                PyTaskRun.status == TaskStatus.RUNNING.value,
                PyTaskRun.lease_expires_at.is_not(None),
                PyTaskRun.lease_expires_at < now,
            )
            .order_by(PyTaskRun.lease_expires_at.asc())
            .limit(limit)
        )
        return list(result.scalars().all())

    # ------------------------------------------------------------------ 统计

    async def count_by_status(self, *, tenant_id: int | None = None) -> dict[str, int]:
        """按状态计数（监控/积压指标），可选按租户过滤。"""
        stmt = select(PyTaskRun.status)
        if tenant_id is not None:
            stmt = stmt.where(PyTaskRun.tenant_id == tenant_id)
        result = await self.session.execute(stmt)
        counts: dict[str, int] = {s.value: 0 for s in TaskStatus}
        for (status,) in result:
            counts[status] = counts.get(status, 0) + 1
        return counts

    async def count_expired_running(self, *, now: datetime | None = None) -> int:
        """过期 RUNNING 数（监控指标）。"""
        return len(await self.find_expired_running(now=now, limit=100000))