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

`require_kb_update_access` 已同时覆盖两层，这里额外确认「分块确实属于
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
from app.core.exceptions import AppError, ErrorCode, bad_request, forbidden, not_found
from app.core.logging import get_logger
from app.core.responses import request_id_of, success_body
from app.db.session import get_write_session
from app.middleware.auth import AuthPrincipal, get_principal
from app.services.kb_authorization import (
    KBAccessDenied,
    KBAccessNotFound,
    require_kb_update_access,
)

logger = get_logger(__name__)

router = APIRouter(prefix="/chunks", tags=["分块写"])


async def _write_session(settings: Settings = Depends(get_app_settings)):
    async for s in get_write_session(settings):
        yield s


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
    try:
        await require_kb_update_access(session, principal, kb_id)
    except KBAccessNotFound:
        raise not_found("knowledge base not found") from None
    except KBAccessDenied:
        raise forbidden("Permission denied to access this knowledge base") from None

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
    except Exception:
        await session.rollback()
        logger.exception("update chunk failed", extra={"chunk_id": chunk_id})
        raise AppError(
            ErrorCode.INTERNAL_SERVER, "failed to update chunk", http_status=500
        ) from None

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
                    "index_status = 'processing', last_editor_id = :editor, updated_at = now() "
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
    except Exception:
        await session.rollback()
        logger.exception("revert chunk failed", extra={"chunk_id": chunk_id})
        raise AppError(
            ErrorCode.INTERNAL_SERVER, "failed to revert chunk", http_status=500
        ) from None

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
    try:
        await require_kb_update_access(session, principal, str(knowledge["knowledge_base_id"]))
    except KBAccessNotFound:
        raise not_found("knowledge base not found") from None
    except KBAccessDenied:
        raise forbidden("Permission denied to access this knowledge base") from None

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
