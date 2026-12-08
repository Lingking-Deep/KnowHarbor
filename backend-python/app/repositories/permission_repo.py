"""M1 权限 Repository（授权过滤的唯一入口）。

设计：M1_PERMISSION_ARCHITECTURE.md §6。Controller 不裸查，必须经本模块。
全部 SQLAlchemy 绑定参数，禁止字符串拼接用户输入。
"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import delete, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.permission import AuditEvent, Document, KBMember, KnowledgeBase, Workspace, WorkspaceMember
from app.services.authorization import WorkspacePrincipal, sanitize_detail


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ---------- workspace/members ----------
async def get_workspace(session: AsyncSession, workspace_id: str) -> Workspace | None:
    return (await session.execute(select(Workspace).where(Workspace.id == workspace_id, Workspace.deleted_at.is_(None)))).scalar_one_or_none()


async def list_workspace_members(session: AsyncSession, workspace_id: str) -> list[WorkspaceMember]:
    return list((await session.execute(select(WorkspaceMember).where(WorkspaceMember.workspace_id == workspace_id, WorkspaceMember.deleted_at.is_(None)).order_by(WorkspaceMember.id))).scalars().all())


async def get_member(session: AsyncSession, workspace_id: str, user_id: str) -> WorkspaceMember | None:
    return (await session.execute(select(WorkspaceMember).where(WorkspaceMember.workspace_id == workspace_id, WorkspaceMember.user_id == user_id, WorkspaceMember.deleted_at.is_(None)))).scalar_one_or_none()


async def upsert_member(session: AsyncSession, *, workspace_id: str, user_id: str, role: str, status: str = "active", invited_by: str | None = None) -> WorkspaceMember:
    existing = await get_member(session, workspace_id, user_id)
    if existing is None:
        # 尝试复活软删行
        revival = (await session.execute(select(WorkspaceMember).where(WorkspaceMember.workspace_id == workspace_id, WorkspaceMember.user_id == user_id))).scalar_one_or_none()
        if revival is not None:
            revival.role = role
            revival.status = status
            revival.deleted_at = None
            revival.invited_by = invited_by
            revival.joined_at = _now() if status == "active" else revival.joined_at
            revival.updated_at = _now()
            await session.flush()
            return revival
        row = WorkspaceMember(workspace_id=workspace_id, user_id=user_id, role=role, status=status, invited_by=invited_by, joined_at=_now() if status == "active" else None)
        session.add(row)
        await session.flush()
        return row
    existing.role = role
    existing.status = status
    existing.invited_by = invited_by
    if status == "active" and existing.joined_at is None:
        existing.joined_at = _now()
    existing.updated_at = _now()
    await session.flush()
    return existing


async def soft_delete_member(session: AsyncSession, row: WorkspaceMember) -> None:
    row.status = "disabled"
    row.deleted_at = _now()
    row.updated_at = _now()
    await session.flush()


# ---------- knowledge bases (强制过滤) ----------
async def list_authorized_knowledge_bases(session: AsyncSession, principal: WorkspacePrincipal) -> list[KnowledgeBase]:
    stmt = select(KnowledgeBase).where(KnowledgeBase.workspace_id == principal.workspace_id, KnowledgeBase.deleted_at.is_(None))
    if not principal.is_owner:
        stmt = stmt.where(
            KBMember.kb_id == KnowledgeBase.id,
            KBMember.workspace_id == principal.workspace_id,
            KBMember.user_id == principal.user_id,
            KBMember.deleted_at.is_(None),
        )
    stmt = stmt.order_by(KnowledgeBase.created_at.desc(), KnowledgeBase.id)
    return list((await session.execute(stmt)).scalars().all())


async def get_authorized_kb(session: AsyncSession, principal: WorkspacePrincipal, kb_id: str) -> KnowledgeBase | None:
    stmt = select(KnowledgeBase).where(KnowledgeBase.id == kb_id, KnowledgeBase.workspace_id == principal.workspace_id, KnowledgeBase.deleted_at.is_(None))
    if not principal.is_owner:
        stmt = stmt.where(
            KBMember.kb_id == KnowledgeBase.id,
            KBMember.workspace_id == principal.workspace_id,
            KBMember.user_id == principal.user_id,
            KBMember.deleted_at.is_(None),
        )
    return (await session.execute(stmt)).scalar_one_or_none()


async def get_kb_grants_map(session: AsyncSession, principal: WorkspacePrincipal) -> dict[str, str]:
    if principal.is_owner:
        return {}
    rows = (await session.execute(select(KBMember).where(KBMember.workspace_id == principal.workspace_id, KBMember.user_id == principal.user_id, KBMember.deleted_at.is_(None)))).scalars().all()
    return {r.kb_id: r.permission for r in rows}


async def list_kb_members(session: AsyncSession, kb_id: str) -> list[KBMember]:
    return list((await session.execute(select(KBMember).where(KBMember.kb_id == kb_id, KBMember.deleted_at.is_(None)).order_by(KBMember.id))).scalars().all())


async def get_kb_member(session: AsyncSession, kb_id: str, user_id: str) -> KBMember | None:
    return (await session.execute(select(KBMember).where(KBMember.kb_id == kb_id, KBMember.user_id == user_id, KBMember.deleted_at.is_(None)))).scalar_one_or_none()


async def upsert_kb_member(session: AsyncSession, *, kb_id: str, workspace_id: str, user_id: str, permission: str, granted_by: str) -> KBMember:
    existing = await get_kb_member(session, kb_id, user_id)
    if existing is None:
        revival = (await session.execute(select(KBMember).where(KBMember.kb_id == kb_id, KBMember.user_id == user_id))).scalar_one_or_none()
        if revival is not None:
            revival.workspace_id = workspace_id
            revival.permission = permission
            revival.granted_by = granted_by
            revival.deleted_at = None
            revival.updated_at = _now()
            revival.granted_at = _now()
            await session.flush()
            return revival
        row = KBMember(kb_id=kb_id, workspace_id=workspace_id, user_id=user_id, permission=permission, granted_by=granted_by)
        session.add(row)
        await session.flush()
        return row
    existing.workspace_id = workspace_id
    existing.permission = permission
    existing.granted_by = granted_by
    existing.updated_at = _now()
    await session.flush()
    return existing


async def revoke_kb_member(session: AsyncSession, *, kb_id: str, user_id: str) -> bool:
    row = await get_kb_member(session, kb_id, user_id)
    if row is None:
        return False
    row.deleted_at = _now()
    row.updated_at = _now()
    await session.flush()
    return True


async def allowed_kb_ids(session: AsyncSession, principal: WorkspacePrincipal) -> list[str]:
    if principal.is_owner:
        rows = (await session.execute(select(KnowledgeBase.id).where(KnowledgeBase.workspace_id == principal.workspace_id, KnowledgeBase.deleted_at.is_(None)))).scalars().all()
        return list(rows)
    mapping = await get_kb_grants_map(session, principal)
    return list(mapping.keys())


# ---------- documents (必须经 KB 授权 JOIN) ----------
async def list_authorized_documents(session: AsyncSession, principal: WorkspacePrincipal, *, kb_id: str | None = None, limit: int = 100) -> list[Document]:
    limit = max(1, min(100, limit))
    stmt = select(Document).where(Document.workspace_id == principal.workspace_id, Document.deleted_at.is_(None))
    if kb_id:
        stmt = stmt.where(Document.kb_id == kb_id)
    if not principal.is_owner:
        stmt = stmt.where(
            KBMember.kb_id == Document.kb_id,
            KBMember.workspace_id == principal.workspace_id,
            KBMember.user_id == principal.user_id,
            KBMember.deleted_at.is_(None),
        )
    stmt = stmt.order_by(Document.created_at.desc()).limit(limit)
    return list((await session.execute(stmt)).scalars().all())


async def get_authorized_document(session: AsyncSession, principal: WorkspacePrincipal, document_id: str) -> tuple[Document, KnowledgeBase] | None:
    # 先取 doc（workspace 隔离），再查 KB 授权
    doc = (await session.execute(select(Document).where(Document.id == document_id, Document.workspace_id == principal.workspace_id, Document.deleted_at.is_(None)))).scalar_one_or_none()
    if doc is None:
        return None
    kb = await get_authorized_kb(session, principal, doc.kb_id)
    if kb is None:
        return None
    return doc, kb


async def search_documents(session: AsyncSession, principal: WorkspacePrincipal, query: str, *, limit: int = 20) -> list[Document]:
    """先按 allowed KB 过滤再检索（M1-10）。"""
    limit = max(1, min(100, limit))
    q = (query or "").strip()
    stmt = select(Document).where(Document.workspace_id == principal.workspace_id, Document.deleted_at.is_(None))
    if not principal.is_owner:
        stmt = stmt.where(
            KBMember.kb_id == Document.kb_id,
            KBMember.workspace_id == principal.workspace_id,
            KBMember.user_id == principal.user_id,
            KBMember.deleted_at.is_(None),
        )
    if q:
        # 参数绑定，无注入
        stmt = stmt.where(or_(Document.title.ilike(f"%{q}%"), Document.content.ilike(f"%{q}%")))
    stmt = stmt.order_by(Document.created_at.desc()).limit(limit)
    return list((await session.execute(stmt)).scalars().all())


# ---------- audit ----------
async def append_audit(session: AsyncSession, *, workspace_id: str, actor_user_id: str, action: str, target_type: str | None = None, target_id: str | None = None, detail: dict | None = None) -> AuditEvent:
    row = AuditEvent(workspace_id=workspace_id, actor_user_id=actor_user_id, action=action, target_type=target_type, target_id=target_id, detail=sanitize_detail(detail))
    session.add(row)
    await session.flush()
    return row


async def list_audit_events(session: AsyncSession, workspace_id: str, *, limit: int = 50) -> list[AuditEvent]:
    limit = max(1, min(100, limit))
    return list((await session.execute(select(AuditEvent).where(AuditEvent.workspace_id == workspace_id).order_by(AuditEvent.id.desc()).limit(limit))).scalars().all())
