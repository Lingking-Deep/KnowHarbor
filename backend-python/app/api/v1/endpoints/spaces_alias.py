# -*- coding: utf-8 -*-
"""契约别名层：前端用 `spaces` / `documents`，后端实现用 `knowledge-bases` / `knowledge`。

背景（2026-12-07 冒烟修复）
--------------------------
前端 `frontend-vue/src/api/spaces.ts` 严格按合并契约调用 A-02 ～ A-08：

    A-02 GET    /api/v1/spaces
    A-03 GET    /api/v1/spaces/{space_id}
    A-04 GET    /api/v1/spaces/{space_id}/members
    A-05 POST   /api/v1/spaces/{space_id}/documents      （原始字节 + query name）
    A-06 GET    /api/v1/documents/{document_id}
    A-07 GET    /api/v1/documents/{document_id}/parse-status
    A-08 POST   /api/v1/documents/{document_id}/reparse

而 Python 侧实现叫 `/api/v1/knowledge-bases/...`，路径与返回结构都不同，
导致知识空间 / 知识收集两页一进来就 404。

本模块只做「契约 -> 现库」的适配：数据全部真实查询 `knowledge_bases` /
`knowledges` / `kb_members` / `chunks`，上传真实落盘并写 `knowledges` 行。
解析状态保持 pending（后续由解析引擎推进），不伪造"已完成"。
"""

from __future__ import annotations

import json
import time
import uuid
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse

from app.core.exceptions import forbidden, not_found
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_session
from app.middleware.auth import AuthPrincipal, get_principal
# 为设置项「解析引擎 / 存储引擎」生效而改（SETTINGS_FULL_TASK §3.7）
from app.services import chunk_service, embedding_service, parse_service
from app.services import settings_store as store

router = APIRouter(tags=["空间 / 文档（契约别名）"])

# 与后端 A 其他上传共用同一个本地存储根
_STORE_ROOT = Path(r"D:\知港系统\backend-python\data\uploads")


def _status_of(raw: Any) -> str:
    """后端 parse_status -> 前端 DocStatus。"""
    v = str(raw or "").lower()
    if v in ("parsed", "ready", "completed", "success"):
        return "parsed"
    if v in ("parsing", "processing", "running"):
        return "parsing"
    if v in ("failed", "error"):
        return "failed"
    return "pending"


def _doc_model(row: Any, chunk_count: int = 0) -> dict[str, Any]:
    name = row["title"] or row["file_name"] or "(未命名)"
    ext = (row["file_type"] or "")
    if ext and not ext.startswith("."):
        ext = "." + ext
    if not ext and "." in name:
        ext = "." + name.rsplit(".", 1)[-1].lower()
    return {
        "document_id": row["id"],
        "space_id": row["knowledge_base_id"],
        "name": name,
        "doc_type": row["type"] or "document",
        "ext": ext,
        "size": int(row["file_size"] or 0),
        "sha256": row["file_hash"] or "",
        "status": _status_of(row["parse_status"]),
        "parser": None,
        "attempt": 1,
        "max_attempts": 3,
        "chunk_count": chunk_count,
        "error": row["error_message"],
        "created_at": row["created_at"].isoformat() if row["created_at"] else "",
        "updated_at": row["updated_at"].isoformat() if row["updated_at"] else "",
        "parsed_at": row["processed_at"].isoformat() if row["processed_at"] else None,
    }


async def _count_chunks(session: AsyncSession, knowledge_id: str) -> int:
    try:
        return int(
            (await session.execute(
                text("SELECT count(*) FROM chunks WHERE knowledge_id = :k AND deleted_at IS NULL"),
                {"k": knowledge_id},
            )).scalar_one() or 0
        )
    except Exception:
        try:
            await session.rollback()
        except Exception:
            pass
        return 0


# -------------------------------------------------- 为设置项生效而加的解析链路（§3.7）

def _require_upload_role(principal: AuthPrincipal) -> None:
    """上传/写操作的角色门禁（13.docx 第 8 条）。

    产品要求有两个账号：一个**仅查看**（viewer），一个**可上传 + 审阅**（contributor）。
    因此 viewer 必须只读：上传、重解析、删除一律 403，而不是像以前那样只要环境
    开关打开就谁都能写。
    """
    role = (getattr(principal, "role", "") or "").lower()
    if role in ("viewer", "readonly", "read"):
        raise forbidden("查看权限账号不能执行上传 / 重解析 / 删除等写操作")


