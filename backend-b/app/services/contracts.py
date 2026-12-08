"""合同审查服务（B-01 ~ B-05；B-06 的归档写库走 `ArchiveService`）。"""

from __future__ import annotations

import hashlib
import re
from html import unescape as html_unescape
from pathlib import Path
from typing import Any

from app.db import Database, new_id, now_iso, dumps_list, loads_list, storage_root
from app.deps import Principal
from app.errors import conflict, not_found, validation_error
from app.review_llm import review_with_dashscope
from app.services.activity import add_material, add_timeline
from app.services.common import (
    RISK_ORDER,
    analyse_contract_text,
    clause_item,
    contract_summary,
    risk_counts,
    safe_filename,
    worst_risk,
)
from app.settings import Settings

SUPPORTED_EXTS: tuple[str, ...] = (".txt", ".md", ".markdown", ".html", ".htm", ".docx", ".pdf")


class ContractService:
    def __init__(self, db: Database, settings: Settings) -> None:
        self.db = db
        self.settings = settings

    # ------------------------------------------------------------------ 查询
    async def list(
        self,
        principal: Principal,
        *,
        status: str | None = None,
        keyword: str | None = None,
        page: int = 1,
        size: int = 20,
    ) -> dict[str, Any]:
        where = ["c.tenant_id = :tenant_id"]
        params: dict[str, Any] = {"tenant_id": principal.tenant_id}
        if status:
            where.append("c.status = :status")
            params["status"] = status
        if keyword:
            where.append("LOWER(c.name) LIKE :kw")
            params["kw"] = f"%{keyword.lower()}%"
        clause = " AND ".join(where)

        total = await self.db.scalar(
            f"SELECT COUNT(*) FROM contracts c WHERE {clause}", params
        )
        params.update({"limit": size, "offset": (page - 1) * size})
        rows = await self.db.fetch_all(
            f"""
            SELECT c.*, s.name AS case_name
              FROM contracts c LEFT JOIN cases s ON s.id = c.case_id
             WHERE {clause}
             ORDER BY c.created_at DESC, c.id DESC
             LIMIT :limit OFFSET :offset
            """,
            params,
        )
        items = [contract_summary(r, r.get("case_name")) for r in rows]
        return {"items": items, "total": int(total or 0)}

    async def detail(self, principal: Principal, contract_id: str) -> dict[str, Any]:
        row = await self._row(principal, contract_id)
        return await self._detail_of(row)

    async def clauses(self, principal: Principal, contract_id: str) -> dict[str, Any]:
        await self._row(principal, contract_id)
        rows = await self.db.fetch_all(
            "SELECT * FROM contract_clauses WHERE contract_id = :cid ORDER BY seq",
            {"cid": contract_id},
        )
        items = [clause_item(r) for r in rows]
        return {"contract_id": contract_id, "items": items, "total": len(items)}

    async def report(self, principal: Principal, contract_id: str) -> dict[str, Any]:
        """审查报告视图：与详情同构，风险分布与重点条款来自同一次审查结果。"""
        row = await self._row(principal, contract_id)
        data = await self._detail_of(row)
        levels = await self._clause_levels(contract_id)
        data["risk_distribution"] = risk_counts(levels)
        data["risk_level"] = worst_risk(levels) if levels else data["risk_level"]
        return data

    # ------------------------------------------------------------------ 上传（B-02）
    async def upload(
        self,
        principal: Principal,
        *,
        name: str,
        data: bytes,
        case_id: str | None = None,
    ) -> dict[str, Any]:
        safe_name = safe_filename(name, "未命名合同")
        ext = Path(safe_name).suffix.lower()
        if ext not in SUPPORTED_EXTS:
            raise validation_error(
                f"不支持的合同格式 {ext or '(无扩展名)'}，仅支持 txt/md/html/docx/pdf",
                details={"field": "name", "reason": f"unsupported_extension:{ext or ''}"},
            )
        if not data:
            raise validation_error(
                "上传内容为空", details={"field": "file", "reason": "empty"}
            )
        if len(data) > self.settings.max_upload_bytes:
            limit_mb = self.settings.max_upload_bytes // (1024 * 1024)
            raise validation_error(
                f"文件超过大小上限 {limit_mb}MB",
                details={
                    "field": "file",
                    "reason": f"size_exceeds:{len(data)}>{self.settings.max_upload_bytes}",
                },
            )
        if case_id:
            await self._require_case(principal, case_id)

        sha256 = hashlib.sha256(data).hexdigest()
        duplicate = await self.db.fetch_one(
            "SELECT id, name FROM contracts WHERE tenant_id = :t AND sha256 = :sha",
            {"t": principal.tenant_id, "sha": sha256},
        )
        if duplicate is not None:
            raise conflict(
                "该合同已上传（内容指纹相同）",
                details={"contract_id": duplicate["id"], "name": duplicate["name"]},
            )

        text = _decode_text(data, ext)
        # 13.docx 第 3 条：抽不到可读正文时，必须如实说「未提取到正文」，
        # 不能拿空文本走规则引擎（那会凭空生成风险条款，也是另一种脏数据）。
        if not text.strip():
            analysis: dict[str, Any] = {
                "clauses": [],
                "risk_level": "low",
                "risk_distribution": {"high": 0, "medium": 0, "low": 0},
                "amount": None,
                "parties": [],
                "summary": "未提取到可读正文（该文件可能是扫描件或加密文档）",
            }
            text = ""
        else:
            analysis = analyse_contract_text(text)
        if text and self.settings.active_review_provider == "dashscope":
            remote_clauses = await review_with_dashscope(text, self.settings)
            if remote_clauses:
                analysis["clauses"] = remote_clauses
                analysis["risk_level"] = worst_risk(
                    [str(item["risk_level"]) for item in remote_clauses]
                )
                analysis["risk_distribution"] = risk_counts(
                    [str(item["risk_level"]) for item in remote_clauses]
                )
                # 摘要只放业务内容：模型供应商（DashScope 等）属于技术细节，不进用户可见文案；
                # 截断放宽到 200 字，避免句子被砍半。
                analysis["summary"] = analysis["summary"][:200]
            else:
                # 兜底路径必须如实标注"未经模型复核"，与模型审查结果区分开
                analysis["summary"] = f"（规则审查，未经模型复核）{analysis['summary'][:200]}"
        contract_id = new_id("ct_")
        ts = now_iso()
        target_dir = storage_root(self.settings) / "contracts"
        target_dir.mkdir(parents=True, exist_ok=True)
        path = target_dir / f"{contract_id}{ext}"
        path.write_bytes(data)

        clauses = analysis["clauses"]
        await self.db.execute(
            """
            INSERT INTO contracts (id, tenant_id, name, status, risk_level, risk_count, parties,
                                   amount, clauses_count, case_id, file_name, storage_path, sha256,
                                   size, doc_type, summary, created_by, created_at, updated_at)
            VALUES (:id, :tenant_id, :name, 'completed', :risk_level, :risk_count, :parties,
                    :amount, :clauses_count, :case_id, :file_name, :storage_path, :sha256,
                    :size, '合同', :summary, :created_by, :ts, :ts)
            """,
            {
                "id": contract_id,
                "tenant_id": principal.tenant_id,
                "name": safe_name,
                "risk_level": analysis["risk_level"],
                "risk_count": len(clauses),
                "parties": dumps_list(analysis["parties"]),
                "amount": analysis["amount"],
                "clauses_count": len(clauses),
                "case_id": case_id,
                "file_name": safe_name,
                "storage_path": str(path),
                "sha256": sha256,
                "size": len(data),
                "summary": analysis["summary"],
                "created_by": principal.user_id,
                "ts": ts,
            },
        )
        for item in clauses:
            await self.db.execute(
                """
                INSERT INTO contract_clauses (id, contract_id, seq, location, risk_level,
                                              issue, suggestion, created_at, updated_at)
                VALUES (:id, :contract_id, :seq, :location, :risk_level, :issue, :suggestion, :ts, :ts)
                """,
                {
                    "id": new_id("cl_"),
                    "contract_id": contract_id,
                    "seq": item["seq"],
                    "location": item["location"],
                    "risk_level": item["risk_level"],
                    "issue": item["issue"],
                    "suggestion": item["suggestion"],
                    "ts": ts,
                },
            )
        await self.db.execute(
            """
            INSERT INTO b_task_runs (task_id, tenant_id, task_type, status, attempt, max_attempts,
                                     resource_id, idempotency_key, lease_holder, last_error,
                                     scheduled_at, started_at, finished_at, created_at, updated_at)
            VALUES (:task_id, :tenant_id, 'contract:review', 'succeeded', 1, 3,
                    :resource_id, :idem, NULL, NULL, :ts, :ts, :ts, :ts, :ts)
            """,
            {
                "task_id": new_id("btask_"),
                "tenant_id": principal.tenant_id,
                "resource_id": contract_id,
                "idem": f"review:{contract_id}",
                "ts": ts,
            },
        )
        if case_id:
            await add_material(
                self.db,
                case_id=case_id,
                tenant_id=principal.tenant_id,
                source_type="contract",
                source_id=contract_id,
                title=f"合同审查 · {safe_name}",
                snippet=(
                    f"审查完成：{len(clauses)} 条风险条款，整体风险 "
                    f"{analysis['risk_level']}；{analysis['summary'][:80]}"
                ),
                created_by=principal.user_id,
            )
            await add_timeline(
                self.db,
                case_id=case_id,
                tenant_id=principal.tenant_id,
                title=f"关联合同审查：{safe_name}",
                detail=f"风险条款 {len(clauses)} 条，风险等级 {analysis['risk_level']}",
                actor=principal.name,
            )
        return await self.detail(principal, contract_id)

    # ------------------------------------------------------------------ 内部
    async def _row(self, principal: Principal, contract_id: str) -> dict[str, Any]:
        row = await self.db.fetch_one(
            """
            SELECT c.*, s.name AS case_name
              FROM contracts c LEFT JOIN cases s ON s.id = c.case_id
             WHERE c.id = :cid AND c.tenant_id = :tid
            """,
            {"cid": contract_id, "tid": principal.tenant_id},
        )
        if row is None:
            raise not_found("contract not found")
        return row

    async def _clause_levels(self, contract_id: str) -> list[str]:
        rows = await self.db.fetch_all(
            "SELECT risk_level FROM contract_clauses WHERE contract_id = :cid",
            {"cid": contract_id},
        )
        return [str(r["risk_level"]) for r in rows]

    async def _detail_of(self, row: dict[str, Any]) -> dict[str, Any]:
        contract_id = str(row["id"])
        levels = await self._clause_levels(contract_id)
        task = await self.db.fetch_one(
            """
            SELECT task_id, status, attempt FROM b_task_runs
             WHERE resource_id = :rid AND task_type = 'contract:review'
             ORDER BY created_at DESC, task_id DESC LIMIT 1
            """,
            {"rid": contract_id},
        )
        data = contract_summary(row, row.get("case_name"))
        data.update(
            {
                "parties": loads_list(row.get("parties")),
                "amount": float(row["amount"]) if row.get("amount") is not None else None,
                "clauses_count": len(levels),
                "risk_distribution": risk_counts(levels),
                "summary": str(row.get("summary") or ""),
                "review_task": (
                    {
                        "task_id": str(task["task_id"]),
                        "status": str(task["status"]),
                        "attempt": int(task.get("attempt") or 0),
                    }
                    if task
                    else None
                ),
            }
        )
        # 风险等级与条款实时一致（条款被删改时不会留下过期等级）
        data["risk_level"] = worst_risk(levels) if levels else str(row["risk_level"])
        data["risk_count"] = len(levels)
        return data

    async def _require_case(self, principal: Principal, case_id: str) -> dict[str, Any]:
        row = await self.db.fetch_one(
            "SELECT * FROM cases WHERE id = :cid AND tenant_id = :tid",
            {"cid": case_id, "tid": principal.tenant_id},
        )
        if row is None:
            raise not_found("case not found")
        return row


