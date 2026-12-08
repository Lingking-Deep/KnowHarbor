"""KB 成员管理服务（M2-08 第 8 批：KB 成员管理 Python 化）。

完整对齐契约 契约定义 + 契约定义
的三层判定：

    第 1 层 authorizeKBForMembers  —— 能看见这个 KB 吗？
        a) 身份完整性：tenant_id<=0 或 user_id 空 -> 401（Go NewUnauthorizedError）
        b) KB 存在性：不存在/已软删 -> 404 "knowledge base not found"
        c) 租户匹配：kb.tenant_id != caller.tenant_id -> 403
           "Permission denied to access this knowledge base"
        d) 非 Owner 必须持 kb_members live 行（任意 role）-> 否则 403 同上
           注意：这一层在 Go 里查询失败返回 503 "cannot verify KB access right now"，
           Python 同样区分"查不到（403）"与"查失败（503）"。

    第 2 层 canManageKBMembers  —— 能不能改成员？
        Owner -> 放行；
        否则 kb_members role == manager（**严格等于**，不是 >= editor）-> 放行；
        其余 -> 403 "only a workspace owner or KB manager can manage KB members"

    第 3 层 业务校验（仅授予）
        - role ∈ {viewer, editor, manager}（非法 -> 400
          "role must be one of viewer/editor/manager"）
        - 目标 email 必须对应已注册用户 -> 否则 404
          "user with this email is not registered"
        - 目标必须已是本工作空间 active 成员 -> 否则 400
          "target user is not an active workspace member"

响应契约（**必须与契约逐字段一致**，前端零改造）：
    GET    /knowledge-bases/{id}/members          -> 200 {success, data:{members:[{user_id,email,username,role}]}}
    POST   /knowledge-bases/{id}/members          -> 201 {success, data:{user_id,email,username,role}}
    DELETE /knowledge-bases/{id}/members/{user_id} -> 200 {success, message:"KB member removed"}

审计：契约层的 KB 成员增删改**不写 audit_logs 行**（实测 handler/service 均无审计调用）。
Python 保持同一语义，不新增 DB 审计行（避免制造与契约不同的第二套事实源），
改为结构化应用日志 `audit_event=kb_member_*`，包含 actor/target/kb/role/outcome，
与既有 `_audit_kb_delete` 风格一致。
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.exceptions import AppError, ErrorCode, bad_request, not_found, service_unavailable
from app.core.logging import get_logger
from app.repositories import kb_member_repo
from app.repositories.kb_member_repo import (
    KBMemberRepoError,
    VALID_KB_ROLES,
    get_active_workspace_membership,
    get_live_member,
    get_user_by_email,
    get_users_by_ids,
    list_members,
    revoke_member,
    upsert_member,
)
from app.repositories.kb_write_repo import get_knowledge_base_by_id
from app.services.auth_service import ROLE_LEVEL, ROLE_OWNER

logger = get_logger(__name__)

# 管理 KB 成员所需的最小 KB 角色（Go：role == KBRoleManager，严格等值）
REQUIRED_MANAGE = "manager"

_MSG_KB_NOT_FOUND = "knowledge base not found"
_MSG_PERMISSION_DENIED = "Permission denied to access this knowledge base"
_MSG_MANAGE_DENIED = "only a workspace owner or KB manager can manage KB members"
_MSG_VERIFY_UNAVAILABLE = "cannot verify KB access right now"
_MSG_ROLE_INVALID = "role must be one of viewer/editor/manager"
_MSG_USER_NOT_FOUND = "user with this email is not registered"
_MSG_NOT_ACTIVE_MEMBER = "target user is not an active workspace member"
_MSG_USER_ID_REQUIRED = "user_id is required"
_MSG_KB_ID_REQUIRED = "knowledge base ID is required"
_MSG_EMAIL_REQUIRED = "email is required"


class KBMemberDenied(Exception):
    """成员管理被拒（403）。"""

    def __init__(self, message: str = _MSG_MANAGE_DENIED) -> None:
        super().__init__(message)
        self.message = message


class KBMemberNotFound(Exception):
    """KB 或用户不存在（404）。"""

    def __init__(self, message: str = _MSG_KB_NOT_FOUND) -> None:
        super().__init__(message)
        self.message = message


class KBMemberInvalid(Exception):
    """请求语义不合法（400）。"""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class KBMemberVerifyUnavailable(Exception):
    """KB 授权状态无法确认（503，对齐契约 ServiceUnavailable）。"""

    def __init__(self, message: str = _MSG_VERIFY_UNAVAILABLE) -> None:
        super().__init__(message)
        self.message = message


# ---------------------------------------------------------------- 身份读取
def _tenant_of(principal: Any) -> int:
    return int(getattr(principal, "tenant_id", 0) or 0)


def _user_of(principal: Any) -> str:
    user = getattr(principal, "user", None)
    if isinstance(user, dict) and user.get("id"):
        return str(user["id"])
    return str(getattr(principal, "user_id", "") or "")


def _role_of(principal: Any) -> str | None:
    role = getattr(principal, "role", None)
    if role is None:
        return None
    value = getattr(role, "value", role)
    return str(value).lower() if value else None


# ---------------------------------------------------------------- 第 1 层
async def authorize_kb_for_members(
    session: AsyncSession, principal: Any, kb_id: str
) -> dict[str, Any]:
    """对齐契约 authorizeKBForMembers：能看见这个 KB 才继续。

    抛 KBMemberNotFound(404) / KBMemberDenied(403) / KBMemberVerifyUnavailable(503)。
    """
    kb_id = (kb_id or "").strip()
    if not kb_id:
        raise KBMemberInvalid(_MSG_KB_ID_REQUIRED)

    tenant_id = _tenant_of(principal)
    user_id = _user_of(principal)
    if tenant_id <= 0 or not user_id:
        # Go: NewUnauthorizedError("Unauthorized") -> 401
        raise AppError(ErrorCode.UNAUTHORIZED, "Unauthorized", http_status=401)

    try:
        kb = await get_knowledge_base_by_id(session, kb_id)
    except Exception as exc:  # noqa: BLE001 - 查询失败区分于"不存在"
        logger.warning(
            "kb member: kb lookup failed",
            extra={"kb_id": kb_id, "error_type": type(exc).__name__},
        )
        raise KBMemberVerifyUnavailable() from exc
    if kb is None:
        raise KBMemberNotFound()

    if int(kb.get("tenant_id") or 0) != tenant_id:
        raise KBMemberDenied(_MSG_PERMISSION_DENIED)

    role = _role_of(principal)
    if role != ROLE_OWNER:
        try:
            _, ok = await _live_role(session, kb_id, user_id)
        except KBMemberRepoError as exc:
            raise KBMemberVerifyUnavailable() from exc
        if not ok:
            raise KBMemberDenied(_MSG_PERMISSION_DENIED)

    return kb


async def _live_role(
    session: AsyncSession, kb_id: str, user_id: str
) -> tuple[str, bool]:
    row = await get_live_member(session, kb_id, user_id)
    if row is None:
        return "", False
    return str(row.get("role") or ""), True


# ---------------------------------------------------------------- 第 2 层
async def can_manage_kb_members(
    session: AsyncSession, principal: Any, kb_id: str
) -> bool:
    """对齐契约 canManageKBMembers：Owner 或 KB manager（严格等值）。

    查询失败抛 KBMemberRepoError（Go 映射为 500）。
    """
    if _role_of(principal) == ROLE_OWNER:
        return True
    user_id = _user_of(principal)
    if not user_id:
        return False
    role, ok = await _live_role(session, kb_id, user_id)
    return ok and role == REQUIRED_MANAGE


def _require_role(role: str | None) -> None:
    """对齐契约 归属层的角色兜底（成员管理只要求可见，不额外限制 workspace 角色）。"""
    # 契约层的成员管理路由守卫是 g.Viewer()（工作空间 viewer 及以上即可观察），
    # 真正的收紧在 canManageKBMembers。此处保留最小断言：角色必须已知。
    if role is not None and role not in ROLE_LEVEL:
        raise KBMemberDenied(_MSG_PERMISSION_DENIED)


# ---------------------------------------------------------------- 用例
def _member_item(row: dict[str, Any], user: dict[str, Any] | None) -> dict[str, Any]:
    """对齐契约 kbMemberItem JSON：user_id / email / username / role。"""
    user = user or {}
    return {
        "user_id": row.get("user_id"),
        "email": user.get("email") or "",
        "username": user.get("username") or "",
        "role": row.get("role"),
    }


async def list_kb_members(
    session: AsyncSession, principal: Any, kb_id: str, *, settings: Settings | None = None
) -> list[dict[str, Any]]:
    """GET /knowledge-bases/{id}/members：返回 live 授权 + 用户展示信息。

    语义：任何能看到该 KB 的成员都可读成员名单（Go 路由守卫为 g.Viewer()，
    可见性由 authorizeKBForMembers 决定，不额外要求 manager）。
    """
    kb = await authorize_kb_for_members(session, principal, kb_id)
    try:
        rows = await list_members(session, kb["id"])
        users = await get_users_by_ids(session, [str(r["user_id"]) for r in rows])
    except KBMemberRepoError as exc:
        logger.warning(
            "kb member: list failed",
            extra={"kb_id": kb["id"], "error_type": type(exc).__name__},
        )
        raise KBMemberVerifyUnavailable() from exc

    items = [_member_item(r, users.get(str(r["user_id"]))) for r in rows]
    _audit(
        "kb_member_listed",
        principal=principal,
        kb_id=str(kb["id"]),
        outcome="success",
        count=len(items),
    )
    return items


async def grant_kb_member(
    session: AsyncSession,
    principal: Any,
    kb_id: str,
    *,
    email: str,
    role: str,
) -> dict[str, Any]:
    """POST /knowledge-bases/{id}/members：授予或更新一个成员的角色。

    - role 校验 -> 400
    - 目标用户不存在 -> 404
    - 目标非本工作空间 active 成员 -> 400
    授予与"成员资格校验"处于**同一事务**由调用方（端点）提交，
    避免"校验通过后成员被移除"的竞态放大。
    """
    kb = await authorize_kb_for_members(session, principal, kb_id)
    try:
        can_manage = await can_manage_kb_members(session, principal, kb["id"])
    except KBMemberRepoError as exc:
        logger.warning(
            "kb member: manage check failed",
            extra={"kb_id": kb["id"], "error_type": type(exc).__name__},
        )
        raise KBMemberVerifyUnavailable() from exc
    if not can_manage:
        _audit("kb_member_grant_denied", principal=principal, kb_id=str(kb["id"]),
               outcome="denied", target_email=_mask_email(email), role=role)
        raise KBMemberDenied(_MSG_MANAGE_DENIED)

    normalized_role = (role or "").strip().lower()
    if normalized_role not in VALID_KB_ROLES:
        raise KBMemberInvalid(_MSG_ROLE_INVALID)

    target_email = (email or "").strip()
    if not target_email:
        raise KBMemberInvalid(_MSG_EMAIL_REQUIRED)

    try:
        target = await get_user_by_email(session, target_email)
    except KBMemberRepoError as exc:
        raise KBMemberVerifyUnavailable() from exc
    if target is None:
        raise KBMemberNotFound(_MSG_USER_NOT_FOUND)

    try:
        membership = await get_active_workspace_membership(
            session, str(target["id"]), int(kb.get("tenant_id") or 0)
        )
    except KBMemberRepoError as exc:
        raise KBMemberVerifyUnavailable() from exc
    if membership is None:
        raise KBMemberInvalid(_MSG_NOT_ACTIVE_MEMBER)

    try:
        row = await upsert_member(
            session,
            kb_id=str(kb["id"]),
            user_id=str(target["id"]),
            role=normalized_role,
            updated_by=_user_of(principal),
        )
    except KBMemberRepoError as exc:
        logger.warning(
            "kb member: grant failed",
            extra={"kb_id": kb["id"], "error_type": type(exc).__name__},
        )
        raise KBMemberVerifyUnavailable() from exc

    _audit(
        "kb_member_granted",
        principal=principal,
        kb_id=str(kb["id"]),
        outcome="success",
        target_user_id=str(target["id"]),
        role=normalized_role,
    )
    return _member_item(row, target)


async def revoke_kb_member(
    session: AsyncSession, principal: Any, kb_id: str, user_id: str
) -> None:
    """DELETE /knowledge-bases/{id}/members/{user_id}：软删授权（幂等）。

    契约层的 Revoke 对不存在行不报错，返回 200 `{"success":true,"message":"KB member removed"}`；
    Python 保持同一行为（幂等），但在审计里区分 revoked / already_absent。
    """
    kb = await authorize_kb_for_members(session, principal, kb_id)
    try:
        can_manage = await can_manage_kb_members(session, principal, kb["id"])
    except KBMemberRepoError as exc:
        logger.warning(
            "kb member: manage check failed",
            extra={"kb_id": kb["id"], "error_type": type(exc).__name__},
        )
        raise KBMemberVerifyUnavailable() from exc
    if not can_manage:
        _audit("kb_member_revoke_denied", principal=principal, kb_id=str(kb["id"]),
               outcome="denied", target_user_id=(user_id or ""))
        raise KBMemberDenied(_MSG_MANAGE_DENIED)

    target_user = (user_id or "").strip()
    if not target_user:
        raise KBMemberInvalid(_MSG_USER_ID_REQUIRED)

    try:
        row = await revoke_member(session, str(kb["id"]), target_user)
    except KBMemberRepoError as exc:
        logger.warning(
            "kb member: revoke failed",
            extra={"kb_id": kb["id"], "error_type": type(exc).__name__},
        )
        raise KBMemberVerifyUnavailable() from exc

    _audit(
        "kb_member_revoked" if row is not None else "kb_member_revoke_noop",
        principal=principal,
        kb_id=str(kb["id"]),
        outcome="success",
        target_user_id=target_user,
        previous_role=(row or {}).get("role"),
    )


# ---------------------------------------------------------------- 审计
def _mask_email(email: str | None) -> str:
    """审计用脱敏邮箱：保留首字符与域名，避免日志成批泄露通讯录。"""
    value = (email or "").strip()
    if "@" not in value:
        return "***"
    local, _, domain = value.partition("@")
    head = local[:1] if local else ""
    return f"{head}***@{domain}"


def _audit(event: str, *, principal: Any, kb_id: str, outcome: str, **fields: Any) -> None:
    """结构化审计日志（与契约一致：KB 成员变更不写 audit_logs 表）。"""
    payload = {
        "audit_event": event,
        "tenant_id": _tenant_of(principal),
        "actor_user_id": _user_of(principal),
        "actor_role": _role_of(principal),
        "kb_id": kb_id,
        "outcome": outcome,
    }
    payload.update(fields)
    logger.info("kb member audit", extra=payload)


# ---------------------------------------------------------------- 异常映射
def map_member_error(exc: Exception) -> AppError:
    """把服务层异常映射为统一信封 AppError（端点统一调用）。"""
    if isinstance(exc, KBMemberNotFound):
        return not_found(exc.message)
    if isinstance(exc, KBMemberInvalid):
        return bad_request(exc.message)
    if isinstance(exc, KBMemberDenied):
        return AppError(ErrorCode.FORBIDDEN, exc.message, http_status=403)
    if isinstance(exc, KBMemberVerifyUnavailable):
        return service_unavailable(exc.message)
    return AppError(ErrorCode.INTERNAL_SERVER, "internal error", http_status=500)


__all__ = [
    "REQUIRED_MANAGE",
    "KBMemberDenied",
    "KBMemberNotFound",
    "KBMemberInvalid",
    "KBMemberVerifyUnavailable",
    "authorize_kb_for_members",
    "can_manage_kb_members",
    "list_kb_members",
    "grant_kb_member",
    "revoke_kb_member",
    "map_member_error",
]