async def _storage_enabled(session: AsyncSession, tenant_id: int) -> tuple[bool, str]:
    """存储引擎是否可用。`disabled` 时必须让上传返回**明确错误**，而不是 500。"""
    try:
        row = (
            await session.execute(
                text(
                    "SELECT status FROM storage_backends WHERE tenant_id = :tid "
                    "AND deleted_at IS NULL ORDER BY created_at ASC LIMIT 1"
                ),
                {"tid": tenant_id},
            )
        ).first()
    except Exception:
        return True, ""
    if row is None:
        return True, ""
    if str(row[0] or "running").lower() != "running":
        return False, "存储引擎已停用（设置 → 解析引擎 → 存储引擎）"
    return True, ""


async def _storage_root(session: AsyncSession, tenant_id: int) -> Path:
    """上传落盘根目录：以 `storage_backends.config.root` 为准，缺失则用模块默认值。

    设置里改了根目录就必须真的落到新目录，否则这个参数就是纯装饰。
    """
    try:
        row = (
            await session.execute(
                text(
                    "SELECT config FROM storage_backends WHERE tenant_id = :tid "
                    "AND deleted_at IS NULL ORDER BY created_at ASC LIMIT 1"
                ),
                {"tid": tenant_id},
            )
        ).first()
    except Exception:
        return _STORE_ROOT
    if not row or not isinstance(row[0], dict):
        return _STORE_ROOT
    raw = str(row[0].get("root") or "").strip()
    if not raw:
        return _STORE_ROOT
    candidate = Path(raw)
    return candidate if candidate.is_absolute() else _STORE_ROOT


async def _run_parse_pipeline(
    session: AsyncSession, tenant_id: int, knowledge_id: str, space_id: str, file_path: str
) -> dict[str, Any]:
    """按**当前默认解析引擎**解析 → 分片 → 向量化 → 写 chunks。

    全同步执行（演示规模），失败写 `parse_status='failed'` + `error_message`，
    绝不吞异常、绝不假装成功。
    """
    await store.ensure_schema(session)
    parser = await store.default_parser(session)
    if parser is None:
        await _mark_parse_failed(session, knowledge_id, "没有可用的解析引擎，请先在设置中启用一个")
        return {"status": "failed", "chunks": 0, "parser": None}

    parser_id = str(parser["id"])
    path = Path(file_path)
    if not path.exists():
        await _mark_parse_failed(session, knowledge_id, f"源文件不存在：{file_path}")
        return {"status": "failed", "chunks": 0, "parser": parser_id}

    try:
        blocks = parse_service.parse_to_blocks(path, parser_id)
    except parse_service.ParseError as exc:
        await _mark_parse_failed(session, knowledge_id, str(exc)[:480])
        return {"status": "failed", "chunks": 0, "parser": parser_id}
    except Exception as exc:  # noqa: BLE001 - 解析异常必须落库为失败，不冒泡成 500
        await _mark_parse_failed(session, knowledge_id, f"解析异常：{str(exc)[:460]}")
        return {"status": "failed", "chunks": 0, "parser": parser_id}

    pieces = chunk_service.split_blocks(blocks)
    if not pieces:
        await _mark_parse_failed(session, knowledge_id, "解析结果为空（文件无有效文本）")
        return {"status": "failed", "chunks": 0, "parser": parser_id}

    cfg = await store.merged(session, store.KEY_DEFAULTS, store.DEFAULTS_DEFAULT)
    # 为设置项「默认 Embedding」生效而改（WORKBUDDY_NEXT_R2 P2）：
    # 原来这里只读 settings.vector.dim，模型名写死 text-embedding-v3。
    emb_model, emb_dim, emb_source = await store.embedding_target(session)
    vectors = await embedding_service.embed_texts(
        [str(p["content"]) for p in pieces], model=emb_model, dim=emb_dim
    )

    # 重解析时先清掉本文档旧分片（只动本文档，不碰其它文档的 7 条演示 chunk）
    await session.execute(
        text("DELETE FROM chunks WHERE knowledge_id = :k AND tenant_id = :tid"),
        {"k": knowledge_id, "tid": tenant_id},
    )
    for piece, vector in zip(pieces, vectors):
        await session.execute(
            text(
                "INSERT INTO chunks (id, tenant_id, knowledge_base_id, knowledge_id, content, "
                "  chunk_index, start_at, end_at, index_status, embedding, created_at, updated_at) "
                "VALUES (:id, :tid, :kbid, :kid, :content, :idx, :start_at, :end_at, :istatus, "
                "  cast(:emb as jsonb), now(), now())"
            ),
            {
                "id": "ch_" + uuid.uuid4().hex[:20],
                "tid": tenant_id,
                "kbid": space_id,
                "kid": knowledge_id,
                "content": str(piece["content"]),
                "idx": int(piece["chunk_index"]),
                "start_at": int(piece["start_at"]),
                "end_at": int(piece["end_at"]),
                "istatus": "indexed" if vector else "pending",
                "emb": json.dumps(vector) if vector else None,
            },
        )

    await session.execute(
        text(
            "UPDATE knowledges SET parse_status = 'parsed', processed_at = now(), "
            "  error_message = NULL, updated_at = now() WHERE id = :id AND tenant_id = :tid"
        ),
        {"id": knowledge_id, "tid": tenant_id},
    )
    await session.commit()
    return {
        "status": "parsed",
        "chunks": len(pieces),
        "parser": parser_id,
        "vectors": sum(1 for v in vectors if v),
        "default_model": cfg.get("chat"),
    }


