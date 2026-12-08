"""Alembic 迁移环境（只管理 Python 自有表）。

设计要点：
1. 复用应用配置 `PYBACKEND_DATABASE_URL`，不在此文件写任何连接串；
2. 版本表独立为 `alembic_version_overlay`，与上游 `schema_migrations` 互不干扰；
3. `include_object` 只允许 `overlay_*` / `lg_*` / `py_*` 表，防止 autogenerate
   误删上游 86 张 Go 表；`py_` 前缀为 M2-08 第 8 批新增，用于 `py_task_runs`
   正式迁移（此前仅由 `create_all` 在隔离测试库创建，不构成交付物）；
4. 支持 `alembic -x db_url=...` 临时覆盖（仅排障用）。
"""

from __future__ import annotations

import asyncio
from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.config import get_settings
from app.db.base import Base

# 后续阶段在此导入 Overlay 模型，供 autogenerate 使用：
# from app.models import overlay_feedback, overlay_retrieval_miss  # noqa: F401

# M2-08 第 8 批：py_task_runs 正式迁移。必须在此导入，否则 target_metadata
# 不含该表，autogenerate 会把它当成"多余对象"生成 drop_table。
from app.tasks.models import PyTaskRun  # noqa: F401,E402

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata

VERSION_TABLE = "alembic_version_overlay"
# Python 自有表前缀白名单：overlay_* / lg_* 为 M1 权限域，py_* 为 M2-08 异步台账域。
# 任何未列入此处的表（含 Go 上游 86 张业务表）都不进入 Alembic 视野。
OVERLAY_TABLE_PREFIXES = ("overlay_", "lg_", "py_")


def _database_url() -> str:
    override = context.get_x_argument(as_dictionary=True).get("db_url")
    url = override or config.get_main_option("sqlalchemy.url") or get_settings().database_url
    if not url:
        raise RuntimeError(
            "database url is not configured; set PYBACKEND_DATABASE_URL "
            "or pass -x db_url=postgresql+psycopg://..."
        )
    return url


def _include_object(object_, name, type_, reflected, compare_to):  # noqa: ANN001
    """只纳入 Overlay 自有表，避免触碰 WeKnora 上游表结构。"""
    if type_ == "table":
        return name.startswith(OVERLAY_TABLE_PREFIXES)
    return True


def run_migrations_offline() -> None:
    context.configure(
        url=_database_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        version_table=VERSION_TABLE,
        include_object=_include_object,
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        version_table=VERSION_TABLE,
        include_object=_include_object,
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    engine = create_async_engine(_database_url(), poolclass=pool.NullPool)
    async with engine.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await engine.dispose()


def run_migrations_online() -> None:
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()