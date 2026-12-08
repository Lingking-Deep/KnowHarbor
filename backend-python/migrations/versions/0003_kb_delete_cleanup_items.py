"""kb_delete_cleanup_items 清理项台账（M2-08 批次 1 分项 A：OD-1 向量清理）

把设计文档 `M2_08_KB_DELETE_CLEANUP_IMPLEMENTATION_DESIGN.md` §3.1 的清理项台账表
落库。本批只实施 OD-1 向量清理（item_type='vector'）；表结构与设计 §3.1 对齐，
但仅为本批需要的字段（向量清理不涉及 file/graph 的 bytes_absent/ledger 细节，
仍保留 bytes_deleted 以满足 A-T1 台账字节口径）。

Revision ID: 0003_kb_delete_cleanup_items
Revises: 0002_py_task_runs
Create Date: 2026-12-04

设计要点：
1. 幂等键 idem_key 唯一（UNIQUE），格式 `kb:<item_type>:<item_id>`；
2. state ∈ pending|in_flight|done|skipped|blocked（§3.2.1）；
3. item_type 仅本批枚举 {vector, file, graph, wiki, binding}，本次写入 vector；
4. 租约字段（lease_owner/lease_token/lease_expires_at）对齐 §3.4，向量删除为
   PostgreSQL 同事务删除，亦支持重试/回收语义；
5. 采纳式建表（存在即补索引），downgrade 删除整表；
6. 仅作用于 kb_delete_cleanup_items（Python 自有表），不触碰 Go 表。
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0003_kb_delete_cleanup_items"
down_revision = "0002_py_task_runs"
branch_labels = None
depends_on = None

TABLE = "kb_delete_cleanup_items"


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
            sa.Column("id", sa.String(length=36), nullable=False),
            sa.Column("kb_id", sa.String(length=36), nullable=False),
            sa.Column("tenant_id", sa.BigInteger(), nullable=False),
            sa.Column("item_type", sa.String(length=32), nullable=False),
            sa.Column("item_id", sa.String(length=128), nullable=False),
            sa.Column("state", sa.String(length=20), nullable=False),
            sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("last_error", sa.Text(), nullable=True),
            sa.Column("idem_key", sa.String(length=255), nullable=False),
            sa.Column("bytes_deleted", sa.BigInteger(), nullable=False, server_default="0"),
            sa.Column("lease_owner", sa.String(length=128), nullable=True),
            sa.Column("lease_token", sa.String(length=36), nullable=True),
            sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.PrimaryKeyConstraint("id"),
        )

    existing = _existing_indexes(TABLE)
    if "uq_kb_delete_cleanup_items_idem" not in existing:
        op.create_index(
            "uq_kb_delete_cleanup_items_idem",
            TABLE,
            ["idem_key"],
            unique=True,
        )
    if "ix_kb_delete_cleanup_items_kb" not in existing:
        op.create_index("ix_kb_delete_cleanup_items_kb", TABLE, ["kb_id", "item_type"])
    if "ix_kb_delete_cleanup_items_state" not in existing:
        op.create_index("ix_kb_delete_cleanup_items_state", TABLE, ["state"])


def downgrade() -> None:
    if TABLE in _existing_tables():
        op.drop_table(TABLE)