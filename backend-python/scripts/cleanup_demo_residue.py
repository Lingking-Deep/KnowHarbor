# -*- coding: utf-8 -*-
"""批次一：清理演示残留（文档 / API Key / 会话令牌 / 探针空间）。

清单条目 8（api_keys 2 条）、15（auth_tokens 890 条、4 个软删探针空间），
以及本次巡检新发现的 2 篇 perm-editor.txt 探针文档（会把语义召回首位顶掉）。
"""

from __future__ import annotations

import sys
from pathlib import Path

import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _local_config import DSN  # noqa: E402

PROBE_DOC_IDS = (
    "140e913b-4ae3-4cd2-877c-33245a453ba1",
    "aff6540c-f05b-4c9b-8606-350d7168223d",
)
PROBE_KB_LIKE = ("__r3%", "__probe%")
PROBE_TITLE_LIKE = ("perm-%", "probe%", "并发-%", "扫描件-%", "verify-%", "assert-%")


def main() -> None:
    with psycopg.connect(DSN, autocommit=True) as conn:
        cur = conn.cursor()

        # 1) 探针文档（含分片）
        cur.execute("DELETE FROM chunks WHERE knowledge_id = ANY(%s)", (list(PROBE_DOC_IDS),))
        c1 = cur.rowcount
        cur.execute("DELETE FROM knowledges WHERE id = ANY(%s)", (list(PROBE_DOC_IDS),))
        d1 = cur.rowcount
        print(f"探针文档：删 {d1} 篇 / {c1} 分片")

        # 1b) 按标题前缀清理（回归脚本反复上传的探针）
        cur.execute(
            "SELECT id FROM knowledges WHERE deleted_at IS NULL AND " +
            " OR ".join(["title LIKE %s"] * len(PROBE_TITLE_LIKE)),
            PROBE_TITLE_LIKE,
        )
        more = [r[0] for r in cur.fetchall()]
        if more:
            cur.execute("DELETE FROM chunks WHERE knowledge_id = ANY(%s)", (more,))
            cur.execute("DELETE FROM knowledges WHERE id = ANY(%s)", (more,))
            print(f"标题前缀探针：再删 {len(more)} 篇")

        # 2) 探针空间（软删行彻底移除）
        cur.execute(
            "SELECT id FROM knowledge_bases WHERE " +
            " OR ".join(["id LIKE %s"] * len(PROBE_KB_LIKE)),
            tuple(p.replace("%", "%%").replace("%%", "%") for p in PROBE_KB_LIKE),
        )
        probe_ids = [r[0] for r in cur.fetchall()]
        for kid in probe_ids:
            cur.execute(
                "DELETE FROM chunks WHERE knowledge_id IN "
                "(SELECT id FROM knowledges WHERE knowledge_base_id = %s)", (kid,)
            )
            cur.execute("DELETE FROM knowledges WHERE knowledge_base_id = %s", (kid,))
            cur.execute("DELETE FROM kb_members WHERE kb_id = %s", (kid,))
            cur.execute("DELETE FROM knowledge_bases WHERE id = %s", (kid,))
        print(f"探针空间：彻底删除 {len(probe_ids)} 个")

        # 3) 平台 API Key（清单第 8 条：期望 0 行）
        cur.execute("DELETE FROM settings_api_keys")
        print(f"API Key：删除 {cur.rowcount} 行")

        # 4) 会话令牌（清单第 15 条：890 条）
        cur.execute("DELETE FROM auth_tokens")
        print(f"auth_tokens：删除 {cur.rowcount} 行")

        # 5) 统计确认
        cur.execute("SELECT count(*) FROM knowledges WHERE deleted_at IS NULL")
        docs = cur.fetchone()[0]
        cur.execute("SELECT count(*) FROM chunks")
        chunks = cur.fetchone()[0]
        cur.execute("SELECT count(*) FROM chunks WHERE embedding IS NOT NULL")
        emb = cur.fetchone()[0]
        cur.execute("SELECT count(*) FROM knowledge_bases WHERE deleted_at IS NULL")
        kbs = cur.fetchone()[0]
        cur.execute("SELECT count(*) FROM settings_api_keys")
        keys = cur.fetchone()[0]
        print(f"\n剩余：{kbs} 空间 / {docs} 文档 / {chunks} 分片（有向量 {emb}）/ API Key {keys}")

        # 6) 演示文档分片口径
        cur.execute(
            "SELECT k.id, (SELECT count(*) FROM chunks c WHERE c.knowledge_id = k.id) "
            "FROM knowledges k WHERE k.id IN ('kn_demo_001','kn_demo_002','kn_demo_003') ORDER BY k.id"
        )
        print("演示文档分片：", dict(cur.fetchall()))


if __name__ == "__main__":
    main()