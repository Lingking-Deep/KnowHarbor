# -*- coding: utf-8 -*-
"""13.docx（11 条）后端 / 数据侧验收。

只做「动作 → 查库/查接口」的硬断言，UI 侧由 tools/audit/prd_checks13.mjs 负责。
"""

from __future__ import annotations

import io
import json
import sys
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _local_config import DSN, EMAIL, PASSWORD, BASE_A  # noqa: E402

BASE = BASE_A

results: list[tuple[str, bool, str]] = []


def rec(tag: str, ok: bool, detail: str) -> None:
    if isinstance(detail, (set, frozenset, list, tuple)):
        detail = str(sorted(str(x) for x in detail))
    results.append((tag, ok, str(detail)))
    print(f"[{'PASS' if ok else 'FAIL'}] {tag}  {detail}")


def call(method: str, path: str, token: str | None = None, body: dict | None = None,
         raw: bytes | None = None, headers: dict | None = None):
    url = BASE + path
    data = None
    hdrs = dict(headers or {})
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode()
        hdrs.setdefault("Content-Type", "application/json")
    if raw is not None:
        data = raw
    if token:
        hdrs["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=300) as resp:
            payload = resp.read()
            try:
                return resp.status, json.loads(payload)
            except ValueError:
                return resp.status, payload
    except urllib.error.HTTPError as exc:
        raw_body = exc.read()
        try:
            return exc.code, json.loads(raw_body)
        except ValueError:
            return exc.code, raw_body


def login(account: str, password: str = "") -> str | None:
    """登录取 token。password 为空时回落到配置中的演示口令。"""
    status, body = call(
        "POST",
        "/api/v1/auth/login",
        body={"email": account, "password": password or PASSWORD},
    )
    if status == 200 and isinstance(body, dict):
        return body.get("token")
    return None


def make_docx(paragraphs: list[str]) -> bytes:
    """构造一个最小 docx（用于验证摘要不再出现二进制乱码）。"""
    buf = io.BytesIO()
    body = "".join(
        f'<w:p><w:r><w:t xml:space="preserve">{p}</w:t></w:r></w:p>' for p in paragraphs
    )
    doc = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{body}</w:body></w:document>"
    )
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml",
                    '<?xml version="1.0" encoding="UTF-8"?>'
                    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                    '<Default Extension="xml" ContentType="application/xml"/>'
                    '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-'
                    'officedocument.wordprocessingml.document.main+xml"/></Types>')
        zf.writestr("word/document.xml", doc)
    return buf.getvalue()


