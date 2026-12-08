"""案件动态写入（材料 / 时间线）与计数，供合同、文书、案件三类服务共用。"""

from __future__ import annotations

from typing import Any

from app.db import Database, new_id, now_iso


async def add_material(
    db: Database,
    *,
    case_id: str,
    tenant_id: int,
    source_type: str,
    source_id: str,
    title: str,
    snippet: str = "",
    created_by: int | None = None,
) -> dict[str, Any]:
    material_id = new_id("mat_")
    ts = now_iso()
    await db.execute(
        """
        INSERT INTO case_materials (id, case_id, tenant_id, source_type, source_id, title,
                                    snippet, created_by, created_at)
        VALUES (:id, :case_id, :tenant_id, :source_type, :source_id, :title,
                :snippet, :created_by, :ts)
        """,
        {
            "id": material_id,
            "case_id": case_id,
            "tenant_id": tenant_id,
            "source_type": source_type,
            "source_id": source_id,
            "title": title,
            "snippet": snippet[:500],
            "created_by": created_by,
            "ts": ts,
        },
    )
    row = await db.fetch_one("SELECT * FROM case_materials WHERE id = :id", {"id": material_id})
    assert row is not None  # noqa: S101 - 刚插入必然存在
    return row


async def add_timeline(
    db: Database,
    *,
    case_id: str,
    tenant_id: int,
    title: str,
    detail: str = "",
    actor: str = "",
    at: str | None = None,
) -> dict[str, Any]:
    timeline_id = new_id("tl_")
    ts = at or now_iso()
    await db.execute(
        """
        INSERT INTO case_timeline (id, case_id, tenant_id, at, title, detail, actor, created_at)
        VALUES (:id, :case_id, :tenant_id, :at, :title, :detail, :actor, :created_ts)
        """,
        {
            "id": timeline_id,
            "case_id": case_id,
            "tenant_id": tenant_id,
            "at": ts,
            "title": title,
            "detail": detail[:500],
            "actor": actor,
            "created_ts": now_iso(),
        },
    )
    row = await db.fetch_one("SELECT * FROM case_timeline WHERE id = :id", {"id": timeline_id})
    assert row is not None  # noqa: S101
    return row


async def case_counts(db: Database, case_id: str) -> tuple[int, int]:
    materials = await db.scalar(
        "SELECT COUNT(*) FROM case_materials WHERE case_id = :cid", {"cid": case_id}
    )
    timeline = await db.scalar(
        "SELECT COUNT(*) FROM case_timeline WHERE case_id = :cid", {"cid": case_id}
    )
    return int(materials or 0), int(timeline or 0)


__all__ = ["add_material", "add_timeline", "case_counts"]
