"""SQLite（aiosqlite）数据层：9 张表 + 通用查询封装。

表与 `sql/pg_ddl.sql` 一一对应（列名相同，类型为 SQLite 亲和类型）：

- `users`             身份表（B 自己持有，验签后查这张表确认用户状态）
- `contracts`         合同审查主档（B-01 / B-02 / B-03 / B-05 / B-06）
- `contract_clauses`  风险条款（B-04）
- `drafts`            文书草稿（B-07 ~ B-13）
- `cases`             案件主档（B-14 ~ B-17）
- `case_materials`    案件关联材料（B-18 / B-19）
- `case_timeline`     案件时间线（B-20）
- `archive_links`     归档链接（B-06 / B-13，记录 A 侧 document_id）
- `b_task_runs`       任务台账（审查/归档任务，语义与 A 的 `task_runs` 同构）

JSON 字段（`parties` / `basis`）在 SQLite 中存 TEXT（JSON 字符串），在 PostgreSQL 中为 JSONB。
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from app.settings import Settings

SCHEMA: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        email TEXT NOT NULL UNIQUE,
        name TEXT NOT NULL,
        tenant_id INTEGER NOT NULL,
        role TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'active',
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS cases (
        id TEXT PRIMARY KEY,
        tenant_id INTEGER NOT NULL,
        name TEXT NOT NULL,
        case_no TEXT NOT NULL,
        case_type TEXT NOT NULL,
        owner_name TEXT NOT NULL DEFAULT '',
        stage TEXT NOT NULL DEFAULT '立案审查',
        status TEXT NOT NULL DEFAULT '办理中',
        description TEXT NOT NULL DEFAULT '',
        parties TEXT NOT NULL DEFAULT '[]',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS contracts (
        id TEXT PRIMARY KEY,
        tenant_id INTEGER NOT NULL,
        name TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending',
        risk_level TEXT NOT NULL DEFAULT 'none',
        risk_count INTEGER NOT NULL DEFAULT 0,
        parties TEXT NOT NULL DEFAULT '[]',
        amount REAL,
        clauses_count INTEGER NOT NULL DEFAULT 0,
        case_id TEXT,
        file_name TEXT NOT NULL DEFAULT '',
        storage_path TEXT NOT NULL DEFAULT '',
        sha256 TEXT NOT NULL DEFAULT '',
        size INTEGER NOT NULL DEFAULT 0,
        doc_type TEXT NOT NULL DEFAULT '合同',
        summary TEXT NOT NULL DEFAULT '',
        created_by INTEGER,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        FOREIGN KEY (case_id) REFERENCES cases (id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS contract_clauses (
        id TEXT PRIMARY KEY,
        contract_id TEXT NOT NULL,
        seq INTEGER NOT NULL DEFAULT 0,
        location TEXT NOT NULL,
        risk_level TEXT NOT NULL,
        issue TEXT NOT NULL,
        suggestion TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        FOREIGN KEY (contract_id) REFERENCES contracts (id),
        UNIQUE (contract_id, seq)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS drafts (
        id TEXT PRIMARY KEY,
        tenant_id INTEGER NOT NULL,
        title TEXT NOT NULL,
        doc_type TEXT NOT NULL,
        case_id TEXT,
        status TEXT NOT NULL DEFAULT 'draft',
        word_count INTEGER NOT NULL DEFAULT 0,
        facts TEXT NOT NULL DEFAULT '',
        basis TEXT NOT NULL DEFAULT '[]',
        content TEXT NOT NULL DEFAULT '',
        archived_target_type TEXT,
        archived_target_id TEXT,
        created_by INTEGER,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        FOREIGN KEY (case_id) REFERENCES cases (id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS case_materials (
        id TEXT PRIMARY KEY,
        case_id TEXT NOT NULL,
        tenant_id INTEGER NOT NULL,
        source_type TEXT NOT NULL,
        source_id TEXT NOT NULL DEFAULT '',
        title TEXT NOT NULL,
        snippet TEXT NOT NULL DEFAULT '',
        created_by INTEGER,
        created_at TEXT NOT NULL,
        FOREIGN KEY (case_id) REFERENCES cases (id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS case_timeline (
        id TEXT PRIMARY KEY,
        case_id TEXT NOT NULL,
        tenant_id INTEGER NOT NULL,
        at TEXT NOT NULL,
        title TEXT NOT NULL,
        detail TEXT NOT NULL DEFAULT '',
        actor TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        FOREIGN KEY (case_id) REFERENCES cases (id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS archive_links (
        id TEXT PRIMARY KEY,
        tenant_id INTEGER NOT NULL,
        source_kind TEXT NOT NULL,
        source_id TEXT NOT NULL,
        target_type TEXT NOT NULL,
        target_id TEXT NOT NULL,
        document_id TEXT,
        doc_name TEXT NOT NULL DEFAULT '',
        word_count INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL DEFAULT 'archived',
        archived_at TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        UNIQUE (source_kind, source_id, target_type, target_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS b_task_runs (
        task_id TEXT PRIMARY KEY,
        tenant_id INTEGER,
        task_type TEXT NOT NULL,
        status TEXT NOT NULL,
        attempt INTEGER NOT NULL DEFAULT 0,
        max_attempts INTEGER NOT NULL DEFAULT 3,
        resource_id TEXT,
        idempotency_key TEXT,
        lease_holder TEXT,
        last_error TEXT,
        scheduled_at TEXT,
        started_at TEXT,
        finished_at TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_cases_tenant_no ON cases (tenant_id, case_no)",
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_contracts_tenant_sha ON contracts (tenant_id, sha256) "
    "WHERE sha256 <> ''",
    "CREATE INDEX IF NOT EXISTS idx_contracts_status ON contracts (tenant_id, status)",
    "CREATE INDEX IF NOT EXISTS idx_contracts_case ON contracts (case_id)",
    "CREATE INDEX IF NOT EXISTS idx_clauses_contract ON contract_clauses (contract_id, seq)",
    "CREATE INDEX IF NOT EXISTS idx_drafts_tenant_type ON drafts (tenant_id, doc_type)",
    "CREATE INDEX IF NOT EXISTS idx_drafts_case ON drafts (case_id)",
    "CREATE INDEX IF NOT EXISTS idx_cases_status ON cases (tenant_id, status)",
    "CREATE INDEX IF NOT EXISTS idx_materials_case ON case_materials (case_id, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_timeline_case ON case_timeline (case_id, at)",
    "CREATE INDEX IF NOT EXISTS idx_archive_source ON archive_links (source_kind, source_id)",
    "CREATE INDEX IF NOT EXISTS idx_archive_document ON archive_links (document_id)",
    "CREATE INDEX IF NOT EXISTS idx_b_task_resource ON b_task_runs (resource_id)",
    "CREATE INDEX IF NOT EXISTS idx_b_task_status ON b_task_runs (tenant_id, status)",
)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def new_id(prefix: str = "") -> str:
    raw = uuid.uuid4().hex[:12]
    return f"{prefix}{raw}" if prefix else raw


def dumps_list(values: Iterable[str] | None) -> str:
    return json.dumps(list(values or []), ensure_ascii=False, separators=(",", ":"))


def loads_list(raw: str | None) -> list[str]:
    if not raw:
        return []
    try:
        value = json.loads(raw)
    except (ValueError, TypeError):
        return []
    if isinstance(value, list):
        return [str(item) for item in value]
    return []


class Database:
    """轻量数据访问对象：一个进程一个实例，挂在 `app.state.db`。

    存储后端二选一，由 `KH_B_DATABASE_URL` 决定：

    - 未设置 → SQLite（`sqlite+aiosqlite`，默认演示口径，零依赖可直接跑）
    - 已设置 → PostgreSQL（`postgresql+asyncpg://...`），用 `sql/pg_ddl.sql` 建表

    两条路径共用同一套 `execute/fetch_all/fetch_one` 封装与具名参数（`:name`），
    业务 SQL 无需分支。PG 模式下 JSONB 列由 asyncpg 自动编解码。
    """

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        database_url = (getattr(settings, "database_url", "") or "").strip()
        self.is_postgres = database_url.startswith(("postgresql", "postgres"))

        if self.is_postgres:
            self.url = database_url
            self.engine: AsyncEngine = create_async_engine(
                self.url, echo=False, future=True, pool_pre_ping=True
            )
            self.schema: tuple[str, ...] = ()
        else:
            path = settings.resolved_db_path
            path.parent.mkdir(parents=True, exist_ok=True)
            self.url = f"sqlite+aiosqlite:///{path.as_posix()}"
            self.engine = create_async_engine(self.url, echo=False, future=True)
            self.schema = SCHEMA

            @event.listens_for(self.engine.sync_engine, "connect")
            def _sqlite_pragmas(dbapi_conn, _record):  # pragma: no cover - 驱动回调
                cursor = dbapi_conn.cursor()
                cursor.execute("PRAGMA journal_mode=WAL")
                cursor.execute("PRAGMA foreign_keys=ON")
                cursor.execute("PRAGMA busy_timeout=5000")
                cursor.close()

        self.session_factory = async_sessionmaker(
            self.engine, expire_on_commit=False, class_=AsyncSession
        )

    async def execute(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        async with self.session_factory() as session:
            result = await session.execute(text(sql), params or {})
            await session.commit()
            return result

    async def fetch_all(self, sql: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        async with self.session_factory() as session:
            result = await session.execute(text(sql), params or {})
            return [dict(row._mapping) for row in result]

    async def fetch_one(self, sql: str, params: dict[str, Any] | None = None) -> dict[str, Any] | None:
        rows = await self.fetch_all(sql, params)
        return rows[0] if rows else None

    async def scalar(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        row = await self.fetch_one(sql, params)
        if not row:
            return None
        return next(iter(row.values()))

    async def init_schema(self) -> None:
        """建表。PG 模式读 `sql/pg_ddl.sql`（与 SQLite SCHEMA 列集合完全一致）。"""
        if self.is_postgres:
            ddl_path = Path(__file__).resolve().parent.parent / "sql" / "pg_ddl.sql"
            ddl_sql = ddl_path.read_text(encoding="utf-8")
            # 按分号切句：pg_ddl.sql 每条语句都带 IF NOT EXISTS，可重复执行
            statements = [part.strip() for part in ddl_sql.split(";") if part.strip()]
            async with self.engine.begin() as conn:
                for stmt in statements:
                    await conn.execute(text(stmt))
            return

        async with self.engine.begin() as conn:
            for stmt in self.schema:
                await conn.execute(text(stmt))

    async def dispose(self) -> None:
        await self.engine.dispose()


def storage_root(settings: Settings) -> Path:
    root = settings.resolved_storage_dir
    root.mkdir(parents=True, exist_ok=True)
    return root


__all__ = [
    "Database",
    "SCHEMA",
    "dumps_list",
    "loads_list",
    "new_id",
    "now_iso",
    "storage_root",
]
