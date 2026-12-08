# -*- coding: utf-8 -*-
"""一次性回填 `chunks.embedding`（WORKBUDDY_NEXT_R2 T2）。

背景
----
设置中心上线后，新上传的文档会走「解析 → 分片 → 向量」，但演示库里的 7 条种子 chunk
是人工灌的、`embedding` 全为 NULL。更糟的是它们的 `index_status` 写着 `indexed` ——
**数据自己在说谎**。本脚本把这 7 条补算一遍，并把仍失败的行如实改回 `pending`。

幂等
----
只处理 `embedding IS NULL` 的行，重复执行无副作用。

安全
----
- 无密钥 → 退出码 2，**不静默降级**（不写 NULL 冒充成功）。
- 写前把待回填行快照到 `scripts/out/`，可人工核对。
- 写库用 `cast(%s as jsonb)`，不用 `:emb::jsonb`（`text()` 会吞绑定参数，坑 2）。

用法
----
    cd D:\\知港系统\\backend-python
    .venv\\Scripts\\python.exe scripts\\backfill_embeddings.py
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path

import psycopg

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from app.services import embedding_service  # noqa: E402
from _local_config import DSN  # noqa: E402

OUT = Path(__file__).resolve().parent / "out"


def _vector_dim(conn: psycopg.Connection) -> int:
    """从 `settings.vector` 读目标维度。

    注意：`system_settings.value` 是 **text**，psycopg 取回的是 str，
    直接 `.get()` 会 AttributeError —— 必须 json.loads。
    """
    try:
        row = conn.execute(
            "select value from system_settings where key = 'settings.vector'"
        ).fetchone()
    except Exception:
        return embedding_service.DEFAULT_DIM
    if not row or row[0] is None:
        return embedding_service.DEFAULT_DIM
    raw = row[0]
    data = raw if isinstance(raw, dict) else json.loads(str(raw))
    try:
        return int(data.get("dim") or embedding_service.DEFAULT_DIM)
    except (TypeError, ValueError):
        return embedding_service.DEFAULT_DIM


def _resolved_model(conn: psycopg.Connection) -> str:
    """默认向量模型：`settings.defaults.embedding → models.name`，取不到才用内置名。"""
    try:
        row = conn.execute(
            "select value from system_settings where key = 'settings.defaults'"
        ).fetchone()
        if row and row[0]:
            raw = row[0]
            cfg = raw if isinstance(raw, dict) else json.loads(str(raw))
            mid = cfg.get("embedding")
            if mid:
                m = conn.execute(
                    "select name from models where id = %s and deleted_at is null", (mid,)
                ).fetchone()
                if m and m[0]:
                    return str(m[0])
    except Exception:
        pass
    return embedding_service.DEFAULT_MODEL


def main() -> int:
    if not embedding_service.available():
        print("[FAIL] DASHSCOPE_API_KEY / KH_DASHSCOPE_API_KEY 均未配置，回填不执行")
        return 2
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

    with psycopg.connect(DSN) as conn:
        dim = _vector_dim(conn)
        model = _resolved_model(conn)

        rows = conn.execute(
            "select id, coalesce(content, '') from chunks "
            "where embedding is null and deleted_at is null and is_enabled = true "
            "order by knowledge_id, chunk_index"
        ).fetchall()
        print(f"[INFO] 待回填 {len(rows)} 条；dim={dim}；model={model}")
        if not rows:
            done = conn.execute("select count(*) from chunks where embedding is not null").fetchone()[0]
            total = conn.execute("select count(*) from chunks").fetchone()[0]
            print(f"[OK] 没有 embedding 为空的行；覆盖 {done}/{total}")
            return 0

        OUT.mkdir(parents=True, exist_ok=True)
        snap = OUT / f"chunks_backup_{int(time.time())}.json"
        snap.write_text(
            json.dumps([{"id": r[0], "content": r[1]} for r in rows], ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        print(f"[INFO] 写前快照：{snap}")

        vectors = asyncio.run(
            embedding_service.embed_texts([r[1] for r in rows], model=model, dim=dim)
        )

        written, failed = 0, []
        for (cid, _content), vec in zip(rows, vectors):
            if not vec:
                failed.append(cid)
                continue
            conn.execute(
                "update chunks set embedding = cast(%s as jsonb), index_status = 'indexed', "
                "updated_at = now() where id = %s",
                (json.dumps(vec), cid),
            )
            written += 1
        conn.commit()

        # 仍为空的行：把「谎称已索引」的状态改回 pending，别让数据继续说谎
        if failed:
            conn.execute(
                "update chunks set index_status = 'pending', updated_at = now() where id = any(%s)",
                (failed,),
            )
            conn.commit()

        done = conn.execute("select count(*) from chunks where embedding is not null").fetchone()[0]
        total = conn.execute("select count(*) from chunks").fetchone()[0]
        dims = conn.execute(
            "select count(*) from chunks where embedding is not null "
            "and jsonb_array_length(embedding) = %s",
            (dim,),
        ).fetchone()[0]
        lying = conn.execute(
            "select count(*) from chunks where embedding is null and index_status = 'indexed'"
        ).fetchone()[0]

    print(f"[RESULT] 写入 {written}；覆盖 {done}/{total}；维度={dim} 的行 {dims} 条；"
          f"失败 {len(failed)} {failed[:5]}")
    print(f"[RESULT] 仍标 indexed 但无向量的行：{lying}（应为 0）")
    return 0 if written == len(rows) else 1


if __name__ == "__main__":
    sys.exit(main())
