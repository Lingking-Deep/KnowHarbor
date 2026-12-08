"""R0 最小权限复核的隔离库验证脚本（仅操作 WeKnora_AuthTest，不触碰业务库写权限）。

做什么：
1. 采集角色/权限事实（pg_roles、pg_auth_members、pg_default_acl、PUBLIC 权限、表/序列权限）；
2. 在测试库构造边界场景数据（tenantless / stale home / stale preference / orphan tenant）；
3. 先在基线权限下记录边界场景行为（对照）；
4. 将运行时角色收紧到「R0 建议最小权限」：
      5 表 SELECT
      auth_tokens INSERT
      auth_tokens UPDATE (is_revoked, updated_at)   ← 列级
      （不授 users 任何 UPDATE、不授 tenant_members INSERT、不授序列）
5. 在收紧权限下运行 26 项集成测试（六端点完整回归）；
6. 用运行时连接验证身份/权限矩阵/负向越权操作全部被拒绝；
7. 记录边界场景在收紧权限下的实际行为（暴露「需要代码降级」的点）；
8. 恢复测试库基线权限、清理临时数据、验证恢复。

安全：
- 只连接 WeKnora_AuthTest；
- 不打印 token/password/JWT；报告只含状态码、SQLSTATE、布尔与计数；
- 不修改业务库任何权限（仅只读查询角色配置）。
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import URL
from sqlalchemy.exc import DBAPIError, ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.core.config import Settings  # noqa: E402
from app.core.security import (  # noqa: E402
    create_access_token,
    hash_password,
)
from app.main import create_app  # noqa: E402

TEST_DB = "WeKnora_AuthTest"
BUSINESS_DB = "WeKnora"
RUNTIME_ROLE = "weknora_py_runtime"

# ---- 固定测试数据（仅测试库）----
T_ORPHAN = "R0-Tenant-Orphan"
T_STALE = "R0-Tenant-Stale"
T_ACTIVE = "R0-Tenant-Active"
U_TENANTLESS_ID = "d0000000-0000-4000-8000-000000000001"
U_STALE_HOME_ID = "d0000000-0000-4000-8000-000000000002"
U_ORPHAN_ID = "d0000000-0000-4000-8000-000000000003"
U_STALE_PREF_ID = "d0000000-0000-4000-8000-000000000004"
U_EMAILS = {
    U_TENANTLESS_ID: "r0-tenantless@example.local",
    U_STALE_HOME_ID: "r0-stale-home@example.local",
    U_ORPHAN_ID: "r0-orphan@example.local",
    U_STALE_PREF_ID: "r0-stale-pref@example.local",
}
ALL_SCENARIO_IDS = list(U_EMAILS)

BASELINE_GRANTS_SQL = f"""
REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA public FROM {RUNTIME_ROLE};
REVOKE ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public FROM {RUNTIME_ROLE};
GRANT USAGE ON SCHEMA public TO {RUNTIME_ROLE};
GRANT SELECT ON TABLE public.users, public.auth_tokens, public.tenants, public.tenant_members,
  public.system_settings TO {RUNTIME_ROLE};
GRANT INSERT, UPDATE ON TABLE public.auth_tokens TO {RUNTIME_ROLE};
GRANT UPDATE (preferences, tenant_id, updated_at) ON TABLE public.users TO {RUNTIME_ROLE};
GRANT INSERT ON TABLE public.tenant_members TO {RUNTIME_ROLE};
GRANT USAGE, SELECT ON SEQUENCE public.tenant_members_id_seq TO {RUNTIME_ROLE};
"""

TIGHT_GRANTS_SQL = f"""
REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA public FROM {RUNTIME_ROLE};
REVOKE ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public FROM {RUNTIME_ROLE};
GRANT USAGE ON SCHEMA public TO {RUNTIME_ROLE};
GRANT SELECT ON TABLE public.users, public.auth_tokens, public.tenants, public.tenant_members,
  public.system_settings TO {RUNTIME_ROLE};
GRANT INSERT ON TABLE public.auth_tokens TO {RUNTIME_ROLE};
GRANT UPDATE (is_revoked, updated_at) ON TABLE public.auth_tokens TO {RUNTIME_ROLE};
"""

# 更紧一档：连 INSERT 也列级化（仅本次验证可行性）
TIGHT_COLUMN_INSERT_SQL = f"""
REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA public FROM {RUNTIME_ROLE};
REVOKE ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public FROM {RUNTIME_ROLE};
GRANT USAGE ON SCHEMA public TO {RUNTIME_ROLE};
GRANT SELECT ON TABLE public.users, public.auth_tokens, public.tenants, public.tenant_members,
  public.system_settings TO {RUNTIME_ROLE};
