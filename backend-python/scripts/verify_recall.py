# -*- coding: utf-8 -*-
"""召回质量验证（WORKBUDDY_NEXT_R2 T3）。

两种模式，用来把「向量算错」和「检索没走向量分支」区分开：

    .venv\\Scripts\\python.exe scripts\\verify_recall.py --rank   # 本地余弦，隔离定位
    .venv\\Scripts\\python.exe scripts\\verify_recall.py          # 走真 SSE 链路

判据（2026-12-07 调整）：语料已按 13.docx 第 10 条重建（清空原空间后只装 法律文献 / 案件库），旧的「首位必须是民法典第577/584条」这一判据失去意义——那篇文档已按要求删掉。新判据与语料无关：
  1) 必须召回到 >=1 条引用；
  2) 至少一条引用片段的正文里出现查询关键词。

为什么先跑 --rank
-----------------
`--rank` 绕开 HTTP 与检索分支，只验证「向量本身 + 余弦排序」。如果它对了而 SSE 不对，
问题就在 `qa_ask._retrieve` 的分支判断（典型：psycopg 取回的 embedding 是 str 而不是 list，
`isinstance(v, (list, tuple))` 永远不成立 → 一直走关键词降级）。
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import httpx
import psycopg

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from app.services import embedding_service  # noqa: E402
from _local_config import DSN, EMAIL, PASSWORD, BASE_A  # noqa: E402

BASE = BASE_A
QUESTION = "合同一方违约时应当承担什么责任"
HIT = ("违约",)


def _as_vec(raw: object) -> list[float] | None:
    """psycopg 对 jsonb 通常已反序列化成 list；若是 str 再兜一层。"""
    if isinstance(raw, (list, tuple)):
        return [float(x) for x in raw]
    if isinstance(raw, str) and raw:
        try:
            return [float(x) for x in json.loads(raw)]
        except Exception:
            return None
    return None


def rank_offline() -> int:
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    query = asyncio.run(embedding_service.embed_texts([QUESTION], dim=1024))[0]
    if not query:
        print("[FAIL] 查询向量为空，先跑 check_embedding_key.py")
        return 1

    with psycopg.connect(DSN) as conn:
        rows = conn.execute(
            "select id, chunk_index, embedding, left(content, 40) from chunks "
            "where embedding is not null order by knowledge_id, chunk_index"
        ).fetchall()

    print(f"[TYPE] psycopg 取回的 embedding 类型 = {type(rows[0][2]).__name__}")
    scored = []
    for row in rows:
        vec = _as_vec(row[2])
        if vec is None:
            continue
        scored.append((embedding_service.cosine(query, vec), row))
    scored.sort(key=lambda t: t[0], reverse=True)

    for score, row in scored:
        print(f"{score:.4f}  idx={row[1]}  {str(row[3]).strip()[:26]}")

    ok = bool(scored) and any(hit in str(scored[0][1][3]) for hit in HIT)
    print("[RESULT]", "PASS 召回非空且命中关键词" if ok else "FAIL 未召回或未命中关键词")
    return 0 if ok else 1


def sse_check() -> int:
    with httpx.Client(timeout=120, trust_env=False) as client:
        token = client.post(
            BASE + "/api/v1/auth/login",
            json={"email": EMAIL, "password": PASSWORD},
        ).json()["token"]
        items, meta, sse_error = None, None, None
        current = ""
        with client.stream(
            "POST",
            BASE + "/api/v1/qa/ask",
            json={"question": QUESTION, "top_k": 5, "persist": False},
            headers={"Authorization": "Bearer " + token},
        ) as resp:
            if resp.status_code != 200:
                print(f"[FAIL] qa/ask HTTP {resp.status_code}")
                return 1
            for line in resp.iter_lines():
                if line.startswith("event:"):
                    current = line.split(":", 1)[1].strip()
                elif line.startswith("data:"):
                    payload = line[5:].strip()
                    if current == "citations":
                        items = json.loads(payload)["items"]
                    elif current == "meta":
                        meta = json.loads(payload)
                    elif current == "error":
                        sse_error = payload

    print("[META]", meta, ("SSE_ERROR=" + sse_error) if sse_error else "")
    for it in (items or [])[:5]:
        print(f"{it['index']}. seq={it['seq']} 《{it['document_name']}》 {it['snippet'][:34]}")

    first = (items or [{}])[0].get("snippet", "")
    ok = any(hit in first for hit in HIT)
    print("[RESULT]", "PASS 召回非空且命中关键词" if ok else "FAIL 未召回或未命中关键词")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(rank_offline() if "--rank" in sys.argv else sse_check())