def _looks_like_garbage(text: str) -> bool:
    """判断一段文本是否是「二进制被当文本读」产生的垃圾。

    判定依据：可打印字符之外、以及常见的二进制残留特征（PK 头、Content_Types、
    .xml 片段、大量非中文非 ASCII 高位字节）。宁可判定为垃圾（返回空），
    也不要把它塞进摘要里给用户看。
    """
    if not text.strip():
        return True
    probe = text[:2000]
    head = probe.lstrip()
    if head.startswith("PK") or "Content_Types" in probe or "[Content_Types].xml" in probe:
        return True
    bad = sum(1 for ch in probe if not (ch.isprintable() or ch in "\n\t"))
    if bad / max(1, len(probe)) > 0.05:
        return True
    # 中文/英文/数字/常用标点之外的高位字符占比过高，说明是错编码
    weird = sum(
        1 for ch in probe
        if ord(ch) > 0x2E80 and not ("\u4e00" <= ch <= "\u9fff") and not ("\u3000" <= ch <= "\u303f")
        and not ("\uff00" <= ch <= "\uffef")
    )
    return weird / max(1, len(probe)) > 0.30


def _docx_text(data: bytes) -> str:
    """docx = zip，正文在 word/document.xml；按段落抽取纯文本。"""
    import io
    import zipfile

    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            raw = zf.read("word/document.xml")
    except Exception:
        return ""
    xml = raw.decode("utf-8", errors="ignore")
    # 段落 / 换行 / 制表位 → 对应空白，避免整篇粘成一行
    xml = xml.replace("</w:p>", "\n").replace("<w:br/>", "\n").replace("<w:br />", "\n")
    xml = xml.replace("<w:tab/>", "\t").replace("<w:tab />", "\t")
    # 先剥标签、再反转义、再剥一次：有文档把标记当文本存（&lt;w:…&gt;），
    # 只剥一次会把这些"标签文本"漏进正文。
    text = re.sub(r"<[^>]+>", "", xml)
    text = html_unescape(text)
    text = re.sub(r"<[^>]+>", "", text)
    return _normalize_text(text)


