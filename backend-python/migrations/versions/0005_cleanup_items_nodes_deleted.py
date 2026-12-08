"""kb_delete_cleanup_items 增加 nodes_deleted 列（M2-08 批次 1 分项 B：OD-3 Graph 清理）

分项 B 的清理项指标与向量不同：图清理删除的是「节点数」，不能复用
`bytes_deleted`（字节口径）。按 V-3.2 I-2「三指标各用各的单位，互不换算」
的原则，为本批新增独立列，避免单位混用：

- `bytes_deleted`  ：向量清理（分项 A，单位=字节）
- `nodes_deleted`  ：图清理（分项 B，单位=节点）

Revision ID: 0005_cleanup_items_nodes_deleted
Revises: 0004_py_task_runs_status_widen
Create Date: 2026-12-04

采纳式加列：列已存在则跳过（与 0003 的「存在即补」风格一致）。
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0005_cleanup_items_nodes_deleted"
down_revision = "0004_py_task_runs_status_widen"
branch_labels = None
depends_on = None

TABLE = "kb_delete_cleanup_items"
COLUMN = "nodes_deleted"


def _existing_columns(table: str) -> set[str]:
    bind = op.get_bind()
    return {c["name"] for c in sa.inspect(bind).get_columns(table)}


def upgrade() -> None:
    if TABLE not in set(sa.inspect(op.get_bind()).get_table_names()):
        return
    if COLUMN in _existing_columns(TABLE):
        return
    op.add_column(
        TABLE,
        sa.Column(COLUMN, sa.BigInteger(), nullable=False, server_default="0"),
    )


def downgrade() -> None:
    if TABLE not in set(sa.inspect(op.get_bind()).get_table_names()):
        return
    if COLUMN not in _existing_columns(TABLE):
        return
    op.drop_column(TABLE, COLUMN)