# -*- coding: utf-8 -*-
"""A-12 工作台总览（`GET /api/v1/overview`）。

背景（2026-12-07 冒烟修复）
--------------------------
前端 `frontend-vue/src/api/dashboard.ts` 严格按合并契约请求 `/api/v1/overview`
（A-12），期望得到 `OverviewData`：

    generated_at / scope / totals{spaces, documents, chunks, conversations,
    answers, citations, questions_today} / documents_by_status /
    documents_by_type / tasks / todo / spaces / recent_documents / recent_answers

而 Python 侧此前只有 `/insights/summary`（另一套结构），于是首页一进来就 404、
所有统计显示「—」。本模块按契约补齐，数字全部来自同库 SQL 聚合，
前端不做任何本地兜底。

计数容错：任一聚合 SQL 失败（例如某张表在当前库里还没建）只让该项归零，
不让整个首页 500。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_session
from app.middleware.auth import AuthPrincipal, get_principal

router = APIRouter(prefix="/overview", tags=["工作台总览"])


async def _safe_count(session: AsyncSession, sql: str, params: dict[str, Any]) -> int:
    try:
        return int((await session.execute(text(sql), params)).scalar_one() or 0)
    except Exception:
        try:
            await session.rollback()
        except Exception:
            pass
        return 0


@router.get("", summary="工作台总览（A-12）")
async def overview(
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    tenant_id = int(principal.tenant_id)
    p = {"tid": tenant_id}

    spaces = await _safe_count(
        session,
        "SELECT count(*) FROM knowledge_bases WHERE tenant_id = :tid AND deleted_at IS NULL",
        p,
    )
    documents = await _safe_count(
        session,
        "SELECT count(*) FROM knowledges WHERE tenant_id = :tid AND deleted_at IS NULL",
        p,
    )
    chunks = await _safe_count(
        session,
        "SELECT count(*) FROM chunks WHERE tenant_id = :tid AND deleted_at IS NULL",
        p,
    )
    conversations = await _safe_count(
        session,
        "SELECT count(*) FROM sessions WHERE tenant_id = :tid AND deleted_at IS NULL",
        p,
    )
    answers = await _safe_count(
        session,
        "SELECT count(*) FROM messages m JOIN sessions s ON m.session_id = s.id "
        "WHERE s.tenant_id = :tid AND m.role = 'assistant' "
        "AND m.deleted_at IS NULL AND s.deleted_at IS NULL",
        p,
    )
    # 引用数：citations 表在本部署不存在（实测 to_regclass('public.citations') = None），
    # 改为从 messages.knowledge_references 聚合。
    # 口径 = 引用条目总数（一条回答可能带 3~5 条引用），而非「有引用的消息数」。
    citations = await _safe_count(
        session,
        """
        SELECT COALESCE(SUM(jsonb_array_length(knowledge_references)), 0)
        FROM messages
        WHERE session_id IN (SELECT id FROM sessions WHERE tenant_id = :tid)
          AND deleted_at IS NULL
          AND knowledge_references IS NOT NULL
          AND jsonb_array_length(knowledge_references) > 0
        """,
        p,
    )
    questions_today = await _safe_count(
        session,
        "SELECT count(*) FROM messages m JOIN sessions s ON m.session_id = s.id "
        "WHERE s.tenant_id = :tid AND m.role = 'user' "
        "AND m.created_at::date = CURRENT_DATE "
        "AND m.deleted_at IS NULL AND s.deleted_at IS NULL",
        p,
    )


    # ---------------------------------------------------------------- 聚合明细
    async def _rows(sql: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        try:
            result = await session.execute(text(sql), params or p)
            return [dict(r) for r in result.mappings().all()]
        except Exception:  # noqa: BLE001 - 单块失败不影响整体
            try:
                await session.rollback()
            except Exception:  # noqa: BLE001
                pass
            return []

    by_status = {
        str(r["k"] or "unknown"): int(r["n"])
        for r in await _rows(
            "SELECT coalesce(parse_status,'unknown') AS k, count(*) AS n FROM knowledges "
            "WHERE tenant_id = :tid AND deleted_at IS NULL GROUP BY 1 ORDER BY 2 DESC"
        )
    }
    by_type = {
        str(r["k"] or "document"): int(r["n"])
        for r in await _rows(
            "SELECT coalesce(type,'document') AS k, count(*) AS n FROM knowledges "
            "WHERE tenant_id = :tid AND deleted_at IS NULL GROUP BY 1 ORDER BY 2 DESC"
        )
    }
    space_items = [
        {
            "space_id": str(r["id"]),
            "name": str(r["name"]),
            "doc_count": int(r["docs"] or 0),
            "source_scope": str(r["scope"] or ""),
            "updated_at": r["updated_at"].isoformat() if r["updated_at"] else None,
        }
        for r in await _rows(
            """
            SELECT kb.id, kb.name, kb.updated_at,
                   coalesce((kb.profile_config::jsonb) ->> 'source_scope', '') AS scope,
                   (SELECT count(*) FROM knowledges k
                     WHERE k.knowledge_base_id = kb.id AND k.deleted_at IS NULL) AS docs
              FROM knowledge_bases kb
             WHERE kb.tenant_id = :tid AND kb.deleted_at IS NULL
             ORDER BY kb.updated_at DESC NULLS LAST
             LIMIT 8
            """
        )
    ]
    recent_documents = [
        {
            "document_id": str(r["id"]),
            "name": str(r["title"] or r["file_name"] or ""),
            "space_id": str(r["kb"] or ""),
            "space_name": str(r["kb_name"] or ""),
            "status": str(r["parse_status"] or ""),
            "chunks": int(r["chunks"] or 0),
            "created_at": r["created_at"].isoformat() if r["created_at"] else None,
        }
        for r in await _rows(
            """
            SELECT k.id, k.title, k.file_name, k.parse_status, k.created_at,
                   k.knowledge_base_id AS kb, kb.name AS kb_name,
                   (SELECT count(*) FROM chunks c WHERE c.knowledge_id = k.id) AS chunks
              FROM knowledges k LEFT JOIN knowledge_bases kb ON kb.id = k.knowledge_base_id
             WHERE k.tenant_id = :tid AND k.deleted_at IS NULL
             ORDER BY k.created_at DESC NULLS LAST
             LIMIT 6
            """
        )
    ]
    recent_answers = [
        {
            "conversation_id": str(r["sid"]),
            "title": str(r["title"] or "（未命名会话）"),
            "answer": str(r["content"] or "")[:160],
            "created_at": r["created_at"].isoformat() if r["created_at"] else None,
        }
        for r in await _rows(
            """
            SELECT m.session_id AS sid, s.title, m.content, m.created_at
              FROM messages m JOIN sessions s ON s.id = m.session_id
             WHERE s.tenant_id = :tid AND m.role = 'assistant'
               AND m.deleted_at IS NULL AND s.deleted_at IS NULL
             ORDER BY m.created_at DESC NULLS LAST
             LIMIT 4
            """
        )
    ]
    pending_docs = int(by_status.get("pending", 0))
    failed_docs = int(by_status.get("failed", 0)) + int(by_status.get("error", 0))
    todo = {
        "pending_documents": pending_docs,
        "failed_documents": failed_docs,
        "total": pending_docs + failed_docs,
    }
    tasks = {
        "by_status": by_status,
        "pending": pending_docs,
        "failed": failed_docs,
    }

    return {
        "success": True,
        "data": {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "scope": {"tenant_id": tenant_id},
            "totals": {
                "spaces": spaces,
                "documents": documents,
                "chunks": chunks,
                "conversations": conversations,
                "answers": answers,
                "citations": citations,
                "questions_today": questions_today,
            },
            "documents_by_status": by_status,
            "documents_by_type": by_type,
            "tasks": tasks,
            "todo": todo,
            "spaces": space_items,
            "recent_documents": recent_documents,
            "recent_answers": recent_answers,
        },
    }


__all__ = ["router"]