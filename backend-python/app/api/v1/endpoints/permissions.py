"""M1 权限端点（M1_API_AUTHORIZATION_DESIGN.md 冻结注册表）。

所有端点走 require_principal -> AuthorizationService.check -> permission_repo 过滤。
"""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Body, Depends, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_app_settings
from app.core.config import Settings
from app.core.exceptions import AppError, ErrorCode, forbidden, not_found, validation_error
from app.core.responses import success_body
from app.db.session import get_session
from app.models.permission import Document, KnowledgeBase, Workspace
from app.repositories import permission_repo
from app.services.authorization import AuthorizationService, KBGrant, KBPermission, Permission, WorkspacePrincipal, WorkspaceRole, ensure_not_last_owner
from app.services.retrieval_scope import build_retrieval_filter, retrieve_documents

router = APIRouter(prefix="/permissions", tags=["权限"])


# ---------- principal 解析（M2-01：生产链路为 AuthGate -> workspace_principal） ----------
# 生产路径：AuthGateMiddleware 在 auth_enabled 时拦截 /permissions/*，验 JWT 并经
# principal_resolver 构建 workspace_principal 写入 scope state；get_principal 只读此可信状态。
# 测试路径：隔离测试可用 dependency_overrides 注入 WorkspacePrincipal（仅测试代码可见，生产不可达）。
# 本函数绝不读取 body/query/header 中的 user_id/role/workspace_id/member_id，天然防伪造。
async def get_principal(request: Request, settings: Settings = Depends(get_app_settings)) -> WorkspacePrincipal:
    principal = getattr(request.state, "workspace_principal", None)
    if principal is not None:
        return principal
    raise AppError(ErrorCode.UNAUTHORIZED, "Unauthorized: missing authentication", http_status=401)


async def _session(settings: Settings = Depends(get_app_settings)):
    async for s in get_session(settings):
        yield s


async def _service(session: AsyncSession, principal: WorkspacePrincipal) -> AuthorizationService:
    grants = await permission_repo.get_kb_grants_map(session, principal)
    return AuthorizationService(grants={k: KBGrant(KBPermission.from_value(v)) for k, v in grants.items()})


def _ws_resp(ws: Workspace) -> dict[str, Any]:
    return {"id": ws.id, "name": ws.name, "tenant_id": ws.tenant_id, "created_by": ws.created_by}


def _kb_resp(kb: KnowledgeBase) -> dict[str, Any]:
    return {"id": kb.id, "workspace_id": kb.workspace_id, "name": kb.name, "description": kb.description, "owner_user_id": kb.owner_user_id}


def _doc_resp(doc: Document) -> dict[str, Any]:
    return {"id": doc.id, "kb_id": doc.kb_id, "workspace_id": doc.workspace_id, "title": doc.title, "content": doc.content, "file_path": doc.file_path, "file_name": doc.file_name, "created_by": doc.created_by}


def _member_resp(m) -> dict[str, Any]:
    return {"user_id": m.user_id, "role": m.role, "status": m.status, "workspace_id": m.workspace_id}


@router.get("/workspace")
async def workspace_info(principal: WorkspacePrincipal = Depends(get_principal), session: AsyncSession = Depends(_session)):
    svc = await _service(session, principal)
    svc.check(principal, Permission.WORKSPACE_VIEW)
    ws = await permission_repo.get_workspace(session, principal.workspace_id)
    if ws is None:
        raise not_found("workspace not found")
    return success_body(_ws_resp(ws))


@router.get("/members")
async def list_members(principal: WorkspacePrincipal = Depends(get_principal), session: AsyncSession = Depends(_session)):
    svc = await _service(session, principal)
    svc.check(principal, Permission.MEMBERS_VIEW)
    rows = await permission_repo.list_workspace_members(session, principal.workspace_id)
    return success_body([_member_resp(r) for r in rows])


