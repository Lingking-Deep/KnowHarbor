#!/usr/bin/env python
"""A + B 真实 HTTP 端到端联调（本机演示，不联网）。

前置：后端 A 已在 8010、后端 B 已在 8001 运行且共享同一 `KH_JWT_SECRET`。

验证链路：
1. A 登录签发 JWT → 拿去调 B（B 不自己签发令牌）；
2. B 的旧 stub 头（X-User-Id/X-Role）不再构成身份（401）；
3. B 侧新建文书 → 生成框架 → `target=space` 归档 → B 调用 A 的
   `POST /spaces/{space_id}/documents` → 拿到 `document_id` 落库；
4. 用该 `document_id` 回查 A 的 `GET /documents/{id}`，确认原文真的进了知识空间。

用法：
    python scripts/e2e_with_a.py
    python scripts/e2e_with_a.py --a http://127.0.0.1:8010 --b http://127.0.0.1:8001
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
    parser = argparse.ArgumentParser(description="KnowHarbor A+B 端到端联调")
    parser.add_argument("--a", default="http://127.0.0.1:8010", help="后端 A 地址")
    parser.add_argument("--b", default="http://127.0.0.1:8001", help="后端 B 地址")
    parser.add_argument("--timeout", type=float, default=20.0)
    args = parser.parse_args(argv)

    a = httpx.Client(base_url=args.a, timeout=args.timeout, trust_env=False)
    b = httpx.Client(base_url=args.b, timeout=args.timeout, trust_env=False)
    failures: list[str] = []

    def check(label: str, ok: bool, detail: str = "") -> None:
        mark = "PASS" if ok else "FAIL"
        print(f"[{mark}] {label}" + (f" —— {detail}" if detail else ""))
        if not ok:
            failures.append(label)

    # 0) 两个服务都活着
    a_health = a.get("/health")
    b_health = b.get("/health")
    check("A /health 200", a_health.status_code == 200, a_health.text[:80])
    check("B /health 200", b_health.status_code == 200, b_health.text[:80])
    if failures:
        return 1

    # 1) A 登录 → 拿令牌
    login = a.post(
        "/api/v1/auth/login", json={"email": DEMO_EMAIL, "password": DEMO_PASSWORD}
    )
    check("A 登录 200", login.status_code == 200, login.text[:120])
    if login.status_code != 200:
        return 1
    token = login.json()["data"]["access_token"]
    headers = {"Authorization": f"Bearer {token}"}
    print(f"[INFO] 拿到 A 签发的 JWT（前 24 位）：{token[:24]}…")

    # 2) stub 头不构成身份
    stub = b.get("/api/v1/contracts", headers={"X-User-Id": "1", "X-Role": "owner"})
    check(
        "B 旧 stub 头返回 401",
        stub.status_code == 401 and stub.json()["code"] == 1001,
        f"status={stub.status_code} code={stub.json().get('code')}",
    )

    # 3) A 的令牌直接调 B
    contracts = b.get("/api/v1/contracts", headers=headers)
    check(
        "A 令牌调 B /contracts 200",
        contracts.status_code == 200,
        f"total={contracts.json()['data']['total'] if contracts.status_code == 200 else '-'}",
    )
    clauses_ok = False
    if contracts.status_code == 200 and contracts.json()["data"]["items"]:
        contract_id = contracts.json()["data"]["items"][0]["contract_id"]
        clauses = b.get(f"/api/v1/contracts/{contract_id}/clauses", headers=headers)
        clauses_ok = clauses.status_code == 200 and clauses.json()["data"]["total"] >= 3
        check(
            "B /contracts/{id}/clauses 返回风险条款",
            clauses_ok,
            f"total={clauses.json()['data']['total'] if clauses_ok else '-'}",
        )

    # 4) 找到 A 的知识空间（归档落点）
    spaces = a.get("/api/v1/spaces", headers=headers)
    check("A /spaces 200", spaces.status_code == 200)
    if spaces.status_code != 200:
        return 1
    items = spaces.json()["data"]["items"]
    target_space = next(
        (item for item in items if item["name"] == "合同与文书库"), items[0] if items else None
    )
    check("A 至少有 1 个知识空间", target_space is not None)
    if target_space is None:
        return 1
    space_id = str(target_space["space_id"])
    print(f"[INFO] 归档落点：space_id={space_id} name={target_space['name']}")

    # 5) B 侧新建文书 → 生成框架
    suffix = uuid.uuid4().hex[:6]
    created = b.post(
        "/api/v1/drafts",
        json={
            "title": f"E2E 民事起诉状-{suffix}",
            "doc_type": "民事起诉状",
            "facts": "卖方交付的电子元件三成存在引脚氧化，经检测无法上机使用，经催告仍拒绝换货。",
        },
        headers=headers,
    )
    check("B 新建文书 201", created.status_code == 201, created.text[:120])
    if created.status_code != 201:
        return 1
    draft_id = created.json()["data"]["draft_id"]

    generated = b.post(
        f"/api/v1/drafts/{draft_id}/generate",
        json={
            "facts": "卖方交付的电子元件三成存在引脚氧化，经检测无法上机使用，经催告仍拒绝换货。",
            "basis": ["《民法典》第五百七十七条", "《民法典》第五百六十三条"],
        },
        headers=headers,
    )
    check("B 生成起草框架 200", generated.status_code == 200)
    word_count = generated.json()["data"]["word_count"] if generated.status_code == 200 else 0

    # 6) 归档到空间：B 必须在内部调用 A 的接收接口
    archived = b.post(
        f"/api/v1/drafts/{draft_id}/archive",
        json={"target": "space", "target_id": space_id},
        headers=headers,
    )
    check("B 归档到空间 201", archived.status_code == 201, archived.text[:160])
    if archived.status_code != 201:
        return 1
    result = archived.json()["data"]
    document_id = result["archived_id"]
    check(
        "归档结果 target/archived_id 正确",
        result["target_type"] == "space" and result["target_id"] == space_id and bool(document_id),
        f"target={result['target_type']}:{result['target_id']} document_id={document_id}",
    )

    # 7) 用 document_id 回查 A，确认原文真的落进知识空间
    document = a.get(f"/api/v1/documents/{document_id}", headers=headers)
    check("A /documents/{id} 200（document_id 可查询）", document.status_code == 200)
    doc_type_ok = False
    if document.status_code == 200:
        document_data = document.json()["data"]["document"]
        doc_type_ok = document_data["doc_type"] == "文书" and document_data["name"].endswith(
            ".txt"
        )
        check(
            "A 侧文档 doc_type=文书 且名为 .txt",
            doc_type_ok,
            f"name={document_data['name']} doc_type={document_data['doc_type']} "
            f"status={document_data['status']} chunks={document_data['chunk_count']}",
        )

    # 8) B 侧文书状态与归档去向
    detail = b.get(f"/api/v1/drafts/{draft_id}", headers=headers)
    check(
        "B 文书状态 archived + archived_to=space",
        detail.status_code == 200
        and detail.json()["data"]["status"] == "archived"
        and detail.json()["data"]["archived_to"] == {"target_type": "space", "target_id": space_id},
        f"word_count={detail.json()['data']['word_count'] if detail.status_code == 200 else '-'}"
        f"（生成时 {word_count}）",
    )

    # 9) 重复归档 → 409（B 侧归档链接唯一）
    repeat = b.post(
        f"/api/v1/drafts/{draft_id}/archive",
        json={"target": "space", "target_id": space_id},
        headers=headers,
    )
    check(
        "重复归档 409",
        repeat.status_code == 409 and repeat.json()["code"] == 1005,
        f"status={repeat.status_code} code={repeat.json().get('code')}",
    )

    # 10) 案件链路：新建案件 → 文书归档到案件 → 时间线
    case = b.post(
        "/api/v1/cases",
        json={
            "name": f"E2E 联调案件-{suffix}",
            "case_no": f"（2026）E2E{suffix}号",
            "case_type": "合同纠纷",
            "owner_name": "王律师",
        },
        headers=headers,
    )
    check("B 新建案件 201", case.status_code == 201, case.text[:120])
    if case.status_code == 201:
        case_id = case.json()["data"]["case_id"]
        archived_case = b.post(
            f"/api/v1/drafts/{draft_id}/archive",
            json={"target": "case", "target_id": case_id},
            headers=headers,
        )
        check("B 文书归档到案件 201", archived_case.status_code == 201, archived_case.text[:160])
        materials = b.get(f"/api/v1/cases/{case_id}/materials", headers=headers)
        timeline = b.get(f"/api/v1/cases/{case_id}/timeline", headers=headers)
        # 新案件建档只写时间线，不预置材料；首次归档 1 份文书后材料数为 1。
        # 原断言要求 >=2 与实现/契约不符（联调用例脚本 bug，2026-12-05 修正）。
        check(
            "案件材料与时间线可见",
            materials.status_code == 200
            and materials.json()["data"]["total"] >= 1
            and timeline.status_code == 200
            and len(timeline.json()["data"]["items"]) >= 2,
            f"materials={materials.json()['data']['total'] if materials.status_code == 200 else '-'} "
            f"timeline={len(timeline.json()['data']['items']) if timeline.status_code == 200 else '-'}",
        )

    print()
    if failures:
        print(f"结果: FAIL（{len(failures)} 项）—— {failures}")
        return 1
    print("结果: PASS（A 令牌鉴权 + B 归档交接 + document_id 回查 + 案件链路 全部通过）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
