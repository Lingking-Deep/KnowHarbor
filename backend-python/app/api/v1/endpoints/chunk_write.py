"""分块写操作端点（阶段 C2：脱离转发）。

## 迁移范围

| 方法 | 路径 | 说明 |
|---|---|---|
| PUT    | /api/v1/chunks/{knowledge_id}/{chunk_id}                | 编辑分块内容/启用状态（乐观锁） |
| POST   | /api/v1/chunks/{knowledge_id}/{chunk_id}/revert         | 回滚到指定历史版本 |
| DELETE | /api/v1/chunks/{knowledge_id}/{chunk_id}                | 删除单个分块 |
| DELETE | /api/v1/chunks/{knowledge_id}                           | 删除文档下全部分块 |

## 契约对齐依据

- 契约定义：UpdateChunk / RevertChunk / DeleteChunk /
  DeleteChunksByKnowledgeID；
- 契约定义：UpdateDocumentChunk 的
  **乐观锁**（expected_revision）+ 写 revision 快照 + 触发索引重建；
- 路由契约：`OwnedChunkKBOrAdmin` +
  `KBAccessWriteFromKnowledgeIDParam`（沿 chunk → knowledge → kb 上溯）。

## 门禁：两层都要

1. **归属层**：分块所属文档的 KB 创建者且角色 ≥ contributor，或 Admin；
2. **授权层**：该 KB 的 KBAccessWrite（editor 及以上）。

`require_kb_role_access(editor)`（2026-12-12 H5-3 起）负责空间授权，这里额外确认「分块确实属于
路径里的 knowledge_id」—— 否则用 A 文档的权限改 B 文档的分块，
是跨文档越权。

## 乐观锁为什么必须保留

`expected_revision` 是 契约层的并发保护：客户端读到 revision=N，编辑后提交
N；若期间别人已提交到 N+1，服务端必须拒绝（409），否则后写者会静默
覆盖前者的编辑。这不是"可选优化"，而是数据安全语义 —— 丢掉它等于
允许静默丢更新。
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_app_settings
from app.api.v1.endpoints.chunks import _CHUNK_COLUMNS, _to_chunk
from app.core.config import Settings
from app.core.exceptions import (
    AppError,
    ErrorCode,
    _undefined_table_in_chain,
    bad_request,
    forbidden,
    not_found,
)
from app.core.logging import get_logger
from app.core.responses import request_id_of
from app.db.session import get_write_session
from app.middleware.auth import AuthPrincipal, get_principal
from app.services import embedding_service
from app.services import settings_store as store
from app.services.kb_authorization import (
    KBAccessDenied,
    KBAccessNotFound,
    require_kb_role_access,
)

logger = get_logger(__name__)

router = APIRouter(prefix="/chunks", tags=["分块写"])


async def _write_session(settings: Settings = Depends(get_app_settings)):
    async for s in get_write_session(settings):
        yield s


async def _require_chunk_kb_write(
    session: AsyncSession, principal: AuthPrincipal, kb_id: str
) -> dict[str, Any]:
    """分块写门禁（2026-12-12 H5-3）：工作空间 viewer 先拦 → require_kb_role_access(editor)。

    原先的旧门禁带归属层（OwnedKBOrAdmin），kb_members 明确授予 editor、但不是空间创建者的
    成员会被 403；空间授权以 kb_members 为准（AGENTS.md §6）。
    """
    if (getattr(principal, "role", "") or "").lower() in ("viewer", "readonly", "read"):
        raise forbidden("查看权限账号不能执行写操作")
    try:
        return await require_kb_role_access(session, principal, kb_id, "editor")
    except KBAccessNotFound:
        raise not_found("knowledge base not found") from None
    except KBAccessDenied:
        raise forbidden("当前空间角色无权执行该操作") from None


async def _load_chunk_for_write(
    session: AsyncSession, principal: AuthPrincipal, knowledge_id: str, chunk_id: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    """取分块并做两层门禁，返回 `(chunk_row, knowledge_row)`。

    顺序：先确认文档归属哪个 KB → KB 写门禁 → 再确认分块属于该文档。
    先做 KB 门禁而不是先查分块，是为了让「无权访问」统一返回 403
    而不是通过 404/403 的差异泄露分块是否存在。
    """
    knowledge = (
        await session.execute(
            text(
                "SELECT id, tenant_id, knowledge_base_id, title, summary_status, description "
                "FROM knowledges WHERE id = :id AND deleted_at IS NULL LIMIT 1"
            ),
            {"id": knowledge_id},
        )
    ).mappings().first()
    if knowledge is None:
        raise not_found("knowledge not found")

    kb_id = str(knowledge["knowledge_base_id"])
    await _require_chunk_kb_write(session, principal, kb_id)

    chunk = (
        await session.execute(
            text(
                f"SELECT {_CHUNK_COLUMNS} FROM chunks WHERE id = :cid AND knowledge_id = :kid "
                "AND deleted_at IS NULL LIMIT 1"
            ),
            {"cid": chunk_id, "kid": knowledge_id},
        )
    ).mappings().first()
    if chunk is None:
        raise not_found("chunk not found")
    if int(chunk["tenant_id"]) != int(knowledge["tenant_id"]):
        logger.warning(
            "chunk tenant mismatch with owning knowledge",
            extra={"chunk_id": chunk_id, "knowledge_id": knowledge_id},
        )
        raise forbidden("Permission denied to access this knowledge base")

    return dict(chunk), dict(knowledge)


async def _read_json_body(request: Request) -> dict[str, Any]:
    raw = await request.body()
    if not raw:
        return {}
    if len(raw) > (1 << 20):
        raise bad_request("request body too large")
    try:
        parsed = json.loads(raw)
    except Exception as exc:  # noqa: BLE001
        raise bad_request("Invalid request parameters") from exc
    return parsed if isinstance(parsed, dict) else {}


def _content_hash(content: str) -> str:
    """对齐 契约层的 content_hash（sha256 hex）。"""
    import hashlib

    return hashlib.sha256(content.encode("utf-8")).hexdigest()


async def _save_revision(
    session: AsyncSession,
    *,
    chunk: dict[str, Any],
    revision: int,
    content: str,
    is_enabled: bool,
    editor_id: str,
    edit_source: str = "user",
) -> None:
    """写一条 chunk_revisions 快照（对齐 契约层的 revision 快照语义）。

    ## 为什么快照必须在更新前写

    快照记录的是「被替换掉的那一版」。若先 UPDATE 再快照，快照里拿到的是
    新内容，历史就断了。契约层的 UpdateDocumentChunk 也是先 `CreateRevision`
    记录旧值，再改 chunks 行。
    """
    import uuid

    await session.execute(
        text(
            "INSERT INTO chunk_revisions (id, tenant_id, knowledge_base_id, knowledge_id, "
            "chunk_id, revision, content, is_enabled, editor_id, edit_source) "
            "VALUES (:id, :tid, :kbid, :kid, :cid, :rev, :content, :enabled, :editor, :src) "
            "ON CONFLICT (chunk_id, revision) DO NOTHING"
        ),
        {
            "id": str(uuid.uuid4()),
            "tid": int(chunk["tenant_id"]),
            "kbid": chunk["knowledge_base_id"],
            "kid": chunk["knowledge_id"],
            "cid": chunk["id"],
            "rev": revision,
            "content": content,
            "enabled": is_enabled,
            "editor": editor_id,
            "src": edit_source,
        },
    )


async def _reembed_chunk(
    session: AsyncSession,
    *,
    chunk_id: str,
    content: str,
    expected_revision: int | None = None,
) -> dict[str, Any] | None:
    """编辑 / 回滚 / 补偿时重算该分片向量（2026-12-13 H6 P3，H7 补 error_message 与版本守卫）。

    复用解析链路同一入口：`settings_store.embedding_target` + `embedding_service.embed_texts`
    （见 spaces_alias._run_parse_pipeline）。`embed_texts` 失败不抛、返回 None。
    - 成功：写 embedding，index_status='indexed'，error_message 清空
    - 失败：embedding 置 NULL（旧向量与新内容不符，留着会误召回），index_status='pending'
      （与解析链路拿不到向量时同值），error_message 写明原因，记 WARNING
    - expected_revision：只在 content_revision 仍等于它时写回；期间又被编辑则返回 None，
      不覆盖新内容（新编辑会自行重算）
    返回实际写入的 `{"index_status", "error_message"}`。内容修改已在调用前提交：
    这里失败不回滚内容、不抛 500；写回本身失败时如实返回 processing，交给补偿任务。
    """
    emb_model, emb_dim, _source = await store.embedding_target(session)
    vectors = await embedding_service.embed_texts([content], model=emb_model, dim=emb_dim)
    vector = vectors[0] if vectors else None
    if vector:
        status, err = "indexed", None
    elif not embedding_service.available():
        status, err = "pending", "向量服务未配置：内容已保存，未重建向量索引"
    else:
        model = emb_model or embedding_service.model_name()
        status, err = "pending", f"向量化失败（模型 {model}）：内容已保存，未重建向量索引，详见服务日志"
    sql = (
        "UPDATE chunks SET embedding = cast(:emb as jsonb), index_status = :st, error_message = :err "
        "WHERE id = :cid AND deleted_at IS NULL"
    )
    params: dict[str, Any] = {
        "emb": json.dumps(vector) if vector else None,
        "st": status,
        "err": err,
        "cid": chunk_id,
    }
    if expected_revision is not None:
        sql += " AND content_revision = :rev"
        params["rev"] = int(expected_revision)
    try:
        res = await session.execute(text(sql), params)
        await session.commit()
    except Exception as exc:  # noqa: BLE001 - 内容已提交，向量回写失败只降级、不 500
        await session.rollback()
        logger.warning(
            "chunk re-embed write failed", extra={"chunk_id": chunk_id, "error": type(exc).__name__}
        )
        return {"index_status": "processing", "error_message": None}
    if not int(res.rowcount or 0):
        logger.info("chunk re-embed skipped: revision changed", extra={"chunk_id": chunk_id})
        return None
    if err:
        logger.warning(
            "chunk re-embed failed, index_status=pending", extra={"chunk_id": chunk_id, "reason": err}
        )
    return {"index_status": status, "error_message": err}


# 2026-12-13 H7：补偿任务参数（main.lifespan 周期调用 reconcile_stuck_chunks）
RECONCILE_INTERVAL_SECONDS = 300
RECONCILE_STALE_SECONDS = 300
RECONCILE_BATCH = 50


async def reconcile_stuck_chunks(
    session: AsyncSession,
    *,
    stale_seconds: int = RECONCILE_STALE_SECONDS,
    limit: int = RECONCILE_BATCH,
) -> dict[str, int]:
    """补偿：重算停在 index_status='processing' 超过 stale_seconds 的分片（2026-12-13 H7）。

    来源：编辑 / 回滚已提交内容、但向量写回失败（DB 瞬断）或进程在两步之间被中断。
    逐条走 `_reembed_chunk`（带 expected_revision 守卫，不覆盖期间的新编辑）。
    结果：indexed / pending（error_message 写明原因）/ skipped（期间被编辑）/
    still_processing（写回仍失败，下一轮再试）。
    """
    rows = (
        await session.execute(
            text(
                "SELECT id, content, content_revision FROM chunks "
                "WHERE index_status = 'processing' AND deleted_at IS NULL "
                "AND updated_at < now() - (:age * interval '1 second') "
                "ORDER BY updated_at LIMIT :lim"
            ),
            {"age": int(stale_seconds), "lim": int(limit)},
        )
    ).mappings().all()
    await session.commit()
    stats = {"scanned": len(rows), "indexed": 0, "pending": 0, "skipped": 0, "still_processing": 0}
    for r in rows:
        res = await _reembed_chunk(
            session,
            chunk_id=str(r["id"]),
            content=str(r["content"] or ""),
            expected_revision=int(r["content_revision"] or 0),
        )
        if res is None:
            stats["skipped"] += 1
        elif res["index_status"] == "indexed":
            stats["indexed"] += 1
        elif res["index_status"] == "pending":
            stats["pending"] += 1
        else:
            stats["still_processing"] += 1
    return stats


@router.put("/{knowledge_id}/{chunk_id}", summary="编辑分块（乐观锁）", response_model=None)
async def update_chunk(
    knowledge_id: str,
    chunk_id: str,
    request: Request,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(_write_session),
) -> JSONResponse:
    """对齐契约 UpdateDocumentChunk。

    `expected_revision` 为空表示不做并发检查（契约层的 `*int` 为 nil 分支）；
    给定且不等于当前 revision → 409，明确要求客户端刷新重试。
    """
    chunk, knowledge = await _load_chunk_for_write(session, principal, knowledge_id, chunk_id)
    body = await _read_json_body(request)
    editor_id = str((principal.user or {}).get("id") or "")

    current_revision = int(chunk["content_revision"] or 0)
    expected = body.get("expected_revision")
    if expected is not None:
        try:
            expected_int = int(expected)
        except (TypeError, ValueError):
            raise bad_request("expected_revision must be an integer") from None
        if expected_int != current_revision:
            raise AppError(
                ErrorCode.CONFLICT,
                "Chunk was modified by another user; refresh and retry",
                http_status=409,
            )

    new_content = body.get("content")
    content_changed = isinstance(new_content, str) and new_content != chunk["content"]
    if new_content is not None and not isinstance(new_content, str):
        raise bad_request("content must be a string")

    enabled = body.get("is_enabled")
    enabled_changed = isinstance(enabled, bool) and bool(enabled) != bool(chunk["is_enabled"])
    if enabled is not None and not isinstance(enabled, bool):
        raise bad_request("is_enabled must be a boolean")

    if not content_changed and not enabled_changed:
        # 无实际变更：不写 revision，直接回当前状态（避免制造空历史）
        return JSONResponse(
            status_code=200,
            content={
                "success": True,
                "data": _to_chunk(chunk),
                "summary_status": knowledge.get("summary_status") or "",
                "description": knowledge.get("description") or "",
                "request_id": request_id_of(request),
            },
        )

    next_revision = current_revision + 1
    sets = ["updated_at = now()", "last_editor_id = :editor"]
    params: dict[str, Any] = {"cid": chunk_id, "editor": editor_id}

    if content_changed:
        sets += [
            "content = :content",
            "content_revision = :rev",
            "content_hash = :chash",
            # 编辑后当前内容未反映到检索库，索引状态置 processing（对齐契约）
            "index_status = 'processing'",
            "error_message = NULL",
        ]
        params.update(
            {
                "content": new_content,
                "rev": next_revision,
                "chash": _content_hash(new_content),
            }
        )
    else:
        # 仅切换启用状态也要递增 revision（快照要记录 enabled 变化）
        sets.append("content_revision = :rev")
        params["rev"] = next_revision

    if enabled_changed:
        sets.append("is_enabled = :enabled")
        params["enabled"] = bool(enabled)

    try:
        await _save_revision(
            session,
            chunk=chunk,
            revision=current_revision,
            content=chunk["content"],
            is_enabled=bool(chunk["is_enabled"]),
            editor_id=editor_id,
        )
        updated = (
            await session.execute(
                text(
                    f"UPDATE chunks SET {', '.join(sets)} WHERE id = :cid AND deleted_at IS NULL "
                    f"RETURNING {_CHUNK_COLUMNS}"
                ),
                params,
            )
        ).mappings().first()
        if updated is None:
            raise not_found("chunk not found")
        # 内容变更后摘要需重算，把文档的 summary_status 置 none（对齐契约）
        if content_changed:
            await session.execute(
                text(
                    "UPDATE knowledges SET summary_status = 'none', updated_at = now() "
                    "WHERE id = :kid AND deleted_at IS NULL"
                ),
                {"kid": knowledge_id},
            )
            knowledge["summary_status"] = "none"
        await session.commit()
    except AppError:
        await session.rollback()
        raise
    except Exception as exc:
        await session.rollback()
        if _undefined_table_in_chain(exc) is not None:
            raise
        logger.exception("update chunk failed", extra={"chunk_id": chunk_id})
        raise AppError(
            ErrorCode.INTERNAL_SERVER, "failed to update chunk", http_status=500
        ) from None

    if content_changed:
        updated = dict(updated)
        reembed = await _reembed_chunk(
            session, chunk_id=chunk_id, content=new_content, expected_revision=next_revision
        )
        if reembed is not None:
            updated.update(reembed)

    logger.info(
        "chunk updated",
        extra={
            "request_id": request_id_of(request),
            "chunk_id": chunk_id,
            "revision": next_revision,
        },
    )
    return JSONResponse(
        status_code=200,
        content={
            "success": True,
            "data": _to_chunk(updated),
            "summary_status": knowledge.get("summary_status") or "",
            "description": knowledge.get("description") or "",
            "request_id": request_id_of(request),
        },
    )


@router.post("/{knowledge_id}/{chunk_id}/revert", summary="回滚分块到历史版本", response_model=None)
async def revert_chunk(
    knowledge_id: str,
    chunk_id: str,
    request: Request,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(_write_session),
) -> JSONResponse:
    """对齐契约 RevertDocumentChunk：把指定历史版本的 content 取回为新版本。

    回滚**不是**删除后续版本：它以当前内容为一条新快照、把目标版本的
    内容写成新的当前值，revision 继续递增。这样历史仍可追溯，
    也能再回滚回来。
    """
    chunk, knowledge = await _load_chunk_for_write(session, principal, knowledge_id, chunk_id)
    body = await _read_json_body(request)
    editor_id = str((principal.user or {}).get("id") or "")

    revision = body.get("revision")
    if revision is None:
        raise bad_request("revision must be a non-negative integer")
    try:
        revision_int = int(revision)
    except (TypeError, ValueError):
        raise bad_request("revision must be a non-negative integer") from None
    if revision_int < 0:
        raise bad_request("revision must be a non-negative integer")

    expected = body.get("expected_revision")
    current_revision = int(chunk["content_revision"] or 0)
    if expected is not None:
        try:
            if int(expected) != current_revision:
                raise AppError(
                    ErrorCode.CONFLICT,
                    "Chunk was modified by another user; refresh and retry",
                    http_status=409,
                )
        except (TypeError, ValueError):
            raise bad_request("expected_revision must be an integer") from None

    target = (
        await session.execute(
            text(
                "SELECT revision, content, is_enabled FROM chunk_revisions "
                "WHERE chunk_id = :cid AND revision = :rev LIMIT 1"
            ),
            {"cid": chunk_id, "rev": revision_int},
        )
    ).mappings().first()
    if target is None:
        raise bad_request(f"revision {revision_int} not found")

    next_revision = current_revision + 1
    try:
        await _save_revision(
            session,
            chunk=chunk,
            revision=current_revision,
            content=chunk["content"],
            is_enabled=bool(chunk["is_enabled"]),
            editor_id=editor_id,
        )
        updated = (
            await session.execute(
                text(
                    "UPDATE chunks SET content = :content, is_enabled = :enabled, "
                    "content_revision = :rev, content_hash = :chash, "
                    "index_status = 'processing', error_message = NULL, last_editor_id = :editor, "
                    "updated_at = now() "
                    f"WHERE id = :cid AND deleted_at IS NULL RETURNING {_CHUNK_COLUMNS}"
                ),
                {
                    "content": target["content"],
                    "enabled": bool(target["is_enabled"]),
                    "rev": next_revision,
                    "chash": _content_hash(target["content"] or ""),
                    "editor": editor_id,
                    "cid": chunk_id,
                },
            )
        ).mappings().first()
        if updated is None:
            raise not_found("chunk not found")
        await session.execute(
            text(
                "UPDATE knowledges SET summary_status = 'none', updated_at = now() "
                "WHERE id = :kid AND deleted_at IS NULL"
            ),
            {"kid": knowledge_id},
        )
        await session.commit()
    except AppError:
        await session.rollback()
        raise
    except Exception as exc:
        await session.rollback()
        if _undefined_table_in_chain(exc) is not None:
            raise
        logger.exception("revert chunk failed", extra={"chunk_id": chunk_id})
        raise AppError(
            ErrorCode.INTERNAL_SERVER, "failed to revert chunk", http_status=500
        ) from None

    updated = dict(updated)
    reembed = await _reembed_chunk(
        session,
        chunk_id=chunk_id,
        content=str(target["content"] or ""),
        expected_revision=next_revision,
    )
    if reembed is not None:
        updated.update(reembed)

    logger.info(
        "chunk reverted",
        extra={
            "request_id": request_id_of(request),
            "chunk_id": chunk_id,
            "from_revision": revision_int,
            "new_revision": next_revision,
        },
    )
    return JSONResponse(
        status_code=200,
        content={
            "success": True,
            "data": _to_chunk(updated),
            "summary_status": "none",
            "description": knowledge.get("description") or "",
            "request_id": request_id_of(request),
        },
    )


@router.delete("/{knowledge_id}/{chunk_id}", summary="删除分块", response_model=None)
async def delete_chunk(
    knowledge_id: str,
    chunk_id: str,
    request: Request,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(_write_session),
) -> JSONResponse:
    """对齐契约 DeleteChunk：软删分块并刷新邻接链。

    ## 为什么软删而不是物理删

    `pre_chunk_id` / `next_chunk_id` 构成读取顺序的链表。物理删除中间节点
    会让前后两个分块的指针悬空，重建上下文时拼不回去。软删保留行，
    读取侧按 `deleted_at IS NULL` 过滤，链表仍完整可回溯。
    """
    chunk, _knowledge = await _load_chunk_for_write(session, principal, knowledge_id, chunk_id)

    try:
        await session.execute(
            text("UPDATE chunks SET deleted_at = now(), updated_at = now() WHERE id = :cid"),
            {"cid": chunk_id},
        )
        # 邻接链修补：让前一个节点的 next 指向被删节点的 next
        prev_id = chunk.get("pre_chunk_id") or ""
        next_id = chunk.get("next_chunk_id") or ""
        if prev_id:
            await session.execute(
                text(
                    "UPDATE chunks SET next_chunk_id = :next, updated_at = now() "
                    "WHERE id = :prev AND deleted_at IS NULL"
                ),
                {"next": next_id or None, "prev": prev_id},
            )
        if next_id:
            await session.execute(
                text(
                    "UPDATE chunks SET pre_chunk_id = :prev, updated_at = now() "
                    "WHERE id = :next AND deleted_at IS NULL"
                ),
                {"prev": prev_id or None, "next": next_id},
            )
        await session.commit()
    except Exception:
        await session.rollback()
        logger.exception("delete chunk failed", extra={"chunk_id": chunk_id})
        raise AppError(
            ErrorCode.INTERNAL_SERVER, "failed to delete chunk", http_status=500
        ) from None

    logger.info(
        "chunk deleted",
        extra={"request_id": request_id_of(request), "chunk_id": chunk_id},
    )
    return JSONResponse(
        status_code=200,
        content={
            "success": True,
            "message": "Chunk deleted",
            "request_id": request_id_of(request),
        },
    )


@router.delete("/{knowledge_id}", summary="删除文档下全部分块", response_model=None)
async def delete_chunks_by_knowledge(
    knowledge_id: str,
    request: Request,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(_write_session),
) -> JSONResponse:
    """对齐契约 DeleteChunksByKnowledgeID：软删该文档全部未删分块。"""
    knowledge = (
        await session.execute(
            text(
                "SELECT id, tenant_id, knowledge_base_id FROM knowledges "
                "WHERE id = :id AND deleted_at IS NULL LIMIT 1"
            ),
            {"id": knowledge_id},
        )
    ).mappings().first()
    if knowledge is None:
        raise not_found("knowledge not found")
    await _require_chunk_kb_write(session, principal, str(knowledge["knowledge_base_id"]))

    try:
        result = await session.execute(
            text(
                "UPDATE chunks SET deleted_at = now(), updated_at = now() "
                "WHERE knowledge_id = :kid AND deleted_at IS NULL"
            ),
            {"kid": knowledge_id},
        )
        affected = result.rowcount or 0
        await session.commit()
    except Exception:
        await session.rollback()
        logger.exception("delete chunks failed", extra={"knowledge_id": knowledge_id})
        raise AppError(
            ErrorCode.INTERNAL_SERVER, "failed to delete chunks", http_status=500
        ) from None

    logger.info(
        "chunks deleted by knowledge",
        extra={
            "request_id": request_id_of(request),
            "knowledge_id": knowledge_id,
            "affected": affected,
        },
    )
    return JSONResponse(
        status_code=200,
        content={
            "success": True,
            "message": "Chunks deleted",
            "data": {"deleted": affected},
            "request_id": request_id_of(request),
        },
    )


__all__ = ["router"]
