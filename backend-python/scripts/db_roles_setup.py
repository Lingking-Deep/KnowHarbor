"""创建/校验 Python 认证所需的两个最小权限 PostgreSQL 角色。

角色：
- weknora_py_shadow  : 只读（影子验证用）。仅 SELECT 认证相关表。
- weknora_py_runtime : 认证运行时用。SELECT + auth_tokens 的 INSERT/UPDATE +
                       users.preferences 的列级 UPDATE + tenant_members 的 INSERT（孤儿空间自愈）。

禁止授予：SUPERUSER / CREATEDB / CREATEROLE / BYPASSRLS / REPLICATION。

安全：
- 密码由脚本随机生成（32 hex），保存到 backend-python/.secrets/db_roles.env（已 gitignore）；
- 密码只通过 psql stdin 传给数据库，不出现在命令行参数、日志或报告；
- 本脚本只创建角色/授权，不修改表结构、不写业务数据。

用法（PowerShell，仓库根目录）：
    python backend-python\\scripts\\db_roles_setup.py --check      # 只校验
    python backend-python\\scripts\\db_roles_setup.py --apply      # 创建/更新角色与授权
    python backend-python\\scripts\\db_roles_setup.py --rollback   # 删除两个角色（需确认）
"""

from __future__ import annotations

import argparse
import secrets
import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SECRETS_DIR = PROJECT_ROOT / ".secrets"
SECRETS_FILE = SECRETS_DIR / "db_roles.env"

CONTAINER = "WeKnora-postgres"
ADMIN_USER = "postgres"

SHADOW_ROLE = "weknora_py_shadow"
RUNTIME_ROLE = "weknora_py_runtime"
BUSINESS_DB = "WeKnora"
TEST_DB = "WeKnora_AuthTest"

# 认证运行所需的最小表集合（依据 docs/AUTH_MIGRATION.md 与 契约定义数据访问）
AUTH_TABLES = ("users", "auth_tokens", "tenants", "tenant_members")

ROLE_ATTRS = (
    "LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION "
    "NOBYPASSRLS CONNECTION LIMIT 10"
)


def _load_or_create_passwords() -> dict[str, str]:
    SECRETS_DIR.mkdir(parents=True, exist_ok=True)
    values: dict[str, str] = {}
    if SECRETS_FILE.exists():
        for line in SECRETS_FILE.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.strip().startswith("#"):
                key, _, val = line.partition("=")
                values[key.strip()] = val.strip()
    changed = False
    for key in ("PY_SHADOW_DB_PASSWORD", "PY_RUNTIME_DB_PASSWORD"):
        if not values.get(key):
            values[key] = secrets.token_hex(16)  # 32 hex chars, URL/SQL-safe
            changed = True
    if changed:
        SECRETS_FILE.write_text(
            "# 自动生成：Python 认证数据库角色密码（禁止提交/外传）\n"
            f"PY_SHADOW_DB_PASSWORD={values['PY_SHADOW_DB_PASSWORD']}\n"
            f"PY_RUNTIME_DB_PASSWORD={values['PY_RUNTIME_DB_PASSWORD']}\n",
            encoding="utf-8",
        )
        try:
            SECRETS_FILE.chmod(0o600)
        except OSError:
            pass
    return values


def _psql(db: str, sql: str) -> subprocess.CompletedProcess:
    """通过 stdin 执行 SQL，避免密码出现在命令行参数、进程列表中。"""
    return subprocess.run(
        ["docker", "exec", "-i", CONTAINER, "psql", "-U", ADMIN_USER, "-d", db, "-v", "ON_ERROR_STOP=1", "-q"],
        input=sql,
        text=True,
        capture_output=True,
        check=False,
    )


def _role_block(role: str, password: str) -> str:
    return f"""
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{role}') THEN
    CREATE ROLE {role} {ROLE_ATTRS};
  END IF;
END $$;
ALTER ROLE {role} WITH PASSWORD '{password}' {ROLE_ATTRS};
"""


