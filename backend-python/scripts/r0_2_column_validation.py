"""R0.2 隔离库最终列级权限验证 + 六端点/边界回归（仅 WeKnora_AuthTest）。

流程：
1. 记录测试库当前（基线）权限；
2. 清空运行时角色在测试库的表/列/序列权限，应用**最终列级权限**：
   - SELECT(列清单) × 5 表
   - INSERT(8 列) auth_tokens
   - UPDATE(is_revoked,updated_at) auth_tokens
   - 无 users 写、无 tenant_members INSERT、无序列、无 DDL；
3. 运行 pytest（含 26 项原有集成测试 + R0.2 边界/权限测试），环境变量 R0_FINAL_GRANTS=1；
4. 恢复测试库基线权限并复核；
5. 输出 JSON（无 token/密码）。

不连接业务库执行任何写操作。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.core.config import Settings  # noqa: E402

TEST_DB = "WeKnora_AuthTest"
BUSINESS_DB = "WeKnora"
ROLE = "weknora_py_runtime"

AUTH_TABLES = ("users", "auth_tokens", "tenants", "tenant_members", "system_settings")

FINAL_COLUMN_GRANTS_SQL = f"""
GRANT USAGE ON SCHEMA public TO {ROLE};

GRANT SELECT (
  id, username, email, password_hash, avatar, tenant_id, is_active,
  can_access_all_tenants, is_system_admin, preferences, created_at, updated_at, deleted_at
) ON TABLE public.users TO {ROLE};

GRANT SELECT (id, user_id, token, token_type, expires_at, is_revoked)
  ON TABLE public.auth_tokens TO {ROLE};

GRANT SELECT (
  id, name, description, status, retriever_engines, business, storage_quota, storage_used,
  context_config, web_search_config, parser_engine_config, storage_engine_config,
  chat_history_config, retrieval_config, memory_config, assistant_config, credentials,
  created_at, updated_at, deleted_at
) ON TABLE public.tenants TO {ROLE};

GRANT SELECT (id, user_id, tenant_id, role, status, joined_at, deleted_at)
  ON TABLE public.tenant_members TO {ROLE};

GRANT SELECT (key, value) ON TABLE public.system_settings TO {ROLE};

GRANT INSERT (id, user_id, token, token_type, expires_at, is_revoked, created_at, updated_at)
  ON TABLE public.auth_tokens TO {ROLE};

GRANT UPDATE (is_revoked, updated_at) ON TABLE public.auth_tokens TO {ROLE};
"""

BASELINE_GRANTS_SQL = f"""
GRANT USAGE ON SCHEMA public TO {ROLE};
GRANT SELECT ON TABLE public.users, public.auth_tokens, public.tenants,
  public.tenant_members, public.system_settings TO {ROLE};
