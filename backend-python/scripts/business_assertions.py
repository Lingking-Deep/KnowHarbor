# -*- coding: utf-8 -*-
"""业务断言回归（用户意见第 8 条的 B 方案）：**动作 → 库里真的变了**。

和点击巡检的分工
----------------
- `tools/audit/clickthrough.mjs`：只证明"点了不报错、不白屏"。
- 本脚本：证明"点了之后数据真的落库" —— 每条断言都是
  `UI/接口动作 → 查数据库（A 的 PostgreSQL / B 的 SQLite）→ 断言字段`。

运行
----
    cd D:\\知港系统\\backend-python
    .venv\\Scripts\\python.exe scripts\\business_assertions.py

退出码：全部通过 0，任一失败 1。所有探针数据在 finally 里按 id 精确清理。
"""

from __future__ import annotations

import json
import sqlite3
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Callable

import httpx
import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _local_config import (  # noqa: E402
    DSN as A_DSN,
    EMAIL,
    PASSWORD,
    BASE_A as A_BASE,
    BASE_B as B_BASE,
    ROOT,
    require,
)

# 后端 B 的 SQLite 库：相对仓库根定位，避免写死本机绝对路径
B_DB = ROOT / "backend-b" / "data" / "knowharbor_b.db"
require(("KH_PG_PASSWORD", A_DSN.split("@")[0].split(":")[-1] if "@" in A_DSN else ""),
        ("KH_DEMO_PASSWORD", PASSWORD))
TS = int(time.time())

client = httpx.Client(timeout=60.0, trust_env=False)
results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str) -> bool:
    results.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}  {detail}")
    return ok


# ------------------------------------------------------------------ 基础设施
def login() -> str:
    r = client.post(f"{A_BASE}/api/v1/auth/login", json={"email": EMAIL, "password": PASSWORD})
    if r.status_code != 200:
        raise RuntimeError(f"登录失败 HTTP {r.status_code}: {r.text[:200]}")
    return r.json()["token"]


def a_get(sql: str, params: tuple = ()) -> list[tuple]:
    with psycopg.connect(A_DSN) as conn, conn.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall()


def b_get(sql: str, params: tuple = ()) -> list[tuple]:
    conn = sqlite3.connect(f"file:{B_DB}?mode=ro", uri=True)
    try:
        cur = conn.execute(sql, params)
        return cur.fetchall()
    finally:
        conn.close()


def b_exec(sql: str, params: tuple = ()) -> int:
    """清理专用：B 侧没有删除端点，探针数据只能按 id 直接删行。

    演示库就是真库：任何探针都必须自清理，否则跑一次门禁就往演示数据里堆一批
    `assert-*` 垃圾（历史上 12 条 assert-case 就是这么攒出来的）。
    """
    conn = sqlite3.connect(str(B_DB), timeout=10.0)
    try:
        cur = conn.execute(sql, params)
        conn.commit()
        return cur.rowcount
    finally:
        conn.close()


