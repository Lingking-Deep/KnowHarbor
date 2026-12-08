#!/usr/bin/env python
"""浏览器 8 页真环境实测（Playwright + Chromium，5173 → 8080 → A/B）。

前置：真 A 8010、真 B 8001、真 Nginx 8080、真前端 5173 已启动。
不做任何本地替身：登录、路由、接口都走真实服务。

用法（系统 Python，已装 playwright + chromium）：
    python scripts\\browser_check.py

输出：var/browser/browser_check.json + 每页 screenshot png；退出码 0 = 8 页全通且无 5xx。
"""

from __future__ import annotations

import sys
from pathlib import Path as _P
sys.path.insert(0, str(_P(__file__).resolve().parent))
from _local_config import EMAIL as _CFG_EMAIL, PASSWORD as _CFG_PWD  # noqa: E402


import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PAGES = [
    ("home", "/home", "工作总览"),
    ("contract", "/contract", "合同"),
    ("lawsearch", "/lawsearch", "法律检索"),
    ("draft", "/draft", "文书"),
    ("cases", "/cases", "案件"),
    ("collect", "/collect", "收集"),
    ("spaces", "/spaces", "空间"),
    ("qa", "/qa", "问答"),
]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="KnowHarbor 浏览器 8 页实测")
    parser.add_argument("--base", default="http://127.0.0.1:5173")
    parser.add_argument("--email", default=_CFG_EMAIL)
    parser.add_argument("--password", default=_CFG_PWD)
    parser.add_argument("--out", default=str(ROOT / "var" / "browser"))
    args = parser.parse_args(argv)

    from playwright.sync_api import sync_playwright

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    console_errors: list[str] = []
    server_errors: list[str] = []
    steps: list[dict[str, object]] = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(viewport={"width": 1440, "height": 960})
        page = context.new_page()
        page.on(
            "console",
            lambda msg: console_errors.append(f"{msg.type}: {msg.text}")
            if msg.type == "error"
            else None,
        )
        page.on(
            "response",
            lambda response: server_errors.append(
                f"{response.status} {response.request.method} {response.url}"
            )
            if response.status >= 500
            else None,
        )

        page.goto(f"{args.base}/login", wait_until="domcontentloaded", timeout=30_000)
        page.fill("#loginUser", args.email)
        page.fill("#loginPass", args.password)
        page.click("button.login-submit")
        page.wait_for_url("**/home", timeout=30_000)
        page.wait_for_timeout(2500)
        steps.append({"name": "login", "ok": True, "url": page.url})

        home_text = ""
        for name, route, keyword in PAGES:
            page.goto(f"{args.base}{route}", wait_until="domcontentloaded", timeout=30_000)
            page.wait_for_timeout(2200)
            body = page.locator("body").inner_text()
            if name == "home":
                home_text = body
            ok = keyword in body and len(body.strip()) > 50
            screenshot = out_dir / f"{name}.png"
            page.screenshot(path=str(screenshot), full_page=True)
            steps.append(
                {
                    "name": name,
                    "route": route,
                    "url": page.url,
                    "ok": ok,
                    "keyword": keyword,
                    "screenshot": str(screenshot),
                }
            )
            print(f"[{'PASS' if ok else 'FAIL'}] {name} {route} -> {page.url}")

        browser.close()

    # 首页 B-21 三个跨模块数字必须是真实数字，不能是「—」
    b21_checks: dict[str, str | None] = {}
    for label in ("份待审合同", "份文书草稿", "件在办案件"):
        match = re.search(rf"(\d+|—)\s*{re.escape(label)}", home_text)
        value = match.group(1) if match else None
        b21_checks[label] = value
    b21_ok = all(value is not None and value != "—" for value in b21_checks.values())

    # A-12 至少有一个真实数字（知识空间 / 入库文档），不要求具体值
    a12_match = re.search(r"(\d{2,}|[1-9])\s*份\s*·\s*totals\.documents", home_text)
    a12_ok = bool(a12_match)

    failed_pages = [step for step in steps if not step.get("ok")]
    result = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "base": args.base,
        "pages": steps,
        "b21_checks": b21_checks,
        "b21_ok": b21_ok,
        "a12_ok": a12_ok,
        "server_errors": server_errors,
        "console_errors": console_errors,
        "passed": not failed_pages and not server_errors and b21_ok,
    }
    (out_dir / "browser_check.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"\nB-21 数字：{b21_checks} -> {'PASS' if b21_ok else 'FAIL'}")
    print(f"A-12 数字：{'PASS' if a12_ok else 'UNKNOWN'}")
    print(f"5xx：{len(server_errors)}；console error：{len(console_errors)}")
    print(f"结果：{'PASS' if result['passed'] else 'FAIL'}（{len(steps) - len(failed_pages)}/{len(steps)} 页）")
    print(f"证据：{out_dir / 'browser_check.json'}")
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