GRANT INSERT, UPDATE ON TABLE public.auth_tokens TO {ROLE};
GRANT UPDATE (preferences, tenant_id, updated_at) ON TABLE public.users TO {ROLE};
GRANT INSERT ON TABLE public.tenant_members TO {ROLE};
GRANT USAGE, SELECT ON SEQUENCE public.tenant_members_id_seq TO {ROLE};
"""


def _admin_engine():
    settings = Settings(_env_file=None)
    return create_engine(
        URL.create(
            drivername="postgresql+psycopg",
            username=settings.database_user,
            password=settings.database_password.get_secret_value(),
            host=settings.database_host,
            port=settings.database_port,
            database=TEST_DB,
        )
    )


def _runtime_engine():
    return create_engine(os.environ["AUTH_TEST_DATABASE_URL"])


def _table_columns(engine, table: str) -> list[str]:
    with engine.connect() as conn:
        return [
            row[0]
            for row in conn.execute(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema='public' AND table_name=:t ORDER BY ordinal_position"
                ),
                {"t": table},
            ).all()
        ]


def _reset_privileges(engine) -> None:
    """清除运行时角色在测试库的全部表/列/序列/schema 权限（用于切换档位）。"""
    tables = {table: _table_columns(engine, table) for table in AUTH_TABLES}
    with engine.begin() as conn:
        conn.execute(text(f"REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA public FROM {ROLE}"))
        conn.execute(text(f"REVOKE ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public FROM {ROLE}"))
        conn.execute(text(f"REVOKE ALL PRIVILEGES ON SCHEMA public FROM {ROLE}"))
        for table, columns in tables.items():
            cols = ", ".join(columns)
            for privilege in ("SELECT", "INSERT", "UPDATE", "REFERENCES"):
                conn.execute(
                    text(f"REVOKE {privilege} ({cols}) ON TABLE public.{table} FROM {ROLE}")
                )
    # 重新授予 schema USAGE（后续 GRANT 语句会再次授予，这里保证干净）
    with engine.begin() as conn:
        conn.execute(text(f"GRANT USAGE ON SCHEMA public TO {ROLE}"))


def _apply_sql(engine, sql: str) -> None:
    with engine.begin() as conn:
        for statement in sql.split(";"):
            statement = statement.strip()
            if statement:
                conn.execute(text(statement))


def _privilege_snapshot(engine) -> dict[str, Any]:
    snapshot: dict[str, Any] = {"table_privileges": [], "column_privileges": [], "sequences": []}
    with engine.connect() as conn:
        snapshot["table_privileges"] = [
            dict(row)
            for row in conn.execute(
                text(
                    "SELECT table_name, privilege_type FROM information_schema.table_privileges "
                    "WHERE grantee=:r AND table_schema='public' ORDER BY 1,2"
                ),
                {"r": ROLE},
            ).mappings().all()
        ]
        snapshot["column_privileges"] = [
            dict(row)
            for row in conn.execute(
                text(
                    "SELECT table_name, column_name, privilege_type "
                    "FROM information_schema.column_privileges "
                    "WHERE grantee=:r AND table_schema='public' ORDER BY 1,2,3"
                ),
                {"r": ROLE},
            ).mappings().all()
        ]
        snapshot["sequences"] = [
            dict(row)
            for row in conn.execute(
                text(
                    "WITH seqs AS MATERIALIZED ("
                    "  SELECT c.oid, c.relname FROM pg_class c "
                    "  JOIN pg_namespace n ON n.oid=c.relnamespace "
                    "  WHERE n.nspname='public' AND c.relkind='S'"
                    ") SELECT relname AS sequence_name, "
                    "has_sequence_privilege(:r, oid, 'USAGE') AS usage "
                    "FROM seqs WHERE has_sequence_privilege(:r, oid, 'USAGE') ORDER BY 1"
                ),
                {"r": ROLE},
            ).mappings().all()
        ]
    return snapshot


def _role_facts(engine) -> dict[str, Any]:
    facts: dict[str, Any] = {}
    with engine.connect() as conn:
        facts["attributes"] = dict(
            (
                conn.execute(
                    text(
                        "SELECT rolname, rolsuper, rolcreatedb, rolcreaterole, rolinherit, rolcanlogin, "
                        "rolreplication, rolbypassrls, rolconnlimit, rolvaliduntil, rolconfig "
                        "FROM pg_roles WHERE rolname=:r"
                    ),
                    {"r": ROLE},
                )
            ).mappings().first()
        )
        facts["memberships_as_member"] = int(
            conn.execute(
                text(
                    "SELECT count(*) FROM pg_auth_members m JOIN pg_roles r ON r.oid=m.member WHERE r.rolname=:r"
                ),
                {"r": ROLE},
            ).scalar_one()
        )
        facts["memberships_as_parent"] = int(
            conn.execute(
                text(
                    "SELECT count(*) FROM pg_auth_members m JOIN pg_roles r ON r.oid=m.roleid WHERE r.rolname=:r"
                ),
                {"r": ROLE},
            ).scalar_one()
        )
        facts["default_acl_count"] = int(
            conn.execute(text("SELECT count(*) FROM pg_default_acl")).scalar_one()
        )
        facts["public_privileges_on_auth_tables"] = int(
            conn.execute(
                text(
                    "SELECT count(*) FROM information_schema.table_privileges "
                    "WHERE grantee='PUBLIC' AND table_schema='public' AND table_name IN "
                    "('users','auth_tokens','tenants','tenant_members','system_settings')"
                )
            ).scalar_one()
        )
        facts["schema_usage"] = bool(
            conn.execute(text("SELECT has_schema_privilege(:r,'public','USAGE')"), {"r": ROLE}).scalar_one()
        )
        facts["schema_create"] = bool(
            conn.execute(text("SELECT has_schema_privilege(:r,'public','CREATE')"), {"r": ROLE}).scalar_one()
        )
        facts["database_create"] = bool(
            conn.execute(text("SELECT has_database_privilege(:r,:d,'CREATE')"), {"r": ROLE, "d": TEST_DB}).scalar_one()
        )
    return facts


def _business_privilege_count() -> int:
    settings = Settings(_env_file=None)
    engine = create_engine(
        URL.create(
            drivername="postgresql+psycopg",
            username=settings.database_user,
            password=settings.database_password.get_secret_value(),
            host=settings.database_host,
            port=settings.database_port,
            database=BUSINESS_DB,
        )
    )
    try:
        with engine.connect() as conn:
            return int(
                conn.execute(
                    text(
                        "SELECT count(*) FROM information_schema.table_privileges "
                        "WHERE grantee=:r"
                    ),
                    {"r": ROLE},
                ).scalar_one()
            )
    finally:
        engine.dispose()


def _run_pytest() -> dict[str, Any]:
    env = os.environ.copy()
    env["R0_FINAL_GRANTS"] = "1"
    completed = subprocess.run(
        [sys.executable, "-m", "pytest", "tests/integration", "-m", "integration"],
        cwd="/app",
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    combined = (completed.stdout or "") + "\n" + (completed.stderr or "")
    summary = re.search(r"(\d+) passed", combined)
    failed = re.findall(r"^FAILED (.+)$", combined, flags=re.MULTILINE)
    summary_line = next((line.strip() for line in combined.splitlines() if " passed" in line), "")
    return {
        "returncode": completed.returncode,
        "passed": int(summary.group(1)) if summary else None,
        "failed": failed,
        "summary_line": summary_line[-250:],
    }


def main() -> int:
    admin = _admin_engine()
    runtime = _runtime_engine()
    report: dict[str, Any] = {}
    try:
        report["role_facts"] = _role_facts(admin)
        report["baseline_snapshot"] = _privilege_snapshot(admin)
        report["business_runtime_table_privileges"] = _business_privilege_count()

        _reset_privileges(admin)
        _apply_sql(admin, FINAL_COLUMN_GRANTS_SQL)
        report["final_snapshot"] = _privilege_snapshot(admin)

        # 运行时实际身份
        with runtime.connect() as conn:
            report["runtime_identity"] = dict(
                (
                    conn.execute(
                        text(
                            "SELECT current_user, session_user, current_database(), current_schema(), "
                            "(SELECT rolsuper FROM pg_roles WHERE rolname=current_user) AS is_superuser, "
                            "(SELECT rolinherit FROM pg_roles WHERE rolname=current_user) AS role_inherit"
                        )
                    )
                ).mappings().one()
            )

        report["pytest"] = _run_pytest()
    finally:
        try:
            _reset_privileges(admin)
            _apply_sql(admin, BASELINE_GRANTS_SQL)
            report["restored_snapshot"] = _privilege_snapshot(admin)
        except Exception as exc:  # noqa: BLE001
            report["restore_error"] = type(exc).__name__
        runtime.dispose()
        admin.dispose()

    print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())