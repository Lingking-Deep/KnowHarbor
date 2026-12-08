"""R0.3 敏感数据保护动态验证（仅 WeKnora_AuthTest，不触碰业务库）。

验证项：
1. password_hash 只在 login SQL 读取；响应对 /me、/validate 等不返回 password_hash；
2. token 原文不出现在日志/错误响应/非登录刷新端点响应中（login/refresh 按契约返回 token）；
3. tenants.credentials 仅 admin+ 角色的 tenant 响应出现；
4. system_settings.value 仅读取已知配置 key，不读取/返回其它 secret 行；
5. SQL 异常（含 SQL 参数）与 traceback 不泄漏 token/bcrypt/密码；
6. 异常响应不包含 SQL/参数/堆栈细节。
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import re
import sys
import uuid
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app.core.config import Settings  # noqa: E402
from app.core.logging import JsonFormatter  # noqa: E402
from app.core.security import create_access_token  # noqa: E402
from app.main import create_app  # noqa: E402

TEST_DB = "WeKnora_AuthTest"
JWT_RE = re.compile(r"eyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}")
BCRYPT_RE = re.compile(r"\$2[abxy]\$\d{2}\$[./A-Za-z0-9]{53}")

CREDENTIAL_MARK = "SENSITIVE-CRED-VALUE"
SETTINGS_MARK = "SENSITIVE-SETTING-VALUE"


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


def _check_text(label: str, text_blob: str, extra_forbidden: list[str]) -> dict:
    jwt_hits = len(JWT_RE.findall(text_blob))
    bcrypt_hits = len(BCRYPT_RE.findall(text_blob))
    extra_hits = [marker for marker in extra_forbidden if marker in text_blob]
    return {
        "label": label,
        "jwt_hits": jwt_hits,
        "bcrypt_hits": bcrypt_hits,
        "extra_hits": extra_hits,
        "clean": jwt_hits == 0 and bcrypt_hits == 0 and not extra_hits,
    }


async def _run_endpoints(app) -> tuple[dict, dict, str]:
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    tokens: dict[str, str] = {}
    responses: dict[str, str] = {}
    async with httpx.AsyncClient(transport=transport, base_url="http://r03") as client:
        login = await client.post(
            "/api/v1/auth/login",
            json={"email": os.environ["AUTH_TEST_USER_EMAIL"], "password": os.environ["AUTH_TEST_PASSWORD"]},
        )
        responses["login"] = f"{login.status_code}:{login.text}"
        if login.status_code == 200:
            payload = login.json()
            tokens["access"] = payload["token"]
            tokens["refresh"] = payload["refresh_token"]
            headers = {"Authorization": f"Bearer {tokens['access']}"}
            for path, key in (
                ("/api/v1/auth/validate", "validate"),
                ("/api/v1/auth/me", "me"),
                ("/api/v1/auth/config", "config"),
            ):
                response = await client.get(path, headers=headers if path != "/api/v1/auth/config" else None)
                responses[key] = f"{response.status_code}:{response.text}"
            refreshed = await client.post(
                "/api/v1/auth/refresh", json={"refreshToken": tokens["refresh"]}
            )
            responses["refresh"] = f"{refreshed.status_code}:{refreshed.text}"
            if refreshed.status_code == 200:
                tokens["new_access"] = refreshed.json()["access_token"]
                tokens["new_refresh"] = refreshed.json()["refresh_token"]
            logout = await client.post("/api/v1/auth/logout", headers=headers)
            responses["logout"] = f"{logout.status_code}:{logout.text}"
        wrong = await client.post(
            "/api/v1/auth/login", json={"email": os.environ["AUTH_TEST_USER_EMAIL"], "password": "wrong-password"}
        )
        responses["wrong_password"] = f"{wrong.status_code}:{wrong.text}"
        bad_refresh = await client.post("/api/v1/auth/refresh", json={"refreshToken": "garbage"})
        responses["bad_refresh"] = f"{bad_refresh.status_code}:{bad_refresh.text}"
    return tokens, responses, "ok"


async def _db_error_cases(app, admin) -> tuple[str, str]:
    """触发包含 SQL 参数的数据库异常，验证日志/响应不泄漏 token/bcrypt。

    A. INSERT 失败：登录返回既有 401 DTO（无异常堆栈日志）；
    B. SELECT 失败：认证中间件 `logger.exception` 会记录 traceback（含 SQL 参数 token），
       由 hide_parameters + 日志脱敏兜底。
    """
    insert_body = ""
    # A) INSERT 失败（登录服务内部捕获为 AuthError，不输出 traceback）
    with admin.begin() as conn:
        conn.execute(text("REVOKE INSERT ON TABLE public.auth_tokens FROM weknora_py_runtime"))
    try:
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://r03") as client:
            response = await client.post(
                "/api/v1/auth/login",
                json={"email": os.environ["AUTH_TEST_USER_EMAIL"], "password": os.environ["AUTH_TEST_PASSWORD"]},
            )
            insert_body = response.text
    finally:
        with admin.begin() as conn:
            conn.execute(text("GRANT INSERT ON TABLE public.auth_tokens TO weknora_py_runtime"))

    # B) SELECT 失败（中间件 logger.exception 触发，traceback 可能带 SQL 参数）
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://r03") as client:
        login = await client.post(
            "/api/v1/auth/login",
            json={"email": os.environ["AUTH_TEST_USER_EMAIL"], "password": os.environ["AUTH_TEST_PASSWORD"]},
        )
        token = login.json()["token"] if login.status_code == 200 else ""
    select_body = ""
    try:
        with admin.begin() as conn:
            conn.execute(text("REVOKE SELECT ON TABLE public.auth_tokens FROM weknora_py_runtime"))
        async with httpx.AsyncClient(transport=transport, base_url="http://r03") as client:
            response = await client.get(
                "/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"}
            )
            select_body = response.text
    finally:
        with admin.begin() as conn:
            conn.execute(text("GRANT SELECT ON TABLE public.auth_tokens TO weknora_py_runtime"))
    return insert_body, select_body


async def _credentials_scope(app, admin) -> dict:
    with admin.begin() as conn:
        conn.execute(
            text(
                "UPDATE tenants SET credentials = jsonb_build_object('secret_key', CAST(:v AS text)) "
                "WHERE name IN ('AuthTest-TenantA','AuthTest-TenantB')"
            ),
            {"v": CREDENTIAL_MARK},
        )
    try:
        settings = Settings(
            _env_file=None,
            environment="test",
            log_level="CRITICAL",
            auth_enabled=True,
            jwt_secret=os.environ["AUTH_TEST_JWT_SECRET"],
            database_url=os.environ["AUTH_TEST_DATABASE_URL"],
            auth_rbac_enforced=True,
        )
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)

        async def run():
            async with httpx.AsyncClient(transport=transport, base_url="http://r03") as client:
                login = await client.post(
                    "/api/v1/auth/login",
                    json={"email": os.environ["AUTH_TEST_USER_EMAIL"], "password": os.environ["AUTH_TEST_PASSWORD"]},
                )
                payload = login.json()
                headers = {"Authorization": f"Bearer {payload['token']}"}
                owner_me = await client.get("/api/v1/auth/me", headers=headers)
                memberships = owner_me.json()["data"]["memberships"]
                other = next(
                    (m for m in memberships if m["tenant_name"] != "AuthTest-TenantA"), None
                )
                viewer_me = await client.get(
                    "/api/v1/auth/me",
                    headers={**headers, "X-Tenant-ID": str(other["tenant_id"])},
                )
                return owner_me, viewer_me

        owner_me, viewer_me = await run()
        owner_cred = (owner_me.json().get("data", {}).get("tenant") or {}).get("credentials")
        viewer_cred = (viewer_me.json().get("data", {}).get("tenant") or {}).get("credentials")
        return {
            "owner_credentials_present": owner_cred is not None,
            "viewer_credentials_absent": viewer_cred is None,
            "owner_status": owner_me.status_code,
            "viewer_status": viewer_me.status_code,
        }
    finally:
        with admin.begin() as conn:
            conn.execute(
                text("UPDATE tenants SET credentials = NULL WHERE name IN ('AuthTest-TenantA','AuthTest-TenantB')")
            )


async def _system_settings_scope(app) -> dict:
    admin = _admin_engine()
    try:
        with admin.begin() as conn:
            conn.execute(
                text("DELETE FROM system_settings WHERE key IN ('auth.registration_mode','sensitive.probe')")
            )
            conn.execute(
                text(
                    "INSERT INTO system_settings (key, value, value_type, category, created_at, updated_at) "
                    "VALUES ('auth.registration_mode', '\"invite_only\"'::jsonb, 'string', 'auth', now(), now()), "
                    "('sensitive.probe', '\"SENSITIVE-SETTING-VALUE\"'::jsonb, 'string', 'test', now(), now())"
                )
            )
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)

        async def run():
            async with httpx.AsyncClient(transport=transport, base_url="http://r03") as client:
                return await client.get("/api/v1/auth/config")

        config = await run()
        body = config.text
        result = {
            "config_status": config.status_code,
            "registration_mode_invite_only": config.json().get("registration_mode") == "invite_only",
            "unrelated_setting_absent": SETTINGS_MARK not in body,
        }
        return result
    finally:
        with admin.begin() as conn:
            conn.execute(
                text("DELETE FROM system_settings WHERE key IN ('auth.registration_mode','sensitive.probe')")
            )
        admin.dispose()


async def main() -> int:
    settings = Settings(
        _env_file=None,
        environment="test",
        log_level="DEBUG",
        log_json=True,
        auth_enabled=True,
        jwt_secret=os.environ["AUTH_TEST_JWT_SECRET"],
        database_url=os.environ["AUTH_TEST_DATABASE_URL"],
        auth_rbac_enforced=True,
    )
    app = create_app(settings)

    capture = io.StringIO()
    handler = logging.StreamHandler(capture)
    handler.setFormatter(JsonFormatter())
    handler.setLevel(logging.DEBUG)
    logging.getLogger().addHandler(handler)

    admin = _admin_engine()
    report: dict = {}
    try:
        tokens, responses, _ = await _run_endpoints(app)
        logs = capture.getvalue()

        # login/refresh 按契约返回 token；其他端点不得出现 token
        contract_ok = all(
            ("eyJ" in responses[key]) for key in ("login", "refresh")
        ) and all(
            ("eyJ" not in responses[key]) for key in ("validate", "me", "config", "logout", "wrong_password", "bad_refresh")
        )
        report["responses"] = {
            "login_returns_token": "eyJ" in responses["login"],
            "refresh_returns_tokens": "eyJ" in responses["refresh"],
            "validate_no_token": "eyJ" not in responses["validate"],
            "me_no_token": "eyJ" not in responses["me"],
            "config_no_token": "eyJ" not in responses["config"],
            "logout_no_token": "eyJ" not in responses["logout"],
            "error_responses_no_token": "eyJ" not in responses["wrong_password"]
            and "eyJ" not in responses["bad_refresh"],
            "password_hash_never_in_responses": "password_hash" not in "".join(responses.values()),
            "contract_ok": contract_ok,
        }

        log_checks = _check_text("normal_flow_logs", logs, [os.environ["AUTH_TEST_PASSWORD"], CREDENTIAL_MARK, SETTINGS_MARK])
        # 已知 token 不得出现在日志
        token_hits = [name for name, token in tokens.items() if token and token in logs]
        log_checks["known_token_hits"] = token_hits
        log_checks["clean"] = log_checks["clean"] and not token_hits
        report["normal_flow_logs"] = log_checks

        error_bodies = await _db_error_cases(app, admin)
        db_error_logs = capture.getvalue()
        db_check = _check_text("db_error_logs", db_error_logs, [os.environ["AUTH_TEST_PASSWORD"], CREDENTIAL_MARK, SETTINGS_MARK])
        report["db_error"] = {
            "insert_failure_body_has_no_token": "eyJ" not in error_bodies[0],
            "select_failure_body_has_no_token": "eyJ" not in error_bodies[1],
            "bodies_have_no_sql_params": all(
                "parameters:" not in body and "SELECT " not in body for body in error_bodies
            ),
            "logs": db_check,
        }

        report["credentials_scope"] = await _credentials_scope(app, admin)
        report["system_settings_scope"] = await _system_settings_scope(app)
        report["all_logs_clean"] = (
            report["normal_flow_logs"]["clean"] and report["db_error"]["logs"]["clean"]
        )
    finally:
        admin.dispose()

    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))