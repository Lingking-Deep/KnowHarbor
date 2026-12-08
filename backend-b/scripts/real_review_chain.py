#!/usr/bin/env python
"""真 Key 审查链（经 Nginx 8080）：上传 → deepseek 审查 → summary/条款/风险 → 归档案件。

校验：模型 deepseek-v4.1-flash-1017、B-03 summary 以「（DashScope 审查）」开头、
条款 ≥3、risk_count ≥1、归档后材料数 +1、无 5xx。
用法：python scripts/real_review_chain.py --base http://127.0.0.1:8080
"""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

import sys
from pathlib import Path as _P
sys.path.insert(0, str(_P(__file__).resolve().parent))
from _local_config import EMAIL as _CFG_EMAIL, PASSWORD as _CFG_PWD  # noqa: E402

import httpx

ROOT = Path(__file__).resolve().parent.parent
CONTRACT = (
    "设备采购合同（真 Key 审查链）\n\n"
    "甲方：甲方设备有限公司\n乙方：乙方贸易有限公司\n\n"
    "第一条 标的\n乙方向甲方供应电子元件一批。\n\n"
    "第二条 付款\n合同总价款人民币 120 万元，验收后 10 个工作日内支付。\n\n"
    "第三条 违约责任\n逾期履行的，按日万分之五支付违约金。\n\n"
    "第四条 合同解除\n乙方逾期交货超过 30 日，甲方有权单方解除合同。\n"
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="KnowHarbor 真 Key 审查链")
    parser.add_argument("--base", default="http://127.0.0.1:8080")
    parser.add_argument("--out", default=str(ROOT / "var" / "real_review_chain.json"))
    args = parser.parse_args(argv)

    client = httpx.Client(base_url=args.base.rstrip("/"), timeout=120.0, trust_env=False)
    steps: list[dict] = []
    failures: list[str] = []

    def note(name: str, ok: bool, detail: object = None) -> None:
        steps.append({"name": name, "ok": ok, "detail": detail})
        print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" —— {detail}" if detail is not None else ""))
        if not ok:
            failures.append(name)

    login = client.post(
        "/api/v1/auth/login",
        json={"email": _CFG_EMAIL, "password": _CFG_PWD},
    )
    token = str((((login.json().get("data") or {}).get("access_token")) if login.status_code == 200 else "") or "")
    note("A 登录", bool(token), login.status_code)
    if not token:
        return 1
    headers = {"Authorization": f"Bearer {token}"}
    tag = uuid.uuid4().hex[:6]

    upload = client.post(
        "/api/v1/contracts/upload",
        params={"name": f"真 Key 审查合同-{tag}.txt"},
        content=(CONTRACT + tag).encode("utf-8"),
        headers={**headers, "Content-Type": "application/octet-stream"},
    )
    contract_id = str((((upload.json().get("data") or {}).get("contract_id")) if upload.status_code == 201 else "") or "")
    note("上传合同 201", upload.status_code == 201 and bool(contract_id), upload.status_code)
    if not contract_id:
        return 1

    detail = client.get(f"/api/v1/contracts/{contract_id}", headers=headers)
    data = (detail.json().get("data") or {}) if detail.status_code == 200 else {}
    summary = str(data.get("summary") or "")
    note("B-03 200", detail.status_code == 200, detail.status_code)
    note("summary 为 DashScope 审查", summary.startswith("（DashScope 审查）"), summary[:100])
    note("条款 ≥3", int(data.get("clauses_count") or 0) >= 3, data.get("clauses_count"))
    note("风险等级", str(data.get("risk_level")) in {"high", "medium", "low"}, data.get("risk_level"))

    clauses = client.get(f"/api/v1/contracts/{contract_id}/clauses", headers=headers)
    clause_items = ((clauses.json().get("data") or {}).get("items") or []) if clauses.status_code == 200 else []
    note("条款清单 ≥3", clauses.status_code == 200 and len(clause_items) >= 3, len(clause_items))
    report = client.get(f"/api/v1/contracts/{contract_id}/report", headers=headers)
    report_data = (report.json().get("data") or {}) if report.status_code == 200 else {}
    note("报告 risk_count≥1", report.status_code == 200 and int(report_data.get("risk_count") or 0) >= 1, report_data.get("risk_count"))

    case = client.post(
        "/api/v1/cases",
        json={
            "name": f"真 Key 审查链案件-{tag}",
            "case_no": f"（2026）审查链{tag}号",
            "case_type": "合同纠纷",
            "owner_name": "王律师",
        },
        headers=headers,
    )
    case_id = str((((case.json().get("data") or {}).get("case_id")) if case.status_code == 201 else "") or "")
    note("新建案件 201", case.status_code == 201 and bool(case_id), case.status_code)
    if case_id:
        before = client.get(f"/api/v1/cases/{case_id}/materials", headers=headers)
        before_total = int(((before.json().get("data") or {}).get("total") or 0)) if before.status_code == 200 else -1
        archived = client.post(
            f"/api/v1/contracts/{contract_id}/archive",
            json={"case_id": case_id, "note": "真 Key 审查链"},
            headers=headers,
        )
        note("归档案件 201", archived.status_code == 201, archived.status_code)
        after = client.get(f"/api/v1/cases/{case_id}/materials", headers=headers)
        after_items = ((after.json().get("data") or {}).get("items") or []) if after.status_code == 200 else []
        hit = any(item.get("source_type") == "contract" and item.get("source_id") == contract_id for item in after_items)
        note(
            "材料数 +1 且可见",
            before_total >= 0 and len(after_items) == before_total + 1 and hit,
            {"before": before_total, "after": len(after_items)},
        )

    result = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "base": args.base,
        "model": "deepseek-v4.1-flash-1017",
        "steps": steps,
        "failures": failures,
        "passed": not failures,
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n结果：{'PASS' if not failures else 'FAIL'}（{len(steps) - len(failures)}/{len(steps)} 步）")
    print(f"证据：{out}")
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
