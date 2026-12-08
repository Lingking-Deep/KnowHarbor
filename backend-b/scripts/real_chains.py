#!/usr/bin/env python
"""真环境两条演示链（A 问答链 + B 合同审查链），不注入任何本地替身。

A 链（真 DashScope Key）：登录 A → 空间上传 → 检索 → SSE 问答 → citations
B 链（真 B 规则审查）：登录 A → 经 Nginx 8080 上传合同 → 条款/报告 → 归档案件 → 材料

用法：
    python scripts/real_chains.py --a http://127.0.0.1:8010 --b http://127.0.0.1:8080
输出：var/real_chains.json；退出码 0 = 两链全通。
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import sys
from pathlib import Path as _P
sys.path.insert(0, str(_P(__file__).resolve().parent))
from _local_config import EMAIL as _CFG_EMAIL, PASSWORD as _CFG_PWD  # noqa: E402

import httpx

ROOT = Path(__file__).resolve().parent.parent
CONTRACT_TEXT = (
    "设备采购合同（真环境链）\n\n"
    "甲方：甲方设备有限公司\n乙方：乙方贸易有限公司\n\n"
    "第一条 标的\n乙方向甲方供应电子元件一批。\n\n"
    "第二条 付款\n合同总价款人民币 120 万元，验收后 10 个工作日内支付。\n\n"
    "第三条 违约责任\n逾期履行的，按日万分之五支付违约金。\n\n"
    "第四条 合同解除\n乙方逾期交货超过 30 日，甲方有权单方解除合同。\n"
)


def parse_sse(lines: list[str]) -> tuple[list[dict], list[str]]:
    events: list[dict] = []
    deltas: list[str] = []
    event_name = ""
    for line in lines:
        if line.startswith("event:"):
            event_name = line[6:].strip()
        elif line.startswith("data:"):
            raw = line[5:].strip()
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                continue
            events.append({"event": event_name, "data": data})
            if event_name == "delta" and isinstance(data.get("text"), str):
                deltas.append(data["text"])
    return events, deltas


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="KnowHarbor 真环境两条链")
    parser.add_argument("--a", default="http://127.0.0.1:8010")
    parser.add_argument("--b", default="http://127.0.0.1:8080")
    parser.add_argument("--b-db", default=str(ROOT / "data" / "knowharbor_b.db"))
    parser.add_argument("--pause-between", type=float, default=0.0, help="A 链与 B 链之间的等待秒数（规避低 RPM 限流）")
    parser.add_argument("--out", default=str(ROOT / "var" / "real_chains.json"))
    args = parser.parse_args(argv)

    a = httpx.Client(base_url=args.a.rstrip("/"), timeout=120.0, trust_env=False)
    b = httpx.Client(base_url=args.b.rstrip("/"), timeout=120.0, trust_env=False)
    steps: list[dict] = []
    failures: list[str] = []

    def note(name: str, ok: bool, detail: object = None) -> None:
        steps.append({"name": name, "ok": ok, "detail": detail})
        print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" —— {detail}" if detail is not None else ""))
        if not ok:
            failures.append(name)

    health = a.get("/health")
    provider = (health.json() or {}).get("provider") if health.status_code == 200 else None
    note("A /health（provider 真实）", health.status_code == 200, {"provider": provider})

    login = a.post(
        "/api/v1/auth/login",
        json={"email": _CFG_EMAIL, "password": _CFG_PWD},
    )
    token = str((((login.json().get("data") or {}).get("access_token")) if login.status_code == 200 else "") or "")
    note("A 登录", bool(token), login.status_code)
    if not token:
        return 1
    headers = {"Authorization": f"Bearer {token}"}
    tag = uuid.uuid4().hex[:6]

    # ---------------------------------------------------------------- A 链
    spaces = a.get("/api/v1/spaces", headers=headers)
    items = ((spaces.json().get("data") or {}).get("items") or []) if spaces.status_code == 200 else []
    target = next((x for x in items if x.get("name") == "法律法规库"), items[0] if items else None)
    note("A 空间列表", target is not None, len(items))
    if target:
        space_id = target["space_id"]
        upload = a.post(
            f"/api/v1/spaces/{space_id}/documents",
            params={"name": f"真环境问答链-{tag}.txt", "doc_type": "法规"},
            content=(
                "第五百七十七条 当事人一方不履行合同义务或者履行合同义务不符合约定的，"
                "应当承担继续履行、采取补救措施或者赔偿损失等违约责任。"
                f"（真环境链批次 {tag}）"
            ).encode(),
            headers={**headers, "Content-Type": "application/octet-stream"},
        )
        upload_body = upload.json() if upload.status_code == 201 else {}
        document_id = ((upload_body.get("data") or {}).get("document") or {}).get("document_id")
        note("A 上传文档", upload.status_code == 201 and bool(document_id), upload.status_code)

        search = a.post(
            "/api/v1/retrieval/search",
            json={"query": "违约责任", "space_ids": [space_id]},
            headers=headers,
        )
        search_items = ((search.json().get("data") or {}).get("items") or []) if search.status_code == 200 else []
        note("A 检索命中", search.status_code == 200 and bool(search_items), len(search_items))

        sse_lines: list[str] = []
        with a.stream(
            "POST",
            "/api/v1/qa/ask",
            json={
                "question": "合同一方违约时应承担什么责任？请依据资料回答。",
                "space_ids": [space_id],
                "citations_enabled": True,
                "top_k": 5,
            },
            headers=headers,
        ) as response:
            note("A 问答 SSE 200", response.status_code == 200, response.status_code)
            for line in response.iter_lines():
                if line:
                    sse_lines.append(line)
        events, deltas = parse_sse(sse_lines)
        citation_events = [e for e in events if e["event"] == "citations"]
        citation_count = int(((citation_events[-1]["data"] if citation_events else {}) or {}).get("count") or 0)
        answer = "".join(deltas)
        note("A 问答有增量文本", bool(answer.strip()), answer[:120])
        note("A 问答有真实引用", citation_count > 0, citation_count)
        note("A 问答 done 结束", any(e["event"] == "done" for e in events), [e["event"] for e in events][-5:])

    # ---------------------------------------------------------------- B 链
    if args.pause_between > 0:
        print(f"[INFO] 等待 {args.pause_between:.0f}s 以规避 DashScope 低 RPM 限流…")
        time.sleep(args.pause_between)
    upload = b.post(
        "/api/v1/contracts/upload",
        params={"name": f"真环境合同链-{tag}.txt"},
        content=(CONTRACT_TEXT + tag).encode("utf-8"),
        headers={**headers, "Content-Type": "application/octet-stream"},
    )
    upload_body = upload.json() if upload.status_code == 201 else {}
    contract_id = str(((upload_body.get("data") or {}).get("contract_id")) or "")
    note("B 上传合同 201", upload.status_code == 201 and bool(contract_id), upload.status_code)
    if contract_id:
        clauses = b.get(f"/api/v1/contracts/{contract_id}/clauses", headers=headers)
        clause_items = ((clauses.json().get("data") or {}).get("items")) if clauses.status_code == 200 else []
        note("B 真实审查条款", clauses.status_code == 200 and len(clause_items or []) >= 3, len(clause_items or []))
        try:
            connection = sqlite3.connect(args.b_db)
            summary_row = connection.execute(
                "SELECT summary FROM contracts WHERE id = ?", (contract_id,)
            ).fetchone()
            connection.close()
            summary = str(summary_row[0]) if summary_row else ""
        except sqlite3.Error as exc:
            summary = f"DB_ERROR:{exc}"
        note(
            "B 真 Key 审查（DashScope）",
            summary.startswith("（DashScope 审查）"),
            summary[:80],
        )
        report = b.get(f"/api/v1/contracts/{contract_id}/report", headers=headers)
        report_data = (report.json().get("data") or {}) if report.status_code == 200 else {}
        note(
            "B 审查报告",
            report.status_code == 200 and int(report_data.get("risk_count") or 0) >= 1,
            {"risk_count": report_data.get("risk_count"), "risk_level": report_data.get("risk_level")},
        )
        case = b.post(
            "/api/v1/cases",
            json={
                "name": f"真环境合同链案件-{tag}",
                "case_no": f"（2026）真链{tag}号",
                "case_type": "合同纠纷",
                "owner_name": "王律师",
            },
            headers=headers,
        )
        case_id = str((((case.json().get("data") or {}).get("case_id")) if case.status_code == 201 else "") or "")
        note("B 新建案件 201", case.status_code == 201 and bool(case_id), case.status_code)
        if case_id:
            archive = b.post(
                f"/api/v1/contracts/{contract_id}/archive",
                json={"case_id": case_id, "note": "真环境合同链"},
                headers=headers,
            )
            note("B 合同归档案件 201", archive.status_code == 201, archive.status_code)
            materials = b.get(f"/api/v1/cases/{case_id}/materials", headers=headers)
            material_items = ((materials.json().get("data") or {}).get("items")) if materials.status_code == 200 else []
            hit = any(
                item.get("source_type") == "contract" and item.get("source_id") == contract_id
                for item in (material_items or [])
            )
            note("B 案件材料可见", materials.status_code == 200 and hit, len(material_items or []))

    result = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "provider": provider,
        "steps": steps,
        "failures": failures,
        "passed": not failures,
        "b_review_note": "A 问答链与 B 合同审查链均使用真 DashScope Key；远程失败时 B 规则兜底并在 summary 标注",
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n结果：{'PASS' if not failures else 'FAIL'}（{len(steps) - len(failures)}/{len(steps)} 步）")
    print(f"证据：{out}")
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