@router.post("/members")
async def invite_member(principal: WorkspacePrincipal = Depends(get_principal), session: AsyncSession = Depends(_session), payload: dict = Body(...)):
    svc = await _service(session, principal)
    svc.check(principal, Permission.MEMBERS_INVITE)
    user_id = payload.get("user_id")
    role = payload.get("role", "viewer")
    if not user_id:
        raise validation_error("user_id required")
    target = WorkspaceRole.from_value(str(role))
    if not svc.can_assign_role(principal.role, target):
        raise forbidden("cannot assign this role")
    row = await permission_repo.upsert_member(session, workspace_id=principal.workspace_id, user_id=str(user_id), role=target.value, status=payload.get("status", "active"), invited_by=principal.user_id)
    await permission_repo.append_audit(session, workspace_id=principal.workspace_id, actor_user_id=principal.user_id, action="member.invite", target_type="member", target_id=row.user_id, detail={"role": target.value})
    await session.commit()
    return success_body(_member_resp(row))


@router.delete("/members/{user_id}")
async def remove_member(user_id: str, principal: WorkspacePrincipal = Depends(get_principal), session: AsyncSession = Depends(_session)):
    svc = await _service(session, principal)
    svc.check(principal, Permission.MEMBERS_REMOVE)
    members = await permission_repo.list_workspace_members(session, principal.workspace_id)
    ensure_not_last_owner(members, user_id, new_role=None)
    target = next((r for r in members if r.user_id == user_id), None)
    if target is None:
        raise not_found("member not found")
    await permission_repo.soft_delete_member(session, target)
    await permission_repo.append_audit(session, workspace_id=principal.workspace_id, actor_user_id=principal.user_id, action="member.remove", target_type="member", target_id=user_id)
    await session.commit()
    return success_body({"removed": True})


@router.patch("/members/{user_id}/role")
async def change_role(user_id: str, principal: WorkspacePrincipal = Depends(get_principal), session: AsyncSession = Depends(_session), payload: dict = Body(...)):
    svc = await _service(session, principal)
    svc.check(principal, Permission.MEMBERS_CHANGE_ROLE)
    new_role_raw = payload.get("role")
    if not new_role_raw:
        raise validation_error("role required")
    target = WorkspaceRole.from_value(str(new_role_raw))
    if not svc.can_assign_role(principal.role, target):
        raise forbidden("cannot assign this role")
    members = await permission_repo.list_workspace_members(session, principal.workspace_id)
    ensure_not_last_owner(members, user_id, new_role=target.value)
    row = await permission_repo.upsert_member(session, workspace_id=principal.workspace_id, user_id=user_id, role=target.value)
    await permission_repo.append_audit(session, workspace_id=principal.workspace_id, actor_user_id=principal.user_id, action="member.change_role", target_type="member", target_id=user_id, detail={"role": target.value})
    await session.commit()
    return success_body(_member_resp(row))


@router.get("/knowledge-bases")
async def list_kbs(principal: WorkspacePrincipal = Depends(get_principal), session: AsyncSession = Depends(_session)):
    svc = await _service(session, principal)
    svc.check(principal, Permission.KB_VIEW)
    rows = await permission_repo.list_authorized_knowledge_bases(session, principal)
    return success_body([_kb_resp(r) for r in rows])


@router.post("/knowledge-bases")
async def create_kb(principal: WorkspacePrincipal = Depends(get_principal), session: AsyncSession = Depends(_session), payload: dict = Body(...)):
    svc = await _service(session, principal)
    svc.check(principal, Permission.KB_CREATE)
    kb_id = str(uuid.uuid4())
    kb = KnowledgeBase(id=kb_id, workspace_id=principal.workspace_id, name=str(payload.get("name") or "untitled"), description=payload.get("description"), owner_user_id=principal.user_id)
    session.add(kb)
    # 创建人自动 manage（本人）
    from app.repositories.permission_repo import upsert_kb_member
    from app.services.authorization import KBPermission as KBP
    await session.flush()
    await upsert_kb_member(session, kb_id=kb_id, workspace_id=principal.workspace_id, user_id=principal.user_id, permission=KBP.MANAGE.value, granted_by=principal.user_id)
    await permission_repo.append_audit(session, workspace_id=principal.workspace_id, actor_user_id=principal.user_id, action="kb.create", target_type="kb", target_id=kb_id)
    await session.commit()
    return success_body(_kb_resp(kb))


@router.get("/knowledge-bases/{kb_id}")
async def get_kb(kb_id: str, principal: WorkspacePrincipal = Depends(get_principal), session: AsyncSession = Depends(_session)):
    svc = await _service(session, principal)
    svc.check(principal, Permission.KB_VIEW, kb_id=kb_id)
    kb = await permission_repo.get_authorized_kb(session, principal, kb_id)
    if kb is None:
        raise not_found("knowledge base not found")
    return success_body(_kb_resp(kb))


