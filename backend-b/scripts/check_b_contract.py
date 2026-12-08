#!/usr/bin/env python
"""B 侧契约冒烟：21 方法 / 16 路径 + 401/403 + B-21。

不启动外部服务：用真实 FastAPI TestClient（真 app、真 SQLite、真路由），
按合并稿 41/34 核对 B 侧 21/21；用于 Windows 重跑。

用法：python scripts/check_b_contract.py
退出码 0 = 21/21 全命中且 401/stub/B-21 均通过。
"""

from __future__ import annotations

import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

import jwt
import yaml
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.main import create_app  # noqa: E402
from app.settings import Settings  # noqa: E402

MERGED = ROOT / "openapi" / "openapi_41_frozen.yaml"
METHODS = {"get", "post", "put", "patch", "delete"}
# 契约自检用的测试密钥：仅用于本脚本内自签自验，与运行时密钥无关。
# 刻意不使用任何真实/默认部署密钥形态。
A_SECRET = "contract-selfcheck-only-not-a-real-secret"


def b_ops(spec: dict[str, Any]) -> list[tuple[str, str, dict[str, Any]]]:
    rows: list[tuple[str, str, dict[str, Any]]] = []
    for path, item in spec["paths"].items():
        for method, op in item.items():
            if method.lower() in METHODS and isinstance(op, dict):
                if op.get("x-kh-owner") == "backend-b" or op.get("x-kh-owned-by") == "B":
                    rows.append((path, method.upper(), op))
    return sorted(rows, key=lambda row: str(row[2].get("x-kh-op-id")))


def token() -> str:
    now = int(time.time())
    return jwt.encode(
        {
            "user_id": 1,
            "tenant_id": 1,
            "role": "owner",
            "name": "演示管理员",
            "type": "access",
            "iat": now,
            "exp": now + 3600,
            "jti": uuid.uuid4().hex[:16],
        },
        A_SECRET,
        algorithm="HS256",
    )


def main() -> int:
    spec = yaml.safe_load(MERGED.read_text(encoding="utf-8"))
    expected = b_ops(spec)
    problems: list[str] = []
    if len(expected) != 21 or len({path for path, _m, _op in expected}) != 16:
        print(f"合并稿 B 侧计数异常：{len(expected)} / {len({p for p, _m, _o in expected})}")
        return 1

    root = Path(tempfile.mkdtemp(prefix="kh_b_contract_"))
    settings = Settings(
        b_db_path=str(root / "b.db"),
        b_storage_dir=str(root / "storage"),
        jwt_secret="unit-contract-secret-with-enough-length-0123456789",
        jwt_secret_extra=A_SECRET,
        a_base="http://127.0.0.1:9",
        seed_demo_data=True,
    )
    app = create_app(settings)
    with TestClient(app) as client:
        served = client.get("/openapi.json").json()
        actual = {
            (method.upper(), path)
            for path, item in served["paths"].items()
            for method, op in item.items()
            if method.lower() in METHODS and isinstance(op, dict)
        }
        missing = sorted({(m, p) for p, m, _o in expected} - actual)
        extra = sorted(actual - {(m, p) for p, m, _o in expected})
        if missing:
            problems.append(f"缺失：{missing}")
        if extra:
            problems.append(f"多出：{extra}")

        for path, method, op in expected:
            ours = served["paths"].get(path, {}).get(method.lower())
            op_id = str(op.get("x-kh-op-id"))
            if not ours:
                problems.append(f"{op_id}: 路由未实现")
                continue
            if ours.get("operationId") != op_id or ours.get("x-kh-id") != op_id:
                problems.append(f"{op_id}: operationId/x-kh-id 不一致")
            if ours.get("x-kh-owned-by") != "B":
                problems.append(f"{op_id}: x-kh-owned-by 不一致")

        auth = {"Authorization": f"Bearer {token()}"}
        if client.get("/api/v1/cases").status_code != 401:
            problems.append("无令牌未 401")
        if client.get("/api/v1/cases", headers={"X-User-Id": "1", "X-Role": "owner"}).status_code != 401:
            problems.append("stub 头未拒绝")
        overview = client.get("/api/v1/overview/b", headers=auth)
        if overview.status_code != 200:
            problems.append(f"B-21 未 200：{overview.status_code} {overview.text[:120]}")

    if problems:
        print("FAIL（21/21 未通过）")
        for item in problems:
            print(" -", item)
        return 1
    print("PASS  B 侧 21/21 方法命中合并稿（16 路径）；无令牌 401；stub 头 401；B-21 200")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