def _pdf_text(data: bytes) -> str:
    """pdf：优先 pdfminer.six；不可用时返回空串（不猜）。"""
    try:
        from pdfminer.high_level import extract_text  # type: ignore
        import io as _io

        text = extract_text(_io.BytesIO(data)) or ""
        return _normalize_text(text)
    except Exception:
        return ""


def _normalize_text(text: str) -> str:
    lines = [ln.strip() for ln in text.replace("\r", "\n").split("\n")]
    return "\n".join(ln for ln in lines if ln)


def _decode_text(data: bytes, ext: str) -> str:
    """把上传的合同字节解成**可读正文**。

    13.docx 第 3 条：合同摘要出现乱码（`PKu]38J[Content_Types].xml…`）。
    根因是旧实现对 docx/pdf 直接按 utf-8 解码二进制，压缩包内容被当正文，
    摘要自然成了乱码。现在按容器格式真实抽取文本；抽不到就返回空串，
    由上层明确提示「未提取到可读正文」，绝不把二进制喂给摘要。
    """
    if ext == ".docx":
        body = _docx_text(data)
        return "" if _looks_like_garbage(body) else body
    if ext == ".pdf":
        body = _pdf_text(data)
        return "" if _looks_like_garbage(body) else body
    for encoding in ("utf-8", "gb18030", "latin-1"):
        try:
            decoded = data.decode(encoding)
        except UnicodeDecodeError:
            continue
        if _looks_like_garbage(decoded):
            continue
        return decoded
    return ""


__all__ = ["SUPPORTED_EXTS", "ContractService"]
