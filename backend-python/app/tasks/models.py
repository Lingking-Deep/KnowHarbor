"""py_task_runs 任务台账 ORM 模型（B2b 异步基础设施）。

对齐 `M2_08_B2A_ASYNC_INFRASTRUCTURE_DESIGN.md` §3 数据模型。

表定位：Python 自有持久台账（类似 overlay_* 表），**不映射 Go 表**。
- PostgreSQL 为「事实源」（生命周期全字段、终态、幂等键唯一约束、历史查询）；
- Redis 为「投递加速」（队列/租约/定时），丢失可由本表重建。
- 命名：`py_` 前缀，与契约现有 `task_pending_ops` / `task_dead_letters` 严格区分。

约束：
- `idempotency_key` 唯一（防重复提交；同一业务动作只入队一次）；
- `status` 仅取值 `app.tasks.states.TaskStatus`；
- 时间统一 UTC。
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import BigInteger, DateTime, Index, Integer, String, Text, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.tasks.states import TaskStatus


def _now() -> datetime:
    return datetime.now(timezone.utc)


def new_task_id() -> str:
    return str(uuid.uuid4())


class PyTaskRun(Base):
    """异步任务运行台账（一行 = 一次任务提交到终态的生命周期）。"""

    __tablename__ = "py_task_runs"

    # 全局唯一任务 ID（PK）
    task_id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=new_task_id
    )
    # 任务类型（对齐契约 22 类 task type 字符串，如 "kb:delete"）
    task_type: Mapped[str] = mapped_column(String(64), nullable=False)
    # 租户隔离（对齐契约 tenant_id）
    tenant_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # 业务资源 ID（kb_id / doc_id 等，查询/审计用）
    resource_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # 生命周期状态（权威，见 states.TaskStatus）
    status: Mapped[str] = mapped_column(
        String(40), nullable=False, default=TaskStatus.CREATED.value
    )
    # 任务参数（jsonb；入队后禁止篡改，只读）
    payload: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    # 幂等键（唯一；task_type:business_id:参数哈希）
    idempotency_key: Mapped[str] = mapped_column(String(255), nullable=False)
    # 当前尝试次数（1-based）
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # 最大重试（对齐 asynq MaxRetry 语义；max_attempts=1 表示不重试）
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    # 计划执行时间（延迟/定时）
    scheduled_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # 首次进入 RUNNING 的时间
    started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # 到达终态的时间
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # 最后错误信息（脱敏：禁止写入凭据/请求头/完整 URL）
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 运行租约持有者（worker 标识；崩溃恢复用）
    lease_holder: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # 租约过期时刻（RUNNING 有效；过期 → UNKNOWN → 回收）
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now, onupdate=_now
    )

    __table_args__ = (
        # 幂等键唯一（防重复提交；跨租户唯一，因为 idempotency_key 已含 task_type+business）
        Index(
            "uq_py_task_runs_idempotency",
            "idempotency_key",
            unique=True,
        ),
        Index("ix_py_task_runs_tenant_status", "tenant_id", "status"),
        Index("ix_py_task_runs_type", "task_type"),
        Index(
            "ix_py_task_runs_active_lease",
            "status",
            "lease_expires_at",
            postgresql_where=text("status = 'running'"),
        ),
        Index("ix_py_task_runs_created", "created_at"),
    )