async def _mark_parse_failed(session: AsyncSession, knowledge_id: str, message: str) -> None:
    await session.execute(
        text(
            "UPDATE knowledges SET parse_status = 'failed', error_message = :m, "
            "  updated_at = now() WHERE id = :id"
        ),
        {"m": message[:500], "id": knowledge_id},
    )
    await session.commit()


# ------------------------------------------------------------------ A-02 列表
def _app_settings() -> Any:
    """读取应用级 Settings（与 knowledge_bases 用的是同一个单例）。"""
    from app.core.config import get_settings

    return get_settings()


@router.get("/spaces", summary="知识空间列表（A-02）")
async def list_spaces(
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    tid = int(principal.tenant_id)
    rows = (
        await session.execute(
            text(
                "SELECT kb.id, kb.name, kb.description, kb.type, kb.created_at, "
                "  (SELECT count(*) FROM knowledges k WHERE k.knowledge_base_id = kb.id "
                "     AND k.deleted_at IS NULL) AS doc_count, "
                "  (SELECT count(*) FROM knowledges k WHERE k.knowledge_base_id = kb.id "
                "     AND k.deleted_at IS NULL AND k.parse_status IN ('parsed','ready','completed')) AS parsed_count, "
                "  (SELECT count(*) FROM knowledges k WHERE k.knowledge_base_id = kb.id "
                "     AND k.deleted_at IS NULL AND k.parse_status IN ('failed','error')) AS failed_count, "
                "  coalesce((kb.profile_config::jsonb) ->> 'source_scope', '') AS source_scope "
                "FROM knowledge_bases kb "
                "WHERE kb.tenant_id = :tid AND kb.deleted_at IS NULL "
                "ORDER BY kb.created_at DESC"
            ),
            {"tid": tid},
        )
    ).mappings().all()

    items = []
    for r in rows:
        items.append({
            "space_id": r["id"],
            "name": r["name"],
            "description": r["description"] or "",
            "purpose": r["type"] or "document",
            # 13.docx 第 10 条：law=公开法律文献（法律检索可见）；case=私有案件库（案件管理可见）
            "source_scope": r["source_scope"] or "",
            "role": "owner",
            "doc_count": int(r["doc_count"] or 0),
            "parsed_count": int(r["parsed_count"] or 0),
            "failed_count": int(r["failed_count"] or 0),
            "created_at": r["created_at"].isoformat() if r["created_at"] else "",
        })
    return {"success": True, "data": {"items": items, "total": len(items)}}


# ------------------------------------------------------------------ A-03 详情
@router.get("/spaces/{space_id}", summary="空间详情（A-03）")
async def get_space(
    space_id: str,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    tid = int(principal.tenant_id)
    kb = (
        await session.execute(
            text(
                "SELECT id, name, description, type, created_at FROM knowledge_bases "
                "WHERE id = :id AND tenant_id = :tid AND deleted_at IS NULL LIMIT 1"
            ),
            {"id": space_id, "tid": tid},
        )
    ).mappings().first()
    if kb is None:
        return {"success": False, "error": {"code": 1004, "message": "空间不存在"}}

    docs = (
        await session.execute(
            text(
                "SELECT id, knowledge_base_id, type, title, file_name, file_type, file_size, "
                "       file_hash, parse_status, error_message, created_at, updated_at, processed_at "
                "FROM knowledges WHERE knowledge_base_id = :kid AND deleted_at IS NULL "
                "ORDER BY created_at DESC LIMIT 200"
            ),
            {"kid": space_id},
        )
    ).mappings().all()

    documents = []
    parsed = failed = 0
    for d in docs:
        cc = await _count_chunks(session, d["id"])
        documents.append(_doc_model(d, cc))
        st = _status_of(d["parse_status"])
        if st == "parsed":
            parsed += 1
        elif st == "failed":
            failed += 1

    member_count = 0
    try:
        member_count = int(
            (await session.execute(
                text("SELECT count(*) FROM kb_members WHERE kb_id = :kid AND deleted_at IS NULL"),
                {"kid": space_id},
            )).scalar_one() or 0
        )
    except Exception:
        pass

    return {
        "success": True,
        "data": {
            "space": {
                "space_id": kb["id"],
                "name": kb["name"],
                "description": kb["description"] or "",
                "purpose": kb["type"] or "document",
                "role": "owner",
                "doc_count": len(documents),
                "parsed_count": parsed,
                "failed_count": failed,
                "created_at": kb["created_at"].isoformat() if kb["created_at"] else "",
            },
            "documents": documents,
            "member_count": member_count,
        },
    }


# ------------------------------------------------------------------ A-04 成员
@router.get("/spaces/{space_id}/members", summary="空间成员（A-04）")
async def get_space_members(
    space_id: str,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    name = ""
    try:
        row = (
            await session.execute(
                text("SELECT name FROM knowledge_bases WHERE id = :id LIMIT 1"), {"id": space_id}
            )
        ).first()
        name = row[0] if row else ""
        rows = (
            await session.execute(
                text(
                    "SELECT m.user_id, m.role, u.username, u.email FROM kb_members m "
                    "LEFT JOIN users u ON u.id = m.user_id "
                    "WHERE m.kb_id = :kid AND m.deleted_at IS NULL"
                ),
                {"kid": space_id},
            )
        ).mappings().all()
        for r in rows:
            items.append({
                "user_id": r["user_id"],
                "name": r["username"] or "",
                "email": r["email"] or "",
                "role": r["role"] or "viewer",
            })
    except Exception:
        items = []

    return {
        "success": True,
        "data": {"space_id": space_id, "space_name": name, "items": items, "total": len(items)},
    }


# ------------------------------------------------------------------ A-05 上传
@router.post("/spaces/{space_id}/documents", summary="上传资料（A-05）", status_code=201)
async def upload_document(
    space_id: str,
    request: Request,
    name: str = Query(..., description="文件名"),
    doc_type: str | None = Query(None),
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    _require_upload_role(principal)

    # 目标空间必须存在且未删除：否则会给已删空间造出孤儿文档，
    # 之后删除这些文档会因 KB 归属校验失败而 404（实测踩到过）。
    alive = (
        await session.execute(
            text(
                "SELECT 1 FROM knowledge_bases WHERE id = :id AND tenant_id = :tid "
                "AND deleted_at IS NULL LIMIT 1"
            ),
            {"id": space_id, "tid": int(principal.tenant_id)},
        )
    ).first()
    if not alive:
        raise not_found("知识空间不存在或已删除")

    raw = await request.body()
    tid = int(principal.tenant_id)
    kid = str(uuid.uuid4())
    safe_name = name.replace("\\", "_").replace("/", "_")[:180] or "upload.bin"

    # 为设置项「存储引擎状态」生效而改（SETTINGS_FULL_TASK §3.7）：
    # 存储被停用时，在上传第一步就返回 400 + 明确原因，不落盘、不写库、不抛 500。
    storage_ok, storage_reason = await _storage_enabled(session, tid)
    if not storage_ok:
        return JSONResponse(
            status_code=400,
            content={
                "success": False,
                # 顶层 message 是前端 extractMessage 读取的字段，必须给，否则只显示通用文案
                "message": storage_reason,
                "error": {"code": 1010, "message": storage_reason},
            },
        )

    target_dir = (await _storage_root(session, tid)) / str(tid) / kid
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        # 根目录不可写（盘符不存在 / 无权限）：明确报错，不写半截文件
        return JSONResponse(
            status_code=400,
            content={
                "success": False,
                "message": f"存储根目录不可写：{exc}（设置 → 解析引擎 → 存储引擎）",
                "error": {"code": 1011, "message": f"存储根目录不可写：{exc}"},
            },
        )
    target = target_dir / safe_name
    target.write_bytes(raw)

    ext = safe_name.rsplit(".", 1)[-1].lower() if "." in safe_name else ""
    ftype = ext or "bin"
    mapped_doc_type = doc_type or ("faq" if ftype in ("faq",) else "document")

    await session.execute(
        text(
            "INSERT INTO knowledges (id, tenant_id, knowledge_base_id, type, title, source, "
            "  parse_status, enable_status, file_name, file_type, file_size, file_path, "
            "  file_hash, storage_size, created_at, updated_at) "
            "VALUES (:id, :tid, :kid, :type, :title, 'upload', 'pending', 'enabled', "
            "  :fname, :ftype, :fsize, :fpath, '', :fsize, now(), now())"
        ),
        {
            "id": kid,
            "tid": tid,
            "kid": space_id,
            "type": mapped_doc_type,
            "title": safe_name,
            "fname": safe_name,
            "ftype": ftype,
            "fsize": len(raw),
            "fpath": str(target),
        },
    )
    await session.commit()

    # 为设置项「默认解析引擎」生效而改（SETTINGS_FULL_TASK §3.7）：
    # 落盘后立刻用当前默认引擎解析 → 分片 → 向量化 → 写 chunks，同步完成。
    parsed = await _run_parse_pipeline(session, tid, kid, space_id, str(target))

    row = (
        await session.execute(
            text(
                "SELECT id, knowledge_base_id, type, title, file_name, file_type, file_size, "
                "       file_hash, parse_status, error_message, created_at, updated_at, processed_at "
                "FROM knowledges WHERE id = :id LIMIT 1"
            ),
            {"id": kid},
        )
    ).mappings().first()

    chunk_count = await _count_chunks(session, kid)
    return {
        "success": True,
        "data": {
            "document": _doc_model(row, chunk_count),
            "task": {
                "task_id": "task_" + kid[:12],
                "document_id": kid,
                "status": parsed["status"],
                "type": "parse",
                "parser": parsed.get("parser"),
                "chunk_count": chunk_count,
            },
            "space_id": space_id,
        },
    }


# ------------------------------------------------------------------ A-06 详情
@router.get("/documents/{document_id}", summary="文档详情（A-06）")
async def get_document(
    document_id: str,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    row = (
        await session.execute(
            text(
                "SELECT id, knowledge_base_id, type, title, file_name, file_type, file_size, "
                "       file_hash, parse_status, error_message, created_at, updated_at, processed_at "
                "FROM knowledges WHERE id = :id AND deleted_at IS NULL LIMIT 1"
            ),
            {"id": document_id},
        )
    ).mappings().first()
    if row is None:
        return {"success": False, "error": {"code": 1004, "message": "文档不存在"}}
    cc = await _count_chunks(session, document_id)
    return {"success": True, "data": {"document": _doc_model(row, cc), "task": None}}


# ------------------------------------------------------- A-07 解析状态 / A-08 重试
@router.get("/documents/{document_id}/parse-status", summary="解析状态（A-07）")
async def get_parse_status(
    document_id: str,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    row = (
        await session.execute(
            text(
                "SELECT id, knowledge_base_id, parse_status, error_message, updated_at "
                "FROM knowledges WHERE id = :id AND deleted_at IS NULL LIMIT 1"
            ),
            {"id": document_id},
        )
    ).mappings().first()
    if row is None:
        return {"success": False, "error": {"code": 1004, "message": "文档不存在"}}
    return {
        "success": True,
        "data": {
            "document_id": row["id"],
            "space_id": row["knowledge_base_id"],
            "status": _status_of(row["parse_status"]),
            "parser": None,
            "attempt": 1,
            "max_attempts": 3,
            "chunk_count": await _count_chunks(session, document_id),
            "error": row["error_message"],
            "task": None,
            "updated_at": row["updated_at"].isoformat() if row["updated_at"] else "",
        },
    }


@router.post("/documents/{document_id}/reparse", summary="重新解析（A-08）")
async def reparse_document(
    document_id: str,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    _require_upload_role(principal)
    # 为设置项「默认解析引擎」生效而改（SETTINGS_FULL_TASK §3.7）：
    # 重解析不再只把状态打回 pending，而是立刻用当前默认引擎重跑一遍，
    # 这样"换引擎 → 重新解析"在演示里能立刻看到分片内容变化。
    tid = int(principal.tenant_id)
    row = (
        await session.execute(
            text(
                "SELECT id, knowledge_base_id, file_path, parse_status FROM knowledges "
                "WHERE id = :id AND deleted_at IS NULL LIMIT 1"
            ),
            {"id": document_id},
        )
    ).mappings().first()
    if row is None:
        return {"success": False, "error": {"code": 1004, "message": "文档不存在"}}

    # 演示数据（kn_demo_*）的 file_path 是相对路径且没有落盘文件；直接重解析会把
    # 状态打成 failed，等于把演示文档弄坏。因此先探文件，不存在就原样返回、不改状态。
    source = Path(str(row["file_path"] or ""))
    if not source.is_absolute():
        source = Path.cwd() / source
    if not source.exists():
        return {
            "success": False,
            "error": {
                "code": 1005,
                "message": "原始文件不可用（该文档没有落盘源文件，无法重新解析）",
            },
            "data": {"document_id": document_id, "status": _status_of(row["parse_status"])},
        }

    await session.execute(
        text(
            "UPDATE knowledges SET parse_status = 'pending', error_message = NULL, "
            "updated_at = now() WHERE id = :id"
        ),
        {"id": document_id},
    )
    await session.commit()

    parsed = await _run_parse_pipeline(
        session, tid, document_id, str(row["knowledge_base_id"]), str(row["file_path"] or "")
    )
    return {
        "success": True,
        "data": {
            "document_id": document_id,
            "status": _status_of(parsed["status"]),
            "task": None,
            "parser": parsed.get("parser"),
            "chunk_count": await _count_chunks(session, document_id),
        },
    }


__all__ = ["router"]


# ---------------------------------------------------------------------------
# A-21/A-22/A-23 写路由别名（前端用的是 /v1/spaces，实现挂在 /v1/knowledge-bases）
#
# 前端 api/spaces.ts 走的是 /v1/spaces：
#   POST   /v1/spaces          新建空间
#   PATCH  /v1/spaces/{id}     改名 / 改描述
#   DELETE /v1/spaces/{id}     删除空间
# 之前只有 GET 挂在这个前缀上，写操作一律 405（点了没反应）。这里补齐三个转发，
# 直接复用 knowledge_bases 里同一套 handler，避免两套逻辑漂移。
# ---------------------------------------------------------------------------


@router.post("/spaces", summary="创建知识空间（A-21）", status_code=201)
async def create_space_alias(
    request: Request,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
    settings: Any = Depends(_app_settings),
):
    from app.api.v1.endpoints import knowledge_bases as kb_mod

    return await kb_mod.create_knowledge_base(
        request=request, principal=principal, session=session, settings=settings
    )


@router.patch("/spaces/{space_id}", summary="更新知识空间（A-22）")
async def update_space_alias(
    space_id: str,
    request: Request,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
    settings: Any = Depends(_app_settings),
):
    from app.api.v1.endpoints import knowledge_bases as kb_mod

    return await kb_mod.update_knowledge_base(
        kb_id=space_id, request=request, principal=principal,
        session=session, settings=settings
    )


@router.delete("/spaces/{space_id}", summary="删除知识空间（A-23）")
async def delete_space_alias(
    space_id: str,
    request: Request,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
    settings: Any = Depends(_app_settings),
):
    from app.api.v1.endpoints import knowledge_bases as kb_mod

    return await kb_mod.delete_knowledge_base(
        kb_id=space_id, request=request, principal=principal,
        session=session, settings=settings
    )
