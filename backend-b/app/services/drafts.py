"""文书起草服务（B-07 ~ B-12；B-13 的归档写库走 `ArchiveService`）。"""

from __future__ import annotations

from typing import Any

from app.db import Database, dumps_list, loads_list, new_id, now_iso
from app.deps import Principal
from app.draft_llm import generate_draft_with_dashscope
from app.errors import not_found, validation_error
from app.services.common import draft_detail, draft_summary, safe_filename, word_count
from app.services.templates import build_draft_content
from app.settings import Settings


class DraftService:
    def __init__(self, db: Database, settings: Settings) -> None:
        self.db = db
        self.settings = settings

    # ------------------------------------------------------------------ 查询
    async def list(
        self,
        principal: Principal,
        *,
        case_id: str | None = None,
        doc_type: str | None = None,
    ) -> dict[str, Any]:
        where = ["d.tenant_id = :tenant_id"]
        params: dict[str, Any] = {"tenant_id": principal.tenant_id}
        if case_id:
            where.append("d.case_id = :case_id")
            params["case_id"] = case_id
        if doc_type:
            where.append("d.doc_type = :doc_type")
            params["doc_type"] = doc_type
        clause = " AND ".join(where)
        rows = await self.db.fetch_all(
            f"""
            SELECT d.*, s.name AS case_name
              FROM drafts d LEFT JOIN cases s ON s.id = d.case_id
             WHERE {clause}
             ORDER BY d.updated_at DESC, d.id DESC
            """,
            params,
        )
        items = [draft_summary(r, r.get("case_name")) for r in rows]
        return {"items": items, "total": len(items)}

    async def get(self, principal: Principal, draft_id: str) -> dict[str, Any]:
        row = await self.get_row(principal, draft_id)
        return draft_detail(row, row.get("case_name"))

    # ------------------------------------------------------------------ 新建（B-08）
    async def create(self, principal: Principal, payload: dict[str, Any]) -> dict[str, Any]:
        title = str(payload.get("title") or "").strip()
        if not title:
            raise validation_error(
                "文书标题不能为空", details={"field": "title", "reason": "required"}
            )
        case_id = payload.get("case_id") or None
        case = await self._case_of(principal, case_id) if case_id else None

        facts = str(payload.get("facts") or "")
        basis: list[str] = []
        doc_type = str(payload["doc_type"])
        draft_id = new_id("dr_")
        ts = now_iso()
        content = build_draft_content(
            doc_type=doc_type, title=title, facts=facts, basis=basis, case=case
        )
        await self.db.execute(
            """
            INSERT INTO drafts (id, tenant_id, title, doc_type, case_id, status, word_count,
                                facts, basis, content, archived_target_type, archived_target_id,
                                created_by, created_at, updated_at, case_doc_id, case_doc_name)
            VALUES (:id, :tenant_id, :title, :doc_type, :case_id, 'draft', :wc,
                    :facts, :basis, :content, NULL, NULL, :created_by, :ts, :ts,
                    :case_doc_id, :case_doc_name)
            """,
            {
                "id": draft_id,
                "tenant_id": principal.tenant_id,
                "title": title,
                "doc_type": doc_type,
                "case_id": case_id,
                "wc": word_count(content),
                "facts": facts,
                "basis": dumps_list(basis),
                "content": content,
                "created_by": principal.user_id,
                "ts": ts,
                "case_doc_id": (str(payload.get("case_doc_id") or "").strip() or None),
                "case_doc_name": (str(payload.get("case_doc_name") or "").strip() or None),
            },
        )
        return await self.get(principal, draft_id)

    # ------------------------------------------------------------------ 保存（B-10）
    async def save(self, principal: Principal, draft_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        row = await self.get_row(principal, draft_id)
        content = row.get("content") or ""
        facts = str(row.get("facts") or "")
        basis = loads_list(row.get("basis"))

        if payload.get("content") is not None:
            content = str(payload["content"])
        if payload.get("facts") is not None:
            facts = str(payload["facts"])
        if payload.get("basis") is not None:
            basis = [str(item) for item in payload["basis"]]

        await self.db.execute(
            """
            UPDATE drafts
               SET content = :content, facts = :facts, basis = :basis,
                   word_count = :wc, updated_at = :ts
             WHERE id = :id AND tenant_id = :tenant_id
            """,
            {
                "id": draft_id,
                "tenant_id": principal.tenant_id,
                "content": content,
                "facts": facts,
                "basis": dumps_list(basis),
                "wc": word_count(content),
                "ts": now_iso(),
            },
        )
        return await self.get(principal, draft_id)

    # ------------------------------------------------------------------ 生成框架（B-11）
    async def generate(
        self, principal: Principal, draft_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        row = await self.get_row(principal, draft_id)
        facts = str(payload.get("facts") if payload.get("facts") is not None else row.get("facts") or "")
        # 依据只保留"可核实"的条目：空白/纯空格视为未核实引用，直接丢弃（不写入正文也不落库）
        raw_basis = (
            [str(item) for item in payload["basis"]]
            if payload.get("basis") is not None
            else loads_list(row.get("basis"))
        )
        basis = [item.strip() for item in raw_basis if str(item).strip()]
        case = await self._case_of(principal, row.get("case_id")) if row.get("case_id") else None
        template = build_draft_content(
            doc_type=str(row["doc_type"]),
            title=str(row["title"]),
            facts=facts,
            basis=basis,
            case=case,
        )
        if self.settings.active_review_provider == "dashscope":
            generated = await generate_draft_with_dashscope(
                doc_type=str(row["doc_type"]),
                title=str(row["title"]),
                facts=facts,
                basis=basis,
                template=template,
                case_name=str((case or {}).get("name") or ""),
                settings=self.settings,
            )
            if generated:
                content = generated
                missing_basis = [item for item in basis if item not in content]
                if missing_basis:
                    content += "\n\n法律依据\n" + "\n".join(
                        f"{idx}. {item}" for idx, item in enumerate(missing_basis, start=1)
                    )
                if "[待补充]" not in content and (not facts.strip() or not basis):
                    content += "\n\n[待补充] 尚需补充经核实的事实或法律依据。"
            else:
                content = (
                    template
                    + f"\n\n【模型调用失败】{self.settings.review_model} 未返回内容；"
                    "以上为模板骨架，未生成正式文书，可稍后重试。"
                )
        else:
            content = (
                template
                + f"\n\n【模型未配置】未调用 {self.settings.review_model}；以上为模板骨架。"
            )
        await self.db.execute(
            """
            UPDATE drafts
               SET content = :content, facts = :facts, basis = :basis, status = 'generated',
                   word_count = :wc, updated_at = :ts
             WHERE id = :id AND tenant_id = :tenant_id
            """,
            {
                "id": draft_id,
                "tenant_id": principal.tenant_id,
                "content": content,
                "facts": facts,
                "basis": dumps_list(basis),
                "wc": word_count(content),
                "ts": now_iso(),
            },
        )
        return await self.get(principal, draft_id)

    # ------------------------------------------------------------------ 导出（B-12）
    async def export(self, principal: Principal, draft_id: str) -> dict[str, Any]:
        row = await self.get_row(principal, draft_id)
        filename = f"{safe_filename(row['title'], '文书')}.txt"
        return {
            "draft_id": draft_id,
            "filename": filename,
            "content_type": "text/plain",
            "content": str(row.get("content") or ""),
        }

    # ------------------------------------------------------------------ 删除
    async def delete(self, principal: Principal, draft_id: str) -> dict[str, Any]:
        """删除草稿文书（13.docx 第 11 条：草稿需提供「删除」操作）。

        先确认归属（`get_row` 会校验 tenant + 存在），再物理删除该行；
        `archive_links` 中已归档的历史记录保留（那是归档事实，不属于草稿本体）。
        """
        row = await self.get_row(principal, draft_id)
        await self.db.execute(
            "DELETE FROM drafts WHERE id = :did AND tenant_id = :tid",
            {"did": draft_id, "tid": principal.tenant_id},
        )
        return {"draft_id": draft_id, "deleted": True, "title": str(row.get("title") or "")}

    # ------------------------------------------------------------------ 内部
    async def get_row(self, principal: Principal, draft_id: str) -> dict[str, Any]:
        row = await self.db.fetch_one(
            """
            SELECT d.*, s.name AS case_name
              FROM drafts d LEFT JOIN cases s ON s.id = d.case_id
             WHERE d.id = :did AND d.tenant_id = :tid
            """,
            {"did": draft_id, "tid": principal.tenant_id},
        )
        if row is None:
            raise not_found("draft not found")
        return row

    async def _case_of(self, principal: Principal, case_id: str) -> dict[str, Any]:
        row = await self.db.fetch_one(
            "SELECT * FROM cases WHERE id = :cid AND tenant_id = :tid",
            {"cid": case_id, "tid": principal.tenant_id},
        )
        if row is None:
            raise not_found("case not found")
        return row


__all__ = ["DraftService"]
