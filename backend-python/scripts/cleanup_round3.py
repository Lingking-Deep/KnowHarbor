# -*- coding: utf-8 -*-
"""第三轮 · 死数据 / 脏数据清理。

清理范围（只删测试过程中自己造的，不动用户真实语料与演示夹具）：
  - 标题含 并发- / 扫描件- / 摘要探针 / 案件文档关联探针 / R2- / assert- / perm- / probe
  - 空壳空间（无文档、非 source_scope 标注的探针空间）
  - B 侧探针草稿 / 探针合同
  - 临时浏览器 profile
"""

from __future__ import annotations

import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _local_config import DSN, ROOT  # noqa: E402

B_DB = str(ROOT / "backend-b" / "data" / "knowharbor_b.db")

DOC_PATTERNS = (
    "并发-%", "扫描件-%", "摘要探针%", "案件文档关联探针%", "R2-%",
    "assert-%", "perm-%", "probe%", "%probe%",
)
KB_PATTERNS = ("__r3%", "__probe%", "%探针%")
DRAFT_PATTERNS = ("案件文档关联探针%", "R2-%", "assert-%", "删除探针%")
CONTRACT_PATTERNS = ("摘要探针%", "assert-%", "%探针%")


def main() -> None:
    removed = {"docs": 0, "chunks": 0, "kbs": 0, "drafts": 0, "contracts": 0, "profiles": 0}

    with psycopg.connect(DSN, autocommit=True) as conn:
        cur = conn.cursor()

        # ---------- 1) 探针文档 ----------
        cond = " OR ".join(["k.title LIKE %s"] * len(DOC_PATTERNS))
        cur.execute(
            f"SELECT k.id, k.title, k.file_path FROM knowledges k "
            f"WHERE k.deleted_at IS NULL AND ({cond})",
            DOC_PATTERNS,
        )
        rows = cur.fetchall()
        ids = [r[0] for r in rows]
        if ids:
            cur.execute("DELETE FROM chunks WHERE knowledge_id = ANY(%s)", (ids,))
            removed["chunks"] = cur.rowcount
            cur.execute("DELETE FROM knowledges WHERE id = ANY(%s)", (ids,))
            removed["docs"] = cur.rowcount
            for _kid, _title, fpath in rows:
                if not fpath:
                    continue
                p = Path(str(fpath))
                try:
                    if p.exists():
                        p.unlink()
                    parent = p.parent
                    if parent.exists() and parent.name and len(parent.name) >= 8:
                        shutil.rmtree(parent, ignore_errors=True)
                except OSError:
                    pass

        # ---------- 2) 探针空间 ----------
        kcond = " OR ".join(["kb.name LIKE %s"] * len(KB_PATTERNS))
        cur.execute(
            f"SELECT kb.id, kb.name FROM knowledge_bases kb "
            f"WHERE kb.deleted_at IS NULL AND ({kcond})",
            KB_PATTERNS,
        )
        kbs = cur.fetchall()
        for kid, kname in kbs:
            cur.execute(
                "DELETE FROM chunks WHERE knowledge_id IN "
                "(SELECT id FROM knowledges WHERE knowledge_base_id = %s)", (kid,)
            )
            cur.execute("DELETE FROM knowledges WHERE knowledge_base_id = %s", (kid,))
            cur.execute(
                "UPDATE knowledge_bases SET deleted_at = now() WHERE id = %s", (kid,)
            )
            cur.execute("DELETE FROM kb_members WHERE kb_id = %s", (kid,))
            removed["kbs"] += 1
            print(f"  删除探针空间 {kname} ({kid[:8]})")

        # ---------- 3) 空壳空间（无文档 + 无 scope 标记 + 非演示夹具） ----------
        cur.execute(
            """
            SELECT kb.id, kb.name
              FROM knowledge_bases kb
             WHERE kb.deleted_at IS NULL
               AND coalesce((kb.profile_config::jsonb) ->> 'source_scope', '') = ''
               AND kb.name NOT IN ('案例资料库', '合同与文书库', '法律法规库')
               AND (SELECT count(*) FROM knowledges k
                     WHERE k.knowledge_base_id = kb.id AND k.deleted_at IS NULL) = 0
            """
        )
        for kid, kname in cur.fetchall():
            cur.execute("UPDATE knowledge_bases SET deleted_at = now() WHERE id = %s", (kid,))
            cur.execute("DELETE FROM kb_members WHERE kb_id = %s", (kid,))
            removed["kbs"] += 1
            print(f"  删除空壳空间 {kname}")

        cur.execute("SELECT count(*) FROM knowledges WHERE deleted_at IS NULL")
        docs_left = cur.fetchone()[0]
        cur.execute("SELECT count(*) FROM knowledge_bases WHERE deleted_at IS NULL")
        kbs_left = cur.fetchone()[0]
        cur.execute("SELECT count(*) FROM chunks")
        chunks_left = cur.fetchone()[0]

    # ---------- 4) B 侧探针草稿 / 合同 ----------
    with sqlite3.connect(B_DB) as bc:
        bc.row_factory = sqlite3.Row
        dcond = " OR ".join(["title LIKE ?"] * len(DRAFT_PATTERNS))
        deleted = bc.execute(f"DELETE FROM drafts WHERE {dcond}", DRAFT_PATTERNS).rowcount
        removed["drafts"] = deleted
        ccond = " OR ".join(["name LIKE ?"] * len(CONTRACT_PATTERNS))
        cdel = bc.execute(f"DELETE FROM contracts WHERE {ccond}", CONTRACT_PATTERNS).rowcount
        removed["contracts"] = cdel
        bc.commit()
        drafts_left = bc.execute("SELECT count(*) FROM drafts").fetchone()[0]
        contracts_left = bc.execute("SELECT count(*) FROM contracts").fetchone()[0]

    # ---------- 5) 浏览器临时 profile ----------
    tmp = Path(tempfile.gettempdir())
    for pat in ("kh-browser-profile*", "kh-dbg*"):
        for p in tmp.glob(pat):
            try:
                shutil.rmtree(p, ignore_errors=True)
                removed["profiles"] += 1
            except OSError:
                pass

    print("\n=== 清理结果 ===")
    print(f"  文档 {removed['docs']} 份 / 分片 {removed['chunks']} 条 → 剩余文档 {docs_left} 份、分片 {chunks_left} 条")
    print(f"  空间 {removed['kbs']} 个 → 剩余 {kbs_left} 个")
    print(f"  B 侧草稿 {removed['drafts']} 份、合同 {removed['contracts']} 份 → 剩余草稿 {drafts_left}、合同 {contracts_left}")
    print(f"  浏览器临时 profile 清理 {removed['profiles']} 个")


if __name__ == "__main__":
    main()