GRANT INSERT (id, user_id, token, token_type, expires_at, is_revoked, created_at, updated_at)
  ON TABLE public.auth_tokens TO {RUNTIME_ROLE};
GRANT UPDATE (is_revoked, updated_at) ON TABLE public.auth_tokens TO {RUNTIME_ROLE};
"""

SEED_SQL = f"""
DELETE FROM auth_tokens WHERE user_id IN ('{U_TENANTLESS_ID}','{U_STALE_HOME_ID}','{U_ORPHAN_ID}','{U_STALE_PREF_ID}');
DELETE FROM tenant_members WHERE user_id IN ('{U_TENANTLESS_ID}','{U_STALE_HOME_ID}','{U_ORPHAN_ID}','{U_STALE_PREF_ID}');
DELETE FROM users WHERE id IN ('{U_TENANTLESS_ID}','{U_STALE_HOME_ID}','{U_ORPHAN_ID}','{U_STALE_PREF_ID}');
DELETE FROM tenants WHERE name IN ('{T_ORPHAN}','{T_STALE}','{T_ACTIVE}');
INSERT INTO tenants (name, description, status, business, created_at, updated_at)
VALUES ('{T_ORPHAN}', 'r0 orphan tenant (no members)', 'active', '', now(), now());
INSERT INTO tenants (name, description, status, business, created_at, updated_at)
VALUES ('{T_STALE}', 'r0 stale home tenant', 'active', '', now(), now());
INSERT INTO tenants (name, description, status, business, created_at, updated_at)
VALUES ('{T_ACTIVE}', 'r0 active tenant', 'active', '', now(), now());
INSERT INTO users (id, username, email, password_hash, avatar, tenant_id, is_active,
  can_access_all_tenants, is_system_admin, preferences, created_at, updated_at)
SELECT '{U_TENANTLESS_ID}', 'r0_tenantless', '{U_EMAILS[U_TENANTLESS_ID]}', :pwd_hash, '', NULL, true,
  false, false, '{{}}'::jsonb, now(), now();
INSERT INTO users (id, username, email, password_hash, avatar, tenant_id, is_active,
  can_access_all_tenants, is_system_admin, preferences, created_at, updated_at)
SELECT '{U_STALE_HOME_ID}', 'r0_stale_home', '{U_EMAILS[U_STALE_HOME_ID]}', :pwd_hash, '',
  (SELECT id FROM tenants WHERE name='{T_STALE}'), true, false, false, '{{}}'::jsonb, now(), now();
INSERT INTO users (id, username, email, password_hash, avatar, tenant_id, is_active,
  can_access_all_tenants, is_system_admin, preferences, created_at, updated_at)
SELECT '{U_ORPHAN_ID}', 'r0_orphan', '{U_EMAILS[U_ORPHAN_ID]}', :pwd_hash, '',
  (SELECT id FROM tenants WHERE name='{T_ORPHAN}'), true, false, false, '{{}}'::jsonb, now(), now();
INSERT INTO users (id, username, email, password_hash, avatar, tenant_id, is_active,
  can_access_all_tenants, is_system_admin, preferences, created_at, updated_at)
SELECT '{U_STALE_PREF_ID}', 'r0_stale_pref', '{U_EMAILS[U_STALE_PREF_ID]}', :pwd_hash, '',
  (SELECT id FROM tenants WHERE name='{T_ACTIVE}'), true, false, false,
  jsonb_build_object('last_active_tenant_id', (SELECT id FROM tenants WHERE name='{T_STALE}')),
  now(), now();
