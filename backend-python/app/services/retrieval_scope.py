"""M1 检索范围计算与过滤（M1_PERMISSION_ARCHITECTURE.md §7）。

向量客户端尚未接入时返回结构化 filter 供 PG/Milvus/Qdrant 映射。
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.permission import Document
from app.repositories import permission_repo
from app.services.authorization import WorkspacePrincipal


async def compute_allowed_kb_ids(session: AsyncSession, principal: WorkspacePrincipal) -> list[str]:
    return await permission_repo.allowed_kb_ids(session, principal)


def build_retrieval_filter(*, workspace_id: str, allowed_kb_ids: list[str]) -> dict:
    """兼容 Pinecone/Qdrant 语义的 payload filter（PG 侧用 WHERE IN）。"""
    return {"workspace_id": workspace_id, "kb_id": {"$in": list(allowed_kb_ids)}}


def verify_retrieved(candidates: list[Document], allowed_kb_ids: list[str]) -> list[Document]:
    allowed = set(allowed_kb_ids)
    out: list[Document] = []
    for c in candidates:
        if c.kb_id in allowed:
            out.append(c)
    return out


async def retrieve_documents(session: AsyncSession, principal: WorkspacePrincipal, query: str, *, limit: int = 20) -> list[Document]:
    limit = max(1, min(50, limit))
    allowed = await compute_allowed_kb_ids(session, principal)
    if not allowed:
        return []
    # 1) 范围已经在 SQL 层过滤；2) 复核一层防绕过
    docs = await permission_repo.search_documents(session, principal, query, limit=limit)
    return verify_retrieved(docs, allowed)
