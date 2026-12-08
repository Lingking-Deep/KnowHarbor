"""归档交接服务（B-06 合同审查报告归档 / B-13 文书归档）。

`target=space` 的时序（与 A 的接收接口对齐）：

```
B 客户端 → B: POST /api/v1/drafts/{id}/archive {target: "space", target_id: "3"}
B → A:      POST /api/v1/spaces/3/documents?name=<title>-<id>.txt&doc_type=文书
            Content-Type: application/octet-stream    body = 文书 UTF-8 字节
A → B:      201 {code:0,data:{document:{document_id:...}}}
            （内容指纹重复时 A 回 409，detail.document_id 为已有 id → 按“已归档”处理）
B:          GET /api/v1/drafts/{id}（本包内部重读，取 content / word_count）
B:          写 archive_links 一条“归档链接”记录（document_id 可查询）
B → 客户端: 201 ArchiveResult
```

`target=case` 不跨服务：只在 B 侧写案件材料、归档链接与时间线。
"""

from __future__ import annotations

from typing import Any

from app.a_client import AArchiveClient
from app.db import Database, new_id, now_iso
from app.deps import Principal
from app.errors import conflict, forbidden, not_found, service_unavailable, unauthorized, validation_error
from app.services.activity import add_material, add_timeline
from app.services.common import word_count
from app.settings import Settings


