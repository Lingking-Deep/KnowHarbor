#!/usr/bin/env python
"""两条演示链全链自检（默认经隔离 Nginx 18080），全程不得出现 5xx。

链 1：上传合同 -> 详情 -> 风险条款 -> 新建案件 -> 归档到案件 -> 案件材料可见
链 2：新建文书 -> 生成 -> 保存 -> 导出 -> 归档到案件 -> 材料/时间线可见
      旁支：再建一份文书 -> 归档到知识空间 -> 用 document_id 回查 A 文档

产出 `var/self_check_chains.json`（逐步状态码与响应摘要），退出码 0 = 全链通过。
用法：
    python scripts/self_check_chains.py
    python scripts/self_check_chains.py --a http://127.0.0.1:18080 --b http://127.0.0.1:18080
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
CONTRACT_TEXT = (
    "设备采购合同（全链自检）\n\n"
    "甲方：甲方设备有限公司\n乙方：乙方贸易有限公司\n\n"
    "第一条 标的\n乙方向甲方供应电子元件一批。\n\n"
    "第二条 付款\n合同总价款人民币 120 万元，验收后 10 个工作日内支付。\n\n"
    "第三条 违约责任\n逾期履行的，按日万分之五支付违约金。\n\n"
    "第四条 合同解除\n乙方逾期交货超过 30 日，甲方有权单方解除合同。\n"
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="KnowHarbor 两条演示链全链自检")
    parser.add_argument("--a", default="http://127.0.0.1:18080", help="A 入口（可指向 Nginx）")
    parser.add_argument("--b", default="http://127.0.0.1:18080", help="B 入口（可指向 Nginx）")
    parser.add_argument("--out", default=str(ROOT / "var" / "self_check_chains.json"))
    parser.add_argument("--timeout", type=float, default=20.0)
    args = parser.parse_args(argv)

    a = httpx.Client(base_url=args.a.rstrip("/"), timeout=args.timeout, trust_env=False)
    b = httpx.Client(base_url=args.b.rstrip("/"), timeout=args.timeout, trust_env=False)
    steps: list[dict[str, object]] = []

    def hit(
        client: httpx.Client,
        method: str,
        url: str,
        label: str,
        expected: int,
        **kwargs: object,
    ) -> httpx.Response:
        response = client.request(method, url, **kwargs)  # type: ignore[arg-type]
        steps.append(
            {
                "label": label,
                "method": method,
                "url": url,
                "status": response.status_code,
                "expected": expected,
                "ok": response.status_code == expected and response.status_code < 500,
                "body": response.text[:200],
            }
        )
        mark = "PASS" if response.status_code == expected and response.status_code < 500 else "FAIL"
        print(f"[{mark}] {label} -> {response.status_code}（期望 {expected}）")
        return response

    login = hit(
        a,
        "POST",
        "/api/v1/auth/login",
        "A 登录",
        200,
        json={"email": _CFG_EMAIL, "password": _CFG_PWD},
    )
    token = str((((login.json().get("data") or {}).get("access_token")) if login.status_code == 200 else "") or "")
    if not token:
        print("\n结果: FAIL（A 登录未拿到令牌）")
        return 1
    headers = {"Authorization": f"Bearer {token}"}
    tag = uuid.uuid4().hex[:6]

    # ---------------------------------------------------------------- 链 1
    upload = hit(
        b,
        "POST",
        "/api/v1/contracts/upload",
        "链1 上传合同",
        201,
        params={"name": f"全链自检合同-{tag}.txt"},
        content=(CONTRACT_TEXT + tag).encode("utf-8"),
        headers={**headers, "Content-Type": "application/octet-stream"},
    )
    contract_id = str((upload.json().get("data") or {}).get("contract_id") or "") if upload.status_code == 201 else ""
    if contract_id:
        hit(b, "GET", f"/api/v1/contracts/{contract_id}", "链1 合同详情", 200, headers=headers)
        hit(b, "GET", f"/api/v1/contracts/{contract_id}/clauses", "链1 风险条款", 200, headers=headers)
    case = hit(
        b,
        "POST",
        "/api/v1/cases",
        "链1 新建案件",
        201,
        json={
            "name": f"全链自检案件-{tag}",
            "case_no": f"（2026）全链{tag}号",
            "case_type": "合同纠纷",
            "owner_name": "王律师",
        },
        headers=headers,
    )
    case_id = str((case.json().get("data") or {}).get("case_id") or "") if case.status_code == 201 else ""
    if contract_id and case_id:
        hit(
            b,
            "POST",
            f"/api/v1/contracts/{contract_id}/archive",
            "链1 合同归档到案件",
            201,
            json={"case_id": case_id, "note": "全链自检"},
            headers=headers,
        )
        materials = hit(
            b, "GET", f"/api/v1/cases/{case_id}/materials", "链1 案件材料", 200, headers=headers
        )
        if materials.status_code == 200:
            items = (materials.json().get("data") or {}).get("items") or []
            found = any(
                item.get("source_type") == "contract" and item.get("source_id") == contract_id
                for item in items
            )
            if not found:
                print("[FAIL] 链1 案件材料里看不到刚归档的合同")
                steps.append({"label": "链1 材料断言", "ok": False})
    # 链 1 结束

    # ---------------------------------------------------------------- 链 2
    draft = hit(
        b,
        "POST",
        "/api/v1/drafts",
        "链2 新建文书",
        201,
        json={
            "title": f"全链自检律师函-{tag}",
            "doc_type": "律师函",
            "case_id": case_id or None,
            "facts": "买方交付的电子元件三成存在引脚氧化，经催告仍拒绝换货。",
        },
        headers=headers,
    )
    draft_id = str((draft.json().get("data") or {}).get("draft_id") or "") if draft.status_code == 201 else ""
    if draft_id:
        generated = hit(
            b,
            "POST",
            f"/api/v1/drafts/{draft_id}/generate",
            "链2 生成框架",
            200,
            json={
                "facts": "买方交付的电子元件三成存在引脚氧化，经催告仍拒绝换货。",
                "basis": ["《民法典》第五百七十七条"],
            },
            headers=headers,
        )
        content = str((((generated.json().get("data") or {}).get("content")) if generated.status_code == 200 else "") or "")
        hit(
            b,
            "PUT",
            f"/api/v1/drafts/{draft_id}",
            "链2 保存草稿",
            200,
            json={"content": (content or "律师函正文") + "\n\n（全链自检补充：请于收函后 7 日内答复。）"},
            headers=headers,
        )
        hit(b, "GET", f"/api/v1/drafts/{draft_id}/export", "链2 导出 TXT", 200, headers=headers)
        if case_id:
            hit(
                b,
                "POST",
                f"/api/v1/drafts/{draft_id}/archive",
                "链2 文书归档到案件",
                201,
                json={"target": "case", "target_id": case_id},
                headers=headers,
            )
            materials = hit(
                b,
                "GET",
                f"/api/v1/cases/{case_id}/materials",
                "链2 案件材料",
                200,
                headers=headers,
            )
            if materials.status_code == 200:
                items = (materials.json().get("data") or {}).get("items") or []
                found = any(
                    item.get("source_type") == "draft" and item.get("source_id") == draft_id
                    for item in items
                )
                if not found:
                    print("[FAIL] 链2 案件材料里看不到刚归档的文书")
                    steps.append({"label": "链2 材料断言", "ok": False})
            timeline = hit(
                b,
                "GET",
                f"/api/v1/cases/{case_id}/timeline",
                "链2 案件时间线",
                200,
                headers=headers,
            )
            if timeline.status_code == 200:
                nodes = (timeline.json().get("data") or {}).get("items") or []
                if len(nodes) < 2:
                    print(f"[FAIL] 链2 时间线节点不足：{len(nodes)}")
                    steps.append({"label": "链2 时间线断言", "ok": False})

    # 链 2 旁支：归档到知识空间（A 侧真实落文档）
    spaces = hit(a, "GET", "/api/v1/spaces", "旁支 A 空间列表", 200, headers=headers)
    items = (((spaces.json().get("data") or {}).get("items")) if spaces.status_code == 200 else None) or []
    target = next((item for item in items if item.get("name") == "合同与文书库"), items[0] if items else None)
    if target:
        draft2 = hit(
            b,
            "POST",
            "/api/v1/drafts",
            "旁支 新建空间归档文书",
            201,
            json={"title": f"全链空间归档-{tag}", "doc_type": "律师函"},
            headers=headers,
        )
        draft2_id = str((draft2.json().get("data") or {}).get("draft_id") or "") if draft2.status_code == 201 else ""
        if draft2_id:
            hit(
                b,
                "POST",
                f"/api/v1/drafts/{draft2_id}/generate",
                "旁支 生成框架",
                200,
                json={"facts": "货物质量不符约定，经催告仍拒绝换货。"},
                headers=headers,
            )
            archive = hit(
                b,
                "POST",
                f"/api/v1/drafts/{draft2_id}/archive",
                "旁支 归档到知识空间",
                201,
                json={"target": "space", "target_id": str(target["space_id"])},
                headers=headers,
            )
            document_id = str((((archive.json().get("data") or {}).get("archived_id")) if archive.status_code == 201 else "") or "")
            if document_id:
                document = hit(
                    a,
                    "GET",
                    f"/api/v1/documents/{document_id}",
                    "旁支 A 文档回查",
                    200,
                    headers=headers,
                )
                if document.status_code == 200:
                    doc = (document.json().get("data") or {}).get("document") or {}
                    if doc.get("doc_type") != "文书":
                        print(f"[FAIL] A 文档 doc_type={doc.get('doc_type')!r}，期望 文书")
                        steps.append({"label": "旁支 doc_type 断言", "ok": False})
    else:
        print("[FAIL] A 没有可用知识空间")
        steps.append({"label": "旁支 空间断言", "ok": False})

    # ---------------------------------------------------------------- 汇总
    no_5xx = all(int(step.get("status", 0)) < 500 for step in steps if "status" in step)
    failed = [step for step in steps if not step.get("ok", False)]
    passed = len(steps) - len(failed)
    evidence = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "a_base": args.a,
        "b_base": args.b,
        "no_5xx": no_5xx,
        "passed": not failed and no_5xx,
        "steps": steps,
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n结果: {'PASS' if evidence['passed'] else 'FAIL'}（{passed}/{len(steps)} 步通过，no_5xx={no_5xx}）")
    print(f"证据: {out}")
    return 0 if evidence["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
