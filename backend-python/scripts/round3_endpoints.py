# -*- coding: utf-8 -*-
"""第三轮 · 前后端连通性巡检（全接口打通）。

做法：把前端 `src/api/*.ts` 里出现的所有 URL 模板抽出来，替换掉路径参数后逐个打真实请求，
判定标准：
  - 2xx / 业务合法 4xx（403 无权限、404 资源不存在、422 校验）→ 视为「已打通」
  - 405（方法不允许）、501、502、`{"code":1007}` 之类未处理异常 → 视为「未打通」
另外检查响应信封结构是否与前端约定的 `{success,data}` / `{code,message,data}` 一致。
"""

from __future__ import annotations

import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _local_config import PASSWORD, BASE_A, BASE_B, ROOT  # noqa: E402

A = BASE_A
B = BASE_B
SRC = ROOT / "frontend-vue" / "src" / "api"
OUT = ROOT / "docs" / "parity" / "round3_endpoints.json"

PAT = re.compile(
    r"""(?:url:\s*(?:`|'|"))((?:/v1|/drafts|/cases|/contracts)[^`'"]*)"""
)
METHOD = re.compile(r"method:\s*'(GET|POST|PUT|PATCH|DELETE)'")

# 路径参数 → 合法样例值
SAMPLES = {
    "space_id": "kb_law_demo",
    "spaceId": "kb_law_demo",
    "document_id": "00000000-0000-0000-0000-000000000000",
    "documentId": "00000000-0000-0000-0000-000000000000",
    "knowledge_id": "00000000-0000-0000-0000-000000000000",
    "knowledgeId": "00000000-0000-0000-0000-000000000000",
    "kb_id": "kb_law_demo",
    "kbId": "kb_law_demo",
    "user_id": "00000000-0000-0000-0000-000000000000",
    "userId": "00000000-0000-0000-0000-000000000000",
    "id": "kb_law_demo",
    "draft_id": "dr_not_exist",
    "draftId": "dr_not_exist",
    "case_id": "case_not_exist",
    "caseId": "case_not_exist",
    "contract_id": "ct_not_exist",
    "backend_id": "sb_local_demo",
    "parser_id": "markitdown",
    "model_id": "m_qwen_plus",
    "conversation_id": "conv_not_exist",
    "conversationId": "conv_not_exist",
    "message_id": "msg_not_exist",
}

results: list[dict] = []


def login() -> str:
    req = urllib.request.Request(
        A + "/api/v1/auth/login",
        data=json.dumps({"email": "owner", "password": PASSWORD}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())["token"]


def resolve(path: str) -> str:
    """把 `/v1/spaces/${encodeURIComponent(String(x))}/documents` 之类替换成实参。"""
    p = re.sub(r"\$\{[^}]+\}", lambda m: _guess(m.group(0)), path)
    if "${" in p:
        return ""
    return p


def _guess(expr: str) -> str:
    for key, val in SAMPLES.items():
        if key in expr:
            return val
    return "probe"


# 破坏性动词的探针值：绝不能用真实空间 id —— 本部署删除是「同步兜底真删」，
# 巡检用 kb_law_demo 打 DELETE 会把演示空间删掉（实测踩过）。
DESTRUCTIVE_SAMPLE = "probe-nonexistent-id"


def probe(token: str, base: str, method: str, path: str) -> dict:
    if not path.startswith("/"):
        return {"ok": False, "skip": True, "note": "非绝对路径"}
    # 破坏性动词：把路径里的 fixture id 换成不存在的值（404 即可证明路由已打通）
    if method == "DELETE":
        path = re.sub(
            r"/(kb_law_demo|kb_law_2|kb_law_3|kb_case_\d+|kb_doc_demo|kb_case_demo|sb_local_demo|m_qwen_plus|markitdown)",
            "/" + DESTRUCTIVE_SAMPLE,
            path,
        )

    # httpA.baseURL = '/api'；httpB.baseURL = 'http://127.0.0.1:8001/api/v1'
    if base == A and path.startswith("/v1"):
        path = "/api" + path
    elif base == B and not path.startswith("/api"):
        path = "/api/v1" + path
    url = base + path
    headers = {"Authorization": f"Bearer {token}"}
    data = None
    if method in ("POST", "PUT", "PATCH"):
        headers["Content-Type"] = "application/json"
        data = b"{}"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            body = r.read()
            status = r.status
    except urllib.error.HTTPError as e:
        body = e.read()
        status = e.code
    except Exception as exc:  # noqa: BLE001
        return {"status": 0, "ok": False, "note": f"{type(exc).__name__}: {exc}"}

    try:
        parsed = json.loads(body)
    except ValueError:
        parsed = None

    # 判定
    unhandled = False
    envelope_ok = True
    if isinstance(parsed, dict):
        err = parsed.get("error") if isinstance(parsed.get("error"), dict) else None
        if err and int(err.get("code") or 0) == 1007:
            unhandled = True
        envelope_ok = ("success" in parsed) or ("code" in parsed) or ("data" in parsed)
    ok = status in (200, 201, 202, 204, 400, 401, 403, 404, 409, 422) and not unhandled
    return {
        "status": status,
        "real_path": path,
        "ok": ok,
        "unhandled": unhandled,
        "envelope": envelope_ok,
        "sample": (body[:120].decode("utf-8", "ignore") if body else ""),
    }


def main() -> None:
    token = login()

    # 从源码抽端点
    endpoints: set[tuple[str, str, str]] = set()  # (base, method, path)
    for fp in SRC.glob("*.ts"):
        text = fp.read_text(encoding="utf-8")
        for m in PAT.finditer(text):
            raw = m.group(1)
            # 找该 url 之后最近一次 method
            tail = text[m.end(): m.end() + 260]
            mm = METHOD.search(tail)
            method = mm.group(1) if mm else "GET"
            path = resolve(raw)
            if not path:
                continue
            base = B if ("/drafts" in path or "/cases" in path or "/contracts" in path
                         or "/overview" in path) and not path.startswith("/v1") else A
            endpoints.add((base, method, path))

    print(f"从源码抽出 {len(endpoints)} 个端点，逐个巡检…\n")
    for base, method, path in sorted(endpoints):
        r = probe(token, base, method, path)
        r.update({"method": method, "path": r.get("real_path") or path,
                  "base": "B" if base == B else "A"})
        results.append(r)
        flag = "OK " if r.get("ok") else "BAD"
        print(f"  [{flag}] {method:<6} {('B' if base == B else 'A')} {path[:60]:<62} → {r.get('status')}"
              + ("  UNHANDLED" if r.get("unhandled") else "")
              + (f"  {r.get('note')}" if r.get("note") else ""))

    bad = [r for r in results if not r.get("ok")]
    unhandled = [r for r in results if r.get("unhandled")]
    no_env = [r for r in results if not r.get("envelope") and r.get("status") in (200, 201)]

    print(f"\n合计 {len(results)} 个：打通 {len(results) - len(bad)}，未打通 {len(bad)}；"
          f"未处理异常 {len(unhandled)}；信封不合规 {len(no_env)}")

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps({"total": len(results), "bad": bad, "unhandled": unhandled,
                               "envelope_bad": no_env, "all": results}, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    print(f"报告：{OUT}")
    raise SystemExit(0 if not bad else 1)


if __name__ == "__main__":
    main()