@router.patch("/knowledge-bases/{kb_id}")
async def update_kb(kb_id: str, principal: WorkspacePrincipal = Depends(get_principal), session: AsyncSession = Depends(_session), payload: dict = Body(...)):
    svc = await _service(session, principal)
    kb = await permission_repo.get_authorized_kb(session, principal, kb_id)
    if kb is None:
        raise not_found("knowledge base not found")
    svc.check(principal, Permission.KB_EDIT, kb_id=kb_id)
    if "name" in payload:
        kb.name = str(payload["name"])
    if "description" in payload:
        kb.description = payload["description"]
    from datetime import datetime, timezone
    kb.updated_at = datetime.now(timezone.utc)
    await session.flush()
    await permission_repo.append_audit(session, workspace_id=principal.workspace_id, actor_user_id=principal.user_id, action="kb.update", target_type="kb", target_id=kb_id)
    await session.commit()
    return success_body(_kb_resp(kb))


@router.delete("/knowledge-bases/{kb_id}")
async def delete_kb(kb_id: str, principal: WorkspacePrincipal = Depends(get_principal), session: AsyncSession = Depends(_session)):
    svc = await _service(session, principal)
    kb = await permission_repo.get_authorized_kb(session, principal, kb_id)
    if kb is None:
        raise not_found("knowledge base not found")
    svc.check(principal, Permission.KB_DELETE, kb_id=kb_id)
    from datetime import datetime, timezone
    kb.deleted_at = datetime.now(timezone.utc)
    kb.updated_at = datetime.now(timezone.utc)
    # 清理 kb_members（软删）
    members = await permission_repo.list_kb_members(session, kb_id)
    for m in members:
        m.deleted_at = datetime.now(timezone.utc)
    await permission_repo.append_audit(session, workspace_id=principal.workspace_id, actor_user_id=principal.user_id, action="kb.delete", target_type="kb", target_id=kb_id)
    await session.commit()
    return success_body({"deleted": True})


@router.post("/knowledge-bases/{kb_id}/members")
async def grant_kb_member(kb_id: str, principal: WorkspacePrincipal = Depends(get_principal), session: AsyncSession = Depends(_session), payload: dict = Body(...)):
    svc = await _service(session, principal)
    kb = await permission_repo.get_authorized_kb(session, principal, kb_id)
    if kb is None:
        raise not_found("knowledge base not found")
    svc.check(principal, Permission.KB_AUTHORIZE, kb_id=kb_id)
    target_user = payload.get("user_id")
    perm_raw = payload.get("permission", "view")
    if not target_user:
        raise validation_error("user_id required")
    target_perm = KBPermission.from_value(str(perm_raw))
    # 授权上限：grant 权限不能超过自己的有效权限
    my_perm = svc.effective_kb_permission(principal, kb_id)
    if my_perm is not None and target_perm.level > my_perm.level:
        raise forbidden("cannot grant higher permission")
    row = await permission_repo.upsert_kb_member(session, kb_id=kb_id, workspace_id=principal.workspace_id, user_id=str(target_user), permission=target_perm.value, granted_by=principal.user_id)
    await permission_repo.append_audit(session, workspace_id=principal.workspace_id, actor_user_id=principal.user_id, action="kb.grant", target_type="kb", target_id=kb_id, detail={"user_id": str(target_user), "permission": target_perm.value})
    await session.commit()
    return success_body({"kb_id": kb_id, "user_id": row.user_id, "permission": row.permission})


@router.delete("/knowledge-bases/{kb_id}/members/{user_id}")
async def revoke_kb_member(kb_id: str, user_id: str, principal: WorkspacePrincipal = Depends(get_principal), session: AsyncSession = Depends(_session)):
    svc = await _service(session, principal)
    kb = await permission_repo.get_authorized_kb(session, principal, kb_id)
    if kb is None:
        raise not_found("knowledge base not found")
    svc.check(principal, Permission.KB_AUTHORIZE, kb_id=kb_id)
    ok = await permission_repo.revoke_kb_member(session, kb_id=kb_id, user_id=user_id)
    if not ok:
        raise not_found("grant not found")
    await permission_repo.append_audit(session, workspace_id=principal.workspace_id, actor_user_id=principal.user_id, action="kb.revoke", target_type="kb", target_id=kb_id, detail={"user_id": user_id})
    await session.commit()
    return success_body({"revoked": True})


