"""py_task_runs.status 列加宽（M2-08 批次 1 分项 A 支撑迁移）

任务书 §4.6 / A-T7 需要任务终态 `succeeded_with_warnings`（23 字符），
现有 status varchar(20) 无法容纳，改为 varchar(40)。

Revision ID: 0004_py_task_runs_status_widen
Revises: 0003_kb_delete_cleanup_items
Create Date: 2026-12-04
"""
from __future__ import annotations

from alembic import op

revision = "0004_py_task_runs_status_widen"
down_revision = "0003_kb_delete_cleanup_items"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE py_task_runs ALTER COLUMN status TYPE VARCHAR(40)")


def downgrade() -> None:
    op.execute("ALTER TABLE py_task_runs ALTER COLUMN status TYPE VARCHAR(20)")