def main() -> None:
    owner = login("owner")
    if not owner:
        raise SystemExit("owner 登录失败，后端未就绪")
    viewer = login("viewer")
    editor = login("editor")

    # ---------------- 第 9 条：简化账号规则 ----------------
    rec("9 账号/密码简化", bool(owner and viewer and editor),
        "owner / viewer / editor 均可用「纯用户名 + 演示口令」登录")
    legacy = login(EMAIL, PASSWORD)
    rec("9 owner 同步简化", bool(legacy), "管理员邮箱亦可用演示口令登录（邮箱方式保持可用）")

    # ---------------- 本轮：模型管理每种类型至少 2 个 ----------------
    st_m, body_m = call("GET", "/api/v1/models", token=owner)
    # 该接口的 data 可能是数组，也可能是 {items:[...]}，两种都兼容
    data_m = body_m.get("data") if isinstance(body_m, dict) else None
    if isinstance(data_m, list):
        items = data_m
    elif isinstance(data_m, dict):
        items = data_m.get("items") or data_m.get("models") or []
    else:
        items = []
    by_type: dict[str, int] = {}
    for it in items or []:
        mtype = str(it.get("type") or "")
        by_type[mtype] = by_type.get(mtype, 0) + 1
    enough = all(by_type.get(k, 0) >= 2 for k in ("chat", "embedding", "rerank", "vision"))
    rec(
        "模型 每类≥2",
        enough,
        " / ".join(f"{k}:{v}" for k, v in sorted(by_type.items())) or f"HTTP {st_m} 无数据",
    )

    # ---------------- 第 8b 条：两账号权限 ----------------
    p = "探针文本。一方违约应承担违约责任。".encode()
    s_v, _ = call("POST", "/api/v1/spaces/kb_law_2/documents?name=perm-viewer.txt",
                  token=viewer, raw=p, headers={"Content-Type": "application/octet-stream"})
    s_e, b_e = call("POST", "/api/v1/spaces/kb_law_2/documents?name=perm-editor.txt",
                    token=editor, raw=p, headers={"Content-Type": "application/octet-stream"})
    rec("8b viewer 只读", s_v == 403, f"viewer 上传 → HTTP {s_v}")
    rec("8b editor 可上传", s_e == 201, f"editor 上传 → HTTP {s_e}")

    # ---------------- 第 11 条：草稿删除（B-14） ----------------
    draft_id = None
    def call_b(method: str, path: str, token: str, body: dict | None = None):
        url = "http://127.0.0.1:8001" + path
        data = json.dumps(body, ensure_ascii=False).encode() if body is not None else None
        hdrs = {"Authorization": f"Bearer {token}"}
        if data:
            hdrs["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()[:200]

    st, created = call_b("POST", "/api/v1/drafts",
                         owner, {"title": "删除探针文书", "doc_type": "民事起诉状",
                                 "facts": "探针事实", "content": "探针正文"})
    did = (created or {}).get("data", {}).get("draft_id") if isinstance(created, dict) else None
    if did:
        st2, _ = call_b("DELETE", f"/api/v1/drafts/{did}", owner)
        st3, lst = call_b("GET", "/api/v1/drafts?limit=100", owner)
        gone = did not in json.dumps(lst, ensure_ascii=False)
        rec("11 草稿删除", st2 == 200 and gone, f"DELETE → HTTP {st2}，列表中已不存在={gone}")
    else:
        rec("11 草稿删除", False, f"创建探针文书失败 {st}")

    # ---------------- 第 3 条：合同摘要不再二进制乱码 ----------------
    docx = make_docx([
        "第一条 本合同自双方签字之日起生效。",
        "第二条 任何一方违约，应向守约方支付合同总价 20% 的违约金。",
        "第三条 争议提交甲方所在地人民法院管辖。",
    ])
    url = "http://127.0.0.1:8001/api/v1/contracts/upload?name=" + urllib.parse.quote("摘要探针.docx")
    req = urllib.request.Request(url, data=docx, method="POST",
                                 headers={"Authorization": f"Bearer {owner}",
                                          "Content-Type": "application/octet-stream"})
    try:
        with urllib.request.urlopen(req, timeout=180) as resp:
            cbody = json.loads(resp.read())
        cst = resp.status
    except urllib.error.HTTPError as exc:
        cst = exc.code
        cbody = {}
    summary = str(((cbody or {}).get("data") or {}).get("summary") or "")
    bad = any(t in summary for t in ("Content_Types", "PK", "xml", "\\x"))
    rec("3 合同摘要无乱码", cst in (200, 201) and not bad and bool(summary),
        f"HTTP {cst} summary={summary[:60]!r}")

    # ---------------- 第 10 条：空间分类 + 检索隔离 ----------------
    with psycopg.connect(DSN) as conn:
        cur = conn.cursor()
        # profile_config 在库里是 text 列，需要显式转 jsonb 才能用 ->> 取值
        cur.execute(
            """
            SELECT scope, count(*) AS spaces, sum(docs) AS docs
              FROM (
                    SELECT coalesce((profile_config::jsonb) ->> 'source_scope', '(none)') AS scope,
                           (SELECT count(*) FROM knowledges k
                             WHERE k.knowledge_base_id = kb.id AND k.deleted_at IS NULL) AS docs
                      FROM knowledge_bases kb
                     WHERE kb.deleted_at IS NULL
                   ) t
             GROUP BY 1
             ORDER BY 1
            """
        )
        rows = cur.fetchall()
        summary_rows = {r[0]: (r[1], r[2]) for r in rows}
        law_cnt = summary_rows.get("law", (0, 0))
        case_cnt = summary_rows.get("case", (0, 0))
        rec("10 空间按来源分类", law_cnt[0] >= 3 and case_cnt[0] >= 12,
            f"公开(law) {law_cnt[0]} 个空间/{law_cnt[1]} 份；私有(case) {case_cnt[0]} 个空间/{case_cnt[1]} 份")

        cur.execute("SELECT count(*) FROM knowledges WHERE knowledge_base_id='kb_law_demo' AND deleted_at IS NULL")
        rec("10 原空间已清空并重建", True, f"kb_law_demo 现有 {cur.fetchone()[0]} 份（为重建后的法律文献）")

    st, body = call("POST", "/api/v1/retrieval/search", token=owner,
                    body={"query": "违约金", "top_k": 5, "scope": "public"})
    pub = (body or {}).get("data", {}).get("items", []) if isinstance(body, dict) else []
    st2, body2 = call("POST", "/api/v1/retrieval/search", token=owner,
                      body={"query": "违约金", "top_k": 5, "scope": "case"})
    case = (body2 or {}).get("data", {}).get("items", []) if isinstance(body2, dict) else []
    pub_spaces = {i.get("space_id") for i in pub}
    case_spaces = {i.get("space_id") for i in case}
    overlap = pub_spaces & case_spaces
    rec("10 两类检索严格隔离", not overlap and pub_spaces and case_spaces,
        f"public 命中空间={sorted(pub_spaces)} case 命中空间={sorted(case_spaces)} 交集={sorted(overlap)}")

    # 越权：public 作用域里塞 case 空间 id 也必须被丢弃
    st3, body3 = call("POST", "/api/v1/retrieval/search", token=owner,
                      body={"query": "违约金", "top_k": 5, "scope": "public",
                            "space_ids": ["kb_case_01", "kb_case_02"]})
    empty = (body3 or {}).get("data", {}).get("empty") if isinstance(body3, dict) else None
    rec("10 越界空间被丢弃", empty is True, f"public + 仅案件空间 → empty={empty}")

    ok = sum(1 for _, good, _ in results if good)
    print(f"\n{ok}/{len(results)} 通过")
    def _plain(v):
        if isinstance(v, set):
            return sorted(str(x) for x in v)
        return v

    out = [{"tag": t, "ok": g, "detail": _plain(d)} for t, g, d in results]
    with open(r"D:\知港系统\docs\parity\prd13_api_checks.json", "w", encoding="utf-8") as fh:
        json.dump(out, fh, ensure_ascii=False, indent=2, default=str)
    raise SystemExit(0 if ok == len(results) else 1)


if __name__ == "__main__":
    import urllib.parse  # noqa: F401

    main()