def build_shadow_sql(password: str) -> str:
    selects = ", ".join(f"public.{table}" for table in AUTH_TABLES)
    return _role_block(SHADOW_ROLE, password) + f"""
GRANT CONNECT ON DATABASE "{BUSINESS_DB}" TO {SHADOW_ROLE};
GRANT USAGE ON SCHEMA public TO {SHADOW_ROLE};
GRANT SELECT ON TABLE {selects} TO {SHADOW_ROLE};
-- 显式不授予任何写权限/DDL；不授予 BYPASSRLS
"""


def build_runtime_sql(password: str) -> str:
    selects = ", ".join(f"public.{table}" for table in AUTH_TABLES)
    return _role_block(RUNTIME_ROLE, password) + f"""
GRANT CONNECT ON DATABASE "{TEST_DB}" TO {RUNTIME_ROLE};
GRANT USAGE ON SCHEMA public TO {RUNTIME_ROLE};
GRANT SELECT ON TABLE {selects}, public.system_settings TO {RUNTIME_ROLE};
GRANT INSERT, UPDATE ON TABLE public.auth_tokens TO {RUNTIME_ROLE};
GRANT UPDATE (preferences) ON TABLE public.users TO {RUNTIME_ROLE};
GRANT INSERT ON TABLE public.tenant_members TO {RUNTIME_ROLE};
GRANT USAGE, SELECT ON SEQUENCE public.tenant_members_id_seq TO {RUNTIME_ROLE};
-- 无 DELETE / TRUNCATE / DDL / 序列 OWNERSHIP
"""


def build_rollback_sql() -> str:
    return f"""
REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA public FROM {SHADOW_ROLE};
REVOKE ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public FROM {SHADOW_ROLE};
REVOKE ALL PRIVILEGES ON SCHEMA public FROM {SHADOW_ROLE};
REVOKE CONNECT ON DATABASE "{BUSINESS_DB}" FROM {SHADOW_ROLE};
REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA public FROM {RUNTIME_ROLE};
REVOKE ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public FROM {RUNTIME_ROLE};
REVOKE ALL PRIVILEGES ON SCHEMA public FROM {RUNTIME_ROLE};
REVOKE CONNECT ON DATABASE "{TEST_DB}" FROM {RUNTIME_ROLE};
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{SHADOW_ROLE}') THEN
    DROP ROLE {SHADOW_ROLE};
  END IF;
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{RUNTIME_ROLE}') THEN
    DROP ROLE {RUNTIME_ROLE};
  END IF;
END $$;
"""


SHADOW_VERIFY_SQL = f"""
SELECT rolname, rolsuper, rolcreatedb, rolcreaterole, rolbypassrls, rolcanlogin, rolconnlimit
FROM pg_roles WHERE rolname = '{SHADOW_ROLE}';
SELECT 'users:SELECT' AS priv, has_table_privilege('{SHADOW_ROLE}','public.users','SELECT') AS allowed
UNION ALL SELECT 'auth_tokens:SELECT', has_table_privilege('{SHADOW_ROLE}','public.auth_tokens','SELECT')
UNION ALL SELECT 'tenants:SELECT', has_table_privilege('{SHADOW_ROLE}','public.tenants','SELECT')
UNION ALL SELECT 'tenant_members:SELECT', has_table_privilege('{SHADOW_ROLE}','public.tenant_members','SELECT')
UNION ALL SELECT 'auth_tokens:INSERT', has_table_privilege('{SHADOW_ROLE}','public.auth_tokens','INSERT')
UNION ALL SELECT 'auth_tokens:UPDATE', has_table_privilege('{SHADOW_ROLE}','public.auth_tokens','UPDATE')
UNION ALL SELECT 'auth_tokens:DELETE', has_table_privilege('{SHADOW_ROLE}','public.auth_tokens','DELETE')
UNION ALL SELECT 'schema:CREATE', has_schema_privilege('{SHADOW_ROLE}','public','CREATE')
UNION ALL SELECT 'database:CREATE', has_database_privilege('{SHADOW_ROLE}','{BUSINESS_DB}','CREATE');
SELECT count(*) AS tables_owned FROM pg_tables WHERE tableowner = '{SHADOW_ROLE}';
"""

