#!/usr/bin/env python
"""经 Nginx 的 5 项联调检查（A/B 分流 + A 登录 + B 鉴权 + 空间归档）。

默认针对隔离 Nginx（18080）：
    python scripts/check_integration.py
    python scripts/check_integration.py --nginx http://127.0.0.1:18080

5 项：
1. GET /health           -> A（响应头 X-KH-Upstream=a）
2. GET /health-b         -> B（响应头 X-KH-Upstream=b）
3. POST /api/v1/auth/login（经 Nginx）-> A 签发 JWT
4. GET /api/v1/contracts（带 A 令牌，经 Nginx）-> B 200；无令牌 -> B 401/1001
5. B 新建文书 -> 归档到 A 空间 -> 用 document_id 回查 A 文档

退出码 0 = 全部通过；1 = 有失败。
"""

from __future__ import annotations

import argparse
import sys
import uuid

import sys
from pathlib import Path as _P
sys.path.insert(0, str(_P(__file__).resolve().parent))
from _local_config import EMAIL as _CFG_EMAIL, PASSWORD as _CFG_PWD  # noqa: E402

import httpx

DEMO_EMAIL = _CFG_EMAIL
DEMO_PASSWORD = _CFG_PWD


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="KnowHarbor Nginx 5 项联调检查")
    parser.add_argument("--nginx", default="http://127.0.0.1:18080", help="Nginx 入口")
    parser.add_argument("--timeout", type=float, default=20.0)
    args = parser.parse_args(argv)

    base = args.nginx.rstrip("/")
    client = httpx.Client(base_url=base, timeout=args.timeout, trust_env=False)
    results: list[tuple[str, str, str]] = []

    def check(label: str, ok: bool, detail: str = "") -> None:
        results.append((label, "PASS" if ok else "FAIL", detail))

    # 1) A 健康
    try:
        health_a = client.get("/health")
        ok = (
            health_a.status_code == 200
            and health_a.headers.get("X-KH-Upstream") == "a"
            and health_a.json().get("service") == "knowharbor-backend-a"
        )
        check("1. A /health 经 Nginx", ok, f"{health_a.status_code} {health_a.text[:100]}")
    except httpx.HTTPError as exc:
        check("1. A /health 经 Nginx", False, f"{type(exc).__name__}: {exc}")

    # 2) B 健康
    try:
        health_b = client.get("/health-b")
        ok = (
            health_b.status_code == 200
            and health_b.headers.get("X-KH-Upstream") == "b"
            and health_b.json().get("service") == "knowharbor-backend-b"
        )
        check("2. B /health 经 Nginx", ok, f"{health_b.status_code} {health_b.text[:100]}")
    except httpx.HTTPError as exc:
        check("2. B /health 经 Nginx", False, f"{type(exc).__name__}: {exc}")

    # 3) A 登录（经 Nginx）
    token = ""
    try:
        login = client.post(
            "/api/v1/auth/login", json={"email": DEMO_EMAIL, "password": DEMO_PASSWORD}
        )
        body = login.json() if login.status_code == 200 else {}
        token = str(((body.get("data") or {}).get("access_token")) or "")
        ok = login.status_code == 200 and bool(token) and login.headers.get("X-KH-Upstream") == "a"
        check("3. A 登录经 Nginx", ok, f"{login.status_code} token={'yes' if token else 'no'}")
    except httpx.HTTPError as exc:
        check("3. A 登录经 Nginx", False, f"{type(exc).__name__}: {exc}")

    if not token:
        for label, status, detail in results:
            print(f"{status:<5} {label}  {detail}")
        print("\n结果: FAIL（无 A 令牌，后续检查无法执行）")
        return 1

    headers = {"Authorization": f"Bearer {token}"}

    # 4) A 令牌访问 B；无令牌必须 401
    try:
        contracts = client.get("/api/v1/contracts", headers=headers)
        body = contracts.json() if contracts.status_code == 200 else {}
        ok = (
            contracts.status_code == 200
            and body.get("code") == 0
            and contracts.headers.get("X-KH-Upstream") == "b"
        )
        check(
            "4. A 令牌访问 B 经 Nginx",
            ok,
            f"{contracts.status_code} upstream={contracts.headers.get('X-KH-Upstream')} "
            f"total={(body.get('data') or {}).get('total', '-')}",
        )
        missing = client.get("/api/v1/contracts")
        check(
            "4b. B 无令牌 401",
            missing.status_code == 401
            and missing.json().get("code") == 1001
            and missing.headers.get("X-KH-Upstream") == "b",
            f"{missing.status_code} {missing.text[:80]}",
        )
    except httpx.HTTPError as exc:
        check("4. A 令牌访问 B 经 Nginx", False, f"{type(exc).__name__}: {exc}")

    # 5) B 新建文书 -> 归档到 A 空间 -> 回查 A 文档
    try:
        spaces = client.get("/api/v1/spaces", headers=headers)
        items = (
            ((spaces.json().get("data") or {}).get("items") or [])
            if spaces.status_code == 200
            else []
        )
        target = next(
            (item for item in items if item.get("name") == "合同与文书库"),
            items[0] if items else None,
        )
        if not target:
            check("5. B→A 空间归档", False, "A 没有可用知识空间")
        else:
            suffix = uuid.uuid4().hex[:6]
            created = client.post(
                "/api/v1/drafts",
                json={
                    "title": f"Nginx 归档检查-{suffix}",
                    "doc_type": "律师函",
                    "facts": "买方交付货物存在质量瑕疵，经催告仍拒绝换货。",
                },
                headers=headers,
            )
            draft_id = (
                ((created.json().get("data") or {}).get("draft_id"))
                if created.status_code == 201
                else None
            )
            if not draft_id:
                check(
                    "5. B→A 空间归档",
                    False,
                    f"新建文书 {created.status_code} {created.text[:100]}",
                )
            else:
                client.post(
                    f"/api/v1/drafts/{draft_id}/generate",
                    json={"facts": "买方交付货物存在质量瑕疵，经催告仍拒绝换货。"},
                    headers=headers,
                )
                archive = client.post(
                    f"/api/v1/drafts/{draft_id}/archive",
                    json={"target": "space", "target_id": str(target["space_id"])},
                    headers=headers,
                )
                archive_body = archive.json() if archive.status_code == 201 else {}
                document_id = str(
                    ((archive_body.get("data") or {}).get("archived_id")) or ""
                )
                document = (
                    client.get(f"/api/v1/documents/{document_id}", headers=headers)
                    if document_id
                    else None
                )
                doc_data = (
                    (document.json().get("data") or {}).get("document") or {}
                    if document is not None and document.status_code == 200
                    else {}
                )
                ok = (
                    archive.status_code == 201
                    and bool(document_id)
                    and document is not None
                    and document.status_code == 200
                    and doc_data.get("doc_type") == "文书"
                )
                check(
                    "5. B→A 空间归档",
                    ok,
                    f"archive={archive.status_code} document_id={document_id or '-'} "
                    f"A文档={document.status_code if document is not None else '-'} "
                    f"doc_type={doc_data.get('doc_type', '-')}",
                )
    except httpx.HTTPError as exc:
        check("5. B→A 空间归档", False, f"{type(exc).__name__}: {exc}")

    width = max(len(label) for label, _s, _d in results)
    fails = 0
    for label, status, detail in results:
        print(f"{status:<5} {label:<{width}}  {detail}")
        if status == "FAIL":
            fails += 1
    passed = sum(1 for _label, status, _detail in results if status == "PASS")
    print(f"\n结果: {'PASS' if fails == 0 else 'FAIL'}（{passed}/{len(results)} 项通过）")
    return 0 if fails == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
