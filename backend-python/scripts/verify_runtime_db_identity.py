"""R0 运行时数据库身份/权限核对（只读；不打印 DSN/密码/Token）。

在 Python 容器内执行：
    python scripts/verify_runtime_db_identity.py --expect runtime
    python scripts/verify_runtime_db_identity.py --expect postgres

退出码：
    0 = 期望项全部满足
    1 = 连接失败或存在不满足项（只输出失败项名称，不输出敏感值）
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

import psycopg
from sqlalchemy.engine import URL, make_url

ROOT = __import__("os").path.dirname(__import__("os").path.dirname(__import__("os").path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app.core.config import Settings  # noqa: E402
from app.db.session import resolve_database_url  # noqa: E402

TARGET_TABLES = ("users", "auth_tokens", "tenants", "tenant_members", "system_settings")
EXPECTED_COLUMN_COUNTS = {"SELECT": 48, "INSERT": 8, "UPDATE": 2}
BOUNDARY = "public"

SELECT_COLUMNS: dict[str, tuple[str, ...]] = {
    "users": (
        "id", "username", "email", "password_hash", "avatar", "tenant_id", "is_active",
        "can_access_all_tenants", "is_system_admin", "preferences", "created_at", "updated_at", "deleted_at",
    ),
    "auth_tokens": ("id", "user_id", "token", "token_type", "expires_at", "is_revoked"),
    "tenants": (
        "id", "name", "description", "status", "retriever_engines", "business", "storage_quota",
        "storage_used", "context_config", "web_search_config", "parser_engine_config",
        "storage_engine_config", "chat_history_config", "retrieval_config", "memory_config",
        "assistant_config", "credentials", "created_at", "updated_at", "deleted_at",
    ),
    "tenant_members": ("id", "user_id", "tenant_id", "role", "status", "joined_at", "deleted_at"),
    "system_settings": ("key", "value"),
}
INSERT_COLUMNS: dict[str, tuple[str, ...]] = {
    "auth_tokens": ("id", "user_id", "token", "token_type", "expires_at", "is_revoked", "created_at", "updated_at"),
}
UPDATE_COLUMNS: dict[str, tuple[str, ...]] = {
    "auth_tokens": ("is_revoked", "updated_at"),
}
EXPECTED_COLUMN_ACL: set[tuple[str, str, str]] = (
    {(table, column, "SELECT") for table, columns in SELECT_COLUMNS.items() for column in columns}
    | {(table, column, "INSERT") for table, columns in INSERT_COLUMNS.items() for column in columns}
    | {(table, column, "UPDATE") for table, columns in UPDATE_COLUMNS.items() for column in columns}
)


def _connect(settings: Settings) -> psycopg.Connection:
    url: URL | None = resolve_database_url(settings)
    if url is None:
        raise RuntimeError("database connection is not configured")
    return psycopg.connect(
        host=url.host,
        port=url.port,
        dbname=url.database,
        user=url.username,
        password=url.password,
        connect_timeout=int(settings.database_connect_timeout),
    )


def _scalar(cur: psycopg.Cursor, sql: str, params: tuple[Any, ...] = ()) -> Any:
    cur.execute(sql, params)
    row = cur.fetchone()
    return row[0] if row else None


def _facts(cur: psycopg.Cursor) -> dict[str, Any]:
    cur.execute("SELECT current_user, session_user, current_database(), current_schema()")
    current_user, session_user, database, schema = cur.fetchone()
    cur.execute(
        "SELECT rolsuper, rolbypassrls, rolcreatedb, rolcreaterole, rolreplication, rolinherit "
        "FROM pg_roles WHERE rolname = current_user"
    )
    attrs = cur.fetchone()

    table_privs = int(
        _scalar(
            cur,
            "SELECT count(*) FROM information_schema.table_privileges WHERE grantee = current_user",
        )
    )
    column_counts: dict[str, int] = {}
    cur.execute(
        "SELECT privilege_type, count(*) FROM information_schema.column_privileges "
        "WHERE grantee = current_user GROUP BY privilege_type"
    )
    for privilege_type, count in cur.fetchall():
        column_counts[privilege_type] = int(count)

    # 直接列级 ACL（区分 PUBLIC / 角色自身）
    cur.execute(
        """
        WITH target(table_name) AS (
          VALUES ('users'),('auth_tokens'),('tenants'),('tenant_members'),('system_settings')
        )
        SELECT
          count(*) FILTER (WHERE x.grantee = (SELECT oid FROM pg_roles WHERE rolname = current_user)
                            AND x.privilege_type = 'SELECT'),
          count(*) FILTER (WHERE x.grantee = (SELECT oid FROM pg_roles WHERE rolname = current_user)
                            AND x.privilege_type = 'INSERT'),
          count(*) FILTER (WHERE x.grantee = (SELECT oid FROM pg_roles WHERE rolname = current_user)
                            AND x.privilege_type = 'UPDATE'),
          count(*) FILTER (WHERE x.grantee = 0)
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        JOIN target t ON t.table_name = c.relname
        JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
        CROSS JOIN LATERAL aclexplode(a.attacl) x
        WHERE n.nspname = 'public'
          AND (x.grantee = 0 OR x.grantee = (SELECT oid FROM pg_roles WHERE rolname = current_user))
        """
    )
    direct_select, direct_insert, direct_update, public_column_grants = (int(v) for v in cur.fetchone())

    # 直接列级 ACL 集合（逐列，供精确集合比较）
    cur.execute(
        """
        SELECT c.relname::text, a.attname::text, x.privilege_type::text
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
        CROSS JOIN LATERAL aclexplode(a.attacl) x
        WHERE n.nspname = 'public'
          AND c.relname = ANY(%s)
          AND x.grantee = (SELECT oid FROM pg_roles WHERE rolname = current_user)
        """,
        (list(TARGET_TABLES),),
    )
    direct_column_acl_set = {(row[0], row[1], row[2]) for row in cur.fetchall()}

    # 直接表级 ACL 与 PUBLIC 表级 ACL
    cur.execute(
        """
        SELECT
          count(*) FILTER (WHERE x.grantee = (SELECT oid FROM pg_roles WHERE rolname = current_user)),
          count(*) FILTER (WHERE x.grantee = 0)
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        CROSS JOIN LATERAL aclexplode(c.relacl) x
        WHERE n.nspname = 'public' AND c.relname = ANY(%s)
        """,
        (list(TARGET_TABLES),),
    )
    direct_table_acl_role, public_table_acl = (int(v) for v in cur.fetchone())
    owned_target_tables = int(
        _scalar(
            cur,
            "SELECT count(*) FROM pg_tables WHERE tableowner = current_user AND tablename = ANY(%s)",
            (list(TARGET_TABLES),),
        )
    )

    # 表级/列级有效权限矩阵
    any_columns: dict[str, dict[str, bool]] = {}
    for table in TARGET_TABLES:
        any_columns[table] = {
            "select": bool(
                _scalar(cur, "SELECT has_any_column_privilege(current_user, %s, 'SELECT')", (f"public.{table}",))
            ),
            "insert": bool(
                _scalar(cur, "SELECT has_any_column_privilege(current_user, %s, 'INSERT')", (f"public.{table}",))
            ),
            "update": bool(
                _scalar(cur, "SELECT has_any_column_privilege(current_user, %s, 'UPDATE')", (f"public.{table}",))
            ),
        }

    sequence_usage = int(
        _scalar(
            cur,
            """
            WITH seqs AS MATERIALIZED (
              SELECT c.oid FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
              WHERE n.nspname = 'public' AND c.relkind = 'S'
            )
            SELECT count(*) FROM seqs WHERE has_sequence_privilege(current_user, oid, 'USAGE')
            """,
        )
    )
    memberships_as_member = int(
        _scalar(
            cur,
            "SELECT count(*) FROM pg_auth_members m JOIN pg_roles r ON r.oid = m.member "
            "WHERE r.rolname = current_user",
        )
    )
    memberships_as_parent = int(
        _scalar(
            cur,
            "SELECT count(*) FROM pg_auth_members m JOIN pg_roles r ON r.oid = m.roleid "
            "WHERE r.rolname = current_user",
        )
    )
    default_acl_rows = int(_scalar(cur, "SELECT count(*) FROM pg_default_acl"))

    schema_usage = bool(_scalar(cur, "SELECT has_schema_privilege(current_user, 'public', 'USAGE')"))
    schema_create = bool(_scalar(cur, "SELECT has_schema_privilege(current_user, 'public', 'CREATE')"))
    db_connect = bool(_scalar(cur, "SELECT has_database_privilege(current_user, current_database(), 'CONNECT')"))
    db_temp = bool(_scalar(cur, "SELECT has_database_privilege(current_user, current_database(), 'TEMP')"))
    db_create = bool(_scalar(cur, "SELECT has_database_privilege(current_user, current_database(), 'CREATE')"))

    return {
        "current_user": current_user,
        "session_user": session_user,
        "database": database,
        "schema": schema,
        "attributes": {
            "rolsuper": bool(attrs[0]),
            "rolbypassrls": bool(attrs[1]),
            "rolcreatedb": bool(attrs[2]),
            "rolcreaterole": bool(attrs[3]),
            "rolreplication": bool(attrs[4]),
            "rolinherit": bool(attrs[5]),
        },
        "table_privilege_rows": table_privs,
        "column_privilege_counts": column_counts,
        "direct_column_acl_counts": {
            "select": direct_select,
            "insert": direct_insert,
            "update": direct_update,
            "public": public_column_grants,
        },
        "direct_column_acl_set": sorted(direct_column_acl_set),
        "direct_table_acl_role": direct_table_acl_role,
        "public_table_acl": public_table_acl,
        "owned_target_tables": owned_target_tables,
        "any_column_privileges": any_columns,
        "sequence_usage_count": sequence_usage,
        "memberships_as_member": memberships_as_member,
        "memberships_as_parent": memberships_as_parent,
        "default_acl_rows": default_acl_rows,
        "schema_usage": schema_usage,
        "schema_create": schema_create,
        "db_connect": db_connect,
        "db_temp": db_temp,
        "db_create": db_create,
    }


def _negative_unapproved_column_read(settings: Settings) -> bool:
    """真实执行未授权列负向读取；返回 True 表示被拒绝（预期）。

    说明：password_hash 是 R0.2 已批准的登录必需 SELECT 列，不能作为“应拒绝”的负向样本；
    这里使用未获授权的 tenants.agent_config 作为负向样本。password_hash 的访问由
    精确列集合断言保证（只允许 SELECT，不允许 UPDATE）。
    """
    try:
        with _connect(settings) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT agent_config FROM public.tenants LIMIT 1")
                cur.fetchall()
    except psycopg.errors.InsufficientPrivilege:
        return True
    return False


def _runtime_checks(
    facts: dict[str, Any], expected_database: str = "WeKnora", negative_unapproved_read_denied: bool = False
) -> list[str]:
    failures: list[str] = []
    if facts["current_user"] != "weknora_py_runtime":
        failures.append("current_user")
    if facts["session_user"] != "weknora_py_runtime":
        failures.append("session_user")
    if facts["database"] != expected_database:
        failures.append("database")
    attrs = facts["attributes"]
    for key in ("rolsuper", "rolbypassrls", "rolcreatedb", "rolcreaterole", "rolreplication", "rolinherit"):
        if bool(attrs.get(key)):
            failures.append(key)
    if facts["table_privilege_rows"] != 0:
        failures.append("table_privilege_rows")
    for privilege_type, expected in EXPECTED_COLUMN_COUNTS.items():
        if facts["column_privilege_counts"].get(privilege_type, 0) != expected:
            failures.append(f"column_{privilege_type.lower()}_count")
    direct = facts["direct_column_acl_counts"]
    for key, expected in (("select", 48), ("insert", 8), ("update", 2), ("public", 0)):
        if direct.get(key) != expected:
            failures.append(f"direct_column_acl_{key}")
    if facts["direct_table_acl_role"] != 0:
        failures.append("direct_table_acl_role")
    if facts["public_table_acl"] != 0:
        failures.append("public_table_acl")
    if facts["owned_target_tables"] != 0:
        failures.append("owned_target_tables")
    actual_acl = {(row[0], row[1], row[2]) for row in facts["direct_column_acl_set"]}
    if actual_acl != EXPECTED_COLUMN_ACL:
        failures.append("exact_column_acl_set")
    if not negative_unapproved_read_denied:
        failures.append("negative_unapproved_column_read_not_denied")
    expected_any = {
        "users": (True, False, False),
        "auth_tokens": (True, True, True),
        "tenants": (True, False, False),
        "tenant_members": (True, False, False),
        "system_settings": (True, False, False),
    }
    for table, (select, insert, update) in expected_any.items():
        got = facts["any_column_privileges"][table]
        if got["select"] != select:
            failures.append(f"{table}_any_select")
        if got["insert"] != insert:
            failures.append(f"{table}_any_insert")
        if got["update"] != update:
            failures.append(f"{table}_any_update")
    if facts["sequence_usage_count"] != 0:
        failures.append("sequence_usage")
    if facts["memberships_as_member"] != 0 or facts["memberships_as_parent"] != 0:
        failures.append("role_memberships")
    if facts["default_acl_rows"] != 0:
        failures.append("default_acl")
    if not facts["schema_usage"]:
        failures.append("schema_usage")
    if facts["schema_create"]:
        failures.append("schema_create")
    if not facts["db_connect"] or not facts["db_temp"]:
        failures.append("db_connect_or_temp")
    if facts["db_create"]:
        failures.append("db_create")
    return failures


def _postgres_checks(facts: dict[str, Any], expected_database: str = "WeKnora") -> list[str]:
    failures: list[str] = []
    if facts["current_user"] != "postgres":
        failures.append("current_user")
    if facts["session_user"] != "postgres":
        failures.append("session_user")
    if facts["database"] != expected_database:
        failures.append("database")
    if not facts["attributes"]["rolsuper"]:
        failures.append("rolsuper")
    return failures


def main() -> int:
    parser = argparse.ArgumentParser(description="Check runtime database identity and privileges")
    parser.add_argument("--expect", choices=("runtime", "postgres", "any"), default="runtime")
    parser.add_argument("--database-name", default="WeKnora", help="expected database name; production default WeKnora")
    args = parser.parse_args()

    settings = Settings(_env_file=None)
    negative_denied = False
    try:
        with _connect(settings) as conn:
            with conn.cursor() as cur:
                facts = _facts(cur)
        if args.expect == "runtime":
            negative_denied = _negative_unapproved_column_read(settings)
    except Exception as exc:  # noqa: BLE001 - 只输出类型，避免 URL/密码
        print(json.dumps({"ok": False, "error": type(exc).__name__}, ensure_ascii=False))
        return 1

    failures: list[str] = []
    if args.expect == "runtime":
        failures = _runtime_checks(facts, args.database_name, negative_denied)
    elif args.expect == "postgres":
        failures = _postgres_checks(facts, args.database_name)

    facts["expected"] = args.expect
    facts["expected_database"] = args.database_name
    facts["negative_unapproved_column_denied"] = negative_denied
    facts["failures"] = failures
    facts["ok"] = not failures
    print(json.dumps(facts, ensure_ascii=False, sort_keys=True))
    return 0 if not failures else 1


if __name__ == "__main__":
    raise SystemExit(main())