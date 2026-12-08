"""案件管理服务（B-14 ~ B-20）。"""

from __future__ import annotations

from typing import Any

from app.db import Database, dumps_list, new_id, now_iso
from app.deps import Principal
from app.errors import conflict, not_found, validation_error
from app.services.activity import add_material, add_timeline, case_counts
from app.services.common import case_detail, case_summary, material_item, timeline_item
from app.settings import Settings

DEFAULT_STAGE = "立案审查"
DEFAULT_STATUS = "办理中"


class CaseService:
    def __init__(self, db: Database, settings: Settings) -> None:
        self.db = db
        self.settings = settings

    # ------------------------------------------------------------------ 列表（B-14）
    async def list(
        self,
        principal: Principal,
        *,
        status: str | None = None,
        case_type: str | None = None,
        keyword: str | None = None,
    ) -> dict[str, Any]:
        where = ["tenant_id = :tenant_id"]
        params: dict[str, Any] = {"tenant_id": principal.tenant_id}
        if status:
            where.append("status = :status")
            params["status"] = status
        if case_type:
            where.append("case_type = :case_type")
            params["case_type"] = case_type
        if keyword:
            where.append(
                "(LOWER(name) LIKE :kw OR LOWER(case_no) LIKE :kw OR LOWER(parties) LIKE :kw)"
            )
            params["kw"] = f"%{keyword.lower()}%"
        rows = await self.db.fetch_all(
            f"""
            SELECT * FROM cases WHERE {' AND '.join(where)}
             ORDER BY updated_at DESC, id DESC
            """,
            params,
        )
        items = [case_summary(r) for r in rows]
        return {"items": items, "total": len(items)}

    # ------------------------------------------------------------------ 新建（B-15）
    async def create(self, principal: Principal, payload: dict[str, Any]) -> dict[str, Any]:
        name = str(payload.get("name") or "").strip()
        case_no = str(payload.get("case_no") or "").strip()
        if not name or not case_no or not payload.get("case_type"):
            raise validation_error(
                "name / case_no / case_type 均为必填",
                details={"field": "name|case_no|case_type", "reason": "required"},
            )
        duplicate = await self.db.fetch_one(
            "SELECT id FROM cases WHERE tenant_id = :tid AND case_no = :no",
            {"tid": principal.tenant_id, "no": case_no},
        )
        if duplicate is not None:
            raise conflict(
                "案号已存在", details={"case_id": duplicate["id"], "case_no": case_no}
            )

        case_id = new_id("case_")
        ts = now_iso()
        owner_name = str(payload.get("owner_name") or principal.name)
        await self.db.execute(
            """
            INSERT INTO cases (id, tenant_id, name, case_no, case_type, owner_name, stage,
                               status, description, parties, created_at, updated_at)
            VALUES (:id, :tenant_id, :name, :case_no, :case_type, :owner_name, :stage,
                    :status, :description, :parties, :ts, :ts)
            """,
            {
                "id": case_id,
                "tenant_id": principal.tenant_id,
                "name": name,
                "case_no": case_no,
                "case_type": str(payload["case_type"]),
                "owner_name": owner_name,
                "stage": DEFAULT_STAGE,
                "status": DEFAULT_STATUS,
                "description": str(payload.get("description") or ""),
                "parties": dumps_list([]),
                "ts": ts,
            },
        )
        await add_timeline(
            self.db,
            case_id=case_id,
            tenant_id=principal.tenant_id,
            title="案件创建",
            detail=f"{name}（{case_no}）已登记，初始阶段：{DEFAULT_STAGE}",
            actor=principal.name,
        )
        return await self.detail(principal, case_id)

    # ------------------------------------------------------------------ 详情（B-16）
    async def detail(self, principal: Principal, case_id: str) -> dict[str, Any]:
        row = await self.get_row(principal, case_id)
        materials, timeline = await case_counts(self.db, case_id)
        return case_detail(row, materials_count=materials, timeline_count=timeline)

    # ------------------------------------------------------------------ 更新阶段（B-17）
    async def update(
        self, principal: Principal, case_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        row = await self.get_row(principal, case_id)
        stage = payload.get("stage")
        status = payload.get("status")
        owner_name = payload.get("owner_name")
        if stage is None and status is None and owner_name is None:
            raise validation_error(
                "未提供可更新字段（stage / status / owner_name）",
                details={"field": "body", "reason": "no_updatable_fields"},
            )

        new_stage = str(stage) if stage is not None else str(row.get("stage") or DEFAULT_STAGE)
        new_status = str(status) if status is not None else str(row["status"])
        new_owner = str(owner_name) if owner_name is not None else str(row.get("owner_name") or "")
        ts = now_iso()
        await self.db.execute(
            """
            UPDATE cases SET stage = :stage, status = :status, owner_name = :owner,
                             updated_at = :ts
             WHERE id = :id AND tenant_id = :tenant_id
            """,
            {
                "stage": new_stage,
                "status": new_status,
                "owner": new_owner,
                "ts": ts,
                "id": case_id,
                "tenant_id": principal.tenant_id,
            },
        )
        changes: list[str] = []
        if new_stage != str(row.get("stage") or ""):
            changes.append(f"阶段：{row.get('stage') or '-'} → {new_stage}")
        if new_status != str(row["status"]):
            changes.append(f"状态：{row['status']} → {new_status}")
        if new_owner != str(row.get("owner_name") or ""):
            changes.append(f"负责人：{row.get('owner_name') or '-'} → {new_owner}")
        if changes:
            await add_timeline(
                self.db,
                case_id=case_id,
                tenant_id=principal.tenant_id,
                title="阶段流转",
                detail="；".join(changes),
                actor=principal.name,
            )
        return await self.detail(principal, case_id)

    # ------------------------------------------------------------------ 材料（B-18 / B-19）
    async def materials(self, principal: Principal, case_id: str) -> dict[str, Any]:
        await self.get_row(principal, case_id)
        rows = await self.db.fetch_all(
            "SELECT * FROM case_materials WHERE case_id = :cid ORDER BY created_at DESC, id DESC",
            {"cid": case_id},
        )
        items = [material_item(r) for r in rows]
        return {"case_id": case_id, "items": items, "total": len(items)}

    async def add_material(
        self, principal: Principal, case_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        await self.get_row(principal, case_id)
        source_type = str(payload["source_type"])
        source_id = str(payload.get("source_id") or "").strip()
        if not source_id:
            raise validation_error(
                "source_id 不能为空",
                details={"field": "source_id", "reason": "required"},
            )
        await self._assert_source(principal, source_type, source_id)
        row = await add_material(
            self.db,
            case_id=case_id,
            tenant_id=principal.tenant_id,
            source_type=source_type,
            source_id=source_id,
            title=str(payload["title"]),
            snippet=str(payload.get("snippet") or ""),
            created_by=principal.user_id,
        )
        await add_timeline(
            self.db,
            case_id=case_id,
            tenant_id=principal.tenant_id,
            title=f"关联材料：{payload['title']}",
            detail=f"来源类型 {source_type}，来源 id {source_id}",
            actor=principal.name,
        )
        return material_item(row)

    # ------------------------------------------------------------------ 时间线（B-20）
    async def timeline(self, principal: Principal, case_id: str) -> dict[str, Any]:
        await self.get_row(principal, case_id)
        rows = await self.db.fetch_all(
            "SELECT * FROM case_timeline WHERE case_id = :cid ORDER BY at DESC, id DESC",
            {"cid": case_id},
        )
        return {"case_id": case_id, "items": [timeline_item(r) for r in rows]}

    # ------------------------------------------------------------------ 内部
    async def get_row(self, principal: Principal, case_id: str) -> dict[str, Any]:
        row = await self.db.fetch_one(
            "SELECT * FROM cases WHERE id = :cid AND tenant_id = :tid",
            {"cid": case_id, "tid": principal.tenant_id},
        )
        if row is None:
            raise not_found("case not found")
        return row

    async def _assert_source(self, principal: Principal, source_type: str, source_id: str) -> None:
        table = {"draft": "drafts", "contract": "contracts"}.get(source_type)
        if table is None:
            return
        row = await self.db.fetch_one(
            f"SELECT id FROM {table} WHERE id = :sid AND tenant_id = :tid",
            {"sid": source_id, "tid": principal.tenant_id},
        )
        if row is None:
            raise not_found(f"{source_type} not found")


__all__ = ["CaseService", "DEFAULT_STAGE", "DEFAULT_STATUS"]