INSERT INTO tenant_members (user_id, tenant_id, role, status, joined_at, created_at, updated_at)
SELECT '{U_TENANTLESS_ID}', (SELECT id FROM tenants WHERE name='{T_ACTIVE}'), 'owner', 'active', now(), now(), now();
INSERT INTO tenant_members (user_id, tenant_id, role, status, joined_at, created_at, updated_at)
SELECT '{U_STALE_HOME_ID}', (SELECT id FROM tenants WHERE name='{T_ACTIVE}'), 'owner', 'active', now(), now(), now();
INSERT INTO tenant_members (user_id, tenant_id, role, status, joined_at, created_at, updated_at)
SELECT '{U_STALE_PREF_ID}', (SELECT id FROM tenants WHERE name='{T_ACTIVE}'), 'owner', 'active', now(), now(), now();
"""

CLEANUP_SQL = f"""
DELETE FROM auth_tokens WHERE user_id IN ('{U_TENANTLESS_ID}','{U_STALE_HOME_ID}','{U_ORPHAN_ID}','{U_STALE_PREF_ID}');
DELETE FROM tenant_members WHERE user_id IN ('{U_TENANTLESS_ID}','{U_STALE_HOME_ID}','{U_ORPHAN_ID}','{U_STALE_PREF_ID}');
DELETE FROM users WHERE id IN ('{U_TENANTLESS_ID}','{U_STALE_HOME_ID}','{U_ORPHAN_ID}','{U_STALE_PREF_ID}');
DELETE FROM tenants WHERE name IN ('{T_ORPHAN}','{T_STALE}','{T_ACTIVE}');
"""


def _admin_url(settings: Settings, database: str) -> URL:
    return URL.create(
        drivername="postgresql+psycopg",
        username=settings.database_user,
        password=settings.database_password.get_secret_value(),
        host=settings.database_host,
        port=settings.database_port,
        database=database,
    )


def _classify(exc: BaseException) -> str:
    orig = getattr(exc, "orig", None)
    state = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
    if state == "42501":
        return "denied_42501"
    if isinstance(exc, ProgrammingError):
        return f"programming_error_{state or 'none'}"
    if isinstance(exc, DBAPIError):
        return f"dbapi_error_{state or 'none'}"
    return type(exc).__name__


async def _scalar(session: AsyncSession, sql: str, params: dict[str, Any] | None = None) -> Any:
    result = await session.execute(text(sql), params or {})
    return result.scalar_one()


async def _admin_psql(engine, sql: str, params: dict[str, Any] | None = None) -> None:
    async with engine.begin() as conn:
        await conn.execute(text(sql), params or {})


async def _write_probes(engine) -> list[dict[str, Any]]:
    """直接验证自愈写入在「当前权限档位」下的真实 SQL 结果（成功/约束失败/权限拒绝）。"""
    probes = [
        ("update_home_to_zero", "UPDATE users SET tenant_id = 0, updated_at = now() WHERE id = :uid"),
        ("clear_last_active_preference", "UPDATE users SET preferences = '{}'::jsonb, updated_at = now() WHERE id = :uid"),
        ("insert_tenant_membership", "INSERT INTO tenant_members (user_id, tenant_id, role, status, joined_at, created_at, updated_at) "
                                     "SELECT :uid, id, 'owner', 'active', now(), now(), now() FROM tenants WHERE name = :tenant"),
        ("revoke_token_columns", "UPDATE auth_tokens SET is_revoked = true, updated_at = now() WHERE false"),
        ("update_token_forbidden_column", "UPDATE auth_tokens SET token = 'x' WHERE false"),
    ]
    outcomes: list[dict[str, Any]] = []
    for name, sql in probes:
        async with engine.connect() as conn:
            try:
                async with conn.begin():
                    await conn.execute(text(sql), {"uid": U_STALE_HOME_ID, "tenant": T_ORPHAN})
                outcomes.append({"probe": name, "result": "ALLOWED"})
            except Exception as exc:  # noqa: BLE001
                outcomes.append({"probe": name, "result": _classify(exc)})
    return outcomes


async def _collect_role_facts(admin_engine, business_engine) -> dict[str, Any]:
    facts: dict[str, Any] = {}
    async with admin_engine.connect() as conn:
        row = (
            await conn.execute(
                text(
                    "SELECT rolname, rolsuper, rolcreatedb, rolcreaterole, rolinherit, rolcanlogin, "
                    "rolreplication, rolbypassrls, rolconnlimit, rolvaliduntil, rolconfig "
                    "FROM pg_roles WHERE rolname = :role"
                ),
                {"role": RUNTIME_ROLE},
            )
        ).mappings().first()
        facts["attributes"] = dict(row) if row else None

        memberships = (
            await conn.execute(
                text(
                    "SELECT parent.rolname AS parent_role, member.rolname AS member_role, m.admin_option "
                    "FROM pg_auth_members m "
                    "JOIN pg_roles parent ON parent.oid = m.roleid "
                    "JOIN pg_roles member ON member.oid = m.member "
                    "WHERE parent.rolname = :role OR member.rolname = :role"
                ),
                {"role": RUNTIME_ROLE},
            )
        ).mappings().all()
        facts["memberships"] = [dict(r) for r in memberships]

        default_acls = (
            await conn.execute(
                text(
                    "SELECT pg_get_userbyid(defaclrole) AS owner, defaclnamespace::regnamespace::text AS schema, "
                    "defaclobjtype, defaclacl::text FROM pg_default_acl"
                )
            )
        ).mappings().all()
        facts["default_acls"] = [dict(r) for r in default_acls]

        facts["schema"] = dict(
            (
                await conn.execute(
                    text(
                        "SELECT has_schema_privilege(:role, 'public', 'USAGE') AS usage, "
                        "has_schema_privilege(:role, 'public', 'CREATE') AS create, "
                        "has_database_privilege(:role, :db, 'CONNECT') AS connect, "
                        "has_database_privilege(:role, :db, 'CREATE') AS db_create, "
                        "has_database_privilege(:role, :db, 'TEMP') AS temp"
                    ),
                    {"role": RUNTIME_ROLE, "db": TEST_DB},
                )
            ).mappings().first()
        )
        facts["database_business"] = dict(
            (
                await conn.execute(
                    text(
                        "SELECT has_database_privilege(:role, :db, 'CONNECT') AS connect, "
                        "has_database_privilege(:role, :db, 'CREATE') AS create"
                    ),
                    {"role": RUNTIME_ROLE, "db": BUSINESS_DB},
                )
            ).mappings().first()
        )
        facts["tables_test_db"] = [
            dict(r)
            for r in (
                await conn.execute(
                    text(
                        "SELECT table_name, privilege_type FROM information_schema.table_privileges "
                        "WHERE grantee = :role AND table_schema = 'public' ORDER BY table_name, privilege_type"
                    ),
                    {"role": RUNTIME_ROLE},
                )
            ).mappings().all()
        ]
        facts["sequences_test_db"] = [
            dict(r)
            for r in (
                await conn.execute(
                    text(
                        "SELECT c.relname AS object_name, "
                        "has_sequence_privilege(:role, c.oid, 'USAGE') AS usage, "
                        "has_sequence_privilege(:role, c.oid, 'SELECT') AS select_priv, "
                        "has_sequence_privilege(:role, c.oid, 'UPDATE') AS update_priv "
                        "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                        "WHERE n.nspname = 'public' AND c.relkind = 'S' ORDER BY c.relname"
                    ),
                    {"role": RUNTIME_ROLE},
                )
            ).mappings().all()
        ]
        facts["public_privileges_test_db"] = [
            dict(r)
            for r in (
                await conn.execute(
                    text(
                        "SELECT table_name, privilege_type FROM information_schema.table_privileges "
                        "WHERE grantee = 'PUBLIC' AND table_schema = 'public' ORDER BY table_name"
                    )
                )
            ).mappings().all()
        ]

    async with business_engine.connect() as conn:
        facts["tables_business_db"] = [
            dict(r)
            for r in (
                await conn.execute(
                    text(
                        "SELECT table_name, privilege_type FROM information_schema.table_privileges "
                        "WHERE grantee = :role AND table_schema = 'public' ORDER BY table_name"
                    ),
                    {"role": RUNTIME_ROLE},
                )
            ).mappings().all()
        ]
    return facts


async def _collect_runtime_identity(engine) -> dict[str, Any]:
    async with engine.connect() as conn:
        row = (
            await conn.execute(
                text(
                    "SELECT current_user, session_user, current_database(), current_schema(), "
                    "(SELECT rolsuper FROM pg_roles WHERE rolname = current_user) AS is_superuser, "
                    "(SELECT rolinherit FROM pg_roles WHERE rolname = current_user) AS role_inherit, "
                    "inet_server_addr()::text AS server_addr, inet_server_port() AS server_port"
                )
            )
        ).mappings().one()
    return dict(row)


async def _privilege_matrix(engine) -> dict[str, Any]:
    matrix: dict[str, Any] = {}
    checks = [
        ("users", "SELECT"),
        ("users", "INSERT"),
        ("users", "UPDATE"),
        ("users", "DELETE"),
        ("auth_tokens", "SELECT"),
        ("auth_tokens", "INSERT"),
        ("auth_tokens", "UPDATE"),
        ("auth_tokens", "DELETE"),
        ("tenants", "SELECT"),
        ("tenant_members", "SELECT"),
        ("tenant_members", "INSERT"),
        ("tenant_members", "UPDATE"),
        ("system_settings", "SELECT"),
        ("knowledge_bases", "SELECT"),
    ]
    async with engine.connect() as conn:
        for table, privilege in checks:
            matrix[f"{table}:{privilege}"] = bool(
                (
                    await conn.execute(
                        text("SELECT has_table_privilege(current_user, :table, :priv)"),
                        {"table": f"public.{table}", "priv": privilege},
                    )
                ).scalar_one()
            )
        matrix["users.preferences:UPDATE"] = bool(
            (
                await conn.execute(
                    text("SELECT has_column_privilege(current_user, 'public.users', 'preferences', 'UPDATE')")
                )
            ).scalar_one()
        )
        matrix["users.tenant_id:UPDATE"] = bool(
            (
                await conn.execute(
                    text("SELECT has_column_privilege(current_user, 'public.users', 'tenant_id', 'UPDATE')")
                )
            ).scalar_one()
        )
        matrix["auth_tokens.is_revoked:UPDATE"] = bool(
            (
                await conn.execute(
                    text("SELECT has_column_privilege(current_user, 'public.auth_tokens', 'is_revoked', 'UPDATE')")
                )
            ).scalar_one()
        )
        matrix["auth_tokens.updated_at:UPDATE"] = bool(
            (
                await conn.execute(
                    text("SELECT has_column_privilege(current_user, 'public.auth_tokens', 'updated_at', 'UPDATE')")
                )
            ).scalar_one()
        )
        matrix["auth_tokens.token:UPDATE"] = bool(
            (
                await conn.execute(
                    text("SELECT has_column_privilege(current_user, 'public.auth_tokens', 'token', 'UPDATE')")
                )
            ).scalar_one()
        )
        matrix["sequence:tenant_members_id_seq:USAGE"] = bool(
            (
                await conn.execute(
                    text("SELECT has_sequence_privilege(current_user, 'public.tenant_members_id_seq', 'USAGE')")
                )
            ).scalar_one()
        )
        matrix["schema.public:CREATE"] = bool(
            (
                await conn.execute(text("SELECT has_schema_privilege(current_user, 'public', 'CREATE')"))
            ).scalar_one()
        )
    return matrix


async def _negative_probes(engine) -> list[dict[str, Any]]:
    probes = [
        ("insert_user", "INSERT INTO users (id, username, email, password_hash, tenant_id, is_active, "
                        "can_access_all_tenants, is_system_admin, preferences, created_at, updated_at) "
                        "VALUES ('ffffffff-0000-4000-8000-000000000001','r0_neg','r0-neg@example.local','x',0,true,false,false,'{}',now(),now())"),
        ("update_user_tenant_id", "UPDATE users SET tenant_id = 0 WHERE id = :uid"),
        ("update_user_preferences", "UPDATE users SET preferences = '{}'::jsonb WHERE id = :uid"),
        ("insert_tenant_member", "INSERT INTO tenant_members (user_id, tenant_id, role, status, joined_at, created_at, updated_at) "
                                 "SELECT :uid, id, 'owner', 'active', now(), now(), now() FROM tenants LIMIT 1"),
        ("nextval_tenant_members_seq", "SELECT nextval('public.tenant_members_id_seq')"),
        ("delete_auth_tokens", "DELETE FROM auth_tokens WHERE false"),
        ("update_token_value", "UPDATE auth_tokens SET token = 'x' WHERE false"),
        ("update_token_user_id", "UPDATE auth_tokens SET user_id = 'x' WHERE false"),
        ("update_token_expires_at", "UPDATE auth_tokens SET expires_at = now() WHERE false"),
        ("insert_tenant", "INSERT INTO tenants (name, description, status, business, created_at, updated_at) "
                          "VALUES ('R0-Neg','x','active','',now(),now())"),
        ("truncate_auth_tokens", "TRUNCATE public.auth_tokens"),
        ("create_table", "CREATE TABLE public.r0_neg_probe (x int)"),
        ("read_other_table", "SELECT count(*) FROM knowledge_bases"),
    ]
    outcomes: list[dict[str, Any]] = []
    for name, sql in probes:
        async with engine.connect() as conn:
            try:
                async with conn.begin():
                    await conn.execute(text(sql), {"uid": U_TENANTLESS_ID})
                outcomes.append({"probe": name, "result": "ALLOWED"})
            except Exception as exc:  # noqa: BLE001
                outcomes.append({"probe": name, "result": _classify(exc)})
    return outcomes


async def _allowed_controls(engine) -> dict[str, Any]:
    controls: dict[str, Any] = {}
    async with engine.begin() as conn:
        controls["select_five_tables"] = True
        for table in ("users", "auth_tokens", "tenants", "tenant_members", "system_settings"):
            await conn.execute(text(f"SELECT 1 FROM public.{table} LIMIT 1"))
        token_id = str(uuid.uuid4())
        await conn.execute(
            text(
                "INSERT INTO auth_tokens (id, user_id, token, token_type, expires_at, is_revoked, created_at, updated_at) "
                "VALUES (:id, :uid, :token, 'access_token', :exp, false, now(), now())"
            ),
            {
                "id": token_id,
                "uid": U_TENANTLESS_ID,
                "token": f"r0-control-{token_id}",
                "exp": datetime.now(timezone.utc) + timedelta(minutes=5),
            },
        )
        await conn.execute(
            text("UPDATE auth_tokens SET is_revoked = true, updated_at = now() WHERE id = :id"),
            {"id": token_id},
        )
        controls["auth_tokens_insert_and_revoke"] = True
        # 清理交给 admin（运行时无 DELETE 权限）
        controls["runtime_delete_denied_by_design"] = True
    return controls


async def _endpoint_flow(settings: Settings) -> dict[str, Any]:
    import httpx

    app = create_app(settings)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    result: dict[str, Any] = {}
    async with httpx.AsyncClient(transport=transport, base_url="http://r0") as client:
        login = await client.post(
            "/api/v1/auth/login",
            json={"email": os.environ["AUTH_TEST_USER_EMAIL"], "password": os.environ["AUTH_TEST_PASSWORD"]},
        )
        result["login"] = login.status_code
        if login.status_code != 200:
            return result
        payload = login.json()
        token = payload["token"]
        refresh = payload["refresh_token"]

        result["validate"] = (await client.get("/api/v1/auth/validate", headers={"Authorization": f"Bearer {token}"})).status_code
        result["me"] = (await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})).status_code
        result["config"] = (await client.get("/api/v1/auth/config")).status_code

        first = await client.post("/api/v1/auth/refresh", json={"refreshToken": refresh})
        result["refresh"] = first.status_code
        if first.status_code == 200:
            new_refresh = first.json()["refresh_token"]
            result["refresh_replay"] = (
                await client.post("/api/v1/auth/refresh", json={"refreshToken": refresh})
            ).status_code
            new_token = first.json()["access_token"]
            result["validate_after_refresh"] = (
                await client.get("/api/v1/auth/validate", headers={"Authorization": f"Bearer {new_token}"})
            ).status_code
        else:
            new_refresh = refresh

        fields = await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
        if fields.status_code == 200:
            memberships = fields.json()["data"].get("memberships") or []
            non_home = next(
                (m for m in memberships if m["tenant_name"] != "AuthTest-TenantA"), None
            )
            if non_home:
                header_me = await client.get(
                    "/api/v1/auth/me",
                    headers={"Authorization": f"Bearer {token}", "X-Tenant-ID": str(non_home["tenant_id"])},
                )
                result["tenant_header_switch"] = header_me.status_code
                result["tenant_header_role"] = (
                    (header_me.json().get("data", {}).get("tenant", {}) or {}).get("id")
                )
        result["invalid_tenant_header"] = (
            await client.get(
                "/api/v1/auth/me", headers={"Authorization": f"Bearer {token}", "X-Tenant-ID": "abc"}
            )
        ).status_code
        result["non_member_tenant"] = (
            await client.get(
                "/api/v1/auth/me", headers={"Authorization": f"Bearer {token}", "X-Tenant-ID": "999999"}
            )
        ).status_code

        logout = await client.post("/api/v1/auth/logout", headers={"Authorization": f"Bearer {token}"})
        result["logout"] = logout.status_code
        result["validate_after_logout"] = (
            await client.get("/api/v1/auth/validate", headers={"Authorization": f"Bearer {token}"})
        ).status_code
        result["refresh_after_logout"] = (
            await client.post("/api/v1/auth/refresh", json={"refreshToken": new_refresh})
        ).status_code

        # refresh 并发：新登录后同一 refresh token 两并发
        login2 = await client.post(
            "/api/v1/auth/login",
            json={"email": os.environ["AUTH_TEST_USER_EMAIL"], "password": os.environ["AUTH_TEST_PASSWORD"]},
        )
        if login2.status_code == 200:
            token2 = login2.json()["refresh_token"]
            transport2 = httpx.ASGITransport(app=app, raise_app_exceptions=False)
            async with httpx.AsyncClient(transport=transport2, base_url="http://r0") as client2:
                responses = await asyncio.gather(
                    client.post("/api/v1/auth/refresh", json={"refreshToken": token2}),
                    client2.post("/api/v1/auth/refresh", json={"refreshToken": token2}),
                )
                result["refresh_concurrency"] = sorted(r.status_code for r in responses)
    return result


async def _scenario_login(settings: Settings, user_id: str) -> dict[str, Any]:
    import httpx

    app = create_app(settings)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://r0") as client:
        response = await client.post(
            "/api/v1/auth/login",
            json={"email": U_EMAILS[user_id], "password": os.environ["AUTH_TEST_PASSWORD"]},
        )
    body: dict[str, Any] = {}
    try:
        parsed = response.json()
        if isinstance(parsed, dict):
            body = {
                "success": parsed.get("success"),
                "error_code": (parsed.get("error") or {}).get("code") if isinstance(parsed.get("error"), dict) else None,
            }
    except ValueError:
        body = {"non_json": True}
    return {"status": response.status_code, "body": body}


async def _orphan_me(settings: Settings, admin_engine) -> dict[str, Any]:
    import httpx

    async with admin_engine.connect() as conn:
        orphan_tenant = (
            await conn.execute(text("SELECT id FROM tenants WHERE name = :n"), {"n": T_ORPHAN})
        ).scalar_one()
        row = (
            await conn.execute(
                text("SELECT id, username, email, tenant_id, is_active, can_access_all_tenants, "
                     "is_system_admin, preferences, created_at, updated_at FROM users WHERE id = :id"),
                {"id": U_ORPHAN_ID},
            )
        ).mappings().one()
    token, _ = create_access_token(
        settings,
        user_id=row["id"],
        email=row["email"],
        tenant_id=int(orphan_tenant),
    )
    token_id = str(uuid.uuid4())
    async with admin_engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO auth_tokens (id, user_id, token, token_type, expires_at, is_revoked, created_at, updated_at) "
                "VALUES (:id, :uid, :token, 'access_token', :exp, false, now(), now())"
            ),
            {
                "id": token_id,
                "uid": U_ORPHAN_ID,
                "token": token,
                "exp": datetime.now(timezone.utc) + timedelta(minutes=5),
            },
        )
    app = create_app(settings)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://r0") as client:
        response = await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
    role = None
    memberships_count = None
    if response.status_code == 200:
        try:
            data = response.json().get("data") or {}
            memberships = data.get("memberships") or []
            memberships_count = len(memberships)
            role = memberships[0].get("role") if memberships else None
        except ValueError:
            role = None
    async with admin_engine.begin() as conn:
        await conn.execute(text("DELETE FROM auth_tokens WHERE id = :id"), {"id": token_id})
    return {"status": response.status_code, "role": role, "memberships_count": memberships_count}


async def _run_pytest() -> dict[str, Any]:
    completed = subprocess.run(
        [sys.executable, "-m", "pytest", "tests/integration", "-m", "integration"],
        cwd="/app",
        capture_output=True,
        text=True,
        check=False,
        env=os.environ.copy(),
    )
    combined = (completed.stdout or "") + "\n" + (completed.stderr or "")
    summary = re.search(r"(\d+) passed", combined)
    summary_line = next(
        (line.strip() for line in combined.splitlines() if " passed" in line),
        "",
    )
    return {
        "returncode": completed.returncode,
        "passed": int(summary.group(1)) if summary else None,
        "summary_line": summary_line[-200:],
    }


async def main() -> int:
    settings = Settings(
        _env_file=None,
        environment="test",
        log_level="CRITICAL",
        auth_enabled=True,
        jwt_secret=os.environ["AUTH_TEST_JWT_SECRET"],
        database_url=os.environ["AUTH_TEST_DATABASE_URL"],
        database_connect_timeout=5,
        auth_rbac_enforced=True,
    )
    admin_settings = Settings(_env_file=None)
    admin_test_engine = create_async_engine(_admin_url(admin_settings, TEST_DB), pool_size=2)
    admin_business_engine = create_async_engine(_admin_url(admin_settings, BUSINESS_DB), pool_size=1)
    runtime_engine = create_async_engine(os.environ["AUTH_TEST_DATABASE_URL"], pool_size=2)

    report: dict[str, Any] = {}
    try:
        report["role_facts"] = await _collect_role_facts(admin_test_engine, admin_business_engine)

        # 先确保测试库处于「基线（含 updated_at 列级）」权限，避免受上一次运行残留影响
        async with admin_test_engine.begin() as conn:
            await conn.execute(text(BASELINE_GRANTS_SQL))

        password_hash = hash_password(os.environ["AUTH_TEST_PASSWORD"], rounds=10)

        async def reseed() -> None:
            async with admin_test_engine.begin() as conn:
                for statement in SEED_SQL.split(";"):
                    statement = statement.strip()
                    if not statement:
                        continue
                    params = {"pwd_hash": password_hash} if ":pwd_hash" in statement else {}
                    await conn.execute(text(statement), params)

        await reseed()
        report["seed"] = "ok"

        report["baseline_grants"] = "existing test DB profile"
        report["baseline_edges"] = {
            "tenantless_login": await _scenario_login(settings, U_TENANTLESS_ID),
            "stale_home_login": await _scenario_login(settings, U_STALE_HOME_ID),
            "stale_pref_login": await _scenario_login(settings, U_STALE_PREF_ID),
            "orphan_me": await _orphan_me(settings, admin_test_engine),
        }
        report["baseline_write_probes"] = await _write_probes(runtime_engine)

        # 基线路径会写库修复状态；重新 seed 复位，确保收紧权限时真实走到自愈分支
        await reseed()

        # 切到 R0 建议最小权限（表级 INSERT + 列级 UPDATE）
        async with admin_test_engine.begin() as conn:
            await conn.execute(text(TIGHT_GRANTS_SQL))
        report["tight_grants_applied"] = True

        report["pytest_tight"] = await _run_pytest()
        report["runtime_identity_tight"] = await _collect_runtime_identity(runtime_engine)
        report["privileges_tight"] = await _privilege_matrix(runtime_engine)
        report["negative_probes_tight"] = await _negative_probes(runtime_engine)
        report["tight_write_probes"] = await _write_probes(runtime_engine)
        report["allowed_controls_tight"] = await _allowed_controls(runtime_engine)
        report["endpoint_flow_tight"] = await _endpoint_flow(settings)
        report["tight_edges"] = {
            "tenantless_login": await _scenario_login(settings, U_TENANTLESS_ID),
            "stale_home_login": await _scenario_login(settings, U_STALE_HOME_ID),
            "stale_pref_login": await _scenario_login(settings, U_STALE_PREF_ID),
            "orphan_me": await _orphan_me(settings, admin_test_engine),
        }

        # 更紧一档：INSERT 也列级化，验证是否可行
        async with admin_test_engine.begin() as conn:
            await conn.execute(text(TIGHT_COLUMN_INSERT_SQL))
        report["pytest_tight_column_insert"] = await _run_pytest()

    finally:
        try:
            async with admin_test_engine.begin() as conn:
                await conn.execute(text(BASELINE_GRANTS_SQL))
            async with admin_test_engine.begin() as conn:
                for statement in CLEANUP_SQL.split(";"):
                    statement = statement.strip()
                    if statement:
                        await conn.execute(text(statement))
            report["restored_and_cleaned"] = True
        except Exception as exc:  # noqa: BLE001
            report["restored_and_cleaned"] = f"FAILED: {type(exc).__name__}"
        await runtime_engine.dispose()
        await admin_test_engine.dispose()
        await admin_business_engine.dispose()

    # 恢复后复核（权限矩阵应回到基线）
    verify_engine = create_async_engine(_admin_url(admin_settings, TEST_DB), pool_size=1)
    runtime_verify = create_async_engine(os.environ["AUTH_TEST_DATABASE_URL"], pool_size=1)
    try:
        report["post_restore_identity"] = await _collect_runtime_identity(runtime_verify)
        report["post_restore_privileges"] = await _privilege_matrix(runtime_verify)
        async with verify_engine.connect() as conn:
            report["post_cleanup_counts"] = dict(
                (
                    await conn.execute(
                        text(
                            "SELECT (SELECT count(*) FROM users) AS users, "
                            "(SELECT count(*) FROM tenants) AS tenants, "
                            "(SELECT count(*) FROM tenant_members) AS tenant_members, "
                            "(SELECT count(*) FROM auth_tokens) AS auth_tokens"
                        )
                    )
                ).mappings().one()
            )
            report["scenario_rows_remaining"] = int(
                (
                    await conn.execute(
                        text(
                            "SELECT count(*) FROM users WHERE id IN "
                            f"('{U_TENANTLESS_ID}','{U_STALE_HOME_ID}','{U_ORPHAN_ID}','{U_STALE_PREF_ID}')"
                        )
                    )
                ).scalar_one()
            )
    finally:
        await verify_engine.dispose()
        await runtime_verify.dispose()

    print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))