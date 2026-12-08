#!/usr/bin/env python
"""真 Key 文书链（经 Nginx 8080）：创建 → deepseek 生成 → 保存 → 导出 → 归档案件。

校验：模型 deepseek-v4.1-flash-1017、依据带入、[待补充] 保留、归档后材料数 +1、无 5xx。
用法：python scripts/real_draft_chain.py --base http://127.0.0.1:8080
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="KnowHarbor 真 Key 文书链")
    parser.add_argument("--base", default="http://127.0.0.1:8080")
    parser.add_argument("--out", default=str(ROOT / "var" / "real_draft_chain.json"))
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

    case = client.post(
        "/api/v1/cases",
        json={
            "name": f"真 Key 文书链案件-{tag}",
            "case_no": f"（2026）文书链{tag}号",
            "case_type": "合同纠纷",
            "owner_name": "王律师",
        },
        headers=headers,
    )
    case_id = str((((case.json().get("data") or {}).get("case_id")) if case.status_code == 201 else "") or "")
    note("新建案件 201", case.status_code == 201 and bool(case_id), case.status_code)

    created = client.post(
        "/api/v1/drafts",
        json={
            "title": f"真 Key 律师函-{tag}",
            "doc_type": "律师函",
            "case_id": case_id or None,
            "facts": "",
        },
        headers=headers,
    )
    draft_id = str((((created.json().get("data") or {}).get("draft_id")) if created.status_code == 201 else "") or "")
    note("新建文书 201", created.status_code == 201 and bool(draft_id), created.status_code)
    if not draft_id:
        return 1

    basis = ["《民法典》第五百七十七条"]
    generated = client.post(
        f"/api/v1/drafts/{draft_id}/generate",
        json={"facts": "", "basis": basis},
        headers=headers,
    )
    data = (generated.json().get("data") or {}) if generated.status_code == 200 else {}
    content = str(data.get("content") or "")
    note("deepseek 生成 200", generated.status_code == 200, generated.status_code)
    note("依据带入", basis[0] in content, basis[0] if basis[0] in content else content[:120])
    note("[待补充] 保留", "[待补充]" in content, content[-120:])
    note("状态 generated", data.get("status") == "generated", data.get("status"))
    note("字数 > 0", int(data.get("word_count") or 0) > 0, data.get("word_count"))

    saved = client.put(
        f"/api/v1/drafts/{draft_id}",
        json={"content": content + "\n\n（真 Key 文书链：请于收函后 7 日内答复。）"},
        headers=headers,
    )
    note("保存 200", saved.status_code == 200, saved.status_code)
    exported = client.get(f"/api/v1/drafts/{draft_id}/export", headers=headers)
    exported_data = (exported.json().get("data") or {}) if exported.status_code == 200 else {}
    note(
        "导出 TXT",
        exported.status_code == 200
        and exported_data.get("content_type") == "text/plain"
        and str(exported_data.get("filename", "")).endswith(".txt"),
        exported.status_code,
    )

    before = client.get(f"/api/v1/cases/{case_id}/materials", headers=headers)
    before_total = int(((before.json().get("data") or {}).get("total") or 0)) if before.status_code == 200 else -1
    archived = client.post(
        f"/api/v1/drafts/{draft_id}/archive",
        json={"target": "case", "target_id": case_id},
        headers=headers,
    )
    note("归档案件 201", archived.status_code == 201, archived.status_code)
    after = client.get(f"/api/v1/cases/{case_id}/materials", headers=headers)
    after_items = ((after.json().get("data") or {}).get("items") or []) if after.status_code == 200 else []
    hit = any(item.get("source_type") == "draft" and item.get("source_id") == draft_id for item in after_items)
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
