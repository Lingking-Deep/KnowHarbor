#!/usr/bin/env python
"""演示数据核对（经 A 登录 + B 只读接口，默认 Nginx 18080）。

断言播种数据至少包含：
- 合同「设备采购合同（演示）.txt」4 条风险条款
- 文书「民事起诉状（张某诉某贸易公司）」status=generated
- 案件「张某诉某贸易公司买卖合同纠纷（（2026）粤0106民初128号）」时间线 ≥2、材料 ≥1

用法：python scripts/check_demo_data.py --base http://127.0.0.1:18080
"""

from __future__ import annotations

import argparse
import sys

import sys
from pathlib import Path as _P
sys.path.insert(0, str(_P(__file__).resolve().parent))
from _local_config import EMAIL as _CFG_EMAIL, PASSWORD as _CFG_PWD  # noqa: E402

import httpx


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="KnowHarbor B 演示数据核对")
    parser.add_argument("--base", default="http://127.0.0.1:18080", help="A/B 共用入口（Nginx）")
    parser.add_argument("--timeout", type=float, default=20.0)
    args = parser.parse_args(argv)

    client = httpx.Client(base_url=args.base.rstrip("/"), timeout=args.timeout, trust_env=False)
    failures: list[str] = []
    checks = 0

    def check(label: str, ok: bool, detail: str = "") -> None:
        nonlocal checks
        checks += 1
        print(f"[{'PASS' if ok else 'FAIL'}] {label}" + (f" —— {detail}" if detail else ""))
        if not ok:
            failures.append(label)

    login = client.post(
        "/api/v1/auth/login",
        json={"email": _CFG_EMAIL, "password": _CFG_PWD},
    )
    token = str((((login.json().get("data") or {}).get("access_token")) if login.status_code == 200 else "") or "")
    check("A 登录", bool(token), f"{login.status_code}")
    if not token:
        return 1
    headers = {"Authorization": f"Bearer {token}"}

    contracts = client.get(
        "/api/v1/contracts", params={"keyword": "设备采购合同"}, headers=headers
    )
    contract_items = ((contracts.json().get("data") or {}).get("items") or []) if contracts.status_code == 200 else []
    contract = next((item for item in contract_items if "设备采购合同" in item.get("name", "")), None)
    check("演示合同存在", contract is not None, f"{contracts.status_code} items={len(contract_items)}")
    if contract:
        clauses = client.get(
            f"/api/v1/contracts/{contract['contract_id']}/clauses", headers=headers
        )
        clause_items = ((clauses.json().get("data") or {}).get("items") or []) if clauses.status_code == 200 else []
        levels = {item.get("risk_level") for item in clause_items}
        check(
            "演示合同 4 条风险条款",
            clauses.status_code == 200 and len(clause_items) == 4 and "high" in levels,
            f"{clauses.status_code} total={len(clause_items)} levels={sorted(levels)}",
        )

    drafts = client.get(
        "/api/v1/drafts", params={"doc_type": "民事起诉状"}, headers=headers
    )
    draft_items = ((drafts.json().get("data") or {}).get("items") or []) if drafts.status_code == 200 else []
    draft = next(
        (item for item in draft_items if "张某诉某贸易公司" in item.get("title", "")), None
    )
    check(
        "演示文书存在且已生成",
        draft is not None and draft.get("status") == "generated",
        f"{drafts.status_code} title={draft.get('title') if draft else '-'} "
        f"status={draft.get('status') if draft else '-'}",
    )

    cases = client.get(
        "/api/v1/cases", params={"keyword": "张某诉某贸易公司"}, headers=headers
    )
    case_items = ((cases.json().get("data") or {}).get("items") or []) if cases.status_code == 200 else []
    case = next((item for item in case_items if "128号" in item.get("case_no", "")), None)
    check("演示案件存在", case is not None, f"{cases.status_code} items={len(case_items)}")
    if case:
        materials = client.get(
            f"/api/v1/cases/{case['case_id']}/materials", headers=headers
        )
        timeline = client.get(
            f"/api/v1/cases/{case['case_id']}/timeline", headers=headers
        )
        material_items = ((materials.json().get("data") or {}).get("items") or []) if materials.status_code == 200 else []
        timeline_items = ((timeline.json().get("data") or {}).get("items") or []) if timeline.status_code == 200 else []
        check(
            "演示案件材料 ≥1",
            materials.status_code == 200 and len(material_items) >= 1,
            f"{materials.status_code} total={len(material_items)}",
        )
        check(
            "演示案件时间线 ≥2",
            timeline.status_code == 200 and len(timeline_items) >= 2,
            f"{timeline.status_code} total={len(timeline_items)}",
        )

    print(f"\n结果: {'PASS' if not failures else 'FAIL'}（{checks - len(failures)}/{checks} 项通过）")
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())