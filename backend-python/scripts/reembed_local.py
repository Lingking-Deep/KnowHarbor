# -*- coding: utf-8 -*-
"""把 `chunks.embedding` 全量重算成当前向量后端（本地 Ollama / bge-m3 或 all-minilm）。

为什么需要
----------
`KH_EMBEDDING_PROVIDER=ollama` 之后，向量维度可能与旧的 DashScope 1024 维不同
（all-minilm 是 384 维，bge-m3 是 1024 维）。维度一变，旧向量与新查询向量就没法算余弦，
所以必须**全量重算**，并把 `settings.vector.dim` 与 `models` 里那条 embedding 记录同步。

流程
----
1. 探测一次真实维度（读环境变量 KH_EMBEDDING_MODEL / provider）；
2. 分批重算所有 `chunks.id` 的向量，写回 jsonb；
3. 同步 `settings.vector.dim`、`models.parameters.dim`（embedding 型号那条）；
4. 索引状态校正（有向量 → indexed）。

用法
----
    cd D:\\知港系统\\backend-python
    set KH_EMBEDDING_PROVIDER=ollama
    set KH_EMBEDDING_MODEL=bge-m3
    .venv\\Scripts\\python.exe scripts\\reembed_local.py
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

BATCH = 16


def main() -> int:
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

    print(f"[INFO] provider={embedding_service.provider()} model={embedding_service.model_name()}")

    probe = asyncio.run(embedding_service.embed_texts(["维度探测"]))
    if not probe or not probe[0]:
        print("[FAIL] 后端不可用（探测向量为空）。ollama 是否在跑？密钥是否配？")
        return 2
    dim = len(probe[0])
    print(f"[INFO] 实际维度 = {dim}")

    with psycopg.connect(DSN) as conn:
        rows = conn.execute("SELECT id, coalesce(content,'') FROM chunks ORDER BY id").fetchall()
        total = len(rows)
        print(f"[INFO] 待重算 {total} 条")

        written = 0
        started = time.monotonic()
        for i in range(0, total, BATCH):
            batch = rows[i : i + BATCH]
            vecs = asyncio.run(embedding_service.embed_texts([c for _id, c in batch], dim=dim))
            for (cid, _content), vec in zip(batch, vecs):
                if not vec:
                    continue
                conn.execute(
                    "UPDATE chunks SET embedding = cast(%s as jsonb), index_status='indexed', "
                    "updated_at = now() WHERE id = %s",
                    (json.dumps(vec), cid),
                )
                written += 1
            conn.commit()
            done = min(i + BATCH, total)
            print(f"  进度 {done}/{total}（{time.monotonic()-started:.1f}s）", end="\r")

        print()
        # 同步维度到设置与模型记录，避免"设置里 1024、实际 384"的自相矛盾
        # 同步维度：system_settings.value 是 **text**（存 JSON 串），不能直接 || jsonb
        row = conn.execute(
            "SELECT value FROM system_settings WHERE key = 'settings.vector'"
        ).fetchone()
        current = {}
        if row and row[0]:
            try:
                current = json.loads(row[0]) if isinstance(row[0], str) else dict(row[0])
            except Exception:  # noqa: BLE001
                current = {}
        current["dim"] = dim
        conn.execute(
            "UPDATE system_settings SET value = %s, updated_at = now() WHERE key = 'settings.vector'",
            (json.dumps(current, ensure_ascii=False),),
        )

        # 同步模型记录（parameters 是 jsonb，按 JSON 合并后整体写回）
        mrows = conn.execute(
            "SELECT id, parameters FROM models WHERE type = 'embedding' AND deleted_at IS NULL"
        ).fetchall()
        for mid, params in mrows:
            merged = dict(params) if isinstance(params, dict) else {}
            merged.update(
                {
                    "dim": dim,
                    "provider": embedding_service.provider(),
                    "base_url": embedding_service.base_url(),
                    "name": embedding_service.model_name(),
                }
            )
            conn.execute(
                "UPDATE models SET parameters = cast(%s as jsonb), name = %s, updated_at = now() WHERE id = %s",
                (json.dumps(merged, ensure_ascii=False), embedding_service.model_name(), mid),
            )
        conn.commit()

        stat = conn.execute(
            "SELECT count(*) FILTER (WHERE embedding IS NOT NULL), "
            "       count(*) FILTER (WHERE embedding IS NOT NULL AND jsonb_array_length(embedding) = %s), "
            "       count(*) FROM chunks",
            (dim,),
        ).fetchone()

    print(f"[RESULT] 写入 {written}；覆盖 {stat[0]}/{stat[2]}；维度对齐 {stat[1]} 条（期望 = {stat[2]}）")
    print("[NEXT] 重启后端 A（应用内向量缓存是进程级的，重启后才会用新向量）")
    return 0 if stat[1] == stat[2] else 1


if __name__ == "__main__":
    sys.exit(main())