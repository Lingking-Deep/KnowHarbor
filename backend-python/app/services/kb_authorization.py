"""统一 KB 授权服务 —— 对齐契约 契约定义。

M2-08 第一批迁移的核心承接层。语义（不可偏离，见 M2_08_MIGRATION_SCOPE.md）：
- 调用者身份必须来自可信认证链路（AuthGate 写入的 AuthPrincipal/WorkspacePrincipal），
  本模块绝不读取请求体/头/查询中的 user_id/role/kb 授权字段；
- workspace Owner（tenant_members.role=owner）-> 工作空间内全部 KB 访问（管理+内容）；
- Admin/Member/Viewer -> 必须持 kb_members live 行且 role 满足所需级别，否则 403；
- 授权撤销（kb_members.deleted_at 置位）-> 立即失效（每次请求实时查库，无缓存）；
- 数据库查询失败 -> fail-closed（403 拒绝，绝不默认放行）；
- 列表过滤：非 Owner 只返回其持有授权的 KB；授权查询失败返回空列表（对齐契约
  filterKnowledgeBasesByMemberGrant 的 fail-closed 行为）。
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import forbidden
from app.repositories import kb_access_repo
from app.repositories.kb_access_repo import (
    KB_ROLE_LEVEL,
    KBAccessLookupError,
    get_kb_member_role,
    get_knowledge_base,
    kb_role_satisfies,
    list_kb_roles_by_user,
    list_knowledge_bases,
)
# 更新路径的 KB 存在性检查（无 tenant 过滤，供 404 分流，对齐契约 GetKnowledgeBaseByID）
from app.repositories.kb_write_repo import SYNTHETIC_USER_PREFIX, get_knowledge_base_by_id

# Go types.TenantRole 的工作空间角色；ResolveKB 只用 Owner 做全访问分支。
ROLE_OWNER = "owner"

# 所需级别（对齐契约 OrgMemberRole 的读取语义）
REQUIRED_READ = "viewer"


# ---- M2-08 第六阶段 B：KB 更新 ----
# 所需级别 = editor（对齐契约 KBAccessWrite 守卫 required=OrgRoleEditor）
REQUIRED_WRITE = "editor"

# ---- M2-08 第七阶段：KB 删除 ----
# 所需级别 = manager（对齐契约 handler DeleteKnowledgeBase 二次收紧
# permission == OrgRoleAdmin；KBMemberRole.OrgRole() 中 manager -> admin，见
# 数据类型契约 L45-54）。KBAccessWrite 守卫以 editor 放行，
# 但 handler 要求 OrgRoleAdmin（knowledgebase.go L1466），故删除授权层
# 实际要求 kb_members role == manager（级别 3）。
REQUIRED_DELETE = "manager"

# 归属层失败文案（对齐契约 rbac.go "Forbidden: must own the resource or have the required role"）
_MSG_MUST_OWN = "Forbidden: must own the resource or have the required role"
# 授权层失败文案（对齐契约 kb_access.go "Permission denied to access this knowledge base"）
_MSG_PERMISSION_DENIED = "Permission denied to access this knowledge base"
# API Key 首批不开放（授权任务书决策 D3）
_MSG_API_KEY_EXCLUDED = "API Key updates are not enabled"
# 删除路径 API Key 首批不开放（本批任务书：首批仅 JWT 用户入口）
_MSG_API_KEY_DELETE_EXCLUDED = "API Key deletes are not enabled"
# 404 文案（对齐契约 kb_access.go "knowledge base not found"）
_MSG_NOT_FOUND = "knowledge base not found"


class KBAccessDenied(Exception):
    """未授权访问 KB（调用方映射为 403）。"""

    def __init__(self, message: str = "Forbidden: no access to this knowledge base") -> None:
        super().__init__(message)
        self.message = message


class KBAccessNotFound(Exception):
    """KB 不存在或已软删（调用方映射为 404，对齐契约 repo.ErrKnowledgeBaseNotFound）。"""

    def __init__(self, message: str = _MSG_NOT_FOUND) -> None:
        super().__init__(message)
        self.message = message


def _tenant_of(principal: Any) -> int:
    """从可信 principal 取 workpsace/tenant id（兼容 AuthPrincipal 与 WorkspacePrincipal）。"""
    return int(getattr(principal, "tenant_id", 0) or 0)


def _user_of(principal: Any) -> str:
    user = getattr(principal, "user", None)
    if isinstance(user, dict) and user.get("id"):
        return str(user["id"])
    return str(getattr(principal, "user_id", "") or "")


def _role_of(principal: Any) -> str | None:
    role = getattr(principal, "role", None)
    if role:
        return str(role).lower()
    # WorkspacePrincipal.role 是 WorkspaceRole 枚举
    value = getattr(role, "value", None)
    return str(value).lower() if value else None


async def resolve_kb_access(
    session: AsyncSession,
    principal: Any,
    kb_id: str,
    *,
    required_role: str = REQUIRED_READ,
) -> dict[str, Any]:
    """对齐契约 ResolveKB：返回已授权的 KB 行；未授权/查库失败抛 KBAccessDenied(403)。

    判定顺序（与契约一致）：
    1. kb 存在且 tenant 匹配（否则视为不存在 -> 403，防枚举）；
    2. 调用者工作空间角色 == owner -> 放行；
    3. 其余 -> 查 kb_members，有行且 role 满足 required -> 放行，否则 403；
    4. 任何 DB 异常 -> 403（fail-closed）。
    """
    tenant_id = _tenant_of(principal)
    user_id = _user_of(principal)
    role = _role_of(principal)

    if tenant_id <= 0 or not user_id:
        raise KBAccessDenied()

    try:
        kb = await get_knowledge_base(session, kb_id, tenant_id)
    except KBAccessLookupError:
        raise KBAccessDenied() from None

    if kb is None:
        raise KBAccessDenied()

    if role == ROLE_OWNER:
        return kb

    try:
        member_role, ok = await get_kb_member_role(session, kb_id, user_id)
    except KBAccessLookupError:
        raise KBAccessDenied() from None

    if not ok or not kb_role_satisfies(member_role, required_role):
        raise KBAccessDenied()

    return kb


async def filter_authorized_kbs(
    session: AsyncSession,
    principal: Any,
) -> list[dict[str, Any]]:
    """对齐契约 filterKnowledgeBasesByMemberGrant：返回调用者可读的 KB 列表。

    - Owner -> 全量（不查 kb_members）；
    - 非 Owner -> 只返回 kb_members 有 live 授权的 KB；
    - 授权查询失败 -> fail-closed 返回空列表（对齐契约：`logger.Warn ... return nil`）。
    """
    tenant_id = _tenant_of(principal)
    user_id = _user_of(principal)
    role = _role_of(principal)

    if tenant_id <= 0 or not user_id:
        return []

    try:
        kbs = await list_knowledge_bases(session, tenant_id)
    except KBAccessLookupError:
        return []

    if role == ROLE_OWNER:
        return kbs

    try:
        roles = await list_kb_roles_by_user(session, user_id)
    except KBAccessLookupError:
        # fail-closed：授权查询失败绝不放大列表
        return []

    authorized = [kb for kb in kbs if kb.get("id") in roles]
    return authorized


async def require_kb_update_access(
    session: AsyncSession,
    principal: Any,
    kb_id: str,
) -> dict[str, Any]:
    """KB 更新权限判定 —— 对齐契约 PUT 更新的两层正交鉴权 + handler 二次收紧。

    复刻契约 routes_knowledge.go PUT 守卫链（OwnedKBOrAdmin + KBAccessWrite(editor)）
    与 `handler/knowledgebase.go` L923-927 的权限收紧：

    1. KB 存在性（软删过滤，`get_knowledge_base_by_id`）：
       - 不存在/软删 -> raise KBAccessNotFound（404 "knowledge base not found"），
         对齐契约 GetKnowledgeBaseByID + ErrResourceNotFound -> 404；
    2. tenant 归属校验（OwnedKBOrAdmin 等价，防 Viewher 持行绕过）：
       - tenant_id <= 0 / user_id 空 -> 403（fail-closed）；
       - API Key synthetic（system- 前缀）-> 403（首批不开放，决策 D3）；
       - 调用者工作空间角色 >= admin（30）-> 归属放行（对齐契约 TenantRoleAdmin 免查）；
       - kb.creator_id == user_id 且调用者角色 >= contributor（20）-> 归属放行
         （对齐契约 ownership.go CheckOwnershipOrRole 创建者豁免，要求 >=Contributor）；
       - 其余 -> 403 "Forbidden: must own the resource or have the required role"；
    3. KB 授权校验（KBAccessWrite(editor) 等价）：
       - Owner 角色 -> 自动放行（对齐 ResolveKB L133-134 Owner -> OrgRoleAdmin）；
       - 其余 -> kb_members live 行, role >= editor，否则 403
         "Permission denied to access this knowledge base"；
    4. handler 二次收紧（对齐契约定义）：
       - 本函数已保证授权 >= editor（handler 层无需再判 Admin/Editor 二值，
         注释保留：permission ∈ {admin, editor} 恒成立）。

    返回已授权 KB 行。任何 DB 查询失败 -> fail-closed 403。
    """
    tenant_id = _tenant_of(principal)
    user_id = _user_of(principal)
    role = _role_of(principal)

    # 步骤 0：身份完整性（fail-closed）
    if tenant_id <= 0 or not user_id:
        raise KBAccessDenied()

    # 步骤 1：KB 存在性（无 tenant 过滤；404 分流，对齐契约 GetKnowledgeBaseByID）
    try:
        kb = await get_knowledge_base_by_id(session, kb_id)
    except KBAccessLookupError:
        raise KBAccessDenied() from None
    except Exception as exc:  # noqa: BLE001 - fail-closed，不泄露 SQL 细节
        raise KBAccessDenied() from exc
    if kb is None:
        raise KBAccessNotFound()

    # 步骤 1.5：租户匹配（跨租户首批不开放——对齐 ResolveKB 跨租户分支需 shares，
    # Python 本批次不实现跨租户能力；任何非本租户请求直接拒绝而非静默放行）
    if int(kb.get("tenant_id") or 0) != tenant_id:
        raise KBAccessDenied(_MSG_PERMISSION_DENIED)

    # 步骤 2：归属层（OwnedKBOrAdmin 等价）
    # - API Key synthetic 不开放（决策 D3）
    if user_id.startswith(SYNTHETIC_USER_PREFIX):
        raise KBAccessDenied(_MSG_API_KEY_EXCLUDED)

    is_admin = _role_level_at_least(role, "admin")
    is_creator = str(kb.get("creator_id") or "") == user_id
    is_contributor_or_above = _role_level_at_least(role, "contributor")
    if not (is_admin or (is_creator and is_contributor_or_above)):
        raise KBAccessDenied(_MSG_MUST_OWN)

    # 步骤 3：授权层（KBAccessWrite(editor) 等价）
    if role == ROLE_OWNER:
        return kb  # Owner 自动 OrgRoleAdmin（对齐 ResolveKB L133-134）
    try:
        member_role, ok = await get_kb_member_role(session, kb_id, user_id)
    except KBAccessLookupError:
        raise KBAccessDenied() from None
    if not ok or not kb_role_satisfies(member_role, REQUIRED_WRITE):
        raise KBAccessDenied(_MSG_PERMISSION_DENIED)

    # 步骤 4：注释性收紧（对齐契约定义）；调用方不再另行放宽
    return kb


async def require_kb_delete_access(
    session: AsyncSession,
    principal: Any,
    kb_id: str,
) -> dict[str, Any]:
    """KB 删除权限判定 —— 对齐契约 DELETE /knowledge-bases/:id 全链鉴权。

    守卫链（路由契约 L338）：
    `OwnedKBOrAdmin`（归属层）+ `KBAccessWrite(editor)`（授权层），随后
    `handler/knowledgebase.go` L1466 二次收紧 `permission == OrgRoleAdmin`。

    删除比更新更严（对齐契约 KBMemberRole.OrgRole()：
    viewer->viewer / editor->editor / manager->admin，数据类型契约
    L45-54）：授权层要求 kb_members role == **manager**（级别 3），
    **不得复用**更新的 editor 级 `require_kb_update_access`。

    ```
    1. 身份完整性（fail-closed）：tenant_id/user_id 缺失 -> 403；
    2. KB 存在性（软删过滤）：不存在/已软删 -> 404 "knowledge base not found"；
    3. 租户匹配：跨租户 -> 403（Python 本批不实现跨租户 shares 能力）；
    4. API Key synthetic（system- 前缀）-> 403（首批仅 JWT，决策 D3/本批任务书）；
    5. 归属层（OwnedKBOrAdmin 等价）：
       - workspace 角色 >= admin -> 放行；
       - kb.creator_id == user_id 且角色 >= contributor -> 放行；
       - 其余 -> 403 "Forbidden: must own the resource or have the required role"；
    6. 授权层（删除收紧 OrgRoleAdmin）：
       - Owner 角色 -> 自动放行（对齐 ResolveKB L133-134 Owner -> OrgRoleAdmin）；
       - 其余 -> kb_members live 行 role >= manager，否则 403
         "Permission denied to access this knowledge base"。
    ```

    返回已授权 KB 行。任何 DB 查询失败 -> fail-closed 403。
    """
    tenant_id = _tenant_of(principal)
    user_id = _user_of(principal)
    role = _role_of(principal)

    # 步骤 0：身份完整性（fail-closed）
    if tenant_id <= 0 or not user_id:
        raise KBAccessDenied()

    # 步骤 1：KB 存在性（软删过滤；404 分流，对齐契约 GetKnowledgeBaseByID）
    try:
        kb = await get_knowledge_base_by_id(session, kb_id)
    except KBAccessLookupError:
        raise KBAccessDenied() from None
    except Exception as exc:  # noqa: BLE001 - fail-closed，不泄露 SQL 细节
        raise KBAccessDenied() from exc
    if kb is None:
        raise KBAccessNotFound()

    # 步骤 1.5：租户匹配（跨租户首批不开放 -> 拒绝而非静默放行）
    if int(kb.get("tenant_id") or 0) != tenant_id:
        raise KBAccessDenied(_MSG_PERMISSION_DENIED)

    # 步骤 2：API Key synthetic 不开放（首批仅 JWT 用户入口）
    if user_id.startswith(SYNTHETIC_USER_PREFIX):
        raise KBAccessDenied(_MSG_API_KEY_DELETE_EXCLUDED)

    # 步骤 3：归属层（OwnedKBOrAdmin 等价）
    is_admin = _role_level_at_least(role, "admin")
    is_creator = str(kb.get("creator_id") or "") == user_id
    is_contributor_or_above = _role_level_at_least(role, "contributor")
    if not (is_admin or (is_creator and is_contributor_or_above)):
        raise KBAccessDenied(_MSG_MUST_OWN)

    # 步骤 4：授权层（删除收紧：manager -> OrgRoleAdmin，对齐契约定义）
    if role == ROLE_OWNER:
        return kb  # Owner 自动 OrgRoleAdmin（对齐 ResolveKB L133-134）
    try:
        member_role, ok = await get_kb_member_role(session, kb_id, user_id)
    except KBAccessLookupError:
        raise KBAccessDenied() from None
    if not ok or not kb_role_satisfies(member_role, REQUIRED_DELETE):
        raise KBAccessDenied(_MSG_PERMISSION_DENIED)

    return kb


async def require_kb_role_access(
    session: AsyncSession,
    principal: Any,
    kb_id: str,
    required_role: str,
) -> dict[str, Any]:
    """空间级角色门禁（2026-12-12 H5-2 新增；与 update / delete 两个旧门禁并存、互不影响）。

    旧门禁带「归属层」（OwnedKBOrAdmin：非创建者的 contributor 一律 403），
    导致 kb_members 里明确授予 editor 的成员连自己上传的文档都删不掉。
    本函数只看「工作空间 owner」与「kb_members 授权级别」两件事：

    0. 身份缺失 / API Key synthetic（system- 前缀）-> KBAccessDenied（403）；
    1. kb 不存在或已软删 -> KBAccessNotFound（404）；
    2. 跨租户 -> KBAccessNotFound（404，与不存在同形，防枚举）；
    3. 工作空间 owner -> 直通；
       工作空间 admin **不**直通，仍须 kb_members 授权（H4 定稿：工作空间角色与
       空间授权正交，Admin 不绕过；这是对 H5-2 任务书 2.4 第 3 条的有意偏离）；
    4. 其余 -> kb_members live 行级别 >= required_role（KB_ROLE_LEVEL），否则 403；
    任何 DB 异常 -> KBAccessDenied（fail-closed，不泄露 SQL）。
    """
    if required_role not in KB_ROLE_LEVEL:
        raise KBAccessDenied()
    tenant_id = _tenant_of(principal)
    user_id = _user_of(principal)
    role = _role_of(principal)

    if tenant_id <= 0 or not user_id or user_id.startswith(SYNTHETIC_USER_PREFIX):
        raise KBAccessDenied()

    try:
        kb = await get_knowledge_base_by_id(session, kb_id)
    except Exception:  # noqa: BLE001 - fail-closed，不泄露 SQL 细节
        raise KBAccessDenied() from None
    if kb is None or int(kb.get("tenant_id") or 0) != tenant_id:
        raise KBAccessNotFound()

    if role == ROLE_OWNER:
        return kb

    try:
        member_role, ok = await get_kb_member_role(session, kb_id, user_id)
    except Exception:  # noqa: BLE001 - fail-closed
        raise KBAccessDenied() from None
    if not ok or not kb_role_satisfies(member_role, required_role):
        raise KBAccessDenied(_MSG_PERMISSION_DENIED)
    return kb


def _role_level_at_least(role: str | None, required: str) -> bool:
    """工作空间角色简表（40/30/20/10），>= 即放行（对齐契约 types.TenantMemberRole 数值）。"""
    _LEVELS = {"owner": 40, "admin": 30, "contributor": 20, "viewer": 10}
    return _LEVELS.get((role or "").lower(), 0) >= _LEVELS.get(required, 0)


def require_kb_access(kb: dict[str, Any] | None = None) -> None:
    """显式兜底：防御式断言，正常由 resolve_kb_access 保证。"""
    if kb is None:
        raise forbidden("Forbidden: no access to this knowledge base")
