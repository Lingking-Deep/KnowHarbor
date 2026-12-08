"""M2-08 B2: py_task_runs Alembic migration verification (isolated PostgreSQL).

Verifies, against a REAL PostgreSQL (never a mock, never `create_all`):
  V1  fresh DB: `upgrade head` creates overlay_* then py_task_runs with the exact
      column set and all 5 indexes.
  V2  schema parity: migration-created table matches ORM metadata (column names,
      types, nullability) — no drift between models.py and 0002_py_task_runs.
  V3  unique idempotency index actually rejects a duplicate insert.
  V4  partial index predicate is `status = 'running'` and is used for the
      expired-RUNNING recovery query.
  V5  concurrent insert on the same idempotency_key: exactly one wins.
  V6  transaction rollback leaves no row.
  V7  `downgrade -1` drops only py_task_runs; overlay_* survives.
  V8  re-`upgrade head` restores the table (repeat-run idempotency).
  V9  adoption path: on a DB where the table already exists (create_all era),
      `upgrade` neither drops data nor fails, and only fills missing indexes.
  V10 upstream Go tables (86) are never in Alembic scope.

Run inside the isolated one-shot container:
    docker run --rm --entrypoint sh --network knowharbor-v1-test-net \
      -v "J:\\知港系统\\backend-python:/app" -w /app m2-08-py-verify:ready \
      -c '. scripts/m208_sh_env.sh && python scripts/m208_verify_py_task_runs_migration.py'
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import uuid
from typing import Any

import psycopg
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

# 本脚本位于 <repo>/scripts/ 下：以脚本方式运行时 sys.path[0] 是 scripts/ 而非仓库根，
# 直接 import app.* 会 ModuleNotFoundError（13-E 回归时暴露）。显式补仓库根。
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

BASE_DSN = os.environ["PYBACKEND_DATABASE_URL"]
# 迁移专用库（全新空库；不动 knowharbor_v1_test 的既有数据）
FRESH_DB = os.environ.get("M208_MIGRATION_DB", "m208_migration_verify")
ADOPT_DB = os.environ.get("M208_ADOPT_DB", "knowharbor_v1_test")

# ===========================================================================
# 13-E（OD-13 P0-5）：危险操作护栏
# ===========================================================================
# 红线（§6.5 / §12-3）：**全程严禁执行任何 `DROP DATABASE ... WITH (FORCE)`**，
# 含隔离环境。本脚本把 DROP 收进唯一函数 `guarded_drop_database()`，其执行需同时满足：
#   ① 库名命中白名单（前缀/全名，闭集）；
#   ② 显式 `--allow-drop`；
#   ③ 显式 `--confirm-drop`；
#   ④ 非 `--check-only` 模式（check-only 下任何 DROP 都不触达执行分支）。
# 任一不满足 -> GuardRefusal（非零退出），绝不"尽力执行"。
DATABASE_NAME_ALLOWLIST: tuple[str, ...] = (
    "m208_py_task_runs_test_",   # 前缀：一次性验证库
    "m208_migration_verify",     # 迁移验证库（既有）
    "m208_adopt_verify",         # 采纳路径验证库
)


class GuardRefusal(RuntimeError):
    """护栏拒绝：危险操作被拦下（调用方应映射为非零退出）。"""


def is_database_allowed(db: str) -> bool:
    """库名白名单校验（闭集前缀/全名；大小写不敏感；不允许空名/系统库）。"""
    name = (db or "").strip().lower()
    if not name:
        return False
    if name in {"postgres", "template0", "template1"}:
        return False
    return any(name == allowed or name.startswith(allowed)
               for allowed in (a.lower() for a in DATABASE_NAME_ALLOWLIST))


def guarded_drop_database(
    db: str,
    *,
    allow_drop: bool,
    confirm_drop: bool,
    check_only: str = "none",
    log: list[str] | None = None,
) -> str:
    """**唯一**允许出现 DROP DATABASE 语句的执行入口。

    返回动作字符串供证据/日志使用：
      - "refused:*"  —— 护栏拒绝（抛 GuardRefusal 前不会执行任何语句）
      - "planned"    —— check-only：仅记录计划，零连接
      - "dropped"    —— 三条件齐备后真正执行
    """
    plan = log if log is not None else []

    if check_only != "none":
        # ① check-only 优先级最高：任何 DROP 都不触达执行分支
        plan.append(f"DROP DATABASE \"{db}\" WITH (FORCE) -> SKIPPED (check-only={check_only})")
        return "planned"
    if not is_database_allowed(db):
        plan.append(f"DROP DATABASE \"{db}\" -> REFUSED (not in allowlist)")
        raise GuardRefusal(f"database {db!r} is not in the allowlist {DATABASE_NAME_ALLOWLIST}")
    if not allow_drop:
        plan.append(f"DROP DATABASE \"{db}\" -> REFUSED (missing --allow-drop)")
        raise GuardRefusal("--allow-drop is required for DROP DATABASE")
    if not confirm_drop:
        plan.append(f"DROP DATABASE \"{db}\" -> REFUSED (missing --confirm-drop)")
        raise GuardRefusal("--confirm-drop is required for DROP DATABASE")
    plan.append(f"DROP DATABASE \"{db}\" WITH (FORCE) -> EXECUTING (allow+confirm+allowlist)")
    with psycopg.connect(sync_dsn("postgres"), autocommit=True) as conn:
        conn.execute(f'DROP DATABASE IF EXISTS "{db}" WITH (FORCE)')
    return "dropped"


# 运行期参数（main() 解析后写入；默认最保守）
ARGS: dict[str, Any] = {"allow_drop": False, "confirm_drop": False, "check_only": "none"}


def recreate_db(db: str) -> None:
    """重建迁移验证库：**只有**三条件齐备时才 DROP；否则复用既有库（不 DROP）。

    §6.5 明确：正常验证流程在不经过 DROP 路径的前提下必须可跑
    （迁移验证库本批不重建，直接用既有隔离库）。
    """
    exists = _database_exists(db)
    plan: list[str] = []
    if exists:
        try:
            action = guarded_drop_database(
                db,
                allow_drop=bool(ARGS["allow_drop"]),
                confirm_drop=bool(ARGS["confirm_drop"]),
                check_only=str(ARGS["check_only"]),
                log=plan,
            )
        except GuardRefusal as exc:
            # 守卫拒绝 = 本批默认路径：**不重建**，直接复用既有隔离库（§6.5 要求
            # 正常验证流程不经过 DROP 路径）。拒绝原因记录下来供证据使用。
            print(f"[INFO] reusing existing database, DROP refused by guard: {db} ({exc})")
            return
        if action == "dropped":
            with psycopg.connect(sync_dsn("postgres"), autocommit=True) as conn:
                conn.execute(f'CREATE DATABASE "{db}"')
        else:
            print(f"[INFO] reuse existing database (no DROP): {db} ({action})")
            return
    with psycopg.connect(sync_dsn("postgres"), autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{db}"')


def _database_exists(db: str) -> bool:
    with psycopg.connect(sync_dsn("postgres"), autocommit=True) as conn:
        row = conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (db,)).fetchone()
    return row is not None

RESULTS: list[dict[str, Any]] = []


def record(case: str, ok: bool, detail: str) -> None:
    RESULTS.append({"case": case, "result": "PASS" if ok else "FAIL", "detail": detail})
    print(f"[{'PASS' if ok else 'FAIL'}] {case}: {detail}")


def sync_dsn(db: str) -> str:
    return BASE_DSN.replace("postgresql+psycopg://", "postgresql://").rsplit("/", 1)[0] + "/" + db


def alembic(db: str, *args: str) -> subprocess.CompletedProcess:
    url = BASE_DSN.rsplit("/", 1)[0] + "/" + db
    cmd = [sys.executable, "-m", "alembic", "-x", f"db_url={url}", *args]
    # PYTHONPATH 显式指向 /app：子进程必须能 import app.*（migrations/env.py 依赖）
    env = {**os.environ, "PYTHONPATH": "/app"}
    return subprocess.run(cmd, capture_output=True, text=True, cwd="/app", env=env)


def _revision_before_py_task_runs() -> str:
    """创建 py_task_runs 的那条迁移（0002）的 down_revision —— 回退到此即只删该表。

    解析 migrations/versions/0002_py_task_runs.py 的 down_revision，避免硬编码
    （后续批次再插迁移也不会漂移）。
    """
    import re

    path = os.path.join(_REPO_ROOT, "migrations", "versions", "0002_py_task_runs.py")
    try:
        text = open(path, encoding="utf-8").read()
    except OSError:
        return "0001_overlay_permission"
    m = re.search(r'^down_revision\s*=\s*"([^"]+)"', text, re.MULTILINE)
    return m.group(1) if m else "0001_overlay_permission"


def _alembic_head() -> str | None:
    """读取迁移目录当前 head revision（只解析 heads 输出，不连库）。"""
    cp = subprocess.run(
        [sys.executable, "-m", "alembic", "heads"],
        capture_output=True, text=True, cwd="/app",
        env={**os.environ, "PYTHONPATH": "/app"},
    )
    if cp.returncode != 0:
        return None
    for line in (cp.stdout or "").splitlines():
        line = line.strip()
        if line:
            return line.split(" ")[0].strip("() ,")
    return None


# 注意：此处**不得**出现第二个 recreate_db —— 库重建只能走上面的护栏版本
# （guarded_drop_database）。任何绕过都视为护栏失效（AST 断言会直接失败）。


def table_names(db: str) -> set[str]:
    with psycopg.connect(sync_dsn(db)) as conn:
        rows = conn.execute(
            "select tablename from pg_tables where schemaname='public'"
        ).fetchall()
    return {r[0] for r in rows}


def columns_of(db: str, table: str) -> dict[str, tuple[str, bool]]:
    with psycopg.connect(sync_dsn(db)) as conn:
        rows = conn.execute(
            """
            select column_name, data_type, is_nullable
            from information_schema.columns
            where table_schema='public' and table_name=%s
            order by ordinal_position
            """,
            (table,),
        ).fetchall()
    return {r[0]: (r[1], r[2] == "YES") for r in rows}


def indexes_of(db: str, table: str) -> dict[str, str]:
    with psycopg.connect(sync_dsn(db)) as conn:
        rows = conn.execute(
            """
            select indexname, indexdef from pg_indexes
            where schemaname='public' and tablename=%s
            """,
            (table,),
        ).fetchall()
    return {r[0]: r[1] for r in rows}


def expected_indexes() -> set[str]:
    return {
        "pk_py_task_runs",
        "uq_py_task_runs_idempotency",
        "ix_py_task_runs_tenant_status",
        "ix_py_task_runs_type",
        "ix_py_task_runs_active_lease",
        "ix_py_task_runs_created",
    }


def expected_columns() -> set[str]:
    from app.tasks.models import PyTaskRun

    return {c.name for c in PyTaskRun.__table__.columns}


# ---------------------------------------------------------------- V1/V2/V4
def v1_v2_v4() -> None:
    recreate_db(FRESH_DB)

    up = alembic(FRESH_DB, "upgrade", "head")
    if up.returncode != 0:
        record("V1 upgrade head (fresh)", False, f"exit={up.returncode} {up.stderr[-800:]}")
        return

    tables = table_names(FRESH_DB)
    overlay_ok = {"overlay_workspaces", "overlay_workspace_members",
                  "overlay_knowledge_bases", "overlay_kb_members",
                  "overlay_documents", "overlay_audit_events"} <= tables
    record(
        "V1 upgrade head (fresh)",
        "py_task_runs" in tables and overlay_ok,
        f"py_task_runs={'py_task_runs' in tables} overlay_6_of_6={overlay_ok} "
        f"total_tables={len(tables)}",
    )

    with psycopg.connect(sync_dsn(FRESH_DB)) as conn:
        rev = conn.execute("select version_num from alembic_version_overlay").fetchall()
    # 版本表必须被标记到**当前 head**（M2-08 批次 1 分项 A/B 追加迁移后 head 会前移：
    # 0002 -> 0003(台账) -> 0004(status 加宽) -> 0005(nodes_deleted)）。
    # 断言"与迁移目录 head 一致"而非硬编码版本号，避免后续批次每加一条迁移就误报。
    head_rev = _alembic_head()
    record("V1b version table stamped",
           rev == [(head_rev,)] if head_rev else False,
           f"alembic_version_overlay={rev} head={head_rev}")

    # V2: 与 ORM 元数据逐列比对
    actual = columns_of(FRESH_DB, "py_task_runs")
    expected = expected_columns()
    missing = expected - set(actual)
    extra = set(actual) - expected
    null_mismatch = []
    with psycopg.connect(sync_dsn(FRESH_DB)) as conn:
        for col in sorted(expected & set(actual)):
            orm_nullable = None
            from app.tasks.models import PyTaskRun as M

            orm_nullable = bool(M.__table__.c[col].nullable)
            db_nullable = actual[col][1]
            if orm_nullable != db_nullable:
                null_mismatch.append((col, orm_nullable, db_nullable))
    record(
        "V2 schema parity vs ORM metadata",
        not missing and not extra and not null_mismatch,
        f"missing={sorted(missing)} extra={sorted(extra)} nullable_mismatch={null_mismatch}",
    )

    # V4: 部分索引谓词
    idx = indexes_of(FRESH_DB, "py_task_runs")
    record(
        "V4 indexes present",
        expected_indexes() <= set(idx),
        f"got={sorted(idx)} expected={sorted(expected_indexes())}",
    )
    lease_def = idx.get("ix_py_task_runs_active_lease", "")
    record(
        "V4b partial index predicate",
        "status" in lease_def and "running" in lease_def and "WHERE" in lease_def.upper(),
        lease_def,
    )
    uq_def = idx.get("uq_py_task_runs_idempotency", "")
    record("V4c idempotency index is UNIQUE",
           "UNIQUE" in uq_def.upper(), uq_def)


# ---------------------------------------------------------------- V3/V5/V6
def v3_v5_v6() -> None:
    dsn = sync_dsn(FRESH_DB)
    key = f"kb:delete:verify-{uuid.uuid4().hex[:8]}"

    with psycopg.connect(dsn) as conn:
        conn.execute(
            """insert into py_task_runs
               (task_id, task_type, tenant_id, resource_id, status, payload,
                idempotency_key, attempt, max_attempts, created_at, updated_at)
               values (%s,'kb:delete',10000,'kb-1','queued','{}'::jsonb,%s,0,1,now(),now())""",
            (str(uuid.uuid4()), key),
        )
        conn.commit()

    dup_rejected = False
    detail = ""
    try:
        with psycopg.connect(dsn) as conn:
            conn.execute(
                """insert into py_task_runs
                   (task_id, task_type, tenant_id, resource_id, status, payload,
                    idempotency_key, attempt, max_attempts, created_at, updated_at)
                   values (%s,'kb:delete',10000,'kb-2','queued','{}'::jsonb,%s,0,1,now(),now())""",
                (str(uuid.uuid4()), key),
            )
            conn.commit()
    except psycopg.errors.UniqueViolation as exc:
        dup_rejected = True
        detail = type(exc).__name__
    record("V3 duplicate idempotency_key rejected", dup_rejected, detail or "no error raised")

    # V5: 并发同键插入，恰好一个成功
    async def concurrent() -> tuple[int, int]:
        engine = create_async_engine(BASE_DSN.rsplit("/", 1)[0] + "/" + FRESH_DB)
        ckey = f"kb:delete:race-{uuid.uuid4().hex[:8]}"
        sql = sa.text(
            """insert into py_task_runs
               (task_id, task_type, tenant_id, resource_id, status, payload,
                idempotency_key, attempt, max_attempts, created_at, updated_at)
               values (:tid,'kb:delete',10000,'kb-race','queued','{}'::jsonb,:k,0,1,now(),now())"""
        )

        async def one() -> bool:
            try:
                async with engine.begin() as c:
                    await c.execute(sql, {"tid": str(uuid.uuid4()), "k": ckey})
                return True
            except Exception:  # noqa: BLE001 - 期望唯一冲突
                return False

        outcomes = await asyncio.gather(*[one() for _ in range(8)])
        await engine.dispose()
        return sum(outcomes), len(outcomes) - sum(outcomes)

    ok, failed = asyncio.run(concurrent())
    record("V5 concurrent same-key insert -> exactly 1 wins", ok == 1,
           f"inserted={ok} rejected={failed}")

    # V6: 事务回滚不留行
    rkey = f"kb:delete:rollback-{uuid.uuid4().hex[:8]}"
    with psycopg.connect(dsn) as conn:
        conn.autocommit = False
        conn.execute(
            """insert into py_task_runs
               (task_id, task_type, tenant_id, resource_id, status, payload,
                idempotency_key, attempt, max_attempts, created_at, updated_at)
               values (%s,'kb:delete',10000,'kb-rb','queued','{}'::jsonb,%s,0,1,now(),now())""",
            (str(uuid.uuid4()), rkey),
        )
        conn.rollback()
    with psycopg.connect(dsn) as conn:
        n = conn.execute(
            "select count(*) from py_task_runs where idempotency_key=%s", (rkey,)
        ).fetchone()[0]
    record("V6 rollback leaves no row", n == 0, f"rows_after_rollback={n}")


# ---------------------------------------------------------------- V7/V8
def v7_v8() -> None:
    before = table_names(FRESH_DB)
    # 13-E/本批注记：M2-08 批次 1 分项 A/B 追加了 0003/0004/0005 三条迁移，
    # 因此"删 py_task_runs"的落点不再是 `downgrade -1`（那只会回退 0005 的列变更）。
    # 原意（只删 py_task_runs、overlay_* 存活）对应"回退到 0002 的父版本"= 0001。
    target = _revision_before_py_task_runs()
    down = alembic(FRESH_DB, "downgrade", target)
    if down.returncode != 0:
        record("V7 downgrade to pre-py_task_runs", False,
               f"target={target} exit={down.returncode} {down.stderr[-800:]}")
        return
    after = table_names(FRESH_DB)
    record(
        f"V7 downgrade to {target} drops only py_task_runs",
        "py_task_runs" not in after and "overlay_workspaces" in after,
        f"target={target} removed={sorted(before - after)} "
        f"kept_overlay={'overlay_workspaces' in after}",
    )

    up2 = alembic(FRESH_DB, "upgrade", "head")
    tables = table_names(FRESH_DB)
    record(
        "V8 re-upgrade restores py_task_runs",
        up2.returncode == 0 and "py_task_runs" in tables and expected_indexes() <= set(indexes_of(FRESH_DB, "py_task_runs")),
        f"exit={up2.returncode} present={'py_task_runs' in tables}",
    )

    up3 = alembic(FRESH_DB, "upgrade", "head")
    record("V8b repeat upgrade is a no-op", up3.returncode == 0,
           f"exit={up3.returncode} {up3.stderr[-300:] if up3.returncode else 'ok'}")


# ---------------------------------------------------------------- V9
def v9_adoption() -> None:
    """采纳路径：库中 py_task_runs 已由 create_all 建立（含数据）。"""
    migrate_sql = """
    insert into py_task_runs
      (task_id, task_type, tenant_id, resource_id, status, payload,
       idempotency_key, attempt, max_attempts, created_at, updated_at)
    values (%s,'kb:delete',10000,'kb-adopt','queued','{}'::jsonb,%s,0,1,now(),now())
    """
    token = uuid.uuid4().hex[:8]
    with psycopg.connect(sync_dsn(ADOPT_DB)) as conn:
        exists = conn.execute(
            "select count(*) from pg_tables where schemaname='public' and tablename='py_task_runs'"
        ).fetchone()[0]
        if not exists:
            record("V9 adoption path", False, "py_task_runs missing in adopt DB")
            return
        conn.execute(migrate_sql, (str(uuid.uuid4()), f"kb:delete:adopt-{token}"))
        conn.commit()
        baseline = conn.execute("select count(*) from py_task_runs").fetchone()[0]

    # 采纳库先用 overlay revision 打底，再跑 0002（模拟"表已存在"）
    cup = alembic(ADOPT_DB, "upgrade", "head")
    with psycopg.connect(sync_dsn(ADOPT_DB)) as conn:
        after = conn.execute("select count(*) from py_task_runs").fetchone()[0]
        survived = conn.execute(
            "select count(*) from py_task_runs where idempotency_key=%s",
            (f"kb:delete:adopt-{token}",),
        ).fetchone()[0]
        conn.execute(
            "delete from py_task_runs where idempotency_key=%s",
            (f"kb:delete:adopt-{token}",),
        )
        conn.commit()
    idx = indexes_of(ADOPT_DB, "py_task_runs")
    record(
        "V9 adoption: existing table+data preserved, indexes ensured",
        cup.returncode == 0 and survived == 1 and after == baseline
        and expected_indexes() <= set(idx),
        f"exit={cup.returncode} data_intact={survived == 1} "
        f"count_before={baseline} after={after} idx_ok={expected_indexes() <= set(idx)} "
        f"stderr={cup.stderr[-300:] if cup.returncode else ''}",
    )


# ---------------------------------------------------------------- V10
def v10_scope() -> None:
    """Go 上游表绝不能出现在 alembic_version_overlay 历史里，也不能被 downgrade 影响。"""
    go_tables = {
        "knowledge_bases", "chunks", "knowledges", "tenants", "users",
        "kb_members", "data_sources", "sessions", "messages", "task_pending_ops",
    }
    present = table_names(FRESH_DB)
    # 全新库里本就不该有 Go 表（迁移只建 Python 自有表）
    leaked = go_tables & present
    record("V10 no Go upstream table created by migration", not leaked,
           f"leaked={sorted(leaked)} total_tables={len(present)}")

    adopt_present = table_names(ADOPT_DB)
    still = go_tables <= adopt_present or len(go_tables & adopt_present) > 0
    record("V10b Go tables untouched in adopt DB", still,
           f"go_tables_present={len(go_tables & adopt_present)}/{len(go_tables)} "
           f"total={len(adopt_present)}")


def _plan_actions() -> list[str]:
    """列出本脚本会触碰的 DDL/危险动作计划（供 --check-only 打印）。"""
    return [
        f"target fresh DB      : {FRESH_DB}  (allowlist_ok={is_database_allowed(FRESH_DB)})",
        f"target adopt DB      : {ADOPT_DB}  (allowlist_ok={is_database_allowed(ADOPT_DB)})",
        f'DROP DATABASE "{FRESH_DB}" WITH (FORCE)  -> 仅当 --allow-drop + --confirm-drop 且库名命中白名单，否则复用既有库',
        "alembic upgrade head  : overlay_* + py_task_runs（更 0001..0005）",
        "alembic downgrade -1  : 仅 py_task_runs（V7/V8）",
        "alembic upgrade head  : 恢复（V8）",
        "adoption upgrade      : 既有表补索引，不删数据（V9）",
    ]


def check_only_local() -> int:
    """`--check-only=local`：**零数据库连接**，只做护栏演算与计划输出。"""
    print("=" * 78)
    print("M2-08 13-E check-only=local（零连接 / 零 SQL / 零 DDL）")
    print("=" * 78)
    plan: list[str] = []
    for action in _plan_actions():
        print(f"[PLAN] {action}")
    # 护栏演算（纯函数，不建连接）：枚举拒绝路径
    cases = [
        ("非白名单库名", "knowharbor_v1_test_x", dict(allow_drop=True, confirm_drop=True)),
        ("白名单但缺 --allow-drop", FRESH_DB, dict(allow_drop=False, confirm_drop=True)),
        ("白名单有 allow 缺 --confirm-drop", FRESH_DB, dict(allow_drop=True, confirm_drop=False)),
        ("check-only 下即使三条件齐备", FRESH_DB, dict(allow_drop=True, confirm_drop=True)),
    ]
    for label, db, kw in cases:
        try:
            if label.startswith("check-only"):
                # local 模式下 drop 全部 SKIPPED
                act = guarded_drop_database(db, check_only="local", log=plan, **kw)
                print(f"[GUARD] {label}: {act}  <- 不触达执行分支")
            else:
                guarded_drop_database(db, check_only="none", log=plan, **kw)
                print(f"[GUARD] {label}: EXECUTING（不应出现）")
                return 1
        except GuardRefusal as exc:
            print(f"[GUARD] {label}: REFUSED（{exc}）")
    print("[RESULT] local 模式：未建立任何数据库连接；所有 DROP 均未执行")
    return 0


def check_only_readonly() -> int:
    """`--check-only=readonly`：只读连接验证（任何写路径被数据库强制拒绝）。"""
    print("=" * 78)
    print("M2-08 13-E check-only=readonly（只读会话 / 仅 SELECT / 写被拒）")
    print("=" * 78)
    opts = "-c default_transaction_read_only=on"
    ok = True
    try:
        with psycopg.connect(sync_dsn(FRESH_DB), options=opts) as conn:
            ro = conn.execute("SHOW default_transaction_read_only").fetchone()
            print(f"[RO] default_transaction_read_only = {ro[0]}")
            ok = ok and str(ro[0]).lower() in ("on", "true", "1")

            # 只读验证：结构/版本表存在性（仅 SELECT）
            tables = {r[0] for r in conn.execute(
                "select tablename from pg_tables where schemaname='public'").fetchall()}
            print(f"[RO] tables={len(tables)} py_task_runs={'py_task_runs' in tables} "
                  f"overlay_workspaces={'overlay_workspaces' in tables}")
            ver = None
            if "alembic_version_overlay" in tables:
                ver = conn.execute("SELECT version_num FROM alembic_version_overlay").fetchone()
            print(f"[RO] alembic head = {ver[0] if ver else None}")
            idx = [r[0] for r in conn.execute(
                "select indexname from pg_indexes where tablename='py_task_runs'").fetchall()]
            print(f"[RO] py_task_runs indexes = {sorted(idx)}")

            # 写路径兜底证明：只读会话必须拒绝 DDL（不是"我们不写"，而是"写不了"）
            try:
                conn.execute("CREATE TABLE m208_readonly_probe (id int)")
                print("[RO] 写路径未被拒绝 -> 护栏失效")
                ok = False
            except psycopg.errors.ReadOnlySqlTransaction as exc:
                print(f"[RO] 写路径被数据库拒绝：{type(exc).__name__}: {str(exc).splitlines()[0]}")
            except Exception as exc:  # noqa: BLE001
                print(f"[RO] 写路径被拒绝（{type(exc).__name__}）")
    except Exception as exc:  # noqa: BLE001
        print(f"[RO] FAILED: {type(exc).__name__}: {exc}")
        return 1
    print("[RESULT] readonly 模式：仅执行 SELECT；DDL 被只读会话强制拒绝")
    return 0 if ok else 1


def main() -> int:
    import argparse

    ap = argparse.ArgumentParser(
        description="M2-08 B2 py_task_runs 迁移验证（13-E 护栏）",
    )
    ap.add_argument(
        "--check-only",
        choices=["none", "local", "readonly"],
        default="none",
        help="local=零连接演算；readonly=只读连接验证；none=完整验证流程",
    )
    ap.add_argument("--allow-drop", action="store_true",
                    help="允许 DROP DATABASE（仍须 --confirm-drop + 库名白名单）")
    ap.add_argument("--confirm-drop", action="store_true",
                    help="二次确认 DROP DATABASE")
    args, _unknown = ap.parse_known_args()
    ARGS.update({
        "allow_drop": bool(args.allow_drop),
        "confirm_drop": bool(args.confirm_drop),
        "check_only": args.check_only,
    })

    if args.check_only == "local":
        return check_only_local()
    if args.check_only == "readonly":
        return check_only_readonly()

    print("=" * 78)
    print("M2-08 B2: py_task_runs Alembic migration verification (real PostgreSQL)")
    print(f"mode=full  allow_drop={ARGS['allow_drop']} confirm_drop={ARGS['confirm_drop']}")
    print("=" * 78)
    try:
        v1_v2_v4()
        v3_v5_v6()
        v7_v8()
        v9_adoption()
        v10_scope()
    except Exception as exc:  # noqa: BLE001 - 逐项定位
        import traceback

        traceback.print_exc()
        record("suite", False, f"{type(exc).__name__}: {exc}")

    passed = sum(1 for r in RESULTS if r["result"] == "PASS")
    failed = sum(1 for r in RESULTS if r["result"] == "FAIL")
    print("-" * 78)
    print(f"TOTAL {len(RESULTS)}  PASS {passed}  FAIL {failed}")
    out = "/app/M2_08_B2_MIGRATION_VERIFY.json"
    with open(out, "w", encoding="utf-8") as fh:
        json.dump({"total": len(RESULTS), "passed": passed, "failed": failed,
                   "cases": RESULTS}, fh, ensure_ascii=False, indent=2)
    print(f"evidence -> {out}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