@router.get("/documents")
async def list_docs(principal: WorkspacePrincipal = Depends(get_principal), session: AsyncSession = Depends(_session), kb_id: str | None = Query(default=None), limit: int = Query(20, ge=1, le=100)):
    svc = await _service(session, principal)
    svc.check(principal, Permission.DOC_VIEW)
    # 若显式 kb_id 且未授权 -> 404（防枚举），否则过滤
    if kb_id:
        kb = await permission_repo.get_authorized_kb(session, principal, kb_id)
        if kb is None:
            raise not_found("knowledge base not found")
    rows = await permission_repo.list_authorized_documents(session, principal, kb_id=kb_id, limit=limit)
    # 引用复核：每条必有 kb 在授权集
    allowed = set(await permission_repo.allowed_kb_ids(session, principal))
    sources = [_doc_resp(r) for r in rows if r.kb_id in allowed]
    return success_body({"documents": sources, "sources": [{"document_id": r["id"], "kb_id": r["kb_id"]} for r in sources]})


@router.post("/documents")
async def create_doc(principal: WorkspacePrincipal = Depends(get_principal), session: AsyncSession = Depends(_session), payload: dict = Body(...)):
    svc = await _service(session, principal)
    kb_id = payload.get("kb_id")
    if not kb_id:
        raise validation_error("kb_id required")
    kb = await permission_repo.get_authorized_kb(session, principal, str(kb_id))
    if kb is None:
        raise not_found("knowledge base not found")
    svc.check(principal, Permission.DOC_UPLOAD, kb_id=str(kb_id))
    fp = payload.get("file_path")
    if fp and (".." in str(fp) or str(fp).startswith("/") or str(fp).startswith("\\")):
        raise validation_error("invalid file_path")
    doc = Document(id=str(uuid.uuid4()), kb_id=str(kb_id), workspace_id=principal.workspace_id, title=str(payload.get("title") or "untitled"), content=payload.get("content"), file_path=payload.get("file_path"), file_name=payload.get("file_name"), created_by=principal.user_id)
    session.add(doc)
    await session.flush()
    await permission_repo.append_audit(session, workspace_id=principal.workspace_id, actor_user_id=principal.user_id, action="doc.create", target_type="document", target_id=doc.id)
    await session.commit()
    return success_body(_doc_resp(doc))


@router.get("/documents/{document_id}")
async def get_doc(document_id: str, principal: WorkspacePrincipal = Depends(get_principal), session: AsyncSession = Depends(_session)):
    svc = await _service(session, principal)
    found = await permission_repo.get_authorized_document(session, principal, document_id)
    if found is None:
        raise not_found("document not found")
    doc, kb = found
    svc.check(principal, Permission.DOC_VIEW, kb_id=doc.kb_id)
    data = _doc_resp(doc)
    data["citation"] = {"document_id": doc.id, "kb_id": doc.kb_id, "source": doc.title}
    return success_body(data)


@router.patch("/documents/{document_id}")
async def update_doc(document_id: str, principal: WorkspacePrincipal = Depends(get_principal), session: AsyncSession = Depends(_session), payload: dict = Body(...)):
    svc = await _service(session, principal)
    found = await permission_repo.get_authorized_document(session, principal, document_id)
    if found is None:
        raise not_found("document not found")
    doc, kb = found
    svc.check(principal, Permission.DOC_EDIT, kb_id=doc.kb_id)
    if "title" in payload:
        doc.title = str(payload["title"])
    if "content" in payload:
        doc.content = payload["content"]
    from datetime import datetime, timezone
    doc.updated_at = datetime.now(timezone.utc)
    await session.flush()
    await permission_repo.append_audit(session, workspace_id=principal.workspace_id, actor_user_id=principal.user_id, action="doc.update", target_type="document", target_id=document_id)
    await session.commit()
    return success_body(_doc_resp(doc))