class ArchiveService:
    def __init__(self, db: Database, settings: Settings, a_client: AArchiveClient) -> None:
        self.db = db
        self.settings = settings
        self.a_client = a_client

    # ------------------------------------------------------------------ B-06
    async def archive_contract(
        self,
        principal: Principal,
        contract_id: str,
        *,
        case_id: str,
        note: str | None = None,
    ) -> dict[str, Any]:
        contract = await self.db.fetch_one(
            "SELECT * FROM contracts WHERE id = :cid AND tenant_id = :tid",
            {"cid": contract_id, "tid": principal.tenant_id},
        )
        if contract is None:
            raise not_found("contract not found")
        case = await self._require_case(principal, case_id)
        await self._assert_link_absent("contract", contract_id, "case", case_id)

        levels = [
            str(r["risk_level"])
            for r in await self.db.fetch_all(
                "SELECT risk_level FROM contract_clauses WHERE contract_id = :cid",
                {"cid": contract_id},
            )
        ]
        snippet = (
            f"审查结论：共 {len(levels)} 条风险条款"
            f"（高 {levels.count('high')} / 中 {levels.count('medium')} / 低 {levels.count('low')}）"
        )
        if note:
            snippet = f"{snippet}；备注：{note}"
        material = await add_material(
            self.db,
            case_id=case_id,
            tenant_id=principal.tenant_id,
            source_type="contract",
            source_id=contract_id,
            title=f"审查报告 · {contract['name']}",
            snippet=snippet,
            created_by=principal.user_id,
        )
        ts = now_iso()
        await self._insert_link(
            principal,
            source_kind="contract",
            source_id=contract_id,
            target_type="case",
            target_id=case_id,
            document_id=None,
            doc_name=f"审查报告 · {contract['name']}",
            words=0,
            archived_at=ts,
        )
        await add_timeline(
            self.db,
            case_id=case_id,
            tenant_id=principal.tenant_id,
            title=f"归档审查报告：{contract['name']}",
            detail=str(case["name"]),
            actor=principal.name,
            at=ts,
        )
        return {
            "target_type": "case",
            "target_id": case_id,
            "archived_id": str(material["id"]),
            "archived_at": ts,
        }

    # ------------------------------------------------------------------ B-13
    async def archive_draft(
        self,
        principal: Principal,
        *,
        token: str,
        draft_id: str,
        target: str,
        target_id: str,
    ) -> dict[str, Any]:
        draft = await self.db.fetch_one(
            """
            SELECT d.*, s.name AS case_name
              FROM drafts d LEFT JOIN cases s ON s.id = d.case_id
             WHERE d.id = :did AND d.tenant_id = :tid
            """,
            {"did": draft_id, "tid": principal.tenant_id},
        )
        if draft is None:
            raise not_found("draft not found")

        if target == "case":
            return await self._archive_draft_to_case(principal, draft, case_id=str(target_id))
        if target != "space":
            raise validation_error(
                "target 只能是 space 或 case",
                details={"field": "target", "reason": "must_be_space_or_case"},
            )

        # 2026-12-07 修复：A 侧知识空间 id 是字符串（如 kb_law_demo），
        # 这里原来强制 `_as_int`，导致「归档到知识空间」在 UI 上必定 422。
        # 现在接受任意非空串：整数照旧走（历史行为），字符串也直接透传给 A 的上传接口。
        space_id = _as_space_id(target_id)
        await self._assert_link_absent("draft", draft_id, "space", str(space_id))

        content = str(draft.get("content") or "")
        if not content.strip():
            raise validation_error(
                "文书内容为空，无法归档到知识空间",
                details={"field": "content", "reason": "empty"},
            )

        name = _archive_name(str(draft["title"]), draft_id)
        payload = content.encode("utf-8")
        response = await self.a_client.upload_document(
            space_id=space_id, name=name, data=payload, token=token
        )

        if response.status_code == 201:
            document_id = response.document_id()
            if not document_id:
                raise service_unavailable(
                    "后端 A 返回 201 但未提供 document_id", details={"body": response.body}
                )
        elif response.status_code == 409:
            document_id = response.conflict_document_id() or await self._lookup_document_id(
                space_id=space_id, name=name, token=token
            )
            if not document_id:
                raise conflict(
                    "该内容在目标知识空间中已存在，但未能定位已有 document_id",
                    details={"name": name},
                )
        elif response.status_code == 401:
            raise unauthorized("后端 A 拒绝了当前令牌，无法完成归档")
        elif response.status_code == 403:
            raise forbidden("后端 A 判定当前用户无该知识空间的写入权限")
        elif response.status_code == 404:
            raise not_found("知识空间不存在或当前用户无权访问")
        else:
            raise service_unavailable(
                "后端 A 归档接口返回异常状态",
                details={"status_code": response.status_code, "body": response.body},
            )

        # 交接第 3 步：重读本包文书（等价 GET /drafts/{draft_id}）后再落“归档链接”
        refreshed = await self.db.fetch_one(
            "SELECT * FROM drafts WHERE id = :did AND tenant_id = :tid",
            {"did": draft_id, "tid": principal.tenant_id},
        )
        if refreshed is None:  # pragma: no cover - 归档过程中被删除
            raise not_found("draft not found")
        words = word_count(refreshed.get("content"))

        ts = now_iso()
        await self._insert_link(
            principal,
            source_kind="draft",
            source_id=draft_id,
            target_type="space",
            target_id=str(space_id),
            document_id=document_id,
            doc_name=name,
            words=words,
            archived_at=ts,
        )
        await self.db.execute(
            """
            UPDATE drafts
               SET status = 'archived', archived_target_type = 'space',
                   archived_target_id = :target_id, word_count = :wc, updated_at = :ts
             WHERE id = :id AND tenant_id = :tenant_id
            """,
            {
                "target_id": str(space_id),
                "wc": words,
                "ts": ts,
                "id": draft_id,
                "tenant_id": principal.tenant_id,
            },
        )
        return {
            "target_type": "space",
            "target_id": str(space_id),
            "archived_id": document_id,
            "archived_at": ts,
        }

    # ------------------------------------------------------------------ 内部
    async def _archive_draft_to_case(
        self, principal: Principal, draft: dict[str, Any], *, case_id: str
    ) -> dict[str, Any]:
        draft_id = str(draft["id"])
        case = await self._require_case(principal, case_id)
        await self._assert_link_absent("draft", draft_id, "case", case_id)
        content = str(draft.get("content") or "")
        material = await add_material(
            self.db,
            case_id=case_id,
            tenant_id=principal.tenant_id,
            source_type="draft",
            source_id=draft_id,
            title=f"文书归档 · {draft['title']}",
            snippet=content[:200],
            created_by=principal.user_id,
        )
        ts = now_iso()
        await self._insert_link(
            principal,
            source_kind="draft",
            source_id=draft_id,
            target_type="case",
            target_id=case_id,
            document_id=None,
            doc_name=str(draft["title"]),
            words=word_count(content),
            archived_at=ts,
        )
        await self.db.execute(
            """
            UPDATE drafts
               SET status = 'archived', archived_target_type = 'case',
                   archived_target_id = :target_id, updated_at = :ts
             WHERE id = :id AND tenant_id = :tenant_id
            """,
            {
                "target_id": case_id,
                "ts": ts,
                "id": draft_id,
                "tenant_id": principal.tenant_id,
            },
        )
        await add_timeline(
            self.db,
            case_id=case_id,
            tenant_id=principal.tenant_id,
            title=f"归档文书：{draft['title']}",
            detail=str(case["name"]),
            actor=principal.name,
            at=ts,
        )
        return {
            "target_type": "case",
            "target_id": case_id,
            "archived_id": str(material["id"]),
            "archived_at": ts,
        }

    async def _require_case(self, principal: Principal, case_id: str) -> dict[str, Any]:
        row = await self.db.fetch_one(
            "SELECT * FROM cases WHERE id = :cid AND tenant_id = :tid",
            {"cid": case_id, "tid": principal.tenant_id},
        )
        if row is None:
            raise not_found("case not found")
        return row

    async def _assert_link_absent(
        self, source_kind: str, source_id: str, target_type: str, target_id: str
    ) -> None:
        existing = await self.db.fetch_one(
            """
            SELECT * FROM archive_links
             WHERE source_kind = :sk AND source_id = :sid
               AND target_type = :tt AND target_id = :tid
            """,
            {"sk": source_kind, "sid": source_id, "tt": target_type, "tid": target_id},
        )
        if existing is not None:
            # detail.archived_id 必须与首次成功响应的 `archived_id` **同语义**：
            # - target=space：归档文档 id（document_id）
            # - target=case ：案件材料 id（case_materials.id）
            # 早期实现直接回 archive_links.id（arc_...），同一个字段两种含义，
            # 客户端拿 409 的 detail 无法定位已存在的材料 —— 已改为回查真实 id。
            archived_id: str | None
            if target_type == "case":
                material = await self.db.fetch_one(
                    """
                    SELECT id FROM case_materials
                     WHERE case_id = :cid AND source_type = :st AND source_id = :sid
                     ORDER BY created_at DESC, id DESC LIMIT 1
                    """,
                    {"cid": target_id, "st": source_kind, "sid": source_id},
                )
                archived_id = str(material["id"]) if material else None
            else:
                archived_id = existing.get("document_id")
            raise conflict(
                "已归档到该目标，无需重复归档",
                details={
                    "archived_id": archived_id or existing.get("document_id") or existing["id"],
                    "document_id": existing.get("document_id"),
                    "target_type": target_type,
                    "target_id": target_id,
                    "archived_at": existing.get("archived_at"),
                },
            )

    async def _insert_link(
        self,
        principal: Principal,
        *,
        source_kind: str,
        source_id: str,
        target_type: str,
        target_id: str,
        document_id: str | None,
        doc_name: str,
        words: int,
        archived_at: str,
    ) -> None:
        await self.db.execute(
            """
            INSERT INTO archive_links (id, tenant_id, source_kind, source_id, target_type,
                                       target_id, document_id, doc_name, word_count, status,
                                       archived_at, created_at, updated_at)
            VALUES (:id, :tenant_id, :source_kind, :source_id, :target_type, :target_id,
                    :document_id, :doc_name, :word_count, 'archived', :archived_at, :ts, :ts)
            """,
            {
                "id": new_id("arc_"),
                "tenant_id": principal.tenant_id,
                "source_kind": source_kind,
                "source_id": source_id,
                "target_type": target_type,
                "target_id": target_id,
                "document_id": document_id,
                "doc_name": doc_name,
                "word_count": words,
                "archived_at": archived_at,
                "ts": now_iso(),
            },
        )

    async def _lookup_document_id(self, *, space_id: int, name: str, token: str) -> str | None:
        """409 且未带 document_id 时，回查 A 的空间详情按文件名定位。"""
        detail = await self.a_client.space_documents(space_id=space_id, token=token)
        if detail.status_code != 200:
            return None
        for item in detail.document_names():
            if item["name"] == name:
                return item["document_id"]
        return None


def _as_int(raw: str, message: str) -> int:
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError) as exc:
        raise validation_error(
            message, details={"field": "target_id", "reason": "must_be_integer"}
        ) from exc


def _as_space_id(raw: Any) -> int | str:
    """知识空间 id 归一：纯数字按整数（兼容旧调用），否则按字符串（A 侧实际用的是 kb_xxx）。"""
    text = str(raw).strip()
    if not text:
        raise validation_error(
            "target_id 不能为空", details={"field": "target_id", "reason": "empty"}
        )
    try:
        return int(text)
    except ValueError:
        return text


def _archive_name(title: str, draft_id: str) -> str:
    """A 侧接收接口按扩展名判格式，归档名统一为 `<标题>-<短id>.txt`。"""
    clean = "".join(ch for ch in title if ch not in '\\/:*?"<>|').strip() or "文书"
    return f"{clean[:60]}-{draft_id}.txt"


__all__ = ["ArchiveService"]
