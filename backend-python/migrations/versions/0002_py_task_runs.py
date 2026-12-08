"""py_task_runs task ledger (M2-08 phase 8)

把 B2b 阶段仅在隔离测试库用 `create_all` 创建的 `py_task_runs` 台账表
正式纳入 Alembic 版本管理。任务书要求：`create_all` 不得作为正式交付，
生产/测试部署必须由迁移创建并可回滚。

Revision ID: 0002_py_task_runs
Revises: 0001_overlay_permission
Create Date: 2026-06-01

设计要点：
1. 表结构 1:1 对齐 `app/tasks/models.py::PyTaskRun`（含 5 个索引、1 个部分索引）；
2. 采用「存在即跳过」的采纳式建表：全新库正常建表；若库中已存在由
   `create_all` 建立的同名表，则只补齐缺失索引，不 drop 数据（幂等可重入）；
3. `downgrade` 删除整表（Python 自有表，不影响 Go 上游 86 张表）；
4. 所有 DDL 只作用于 `py_` 前缀表，env.py 的 include_object 白名单同为
   `overlay_* / lg_* / py_*`，任何 Go 表都不在 Alembic 视野内。
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0002_py_task_runs"
down_revision = "0001_overlay_permission"
branch_labels = None
depends_on = None

TABLE = "py_task_runs"


def _existing_tables() -> set[str]:
    bind = op.get_bind()
    return set(sa.inspect(bind).get_table_names())


def _existing_indexes(table: str) -> set[str]:
    bind = op.get_bind()
    return {ix["name"] for ix in sa.inspect(bind).get_indexes(table)}


def upgrade() -> None:
    created = TABLE not in _existing_tables()

    if created:
        op.create_table(
            TABLE,
            # 全局唯一任务 ID（PK）；长度 36 = UUID 文本
            sa.Column("task_id", sa.String(length=36), nullable=False),
            # 任务类型，对齐契约 任务 type 字符串（如 "kb:delete"）
            sa.Column("task_type", sa.String(length=64), nullable=False),
            # 租户隔离（对齐契约 tenant_id，可为空以容纳系统级任务）
            sa.Column("tenant_id", sa.BigInteger(), nullable=True),
            # 业务资源 ID（kb_id / doc_id 等）
            sa.Column("resource_id", sa.String(length=64), nullable=True),
            # 生命周期状态（8 态机，见 app/tasks/states.py）
            sa.Column("status", sa.String(length=20), nullable=False),
            # 任务参数（jsonb，入队后只读）
            sa.Column("payload", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
            # 幂等键（唯一约束）
            sa.Column("idempotency_key", sa.String(length=255), nullable=False),
            # 当前尝试次数（1-based，claim 时 +1）
            sa.Column("attempt", sa.Integer(), nullable=False),
            # 最大尝试次数（1 = 不重试）
            sa.Column("max_attempts", sa.Integer(), nullable=False),
            sa.Column("scheduled_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
            # 最后错误（调用方保证已脱敏）
            sa.Column("last_error", sa.Text(), nullable=True),
            # 租约持有者 / 过期时刻（崩溃回收）
            sa.Column("lease_holder", sa.String(length=128), nullable=True),
            sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.PrimaryKeyConstraint("task_id", name="pk_py_task_runs"),
        )

    existing = _existing_indexes(TABLE)

    # 幂等键唯一：同一业务动作只允许入队一次（跨租户唯一，键内已含 task_type）
    if "uq_py_task_runs_idempotency" not in existing:
        op.create_index(
            "uq_py_task_runs_idempotency",
            TABLE,
            ["idempotency_key"],
            unique=True,
        )
    # 租户 + 状态：任务历史查询与租户维度积压统计
    if "ix_py_task_runs_tenant_status" not in existing:
        op.create_index("ix_py_task_runs_tenant_status", TABLE, ["tenant_id", "status"])
    # 类型维度：按 task_type 统计/过滤
    if "ix_py_task_runs_type" not in existing:
        op.create_index("ix_py_task_runs_type", TABLE, ["task_type"])
    # 部分索引：只索引 RUNNING 行，崩溃回收扫描 lease_expires_at 用
    if "ix_py_task_runs_active_lease" not in existing:
        op.create_index(
            "ix_py_task_runs_active_lease",
            TABLE,
            ["status", "lease_expires_at"],
            postgresql_where=sa.text("status = 'running'"),
        )
    # 创建时间：历史倒序分页
    if "ix_py_task_runs_created" not in existing:
        op.create_index("ix_py_task_runs_created", TABLE, ["created_at"])


def downgrade() -> None:
    if TABLE in _existing_tables():
        op.drop_table(TABLE)