@router.delete("/documents/{document_id}")
async def delete_doc(document_id: str, principal: WorkspacePrincipal = Depends(get_principal), session: AsyncSession = Depends(_session)):
    svc = await _service(session, principal)
    found = await permission_repo.get_authorized_document(session, principal, document_id)
    if found is None:
        raise not_found("document not found")
    doc, kb = found
    svc.check(principal, Permission.DOC_DELETE, kb_id=doc.kb_id)
    from datetime import datetime, timezone
    doc.deleted_at = datetime.now(timezone.utc)
    await permission_repo.append_audit(session, workspace_id=principal.workspace_id, actor_user_id=principal.user_id, action="doc.delete", target_type="document", target_id=document_id)
    await session.commit()
    return success_body({"deleted": True})


@router.get("/search")
async def search(principal: WorkspacePrincipal = Depends(get_principal), session: AsyncSession = Depends(_session), q: str = Query("", max_length=500), limit: int = Query(20, ge=1, le=100)):
    svc = await _service(session, principal)
    svc.check(principal, Permission.SEARCH)
    rows = await permission_repo.search_documents(session, principal, q, limit=limit)
    return success_body({"results": [_doc_resp(r) for r in rows], "filter": build_retrieval_filter(workspace_id=principal.workspace_id, allowed_kb_ids=await permission_repo.allowed_kb_ids(session, principal))})


@router.post("/rag/retrieve")
async def rag_retrieve(principal: WorkspacePrincipal = Depends(get_principal), session: AsyncSession = Depends(_session), payload: dict = Body(...)):
    svc = await _service(session, principal)
    svc.check(principal, Permission.RAG_RETRIEVE)
    query = str(payload.get("query") or "")[:500]
    top_k = int(payload.get("top_k", 10))
    kb_id = payload.get("kb_id")
    if kb_id:
        kb = await permission_repo.get_authorized_kb(session, principal, str(kb_id))
        if kb is None:
            raise not_found("knowledge base not found")
        # 单 KB 范围 RAG：仅检索该 KB
        rows = [r for r in await permission_repo.search_documents(session, principal, query, limit=min(50, max(1, top_k))) if r.kb_id == str(kb_id)]
    else:
        rows = await retrieve_documents(session, principal, query, limit=min(50, max(1, top_k)))
    chunks = [{"document_id": r.id, "kb_id": r.kb_id, "title": r.title, "content": (r.content or "")[:2000]} for r in rows]
    return success_body({"chunks": chunks, "filter": build_retrieval_filter(workspace_id=principal.workspace_id, allowed_kb_ids=await permission_repo.allowed_kb_ids(session, principal))})


@router.get("/files/{document_id}/download")
async def download_file(document_id: str, principal: WorkspacePrincipal = Depends(get_principal), session: AsyncSession = Depends(_session), is_export: bool = Query(False)):
    svc = await _service(session, principal)
    found = await permission_repo.get_authorized_document(session, principal, document_id)
    if found is None:
        raise not_found("document not found")
    doc, kb = found
    svc.check(principal, Permission.FILE_DOWNLOAD, kb_id=doc.kb_id)
    fp = doc.file_path or ""
    if fp and (fp.startswith("/") or fp.startswith("\\") or ".." in fp):
        raise forbidden("forbidden")
    await permission_repo.append_audit(session, workspace_id=principal.workspace_id, actor_user_id=principal.user_id, action="file.download" + (".export" if is_export else ""), target_type="document", target_id=document_id, detail={"is_export": is_export})
    await session.commit()
    return success_body({"document_id": doc.id, "kb_id": doc.kb_id, "file_name": doc.file_name or doc.title, "file_path": fp, "is_export": is_export})


@router.get("/audit")
async def list_audit(principal: WorkspacePrincipal = Depends(get_principal), session: AsyncSession = Depends(_session), limit: int = Query(50, ge=1, le=100)):
    svc = await _service(session, principal)
    svc.check(principal, Permission.AUDIT_VIEW)
    rows = await permission_repo.list_audit_events(session, principal.workspace_id, limit=limit)
    return success_body([{"id": r.id, "actor_user_id": r.actor_user_id, "action": r.action, "target_type": r.target_type, "target_id": r.target_id, "detail": r.detail, "created_at": r.created_at.isoformat() if r.created_at else None} for r in rows])
