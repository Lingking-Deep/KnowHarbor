"""M1 统一授权服务（文档：M1_PERMISSION_ARCHITECTURE.md §3-§5）。

- Role/Permission 矩阵为单源（M1_ROLE_PERMISSION_MATRIX.md）。
- Member 映射 Go contributor；KBPermission 单调。
- 默认拒绝；Owner bypass 仅 Owner；Admin 仍需 KB 授权。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Literal

from app.core.exceptions import AppError, ErrorCode, forbidden, not_found


class WorkspaceRole(str, Enum):
    OWNER = "owner"
    ADMIN = "admin"
    MEMBER = "member"
    VIEWER = "viewer"

    @property
    def level(self) -> int:
        return {WorkspaceRole.OWNER: 40, WorkspaceRole.ADMIN: 30, WorkspaceRole.MEMBER: 20, WorkspaceRole.VIEWER: 10}[self]

    def has_role(self, required: WorkspaceRole) -> bool:
        return self.level >= required.level

    @classmethod
    def from_value(cls, value: str) -> WorkspaceRole:
        # Go 兼容别名
        alias = {"contributor": "member"}
        v = alias.get((value or "").strip().lower(), (value or "").strip().lower())
        try:
            return cls(v)
        except ValueError:
            raise forbidden(f"unknown role: {value}") from None


class KBPermission(str, Enum):
    VIEW = "view"
    USE = "use"
    EDIT = "edit"
    MANAGE = "manage"

    @property
    def level(self) -> int:
        return {KBPermission.VIEW: 1, KBPermission.USE: 2, KBPermission.EDIT: 3, KBPermission.MANAGE: 4}[self]

    def has(self, required: KBPermission) -> bool:
        return self.level >= required.level

    @classmethod
    def from_value(cls, value: str) -> KBPermission:
        # Go OrgMemberRole 映射：editor->edit, admin->manage
        alias = {"editor": "edit", "admin": "manage", "viewer": "view", "use": "use"}
        try:
            return cls(alias.get((value or "").strip().lower(), (value or "").strip().lower()))
        except ValueError:
            raise forbidden(f"unknown kb permission: {value}") from None


class Permission(str, Enum):
    AUTH_LOGIN = "auth.login"
    WORKSPACE_VIEW = "workspace.view"
    MEMBERS_VIEW = "members.view"
    MEMBERS_INVITE = "members.invite"
    MEMBERS_REMOVE = "members.remove"
    MEMBERS_CHANGE_ROLE = "members.change_role"
    KB_CREATE = "kb.create"
    KB_VIEW = "kb.view"
    KB_EDIT = "kb.edit"
    KB_DELETE = "kb.delete"
    KB_AUTHORIZE = "kb.authorize"
    DOC_UPLOAD = "doc.upload"
    DOC_VIEW = "doc.view"
    DOC_EDIT = "doc.edit"
    DOC_DELETE = "doc.delete"
    SEARCH = "search"
    RAG_RETRIEVE = "rag.retrieve"
    QA_ASK = "qa.ask"
    CITATION_VIEW = "citation.view"
    FILE_DOWNLOAD = "file.download"
    AUDIT_VIEW = "audit.view"


# M1_ROLE_PERMISSION_MATRIX.md 冻结矩阵
ROLE_PERMISSIONS: dict[WorkspaceRole, set[Permission]] = {
    WorkspaceRole.OWNER: set(Permission),
    WorkspaceRole.ADMIN: {
        Permission.AUTH_LOGIN, Permission.WORKSPACE_VIEW, Permission.MEMBERS_VIEW,
        Permission.MEMBERS_INVITE, Permission.MEMBERS_REMOVE, Permission.MEMBERS_CHANGE_ROLE,
        Permission.KB_CREATE, Permission.KB_VIEW, Permission.KB_EDIT, Permission.KB_DELETE,
        Permission.KB_AUTHORIZE, Permission.DOC_UPLOAD, Permission.DOC_VIEW, Permission.DOC_EDIT,
        Permission.DOC_DELETE, Permission.SEARCH, Permission.RAG_RETRIEVE, Permission.QA_ASK,
        Permission.CITATION_VIEW, Permission.FILE_DOWNLOAD, Permission.AUDIT_VIEW,
    },
    WorkspaceRole.MEMBER: {
        Permission.AUTH_LOGIN, Permission.WORKSPACE_VIEW, Permission.MEMBERS_VIEW,
        Permission.KB_CREATE, Permission.KB_VIEW, Permission.KB_EDIT,
        Permission.DOC_UPLOAD, Permission.DOC_VIEW, Permission.DOC_EDIT, Permission.DOC_DELETE,
        Permission.SEARCH, Permission.RAG_RETRIEVE, Permission.QA_ASK, Permission.CITATION_VIEW,
        Permission.FILE_DOWNLOAD,
    },
    WorkspaceRole.VIEWER: {
        Permission.AUTH_LOGIN, Permission.WORKSPACE_VIEW, Permission.MEMBERS_VIEW,
        Permission.KB_VIEW, Permission.DOC_VIEW, Permission.SEARCH, Permission.RAG_RETRIEVE,
        Permission.QA_ASK, Permission.CITATION_VIEW, Permission.FILE_DOWNLOAD,
    },
}

# 操作 -> 所需 KB 级别（无 KB 上下文则忽略）
KB_LEVEL_REQUIRED: dict[Permission, KBPermission | None] = {
    Permission.KB_VIEW: KBPermission.VIEW,
    Permission.KB_EDIT: KBPermission.EDIT,
    Permission.KB_DELETE: KBPermission.MANAGE,
    Permission.KB_AUTHORIZE: KBPermission.MANAGE,
    Permission.DOC_UPLOAD: KBPermission.EDIT,
    Permission.DOC_VIEW: KBPermission.VIEW,
    Permission.DOC_EDIT: KBPermission.EDIT,
    Permission.DOC_DELETE: KBPermission.EDIT,
    Permission.SEARCH: KBPermission.USE,
    Permission.RAG_RETRIEVE: KBPermission.USE,
    Permission.QA_ASK: KBPermission.USE,
    Permission.CITATION_VIEW: KBPermission.VIEW,
    Permission.FILE_DOWNLOAD: KBPermission.VIEW,
}

MemberStatus = Literal["active", "invited", "disabled"]


@dataclass(frozen=True)
class WorkspacePrincipal:
    user_id: str
    workspace_id: str
    role: WorkspaceRole
    status: MemberStatus = "active"
    is_active: bool = True

    @property
    def is_owner(self) -> bool:
        return self.role == WorkspaceRole.OWNER

    @property
    def member_active(self) -> bool:
        return self.status == "active" and self.is_active


@dataclass
class KBGrant:
    permission: KBPermission


@dataclass
class AuthorizationService:
    """无状态判断；KB 授权由调用方注入 per-request 快照（不可变）。"""

    grants: dict[str, KBGrant] = field(default_factory=dict)

    def check(self, principal: WorkspacePrincipal, permission: Permission, *, kb_id: str | None = None, kb_workspace_id: str | None = None) -> None:
        """通过 raise AppError 表示拒绝。"""
        if not principal.member_active:
            raise forbidden("member is not active")
        if kb_workspace_id is not None and kb_workspace_id != principal.workspace_id:
            raise not_found("knowledge base not found")
        # 角色矩阵
        if permission not in ROLE_PERMISSIONS.get(principal.role, set()):
            raise forbidden("forbidden")
        # KB 资源
        required = KB_LEVEL_REQUIRED.get(permission)
        if kb_id is not None and required is not None:
            if principal.is_owner:
                return
            grant = self.grants.get(kb_id)
            if grant is None:
                # 直接 ID 场景 -> 404 防枚举
                raise not_found("knowledge base not found")
            if not grant.permission.has(required):
                raise forbidden("forbidden")

    def role_allows(self, role: WorkspaceRole, permission: Permission) -> bool:
        return permission in ROLE_PERMISSIONS.get(role, set())

    def effective_kb_permission(self, principal: WorkspacePrincipal, kb_id: str) -> KBPermission | None:
        if principal.is_owner:
            return KBPermission.MANAGE
        grant = self.grants.get(kb_id)
        return grant.permission if grant else None

    def can_assign_role(self, assigner: WorkspaceRole, target: WorkspaceRole) -> bool:
        """Admin 不能产生 Admin/Owner，老 Owner 才能。"""
        if assigner == WorkspaceRole.OWNER:
            return True
        # Admin 仅可授 viewer/member
        return target in (WorkspaceRole.VIEWER, WorkspaceRole.MEMBER)


def owner_count(rows: list[object]) -> int:
    c = 0
    for r in rows:
        role = getattr(r, "role", None)
        status = getattr(r, "status", None)
        deleted = getattr(r, "deleted_at", None)
        if role == "owner" and status == "active" and deleted is None:
            c += 1
    return c


def ensure_not_last_owner(members: list, target_user_id: str, *, new_role: str | None = None) -> None:
    """移除/降权前调用。new_role=None 表示移除。"""
    target = None
    for r in members:
        if getattr(r, "user_id", None) == target_user_id:
            target = r
            break
    if target is None:
        raise not_found("member not found")
    if getattr(target, "role", None) != "owner" or getattr(target, "status", None) != "active" or getattr(target, "deleted_at", None) is not None:
        return
    if new_role is not None and new_role == "owner":
        return  # 升 Owner 不会减少
    if owner_count(members) <= 1:
        raise AppError(ErrorCode.CONFLICT, "last owner is protected", http_status=409)


SENSITIVE_DETAIL_KEYS = {"password", "token", "secret", "jwt", "authorization"}

def sanitize_detail(detail: dict | None) -> dict | None:
    if not detail:
        return None
    out = {}
    for k, v in detail.items():
        kl = str(k).lower()
        if any(s in kl for s in SENSITIVE_DETAIL_KEYS):
            out[k] = "***"
        else:
            out[k] = v
    return out