RUNTIME_VERIFY_SQL = f"""
SELECT rolname, rolsuper, rolcreatedb, rolcreaterole, rolbypassrls, rolcanlogin, rolconnlimit
FROM pg_roles WHERE rolname = '{RUNTIME_ROLE}';
SELECT 'users:SELECT' AS priv, has_table_privilege('{RUNTIME_ROLE}','public.users','SELECT') AS allowed
UNION ALL SELECT 'auth_tokens:SELECT', has_table_privilege('{RUNTIME_ROLE}','public.auth_tokens','SELECT')
UNION ALL SELECT 'auth_tokens:INSERT', has_table_privilege('{RUNTIME_ROLE}','public.auth_tokens','INSERT')
UNION ALL SELECT 'auth_tokens:UPDATE', has_table_privilege('{RUNTIME_ROLE}','public.auth_tokens','UPDATE')
UNION ALL SELECT 'auth_tokens:DELETE', has_table_privilege('{RUNTIME_ROLE}','public.auth_tokens','DELETE')
UNION ALL SELECT 'users:UPDATE(any column)', has_table_privilege('{RUNTIME_ROLE}','public.users','UPDATE')
UNION ALL SELECT 'users:UPDATE(preferences)', has_column_privilege('{RUNTIME_ROLE}','public.users','preferences','UPDATE')
UNION ALL SELECT 'tenant_members:INSERT', has_table_privilege('{RUNTIME_ROLE}','public.tenant_members','INSERT')
UNION ALL SELECT 'sequence:USAGE', has_sequence_privilege('{RUNTIME_ROLE}','public.tenant_members_id_seq','USAGE')
UNION ALL SELECT 'schema:CREATE', has_schema_privilege('{RUNTIME_ROLE}','public','CREATE')
UNION ALL SELECT 'database:CREATE', has_database_privilege('{RUNTIME_ROLE}','{TEST_DB}','CREATE');
SELECT count(*) AS tables_owned FROM pg_tables WHERE tableowner = '{RUNTIME_ROLE}';
"""


def _run_sql(db: str, sql: str, label: str) -> bool:
    result = _psql(db, sql)
    if result.returncode != 0:
        # 只输出错误类型/摘要，避免把含密码的 SQL 打进日志
        print(f"[FAIL] {label}: psql exit={result.returncode}")
        print(f"       stderr(first line): {result.stderr.splitlines()[0] if result.stderr else ''}")
        return False
    print(f"[OK]   {label}")
    return True


def verify() -> bool:
    checks: list[tuple[str, str, str]] = [
        (BUSINESS_DB, SHADOW_VERIFY_SQL, "shadow role on business DB"),
        (TEST_DB, RUNTIME_VERIFY_SQL, "runtime role on test DB"),
    ]
    ok = True
    for db, sql, label in checks:
        result = _psql(db, sql)
        if result.returncode != 0:
            print(f"[FAIL] verify {label}: {result.stderr.strip()[:200]}")
            ok = False
            continue
        print(f"\n--- {label} ({db}) ---")
        print(result.stdout.strip())
    return ok


def main() -> int:
    parser = argparse.ArgumentParser(description="Setup least-privilege PostgreSQL roles for Python auth")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--apply", action="store_true", help="create/refresh roles and grants")
    group.add_argument("--check", action="store_true", help="verify attributes/privileges only")
    group.add_argument("--rollback", action="store_true", help="revoke and drop the two roles")
    args = parser.parse_args()

    if args.check:
        return 0 if verify() else 1

    if args.rollback:
        ok = _run_sql(BUSINESS_DB, build_rollback_sql(), "rollback roles")
        verify()  # 输出删除后的状态供人工确认
        return 0 if ok else 1

    passwords = _load_or_create_passwords()
    print(f"[INFO] secrets file: {SECRETS_FILE} (contents never printed)")
    shadow_ok = _run_sql(BUSINESS_DB, build_shadow_sql(passwords["PY_SHADOW_DB_PASSWORD"]), "shadow role + read-only grants (WeKnora)")
    runtime_ok = _run_sql(TEST_DB, build_runtime_sql(passwords["PY_RUNTIME_DB_PASSWORD"]), "runtime role + minimal grants (WeKnora_AuthTest)")
    print("\n[INFO] passwords: <redacted>")
    verified = verify()
    return 0 if shadow_ok and runtime_ok and verified else 1


if __name__ == "__main__":
    sys.exit(main())
