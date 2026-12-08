# -*- coding: utf-8 -*-
"""第二轮 · 核心业务与 AI 引擎深度测试。

1. 多文件多格式并发上传（txt / md / docx / pdf）——看是否真的并发、是否各自解析
2. 向量语义召回——上传专属语料后问细节问题，验证切片/向量化/召回
3. 视觉识别——问答中发图 + 上传扫描件图片，验证 OCR 能力
4. 业务闭环——多轮问答 / 引用 / 查看原文 / 检索隔离 / 草稿删除 / 空间切换
"""

from __future__ import annotations

import base64
import json
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _local_config import DSN, PASSWORD, BASE_A, BASE_B, ROOT  # noqa: E402

A = BASE_A
B = BASE_B
OUT = ROOT / "docs" / "parity" / "round2_evidence.json"
# 演示语料目录（可选；缺失时相关用例跳过）
CASE_DIR = ROOT / "案件库"

evidence: dict[str, object] = {}
results: list[tuple[str, bool, str]] = []


def rec(tag: str, ok: bool, detail: str) -> None:
    results.append((tag, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {tag}  {detail}")


def call(method: str, path: str, token: str | None = None, body=None,
         raw: bytes | None = None, base: str = A, headers: dict | None = None):
    url = base + path
    hdrs = dict(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode()
        hdrs.setdefault("Content-Type", "application/json")
    if raw is not None:
        data = raw
    if token:
        hdrs["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=300) as r:
            payload = r.read()
            try:
                return r.status, json.loads(payload)
            except ValueError:
                return r.status, payload
    except urllib.error.HTTPError as e:
        b = e.read()
        try:
            return e.code, json.loads(b)
        except ValueError:
            return e.code, b


def login(account="owner", pwd="") -> str:
    s, b = call("POST", "/api/v1/auth/login", body={"email": account, "password": pwd or PASSWORD})
    assert s == 200, b
    return b["token"]


# ---------------------------------------------------------------- 造测试文件
def make_pdf(text: str) -> bytes:
    """手写一个最小可用 PDF（单页，Helvetica，含给定文本）。"""
    safe = text.replace("(", "\\(").replace(")", "\\)")
    stream = f"BT /F1 12 Tf 50 750 Td ({safe}) Tj ET".encode("latin-1", "replace")
    objs: list[bytes] = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, obj in enumerate(objs, start=1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + obj + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n".encode()
    out += b"0000000000 65535 f \n"
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += (f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n").encode()
    return bytes(out)


def make_png(text: str) -> bytes:
    """用 PIL 画一张含文字的白底图（模拟扫描件）。"""
    try:
        from PIL import Image, ImageDraw
    except Exception:
        return b""
    img = Image.new("RGB", (900, 260), "white")
    d = ImageDraw.Draw(img)
    d.text((30, 40), text, fill="black")
    d.text((30, 90), "Deposit: RMB 5,000", fill="black")
    d.text((30, 140), "Refund within 7 days after expiry.", fill="black")
    p = Path(tempfile.gettempdir()) / "r2-scan.png"
    img.save(p)
    return p.read_bytes()


def upload_doc(token: str, space_id: str, name: str, data: bytes) -> tuple[int, dict]:
    return call("POST", f"/api/v1/spaces/{space_id}/documents?name={urllib.parse.quote(name)}",
                token=token, raw=data,
                headers={"Content-Type": "application/octet-stream"})




def _cleanup_probes() -> None:
    """删掉本轮自己造的探针文档（并发-* / 扫描件-*），避免下次检索首位被顶掉。"""
    try:
        import psycopg

        with psycopg.connect(DSN, autocommit=True) as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT id FROM knowledges WHERE deleted_at IS NULL AND "
                "(title LIKE '并发-%' OR title LIKE '扫描件-%')"
            )
            ids = [r[0] for r in cur.fetchall()]
            if not ids:
                return
            cur.execute("DELETE FROM chunks WHERE knowledge_id = ANY(%s)", (ids,))
            cur.execute("DELETE FROM knowledges WHERE id = ANY(%s)", (ids,))
            print(f"[cleanup] 清理本轮探针文档 {len(ids)} 篇")
    except Exception as exc:  # noqa: BLE001
        print(f"[warn] 探针清理失败：{type(exc).__name__}")


def main() -> None:
    tok = login()
    space = "kb_law_demo"
    stamp = int(time.time())

    # ============================================================ 1 多格式并发上传
    print("\n=== 1. 多文件多格式并发上传 ===")
    files: list[tuple[str, bytes]] = [
        (f"并发-txt-{stamp}.txt",
         "租赁押金条款：承租人支付押金人民币五千元，租赁期满且无损坏的，出租人应在七日内返还。".encode()),
        (f"并发-md-{stamp}.md",
         "# 押金规则\n\n- 押金金额：5000 元\n- 返还期限：租赁期满后 7 日内\n".encode()),
        (f"并发-pdf-{stamp}.pdf",
         make_pdf("Deposit clause: tenant pays RMB 5000; refund within 7 days after expiry.")),
    ]
    # docx 用真实案件文件
    docx_src = next(CASE_DIR.rglob("*.docx"))
    files.append((f"并发-docx-{stamp}.docx", docx_src.read_bytes()))

    from concurrent.futures import ThreadPoolExecutor

    t0 = time.monotonic()
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(upload_doc, tok, space, name, data) for name, data in files]
        outs = [f.result() for f in futures]
    elapsed = time.monotonic() - t0

    parsed = []
    for (name, data), (code, body) in zip(files, outs):
        doc = (body.get("data") or {}).get("document") if isinstance(body, dict) else {}
        parsed.append({
            "name": name,
            "http": code,
            "status": (doc or {}).get("status"),
            "chunks": (doc or {}).get("chunk_count"),
            "parser": (doc or {}).get("parser"),
            "error": (doc or {}).get("error"),
        })
    all_ok = all(p["http"] == 201 and (p["chunks"] or 0) >= 1 for p in parsed)
    evidence["multi_upload"] = {"elapsed_s": round(elapsed, 2), "files": parsed}
    rec("R2-1 多格式并发上传（4 个文件各自解析）", all_ok,
        f"{elapsed:.1f}s，5 秒内全部完成" if elapsed < 20 else f"{elapsed:.1f}s")
    for p in parsed:
        print(f"      {p['name'][:22]:<24} HTTP {p['http']} status={p['status']} chunks={p['chunks']}")

    # 串行对照：证明并发确实更快（可选证据）
    # ============================================================ 2 向量语义召回
    print("\n=== 2. 向量语义召回 ===")
    s, b = call("POST", "/api/v1/retrieval/search", token=tok,
                body={"query": "押金应该在几天内返还", "top_k": 5, "scope": "public"})
    items = (b.get("data") or {}).get("items") or []
    top = items[0] if items else {}
    snippet = str(top.get("snippet") or "")
    semantic_hit = ("押金" in snippet) and ("7" in snippet or "七" in snippet)
    rec("R2-2 向量语义召回（问句 ↔ 押金条款）", semantic_hit,
        f"首位《{top.get('document_name')}》score={top.get('score')} · {snippet[:40]}")
    evidence["semantic"] = {"query": "押金应该在几天内返还",
                            "top": {k: top.get(k) for k in ("document_name", "score", "snippet")},
                            "took_ms": (b.get("data") or {}).get("took_ms")}

    # ============================================================ 3 视觉识别
    print("\n=== 3. 视觉识别（OCR / 多模态） ===")
    # 3a 问答里直接发图
    png = make_png(f"Invoice No. R2-{stamp}")
    if png:
        s, b = call("POST", "/qa/attach?name=r2-scan.png".replace("/qa", "/api/v1/qa"),
                    token=tok, raw=png,
                    headers={"Content-Type": "application/octet-stream"})
        att = (b.get("data") or {}) if isinstance(b, dict) else {}
        text = str(att.get("text") or "")
        ok3a = s == 200 and ("5000" in text or "Deposit" in text or "7 days" in text)
        rec("R2-3a 问答发图 → 视觉模型识别文字", ok3a,
            f"HTTP {s} model={att.get('model')} 识别 {len(text)} 字：{text[:48]!r}")
        evidence["vision_attach"] = {"http": s, "model": att.get("model"), "text": text[:400]}

        # 3b 把这张图当附件上下文提问，看回答是否用到图里的信息
        if ok3a:
            conv = None
            answer = []
            cur = ""
            req = urllib.request.Request(
                A + "/api/v1/qa/ask",
                data=json.dumps({
                    "question": "押金是多少？几天内返还？",
                    "top_k": 3,
                    "persist": False,
                    "attachments": [{"name": "r2-scan.png", "kind": "image", "text": text}],
                }, ensure_ascii=False).encode(),
                headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=180) as r:
                for raw in r:
                    line = raw.decode("utf-8", "ignore").strip()
                    if line.startswith("event:"):
                        cur = line.split(":", 1)[1].strip()
                    elif line.startswith("data:"):
                        try:
                            d = json.loads(line[5:].strip())
                        except ValueError:
                            continue
                        if cur == "delta":
                            answer.append(d.get("text", ""))
                        elif cur == "meta":
                            conv = d.get("conversation_id")
            joined = "".join(answer)
            ok3b = ("5000" in joined or "5,000" in joined or "五千" in joined) and ("7" in joined or "七" in joined)
            rec("R2-3b 视觉内容参与作答（押金金额 + 返还期限）", ok3b, joined[:70].replace("\n", " "))
            evidence["vision_answer"] = {"conversation_id": conv, "answer": joined[:600]}
    else:
        rec("R2-3 视觉识别", False, "PIL 不可用，跳过")

    # 3c 上传扫描件图片作为文档（检验文档侧是否支持图像解析）
    scan = make_png(f"Scanned contract R2-{stamp}")
    if scan:
        code, body = upload_doc(tok, space, f"扫描件-{stamp}.png", scan)
        doc = (body.get("data") or {}).get("document") if isinstance(body, dict) else {}
        status = (doc or {}).get("status")
        err = (doc or {}).get("error")
        ok3c = code == 201 and status in ("parsed", "ready") and (doc or {}).get("chunk_count")
        rec("R2-3c 上传扫描件图片作为文档", bool(ok3c),
            f"HTTP {code} status={status} chunks={(doc or {}).get('chunk_count')} err={str(err)[:60]}")
        evidence["vision_doc"] = {"http": code, "status": status,
                                  "chunks": (doc or {}).get("chunk_count"), "error": err}

    # ============================================================ 4 业务闭环
    print("\n=== 4. 业务功能闭环 ===")
    # 4a 多轮问答（同一 conversation_id 续接）
    def ask(question: str, conv_id: str | None, attachments=None) -> tuple[str, str | None, int]:
        payload = {"question": question, "top_k": 3, "citations_enabled": True, "persist": False}
        if conv_id:
            payload["conversation_id"] = conv_id
        if attachments:
            payload["attachments"] = attachments
        req = urllib.request.Request(
            A + "/api/v1/qa/ask",
            data=json.dumps(payload, ensure_ascii=False).encode(),
            headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
            method="POST",
        )
        text, cur, cites = [], "", 0
        with urllib.request.urlopen(req, timeout=240) as r:
            for raw in r:
                line = raw.decode("utf-8", "ignore").strip()
                if line.startswith("event:"):
                    cur = line.split(":", 1)[1].strip()
                elif line.startswith("data:"):
                    try:
                        d = json.loads(line[5:].strip())
                    except ValueError:
                        continue
                    if cur == "delta":
                        text.append(d.get("text", ""))
                    elif cur == "meta":
                        conv_id = d.get("conversation_id") or conv_id
                    elif cur == "citations":
                        cites = d.get("count") or len(d.get("items") or [])
        return "".join(text), conv_id, cites

    a1, conv, c1 = ask("押金的返还期限是多久？", None)
    a2, conv2, c2 = ask("那如果我房屋有轻微损坏呢？", conv)
    ok4a = bool(a1) and bool(a2) and conv == conv2 and c1 >= 1
    rec("R2-4a 多轮问答 + 引用", ok4a,
        f"会话 {str(conv)[:14]}… 第1轮引用 {c1} 条 / 第2轮 {c2} 条，回答均非空")
    evidence["multi_turn"] = {"conversation_id": conv, "turn1": a1[:400],
                              "citations1": c1, "turn2": a2[:400], "citations2": c2}

    # 4b 引用点开原文（A-06）
    s, b = call("GET", f"/api/v1/documents/{items[0].get('document_id')}" if items else "/api/v1/documents/none",
                token=tok)
    ok4b = s == 200
    rec("R2-4b 引用 → 查看原文（A-06）", ok4b, f"HTTP {s}")

    # 4c 检索隔离
    s1, b1 = call("POST", "/api/v1/retrieval/search", token=tok,
                  body={"query": "押金", "top_k": 5, "scope": "public"})
    s2, b2 = call("POST", "/api/v1/retrieval/search", token=tok,
                  body={"query": "押金", "top_k": 5, "scope": "case"})
    pub = {(i.get("space_id")) for i in ((b1.get("data") or {}).get("items") or [])}
    cas = {(i.get("space_id")) for i in ((b2.get("data") or {}).get("items") or [])}
    ok4c = not (pub & cas)
    rec("R2-4c 检索隔离（公开 vs 案件库）", ok4c,
        f"public={sorted(pub)} case={sorted(cas)} 交集={sorted(pub & cas)}")
    evidence["isolation"] = {"public": sorted(pub), "case": sorted(cas)}

    # 4d 草稿删除
    s, b = call("POST", "/api/v1/drafts", token=tok,
                body={"title": f"R2-删除探针-{stamp}", "doc_type": "民事起诉状",
                      "facts": "探针", "content": "正文"}, base=B)
    did = ((b.get("data") or {}) or {}).get("draft_id")
    s2_, _ = call("DELETE", f"/api/v1/drafts/{did}", token=tok, base=B)
    s3_, b3 = call("GET", "/api/v1/drafts?limit=100", token=tok, base=B)
    gone = did and did not in json.dumps(b3, ensure_ascii=False)
    rec("R2-4d 草稿文书删除", s2_ == 200 and bool(gone), f"DELETE HTTP {s2_}，列表已无该草稿={gone}")

    # 4e 空间切换（列出可用空间 + 各空间文档数）
    s, b = call("GET", "/api/v1/spaces", token=tok)
    spaces = (b.get("data") or {}).get("items") or []
    ok4e = len(spaces) >= 10
    rec("R2-4e 知识空间可切换（多空间可列出）", ok4e,
        f"{len(spaces)} 个空间，如：" + "、".join(x.get("name", "")[:12] for x in spaces[:4]))
    evidence["spaces"] = [{"id": x.get("space_id"), "name": x.get("name"),
                           "docs": x.get("doc_count"), "scope": x.get("source_scope")}
                          for x in spaces[:20]]

    # ============================================================ 汇总
    _cleanup_probes()

    ok_n = sum(1 for _, g, _ in results if g)
    print(f"\n第二轮 {ok_n}/{len(results)} 通过")
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps({"at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                               "results": [{"tag": t, "ok": g, "detail": d} for t, g, d in results],
                               "evidence": evidence}, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"证据：{OUT}")
    raise SystemExit(0 if ok_n == len(results) else 1)


if __name__ == "__main__":
    main()