"""Go/Python 认证影子比对 + 双向 Token 互操作（**不切流、不打印 token**）。

运行位置：Python 后端容器内（可访问 app:8080 与 127.0.0.1:8000，且已注入 JWT_SECRET）。
所需环境（由 scripts/run_auth_shadow.ps1 注入）：
- JWT_SECRET                         与契约相同
- PYBACKEND_DATABASE_*               业务库超级用户（仅用于本测试脚本的临时行插入/清理）
- AUTH_SHADOW_DATABASE_URL           业务库**只读**影子角色（Python 侧校验使用）
- PYBACKEND_UPSTREAM_BASE_URL        http://app:8080
- PY_AUTH_PYTHON_BASE_URL            http://127.0.0.1:8000

安全：
- 不打印任何 token/密码/密钥；报告只含样本标签与布尔/ID 比较结果；
- 业务库中只插入**临时测试 token 行**（短 TTL、随机 UUID、结束时删除），不修改既有 token；
- 不向 Go 发送写请求，不触碰真实用户 token 的吊销/轮换。

输出：JSON 报告到 stdout（宿主脚本保存为 .run/auth_shadow_report.json）。
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import string
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
import jwt
from sqlalchemy import text
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import Settings
from app.core.security import (
    ACCESS_TOKEN_TYPE,
    REFRESH_TOKEN_TYPE,
)
from app.services import auth_service


def _now() -> int:
    return int(time.time())


def _random_string(length: int = 24) -> str:
    alphabet = string.ascii_letters + string.digits + "-_"
    return "".join(secrets.choice(alphabet) for _ in range(length))


def structural_signature(value: Any) -> Any:
    """递归描述 JSON 结构（键名 + 类型），忽略具体值/文本内容。"""
    if isinstance(value, dict):
        return {key: structural_signature(val) for key, val in value.items()}
    if isinstance(value, list):
        return [structural_signature(value[0])] if value else []
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if isinstance(value, str):
        return "str"
    if value is None:
        return "null"
    return type(value).__name__


def _skip_details(signature: Any) -> Any:
    """details 文本属于实现细节，比较时忽略其内容（只看键存在与否）。"""
    if isinstance(signature, dict):
        return {
            key: ("str" if key in ("details", "request_id") and isinstance(val, str) else _skip_details(val))
            for key, val in signature.items()
            if key != "request_id"
        }
    if isinstance(signature, list):
        return [_skip_details(signature[0])] if signature else []
    return signature


class Pairing:
    def __init__(self) -> None:
        self.samples: list[dict[str, Any]] = []
        self.contracts: list[dict[str, Any]] = []
        self.interop: dict[str, Any] = {}
        self.cleanup_ids: list[str] = []

    def add_sample(self, label: str, py_accept: bool, go_accept: bool, py_user: str | None, go_user: str | None,
                   py_home_tenant: int | None, go_home_tenant: int | None) -> None:
        matched = py_accept == go_accept
        identity_matched = True
        if py_accept and go_accept:
            identity_matched = (py_user == go_user) and (py_home_tenant == go_home_tenant)
        self.samples.append(
            {
                "label": label,
                "python_accept": py_accept,
                "go_accept": go_accept,
                "decision_match": matched,
                "identity_match": identity_matched,
            }
        )

    def add_contract(self, label: str, go_status: int, py_status: int, go_body: Any, py_body: Any) -> None:
        go_sig = _skip_details(structural_signature(go_body))
        py_sig = _skip_details(structural_signature(py_body))
        self.contracts.append(
            {
                "label": label,
                "status_match": go_status == py_status,
                "structure_match": go_sig == py_sig,
                "go_status": go_status,
                "python_status": py_status,
                "go_signature": go_sig,
                "python_signature": py_sig,
            }
        )


async def _go_get(client: httpx.AsyncClient, path: str, headers: dict[str, str] | None = None) -> httpx.Response:
    return await client.get(path, headers=headers or {})


async def _go_post(client: httpx.AsyncClient, path: str, body: dict[str, Any]) -> httpx.Response:
    return await client.post(path, json=body)


async def _py_get(client: httpx.AsyncClient, path: str, headers: dict[str, str] | None = None) -> httpx.Response:
    return await client.get(path, headers=headers or {})


async def _py_post(client: httpx.AsyncClient, path: str, body: dict[str, Any]) -> httpx.Response:
    return await client.post(path, json=body)


async def _python_decision(shadow_settings: Settings, session, token: str) -> tuple[bool, str | None, int | None]:
    try:
        user, tenant_claim = await auth_service.validate_access_token(session, shadow_settings, token)
        return True, user["id"], int(user.get("tenant_id") or 0)
    except Exception:  # noqa: BLE001 - 影子判定只需要 accept/reject
        return False, None, None


async def _go_decision(client: httpx.AsyncClient, token: str) -> tuple[bool, str | None, int | None]:
    if not token:
        # 空 token 无法作为 HTTP header 值发送；契约层的等价行为是 401 拒绝
        return False, None, None
    response = await _go_get(client, "/api/v1/auth/validate", {"Authorization": f"Bearer {token}"})
    if response.status_code == 200:
        body = response.json()
        user = body.get("user") or {}
        return True, user.get("id"), int(user.get("tenant_id") or 0)
    return False, None, None


def _expired_token(secret: str, user_id: str) -> str:
    return jwt.encode(
        {
            "user_id": user_id,
            "exp": _now() - 60,
            "iat": _now() - 120,
            "type": ACCESS_TOKEN_TYPE,
        },
        secret.encode(),
        algorithm="HS256",
    )


def _wrong_secret_token(user_id: str) -> str:
    return jwt.encode(
        {"user_id": user_id, "exp": _now() + 60, "iat": _now(), "type": ACCESS_TOKEN_TYPE},
        b"definitely-not-the-shared-secret",
        algorithm="HS256",
    )


def _alg_none_token(user_id: str) -> str:
    return jwt.encode({"user_id": user_id, "type": ACCESS_TOKEN_TYPE}, key=None, algorithm="none")


def _signed_real_secret(secret: str, user_id: str, *, token_type: str, expires_in: int = 90,
                        extra: dict[str, Any] | None = None) -> str:
    claims: dict[str, Any] = {
        "user_id": user_id,
        "exp": _now() + expires_in,
        "iat": _now(),
        "type": token_type,
    }
    if extra:
        claims.update(extra)
    return jwt.encode(claims, secret.encode(), algorithm="HS256")


def _build_six_cases(valid_access: str, valid_refresh: str, secret: str, user_id: str) -> list[tuple[str, str]]:
    """生成 ≥50 个 token 样本（多数为非法 token，不触发 DB 写入）。"""
    cases: list[tuple[str, str]] = [
        ("existing_access_token", valid_access),
        ("existing_refresh_token", valid_refresh),
        ("empty_token", ""),
        ("garbage_token", "garbage"),
        ("three_part_garbage", "a.b.c"),
        ("random_string", _random_string(32)),
        ("expired_access", _expired_token(secret, user_id)),
        ("wrong_secret_access", _wrong_secret_token(user_id)),
        ("alg_none_access", _alg_none_token(user_id)),
        (
            "signed_no_db_row_access",
            _signed_real_secret(secret, user_id, token_type=ACCESS_TOKEN_TYPE),
        ),
        (
            "signed_sandbox_ticket_type",
            _signed_real_secret(secret, user_id, token_type="sandbox_terminal_ticket"),
        ),
        (
            "signed_missing_type",
            jwt.encode({"user_id": user_id, "exp": _now() + 60, "iat": _now()}, secret.encode(), algorithm="HS256"),
        ),
    ]
    # 篡改签名：翻转最后一个字符（不同位置 × 多种变体）
    if valid_access:
        for index in range(1, 11):
            chars = list(valid_access)
            position = max(0, len(chars) - index)
            original = chars[position]
            chars[position] = "A" if original != "A" else "B"
            cases.append((f"tampered_signature_{index}", "".join(chars)))
        cases.append(("truncated_access", valid_access[:-12]))
        cases.append(("access_plus_suffix", valid_access + "x"))
        cases.append(("access_with_prefix", "x" + valid_access))
        cases.append(("original_access_case_mix", valid_access.lower()))
    # 过期变体
    for index in (1, 5, 30, 300):
        cases.append(
            (
                f"expired_after_{index}s",
                jwt.encode(
                    {
                        "user_id": user_id,
                        "exp": _now() - index,
                        "iat": _now() - index - 60,
                        "type": ACCESS_TOKEN_TYPE,
                    },
                    secret.encode(),
                    algorithm="HS256",
                ),
            )
        )
    # 随机字符串变体，补足 50
    while len(cases) < 50:
        cases.append((f"random_{len(cases)}", _random_string(16 + len(cases))))
    return cases[:50]


async def main() -> int:
    secret = (os.getenv("JWT_SECRET") or "").strip()
    shadow_url = os.getenv("AUTH_SHADOW_DATABASE_URL")
    upstream = os.getenv("PYBACKEND_UPSTREAM_BASE_URL") or "http://app:8080"
    python_base = os.getenv("PY_AUTH_PYTHON_BASE_URL") or "http://127.0.0.1:8000"
    if not secret or not shadow_url:
        print(json.dumps({"error": "missing env: JWT_SECRET or AUTH_SHADOW_DATABASE_URL"}))
        return 2

    shadow_settings = Settings(
        _env_file=None,
        environment="test",
        auth_enabled=True,
        jwt_secret=secret,
        database_url=shadow_url,
        upstream_base_url=upstream,
        log_level="WARNING",
    )
    admin_settings = Settings(_env_file=None, environment="test", auth_enabled=True, jwt_secret=secret)

    shadow_engine = create_async_engine(shadow_url, pool_size=2)
    shadow_sessions = async_sessionmaker(shadow_engine, expire_on_commit=False)

    admin_url = URL.create(
        drivername="postgresql+psycopg",
        username=admin_settings.database_user,
        password=admin_settings.database_password.get_secret_value(),
        host=admin_settings.database_host,
        port=admin_settings.database_port,
        database=admin_settings.database_name,
    )
    admin_engine = create_async_engine(admin_url, pool_size=1)
    admin_sessions = async_sessionmaker(admin_engine, expire_on_commit=False)

    pairing = Pairing()
    try:
        async with shadow_sessions() as session:
            rows = (
                await session.execute(
                    text(
                        "SELECT token, token_type FROM auth_tokens WHERE NOT is_revoked AND expires_at > now() "
                        "ORDER BY created_at DESC LIMIT 2"
                    )
                )
            ).all()
        valid_access = next((row[0] for row in rows if row[1] == "access_token"), "")
        valid_refresh = next((row[0] for row in rows if row[1] == "refresh_token"), "")
        if not valid_access or not valid_refresh:
            print(json.dumps({"error": "no active tokens found in business DB for shadow comparison"}))
            return 3

        # 取一个真实用户 ID（从 token claim 中解析；不打印）
        claims = jwt.decode(valid_access, secret.encode(), algorithms=["HS256"])
        existing_user_id = claims["user_id"]

        cases = _build_six_cases(valid_access, valid_refresh, secret, existing_user_id)

        async with httpx.AsyncClient(base_url=upstream, trust_env=False, timeout=15) as go_client, \
                httpx.AsyncClient(base_url=python_base, trust_env=False, timeout=15) as py_client:
            for label, token in cases:
                async with shadow_sessions() as session:
                    py_accept, py_user, py_tenant = await _python_decision(shadow_settings, session, token)
                go_accept, go_user, go_tenant = await _go_decision(go_client, token)
                pairing.add_sample(label, py_accept, go_accept, py_user, go_user, py_tenant, go_tenant)

            # ---- 双向互操作：Python 签发 → Go 验证（临时行，结束即删） ----
            async with admin_sessions() as admin_session:
                async with admin_session.begin():
                    py_access = _signed_real_secret(
                        secret,
                        existing_user_id,
                        token_type=ACCESS_TOKEN_TYPE,
                        extra={"email": claims.get("email", ""), "tenant_id": int(claims.get("tenant_id") or 0)},
                    )
                    access_row_id = str(uuid.uuid4())
                    await admin_session.execute(
                        text(
                            "INSERT INTO auth_tokens (id, user_id, token, token_type, expires_at, is_revoked, created_at, updated_at) "
                            "VALUES (:id, :uid, :token, 'access_token', :exp, false, now(), now())"
                        ),
                        {
                            "id": access_row_id,
                            "uid": existing_user_id,
                            "token": py_access,
                            "exp": datetime.now(timezone.utc) + timedelta(seconds=90),
                        },
                    )
                    pairing.cleanup_ids.append(access_row_id)
                    py_refresh = _signed_real_secret(secret, existing_user_id, token_type=REFRESH_TOKEN_TYPE)
                    refresh_row_id = str(uuid.uuid4())
                    await admin_session.execute(
                        text(
                            "INSERT INTO auth_tokens (id, user_id, token, token_type, expires_at, is_revoked, created_at, updated_at) "
                            "VALUES (:id, :uid, :token, 'refresh_token', :exp, false, now(), now())"
                        ),
                        {
                            "id": refresh_row_id,
                            "uid": existing_user_id,
                            "token": py_refresh,
                            "exp": datetime.now(timezone.utc) + timedelta(seconds=90),
                        },
                    )
                    pairing.cleanup_ids.append(refresh_row_id)

                # Python 侧需能看到刚写入的行（同一业务库，只读影子角色）
                async with shadow_sessions() as session:
                    py_self_accept, py_self_user, _ = await _python_decision(shadow_settings, session, py_access)
                    py_refresh_accept, _, _ = await _python_decision(shadow_settings, session, py_refresh)
                go_self = await _go_get(go_client, "/api/v1/auth/validate", {"Authorization": f"Bearer {py_access}"})
                go_refresh = await _go_get(go_client, "/api/v1/auth/validate", {"Authorization": f"Bearer {py_refresh}"})
                go_self_body = go_self.json() if go_self.status_code == 200 else {}
                pairing.interop = {
                    "python_token_go_validate": {
                        "status": go_self.status_code,
                        "user_id_match": go_self_body.get("user", {}).get("id") == py_self_user,
                    },
                    "python_token_python_validate": {"accept": py_self_accept},
                    "python_refresh_token_go_validate": {"status": go_refresh.status_code, "rejected": go_refresh.status_code != 200},
                    "python_refresh_token_python_validate": {"rejected": not py_refresh_accept},
                }
                # 立即清理临时 token 行
                async with admin_sessions() as cleanup_session:
                    async with cleanup_session.begin():
                        for row_id in pairing.cleanup_ids:
                            await cleanup_session.execute(
                                text("DELETE FROM auth_tokens WHERE id = :id"), {"id": row_id}
                            )
                pairing.cleanup_ids.clear()

            # ---- HTTP 错误契约比对（只读向量） ----
            contract_vectors: list[tuple[str, str, str, dict | None, dict | None]] = [
                ("me_no_auth", "GET", "/api/v1/auth/me", None, None),
                ("me_garbage_bearer", "GET", "/api/v1/auth/me", {"Authorization": "Bearer garbage"}, None),
                (
                    "me_expired_bearer",
                    "GET",
                    "/api/v1/auth/me",
                    {"Authorization": f"Bearer {_expired_token(secret, existing_user_id)}"},
                    None,
                ),
                ("validate_garbage", "GET", "/api/v1/auth/validate", {"Authorization": "Bearer garbage"}, None),
                ("refresh_garbage", "POST", "/api/v1/auth/refresh", None, {"refreshToken": "garbage"}),
                ("refresh_empty", "POST", "/api/v1/auth/refresh", None, {}),
                ("login_empty", "POST", "/api/v1/auth/login", None, {}),
                ("login_bad_email_format", "POST", "/api/v1/auth/login", None, {"email": "bad", "password": "123456"}),
                (
                    "login_unknown_account",
                    "POST",
                    "/api/v1/auth/login",
                    None,
                    {"email": "no-such-user@example.local", "password": "wrong-password"},
                ),
                ("config_public", "GET", "/api/v1/auth/config", None, None),
                (
                    "validate_existing_access",
                    "GET",
                    "/api/v1/auth/validate",
                    {"Authorization": f"Bearer {valid_access}"},
                    None,
                ),
            ]
            for label, method, path, headers, body in contract_vectors:
                if method == "GET":
                    go_response = await _go_get(go_client, path, headers)
                    py_response = await _py_get(py_client, path, headers)
                else:
                    go_response = await _go_post(go_client, path, body or {})
                    py_response = await _py_post(py_client, path, body or {})
                try:
                    go_json = go_response.json()
                except ValueError:
                    go_json = {"<non-json>": go_response.text[:40]}
                try:
                    py_json = py_response.json()
                except ValueError:
                    py_json = {"<non-json>": py_response.text[:40]}
                pairing.add_contract(label, go_response.status_code, py_response.status_code, go_json, py_json)

    finally:
        # 确保临时行清理（异常路径）
        if pairing.cleanup_ids:
            try:
                async with admin_sessions() as cleanup_session:
                    async with cleanup_session.begin():
                        for row_id in pairing.cleanup_ids:
                            await cleanup_session.execute(
                                text("DELETE FROM auth_tokens WHERE id = :id"), {"id": row_id}
                            )
            except Exception:  # noqa: BLE001
                pass
        await shadow_engine.dispose()
        await admin_engine.dispose()

    sample_total = len(pairing.samples)
    decision_matches = sum(1 for sample in pairing.samples if sample["decision_match"])
    accepted_samples = [sample for sample in pairing.samples if sample["python_accept"] and sample["go_accept"]]
    identity_matches = sum(1 for sample in accepted_samples if sample["identity_match"])
    accepted = len(accepted_samples)
    go_to_python = next(
        (sample for sample in pairing.samples if sample["label"] == "existing_access_token"), None
    )
    if go_to_python is not None:
        pairing.interop["go_token_python_validate"] = {
            "accept": go_to_python["python_accept"],
            "user_id_and_tenant_match": go_to_python["identity_match"],
        }
    contract_total = len(pairing.contracts)
    contract_ok = sum(
        1 for item in pairing.contracts if item["status_match"] and item["structure_match"]
    )
    report = {
        "token_samples": {
            "total": sample_total,
            "accepted_by_both": accepted,
            "decision_match": decision_matches,
            "decision_match_rate": round(decision_matches / sample_total, 4) if sample_total else 0.0,
            "identity_match": identity_matches,
            "identity_match_rate": round(identity_matches / accepted, 4) if accepted else 1.0,
            "mismatches": [
                sample for sample in pairing.samples if not (sample["decision_match"] and sample["identity_match"])
            ],
        },
        "interop": pairing.interop,
        "http_contract": {
            "total": contract_total,
            "match": contract_ok,
            "match_rate": round(contract_ok / contract_total, 4) if contract_total else 0.0,
            "mismatches": [
                {
                    "label": item["label"],
                    "go_status": item["go_status"],
                    "python_status": item["python_status"],
                    "status_match": item["status_match"],
                    "structure_match": item["structure_match"],
                    "go_signature": item["go_signature"],
                    "python_signature": item["python_signature"],
                }
                for item in pairing.contracts
                if not (item["status_match"] and item["structure_match"])
            ],
        },
        "samples_detail": pairing.samples,
        "contracts_detail": pairing.contracts,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))