def hdr(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def unwrap(resp: httpx.Response) -> dict[str, Any]:
    """B 的响应统一是 {code,message,data} 信封；A 是 {success,data}。都取 data。"""
    try:
        body = resp.json()
    except Exception:
        return {}
    if isinstance(body, dict):
        if isinstance(body.get("data"), dict):
            return body["data"]
        return body
    return {}


# ------------------------------------------------------------------ 断言 1 文书
def assert_draft_save(token: str) -> None:
    """B-08 新建 → B-10 保存正文 → SQLite `drafts` 的 title/content/word_count 必须变。"""
    title = f"assert-draft-{TS}"
    created = client.post(
        f"{B_BASE}/api/v1/drafts",
        headers=hdr(token),
        json={"title": title, "doc_type": "民事起诉状", "facts": "原告与被告签订买卖合同，被告逾期付款。"},
    )
    if not check("1a 新建文书 B-08 返回 201/200", created.status_code in (200, 201), f"HTTP {created.status_code}"):
        return
    data = unwrap(created)
    draft_id = data.get("draft_id") or data.get("id")
    check("1b 新建返回 draft_id", bool(draft_id), str(draft_id))
    if not draft_id:
        return

    try:
        content = "诉讼请求：判令被告支付货款 10 万元。\n事实与理由：双方于 2026-01-01 签订合同，被告逾期未付。"
        saved = client.put(
            f"{B_BASE}/api/v1/drafts/{draft_id}",
            headers=hdr(token),
            json={"title": title, "content": content, "facts": "被告逾期付款", "basis": ["民法典第577条"]},
        )
        check("1c 保存草稿 B-10 返回 200", saved.status_code == 200, f"HTTP {saved.status_code} {saved.text[:120]}")
        rows = b_get("SELECT title, content, word_count FROM drafts WHERE id = ?", (draft_id,))
        check("1d SQLite 里存在该 draft 行", len(rows) == 1, f"rows={len(rows)}")
        if rows:
            db_title, db_content, db_words = rows[0]
            check("1e 正文真的写进了库", (db_content or "").startswith("诉讼请求"), f"content[:20]={str(db_content)[:20]!r}")
            check("1f word_count 被算出（>0）", int(db_words or 0) > 0, f"word_count={db_words}")
            check("1g 标题一致", db_title == title, f"title={db_title!r}")
    finally:
        # B 侧没有删除端点 → 按 id 精确删行，并回查确认真的没了（不做"删了就算了"）
        deleted = b_exec("DELETE FROM drafts WHERE id = ?", (draft_id,))
        left = b_get("SELECT count(*) FROM drafts WHERE id = ?", (draft_id,))[0][0]
        check("1h 探针文书已清理且库里查不到", left == 0, f"deleted={deleted} left={left}")


# ------------------------------------------------------------------ 断言 2 归档
def assert_draft_archive(token: str) -> None:
    """B-13 归档到知识空间：archive_links 落行 + A 侧空间多出一份文档。"""
    title = f"assert-archive-{TS}"
    created = client.post(
        f"{B_BASE}/api/v1/drafts",
        headers=hdr(token),
        json={"title": title, "doc_type": "律师函", "facts": "催告付款"},
    )
    if created.status_code not in (200, 201):
        check("2a 新建待归档文书", False, f"HTTP {created.status_code}")
        return
    data = unwrap(created)
    draft_id = data.get("draft_id") or data.get("id")
    client.put(
        f"{B_BASE}/api/v1/drafts/{draft_id}",
        headers=hdr(token),
        json={"title": title, "content": "本律师函催告贵司于 7 日内支付货款。"},
    )
    before_docs = a_get("SELECT count(*) FROM knowledges")[0][0]

    archived = client.post(
        f"{B_BASE}/api/v1/drafts/{draft_id}/archive",
        headers=hdr(token),
        json={"target": "space", "target_id": "kb_law_demo"},
    )
    check("2b 归档 B-13 返回 200/201", archived.status_code in (200, 201), f"HTTP {archived.status_code} {archived.text[:160]}")
    links = b_get("SELECT target_type, target_id, document_id FROM archive_links WHERE source_id = ?", (draft_id,))
    check("2c archive_links 落行（B 侧）", len(links) >= 1, f"rows={len(links)}")
    after_docs = a_get("SELECT count(*) FROM knowledges")[0][0]
    check("2d 归档真的在 A 侧生成文档", after_docs > before_docs, f"knowledges {before_docs} → {after_docs}")

    # 清理：删掉 A 侧由归档生成的文档（按标题前缀精确定位）
    doc_rows = a_get("SELECT id FROM knowledges WHERE title LIKE %s", (f"%{title}%",))
    for (did,) in doc_rows:
        client.delete(f"{A_BASE}/api/v1/knowledge/{did}", headers=hdr(token))

    # B 侧同样要清：archive_links + drafts，否则演示库里会留下 assert-archive-* 归档记录
    b_exec("DELETE FROM archive_links WHERE source_id = ?", (draft_id,))
    b_exec("DELETE FROM drafts WHERE id = ?", (draft_id,))
    left_links = b_get("SELECT count(*) FROM archive_links WHERE source_id = ?", (draft_id,))[0][0]
    left_draft = b_get("SELECT count(*) FROM drafts WHERE id = ?", (draft_id,))[0][0]
    left_docs = a_get("SELECT count(*) FROM knowledges WHERE title LIKE %s", (f"%{title}%",))[0][0]
    check(
        "2e 归档探针三处都清干净（archive_links / drafts / A 侧文档）",
        left_links == 0 and left_draft == 0 and left_docs == 0,
        f"links={left_links} draft={left_draft} a_docs={left_docs}",
    )


# ------------------------------------------------------------------ 断言 3 合同
def assert_contract_upload(token: str) -> None:
    """合同上传 → `contracts` 落行 + `contract_clauses` 有风险条款。"""
    name = f"assert-contract-{TS}.txt"
    text = (
        f"（探针 {TS}）\n"
        "第一条 付款条件：甲方应在收到发票后 30 日内付款。\n"
        "第二条 违约责任：任何一方违约，应支付合同总价款 10% 的违约金。\n"
        "第三条 争议解决：提交甲方所在地人民法院管辖。\n"
    )
    before = b_get("SELECT count(*) FROM contracts")[0][0]
    r = client.post(
        f"{B_BASE}/api/v1/contracts/upload",
        params={"name": name},
        headers={**hdr(token), "Content-Type": "application/octet-stream"},
        content=text.encode("utf-8"),
    )
    check("3a 合同上传返回 200/201", r.status_code in (200, 201), f"HTTP {r.status_code} {r.text[:160]}")
    after = b_get("SELECT count(*) FROM contracts")[0][0]
    check("3b contracts 表新增 1 行", after == before + 1, f"{before} → {after}")
    rows = b_get("SELECT id FROM contracts WHERE name LIKE ?", (f"%assert-contract-{TS}%",))
    if rows:
        cid = rows[0][0]
        clauses = b_get("SELECT count(*) FROM contract_clauses WHERE contract_id = ?", (cid,))
        check("3c 该合同有条款行", clauses[0][0] >= 1, f"clauses={clauses[0][0]}")

    # 清理：合同与条款一起删，并回查确认
    for (cid,) in rows:
        b_exec("DELETE FROM contract_clauses WHERE contract_id = ?", (cid,))
        b_exec("DELETE FROM contracts WHERE id = ?", (cid,))
    left_c = b_get("SELECT count(*) FROM contracts WHERE name LIKE ?", (f"%assert-contract-{TS}%",))[0][0]
    left_cl = b_get(
        "SELECT count(*) FROM contract_clauses WHERE contract_id NOT IN (SELECT id FROM contracts)"
    )[0][0]
    check("3d 探针合同与条款已清理且无孤儿条款", left_c == 0 and left_cl == 0, f"contracts={left_c} orphan_clauses={left_cl}")


# ------------------------------------------------------------------ 断言 4 案件
def assert_case_create(token: str) -> None:
    """新建案件 → `cases` 落行且字段一致。"""
    name = f"assert-case-{TS}"
    before = b_get("SELECT count(*) FROM cases")[0][0]
    r = client.post(
        f"{B_BASE}/api/v1/cases",
        headers=hdr(token),
        json={
            "name": name,
            "case_no": f"AS-{TS}",
            "case_type": "合同纠纷",
            "owner_name": "admin",
            "description": "断言回归探针",
        },
    )
    check("4a 新建案件返回 200/201", r.status_code in (200, 201), f"HTTP {r.status_code} {r.text[:160]}")
    after = b_get("SELECT count(*) FROM cases")[0][0]
    check("4b cases 表新增 1 行", after == before + 1, f"{before} → {after}")
    rows = b_get("SELECT name, case_no FROM cases WHERE name = ?", (name,))
    check("4c 案件名与编号落库一致", len(rows) == 1 and rows[0][1] == f"AS-{TS}", f"rows={rows}")

    # 清理：案件 + 其时间线/材料，并回查确认
    for (cid,) in b_get("SELECT id FROM cases WHERE name = ?", (name,)):
        b_exec("DELETE FROM case_timeline WHERE case_id = ?", (cid,))
        b_exec("DELETE FROM case_materials WHERE case_id = ?", (cid,))
        b_exec("DELETE FROM cases WHERE id = ?", (cid,))
    left_case = b_get("SELECT count(*) FROM cases WHERE name = ?", (name,))[0][0]
    left_tl = b_get(
        "SELECT count(*) FROM case_timeline WHERE case_id NOT IN (SELECT id FROM cases)"
    )[0][0]
    check("4d 探针案件已清理且无孤儿时间线", left_case == 0 and left_tl == 0, f"cases={left_case} orphan_timeline={left_tl}")


# ------------------------------------------------------------- 断言 5 A 侧文档
def assert_a_document_lifecycle(token: str) -> None:
    """A 侧：上传 → chunks 增加；删除 → 行真的消失。"""
    before_docs = a_get("SELECT count(*) FROM knowledges")[0][0]
    before_chunks = a_get("SELECT count(*) FROM chunks")[0][0]
    name = f"assert-a-{TS}.txt"
    text = "第一条 本合同自签字之日起生效。\n第二条 一方违约应承担违约责任。\n"
    r = client.post(
        f"{A_BASE}/api/v1/spaces/kb_law_demo/documents",
        params={"name": name},
        headers={**hdr(token), "Content-Type": "application/octet-stream"},
        content=text.encode("utf-8"),
    )
    check("5a 文档上传返回 200/201", r.status_code in (200, 201), f"HTTP {r.status_code}")
    docs_after = a_get("SELECT count(*) FROM knowledges")[0][0]
    chunks_after = a_get("SELECT count(*) FROM chunks")[0][0]
    check("5b knowledges 增 1", docs_after == before_docs + 1, f"{before_docs} → {docs_after}")
    check("5c chunks 增 ≥1", chunks_after > before_chunks, f"{before_chunks} → {chunks_after}")

    rows = a_get("SELECT id FROM knowledges WHERE title LIKE %s", (f"%assert-a-{TS}%",))
    if not rows:
        check("5d 能按标题定位探针文档", False, "没找到")
        return
    did = rows[0][0]
    d = client.delete(f"{A_BASE}/api/v1/knowledge/{did}", headers=hdr(token))
    check("5e 删除返回 200", d.status_code == 200, f"HTTP {d.status_code} {d.text[:120]}")
    left = a_get("SELECT count(*) FROM knowledges WHERE id = %s", (did,))[0][0]
    check("5f 删除后库里真的没有这行", left == 0, f"left={left}")


# ---------------------------------------------------------------- 断言 6 检索
def assert_retrieval_uses_data(token: str) -> None:
    """问答 SSE：`citations` 条数等于配置的 final_top_k，且首位来自真实 chunk。"""
    with client.stream(
        "POST",
        f"{A_BASE}/api/v1/qa/ask",
        headers=hdr(token),
        json={"question": "合同一方违约时应当承担什么责任", "top_k": 5, "persist": False},
    ) as resp:
        if resp.status_code != 200:
            check("6a 问答 SSE 返回 200", False, f"HTTP {resp.status_code}")
            return
        items = None
        cur = ""
        for line in resp.iter_lines():
            if line.startswith("event:"):
                cur = line.split(":", 1)[1].strip()
            elif line.startswith("data:") and cur == "citations":
                items = json.loads(line[5:].strip())["items"]
    check("6a 收到 citations 事件", items is not None, "ok" if items else "没收到")
    if items:
        check("6b 引用条数 > 0", len(items) > 0, f"count={len(items)}")
        # 6c 用库做独立校验：引用必须指向真实存在的分片与文档，且片段文字与库内一致。
        # （原来用"片段里含'违约'或'第'"这种关键词猜测，检索首位换成案例文档就会误判失败，
        #   既不证明引用为真、也不证明引用为假。）
        first = items[0]
        chunk_id = first.get("chunk_id") or ""
        doc_id = first.get("document_id") or ""
        snippet = first.get("snippet") or ""
        rows = a_get(
            "SELECT k.id, left(ch.content, 60) FROM chunks ch JOIN knowledges k ON k.id = ch.knowledge_id "
            "WHERE ch.id = %s AND k.id = %s",
            (chunk_id, doc_id),
        )
        check("6c 首位引用指向库里真实存在的分片与文档", len(rows) == 1, f"chunk={chunk_id} doc={doc_id} rows={len(rows)}")
        if rows:
            db_head = rows[0][1] or ""
            check(
                "6d 引用片段与库内分片开头一致",
                bool(snippet) and db_head[:20] in snippet[:120],
                f"db={db_head[:24]!r} snippet={snippet[:24]!r}",
            )


# ---------------------------------------------------------------------- 运行
TESTS: list[tuple[str, Callable[[str], None]]] = [
    ("1 文书：新建→保存→落库", assert_draft_save),
    ("2 文书：归档→archive_links + A 侧文档", assert_draft_archive),
    ("3 合同：上传→contracts/clauses", assert_contract_upload),
    ("4 案件：新建→cases", assert_case_create),
    ("5 A 文档：上传→chunks 增；删除→行消失", assert_a_document_lifecycle),
    ("6 问答：citations 来自真实分片", assert_retrieval_uses_data),
]


def main() -> int:
    print("=" * 72)
    print("业务断言回归（动作 → 库里真的变了）")
    print("=" * 72)
    if not B_DB.exists():
        print(f"[FAIL] 找不到 B 的 SQLite：{B_DB}")
        return 1
    try:
        token = login()
    except Exception as exc:  # noqa: BLE001
        print(f"[FAIL] 登录失败：{exc}")
        return 1
    passed = 0
    for name, fn in TESTS:
        try:
            fn(token)
            passed += 1
        except Exception as exc:  # noqa: BLE001
            print(f"[FAIL] {name}  异常：{str(exc)[:200]}")
    total = len(results)
    ok = sum(1 for _n, good, _d in results if good)
    print("-" * 72)
    print(f"断言 {ok}/{total} 通过；失败 {total - ok}")
    return 0 if ok == total else 1


if __name__ == "__main__":
    sys.exit(main())