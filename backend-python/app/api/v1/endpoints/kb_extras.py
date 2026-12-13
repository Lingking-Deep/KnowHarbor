"""知识库扩展端点 —— 阶段 C1（pin / move-targets / shares / folder rename / images）。

## 这些端点为什么值得由 Python 独立承担

契约侧当前部署（`coreOnly`）对其中绝大部分**未注册路由**，实测返回 gin 裸
`404 page not found`。它们是真实功能缺口，不是"Python 抢 契约层的活"。
按任务书 §E1 口径，这一组**不计入 A 口径**（真实迁移端点数 / 312），
在 `remaining-endpoints.md` 里单列为"能力补齐"。

例外是 `PUT /knowledge-bases/{id}/pin`、`GET /knowledge-bases/{id}/shares`：
这两条在非 coreOnly 栈里是 Go 提供的功能，Python 实现是对齐复刻。

## 全部是纯数据库操作

这一组刻意只做 **PostgreSQL 单库读写**，不碰 embedding、不碰 DocReader、
不碰对象存储 —— 因此可以完全脱离 Go 独立成立，符合 AGENTS.md §2
「Python 承担业务管理」的边界。

## 契约对齐依据

对照 契约定义（TogglePinKnowledgeBase /
ListMoveTargets / ListKnowledgeImages）、契约定义
（ListKBShares）、契约定义（RenameKnowledgeFolder）、
契约定义（RenameKnowledgeFolderPath）。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.endpoints.kb_knowledge import _normalize_folder_path
from app.core.exceptions import AppError, ErrorCode, bad_request, forbidden, not_found
from app.core.gotime import go_time
from app.core.logging import get_logger
from app.db.session import get_session, get_write_session
from app.middleware.auth import AuthPrincipal, get_principal
from app.services.kb_audit import record_kb_activity
from app.services.kb_authorization import (
    KBAccessDenied,
    KBAccessNotFound,
    require_kb_role_access,
    resolve_kb_access,
)

logger = get_logger(__name__)

router = APIRouter(prefix="/knowledge-bases", tags=["知识库"])

# 对齐契约 upload_limit 的 1 MiB body 上限
_BODY_MAX_BYTES = 1 << 20


async def _write_session(request: Request) -> Any:
    """可写会话（与 knowledge_bases.py 一致的形态）。

    ## 为什么 `get_app_settings` 必须从 `app.api.deps` 导入

    它是 `Depends()` 用的**请求级**读取器（`request.app.state.settings`），
    住在 `app/api/deps.py`；`app/core/config.py` 里对应的是无参的
    `get_settings()`（进程级 lru_cache 单例）。

    早期本模块写成了 `from app.core.config import get_app_settings`，
    在真实容器里直接 `ImportError` → 任何走本依赖的写端点一律 500。
    单测不会暴露它（单测注入的是自己的 session 依赖，不经这条路径），
    只有端到端 curl 才看得见 —— 因此这里改成与其他模块完全一致的显式导入。
    """
    from app.api.deps import get_app_settings

    settings = get_app_settings(request)
    async for session in get_write_session(settings):
        yield session


async def _read_body(request: Request) -> dict[str, Any]:
    import json

    body = await request.body()
    if len(body) > _BODY_MAX_BYTES:
        raise bad_request("request body is too large")
    if not body:
        return {}
    try:
        decoded = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise bad_request("Invalid request parameters") from None
    if not isinstance(decoded, dict):
        raise bad_request("Invalid request parameters")
    return decoded


async def _kb_read(session: AsyncSession, principal: AuthPrincipal, kb_id: str) -> dict[str, Any]:
    try:
        return await resolve_kb_access(session, principal, kb_id, required_role="viewer")
    except KBAccessNotFound:
        raise not_found("knowledge base not found") from None
    except KBAccessDenied:
        raise forbidden("access denied") from None


async def _kb_write(session: AsyncSession, principal: AuthPrincipal, kb_id: str) -> dict[str, Any]:
    """KB 写门禁（2026-12-12 H5-3）：工作空间 viewer 先拦 → require_kb_role_access(editor)。"""
    if (getattr(principal, "role", "") or "").lower() in ("viewer", "readonly", "read"):
        raise forbidden("查看权限账号不能执行写操作")
    try:
        return await require_kb_role_access(session, principal, kb_id, "editor")
    except KBAccessNotFound:
        raise not_found("knowledge base not found") from None
    except KBAccessDenied:
        raise forbidden("当前空间角色无权执行该操作") from None


# ---------------------------------------------------------------------------
# 置顶（个人维度，不是 KB 字段）
# ---------------------------------------------------------------------------

@router.put("/{kb_id}/pin", summary="切换知识库置顶", response_model=None)
async def toggle_pin(
    kb_id: str,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(_write_session),
) -> Any:
    """置顶 —— 2026-12-12 H5-2 止血：功能未启用，返回 501。

    原实现依赖 `user_kb_pins` 表，本库没有这张表，任何调用都会 500。
    前端无入口、冻结契约未定义此路径，因此不建表，改为明确的 501「置顶功能未启用」。
    仍先做读权限判定：无权者拿到 403，不借 501 泄露空间是否存在。
    """
    await _kb_read(session, principal, kb_id)
    raise AppError(
        ErrorCode.SERVICE_UNAVAILABLE,
        "置顶功能未启用",
        http_status=501,
        details={"feature": "kb_pin"},
    )


# ---------------------------------------------------------------------------
# 迁移目标（同类型、同 embedding 模型的其他 KB）
# ---------------------------------------------------------------------------

@router.get("/{kb_id}/move-targets", summary="文档可迁移的目标知识库", response_model=None)
async def list_move_targets(
    kb_id: str,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """对齐契约 ListMoveTargets。

    候选集必须**同时**满足三条，缺一条都会造成迁移后立即失效：
    1. `type` 相同 —— 文档知识库的文档搬进 FAQ 库没有意义（条目语义不同）；
    2. `embedding_model_id` 相同 —— 换了向量模型，旧向量在新库检索里对不上；
    3. 不是临时库 —— 临时库是会话级沙箱，随时会被回收。

    源 KB 必须属于调用者自己的租户（Go 原文：`sourceKB.TenantID != tenantID` → 403），
    共享进来的 KB 不能作为迁移源 —— 迁移会改变行归属。
    """
    source = (
        await session.execute(
            text(
                "SELECT id, tenant_id, type, embedding_model_id FROM knowledge_bases "
                "WHERE id = :id AND deleted_at IS NULL LIMIT 1"
            ),
            {"id": kb_id},
        )
    ).mappings().first()
    if source is None:
        raise not_found("Source knowledge base not found")

    caller_tenant = int(getattr(principal, "tenant_id", 0) or 0)
    if int(source["tenant_id"]) != caller_tenant:
        raise forbidden("No permission to access this knowledge base")

    await _kb_read(session, principal, kb_id)

    rows = (
        await session.execute(
            text(
                "SELECT id, name, type, description, tenant_id, creator_id, "
                "embedding_model_id, summary_model_id, vector_store_id, "
                "is_temporary, created_at, updated_at FROM knowledge_bases "
                "WHERE tenant_id = :tid AND deleted_at IS NULL AND id <> :id "
                "AND type = :ktype AND embedding_model_id = :emb "
                "AND COALESCE(is_temporary, false) = false "
                "ORDER BY created_at DESC"
            ),
            {
                "tid": caller_tenant,
                "id": kb_id,
                "ktype": source["type"],
                "emb": source["embedding_model_id"] or "",
            },
        )
    ).mappings().all()

    data = [
        {
            "id": r["id"],
            "name": r["name"],
            "type": r["type"] or "document",
            "description": r["description"] or "",
            "tenant_id": int(r["tenant_id"]),
            "creator_id": r["creator_id"],
            "embedding_model_id": r["embedding_model_id"] or "",
            "summary_model_id": r["summary_model_id"] or "",
            "vector_store_id": r["vector_store_id"] or "",
            "created_at": go_time(r["created_at"]),
            "updated_at": go_time(r["updated_at"]),
        }
        for r in rows
    ]
    return {"success": True, "data": data}


# ---------------------------------------------------------------------------
# 共享（组织维度）
# ---------------------------------------------------------------------------

@router.get("/{kb_id}/shares", summary="知识库共享列表", response_model=None)
async def list_kb_shares(
    kb_id: str,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """对齐契约 ListKBShares。

    ## 只有所有者能看自己的共享清单

    Go：`ErrNotKBOwner` → 403「Only the knowledge base owner can list its shares」。
    能读一个被共享给你的 KB，不等于能看它被共享给了哪些组织 ——
    那是所有者的授权拓扑，属敏感元数据。

    响应是 `{"success": true, "data": {"shares": [...], "total": n}}`，
    注意是**嵌套**结构而不是扁平数组（`types.ListSharesResponse`）。
    """
    kb = (
        await session.execute(
            text(
                "SELECT id, tenant_id, creator_id FROM knowledge_bases "
                "WHERE id = :id AND deleted_at IS NULL LIMIT 1"
            ),
            {"id": kb_id},
        )
    ).mappings().first()
    if kb is None:
        raise not_found("Knowledge base not found")

    caller_tenant = int(getattr(principal, "tenant_id", 0) or 0)
    user_id = str((principal.user or {}).get("id") or "")
    role = str(getattr(principal, "role", "") or "").lower()

    # 所有者判定：同租户 且（创建者本人 或 admin+）
    is_owner = int(kb["tenant_id"]) == caller_tenant and (
        str(kb["creator_id"] or "") == user_id or role in {"owner", "admin"}
    )
    if not is_owner:
        raise forbidden("Only the knowledge base owner can list its shares")

    rows = (
        await session.execute(
            text(
                "SELECT s.id, s.knowledge_base_id, s.organization_id, s.shared_by_user_id, "
                "s.source_tenant_id, s.permission, s.created_at, o.name AS org_name "
                "FROM kb_shares s LEFT JOIN organizations o ON o.id = s.organization_id "
                "WHERE s.knowledge_base_id = :kid AND s.deleted_at IS NULL "
                "ORDER BY s.created_at DESC"
            ),
            {"kid": kb_id},
        )
    ).mappings().all()

    shares = [
        {
            "id": r["id"],
            "knowledge_base_id": r["knowledge_base_id"],
            "organization_id": r["organization_id"],
            "organization_name": str(r["org_name"] or ""),
            "shared_by_user_id": r["shared_by_user_id"],
            "source_tenant_id": int(r["source_tenant_id"]),
            "permission": r["permission"],
            "created_at": go_time(r["created_at"]),
        }
        for r in rows
    ]
    return {"success": True, "data": {"shares": shares, "total": len(shares)}}


# ---------------------------------------------------------------------------
# 文件夹重命名 / 移动
# ---------------------------------------------------------------------------

@router.put("/{kb_id}/knowledge/folders", summary="重命名或移动文件夹", response_model=None)
async def rename_knowledge_folder(
    kb_id: str,
    request: Request,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(_write_session),
) -> Any:
    """对齐契约 RenameKnowledgeFolder。

    ## 三条必须拒绝的输入

    1. 源路径为空 → 400「源文件夹路径不能为空」（空路径是整个 KB 的根，
       挪根等于挪全部文档，语义上应走迁移而不是重命名）；
    2. 目标路径为空 → 400「目标文件夹路径不能为空」；
    3. 目标是源的子路径 → 400「不能将文件夹移动到它自己的子目录下」——
       这会让整棵子树从树里消失（自己成了自己的祖先），数据没丢但不可达。

    ## 改写方式：按行改写而非 SQL 字符串函数

    Go 原实现特意逐行读出再按组 UPDATE，理由是 PG 与 SQLite 的字符串函数
    行为不一致。这里沿用「逐行算出新路径、按目标分组」的策略 ——
    这样 `a/b` 改到 `x` 时，`a/b/c` 会精确变成 `x/c` 而不是 `x/b/c`。
    """
    body = await _read_body(request)
    raw_from = str(body.get("from") or "")
    raw_to = str(body.get("to") or "")
    if not raw_from.strip():
        raise bad_request("源文件夹路径不能为空")

    source = _normalize_folder_path(raw_from)
    target = _normalize_folder_path(raw_to)
    if not target:
        raise bad_request("目标文件夹路径不能为空")
    if source == target:
        return {"success": True, "data": {"moved_count": 0, "folder_path": target}}
    if target.startswith(source + "/"):
        raise bad_request("不能将文件夹移动到它自己的子目录下")

    kb = await _kb_write(session, principal, kb_id)
    tenant_id = int(kb["tenant_id"])

    try:
        rows = (
            await session.execute(
                text(
                    "SELECT id, folder_path FROM knowledges "
                    "WHERE tenant_id = :tid AND knowledge_base_id = :kid "
                    "AND deleted_at IS NULL "
                    "AND (folder_path = :src OR folder_path LIKE :prefix)"
                ),
                {"tid": tenant_id, "kid": kb_id, "src": source, "prefix": f"{source}/%"},
            )
        ).mappings().all()

        if not rows:
            await session.rollback()
            return {"success": True, "data": {"moved_count": 0, "folder_path": target}}

        # 按目标路径分组：同一目标一条 UPDATE，避免 N 次往返
        groups: dict[str, list[str]] = {}
        for r in rows:
            old = str(r["folder_path"] or "")
            suffix = old[len(source):] if old.startswith(source) else ""
            new_path = _normalize_folder_path(target + suffix)
            groups.setdefault(new_path, []).append(str(r["id"]))

        moved = 0
        for new_path, ids in groups.items():
            result = await session.execute(
                text(
                    "UPDATE knowledges SET folder_path = :fp, updated_at = now() "
                    "WHERE tenant_id = :tid AND knowledge_base_id = :kid "
                    "AND id = ANY(:ids) AND deleted_at IS NULL"
                ),
                {"fp": new_path, "tid": tenant_id, "kid": kb_id, "ids": ids},
            )
            moved += result.rowcount or 0

        await record_kb_activity(
            session,
            tenant_id=tenant_id,
            kb_id=kb_id,
            action="knowledge.updated",
            target_type="knowledge_base",
            target_id=kb_id,
            details={"folder_renamed_from": source, "folder_renamed_to": target, "moved": moved},
            actor_user_id=str((principal.user or {}).get("id") or ""),
            actor_role=str(getattr(principal, "role", "") or ""),
        )
        await session.commit()
    except AppError:
        await session.rollback()
        raise
    except Exception:
        await session.rollback()
        logger.exception("rename knowledge folder failed", extra={"kb_id": kb_id})
        raise

    return {"success": True, "data": {"moved_count": moved, "folder_path": target}}


# ---------------------------------------------------------------------------
# 共享权限变更 / 取消共享
# ---------------------------------------------------------------------------

# 对齐契约 types.OrgMemberRole 的合法取值（`IsValid`）。
_ORG_ROLES = ("viewer", "editor", "admin")

# 角色等级：用于「不得授予高于源租户的权限」与 OrgRoleAdmin 判定。
_ORG_ROLE_LEVEL = {"": 0, "viewer": 1, "editor": 2, "admin": 3}
_KB_ROLE_LEVEL = {"": 0, "viewer": 1, "contributor": 2, "editor": 2, "admin": 3, "owner": 4}


async def _load_share(session: AsyncSession, share_id: str) -> dict[str, Any] | None:
    """读一行未软删的 share（对齐契约 shareRepo.GetByID）。"""
    row = (
        await session.execute(
            text(
                "SELECT id, knowledge_base_id, organization_id, shared_by_user_id, "
                "source_tenant_id, permission, created_at, updated_at "
                "FROM kb_shares WHERE id = :id AND deleted_at IS NULL LIMIT 1"
            ),
            {"id": share_id},
        )
    ).mappings().first()
    return dict(row) if row is not None else None


async def _org_member_role(
    session: AsyncSession, org_id: str, tenant_id: int
) -> str | None:
    """调用者租户在目标组织里的角色；不是成员 → None（对齐 `GetTenantMember`）。"""
    value = (
        await session.execute(
            text(
                "SELECT role FROM organization_tenant_members "
                "WHERE organization_id = :oid AND tenant_id = :tid LIMIT 1"
            ),
            {"oid": org_id, "tid": tenant_id},
        )
    ).scalar()
    if value is None:
        return None
    return str(value or "").lower()


async def _can_manage_share(
    session: AsyncSession,
    principal: AuthPrincipal,
    share: dict[str, Any],
    requested: str,
) -> bool:
    """对齐契约 canManageShare（`契约定义:232`）。

    三类允许者，逐条照抄：

    1. **原分享者**：同源租户 + user_id 相符 + 租户角色 ≥ Contributor。
       Go 注释强调「user ID alone is not proof once they left or were demoted」——
       所以必须叠加角色判定，不能只看 id。
    2. **源租户 Admin+**：Plan 3 的所有权是租户级的，分享者离职后
       任何 Admin 都能接手管理这个租户分享出去的东西。
    3. **目标组织里是 admin 的租户的 Admin+**：用于治理场景（修复分享者已离开的
       脏分享）。这条**只能降权或删除**，绝不能授予比源租户本次分享更高的权限 ——
       否则等于把别的租户的 KB 写权限发给每个 editor 成员。

    `requested == ""` 表示删除操作（没有新权限要授予），此时第 3 条的降权
    约束自然不触发。
    """
    caller_user = str((principal.user or {}).get("id") or "")
    caller_tenant = int(getattr(principal, "tenant_id", 0) or 0)
    if caller_tenant == 0:
        return False

    role = str(getattr(principal, "role", "") or "").lower()
    role_level = _KB_ROLE_LEVEL.get(role, 0)
    source_tenant = int(share.get("source_tenant_id") or 0)

    if caller_tenant == source_tenant:
        is_sharer = (
            bool(caller_user)
            and str(share.get("shared_by_user_id") or "") == caller_user
            and role_level >= _KB_ROLE_LEVEL["contributor"]
        )
        if is_sharer or role_level >= _KB_ROLE_LEVEL["admin"]:
            return True

    if role_level < _KB_ROLE_LEVEL["admin"]:
        return False

    # 第 3 条：只能降权，不能提权（requested 为空 = 删除，不参与比较）
    if requested and not (
        _ORG_ROLE_LEVEL.get(str(share.get("permission") or "").lower(), 0)
        >= _ORG_ROLE_LEVEL.get(requested, 0)
    ):
        return False

    org_role = await _org_member_role(session, str(share["organization_id"]), caller_tenant)
    return org_role == "admin"


@router.put("/{kb_id}/shares/{share_id}", summary="更新知识库共享权限", response_model=None)
async def update_kb_share_permission(
    kb_id: str,
    share_id: str,
    request: Request,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(_write_session),
) -> Any:
    """对齐契约 UpdateSharePermission。

    ## 先做「share 属于这条路径的 KB」校验

    契约层的 `kbShareOnPath`（`organization.go:1194`）在业务动作之前跑：
    路由守卫判的是 `:id` 的归属，如果 `share_id` 属于**另一个** KB，
    就能借一条自己有权的路径去改别人的分享。因此不匹配 → 404 Share not found
    （不是 403 —— 不确认这条 share 存在于别处）。

    ## 权限值必须合法

    `permission.IsValid()` 失败 → Go 返回 `ErrInvalidRole`，handler 统一
    映射成 403「Permission denied」。这里保留该行为而不是 400：
    与 契约层的可观测契约一致，前端对该路径只有一条错误分支。

    ## 错误一律 403

    契约层的 handler 把 service 的任何错误都 `c.Error(Forbidden)`，
    包括 `ErrShareNotFound` —— 即「找不到 share」对外也表现为 403。
    这是刻意的：能枚举 share_id 的人不该通过状态码区分「不存在」与「无权」。
    照抄，唯一例外是前面的 path 校验（那是 404）。
    """
    body = await _read_body(request)
    permission = str(body.get("permission") or "").strip().lower()

    share = await _load_share(session, share_id)
    if share is None or str(share["knowledge_base_id"]) != kb_id:
        raise not_found("Share not found")

    if permission not in _ORG_ROLES:
        raise forbidden("Permission denied")

    if not await _can_manage_share(session, principal, share, permission):
        raise forbidden("Permission denied")

    user_id = str((principal.user or {}).get("id") or "")
    tenant_id = int(getattr(principal, "tenant_id", 0) or 0)
    try:
        await session.execute(
            text(
                "UPDATE kb_shares SET permission = :perm, updated_at = now() "
                "WHERE id = :sid AND deleted_at IS NULL"
            ),
            {"perm": permission, "sid": share_id},
        )
        await record_kb_activity(
            session,
            tenant_id=int(share["source_tenant_id"]),
            kb_id=str(share["knowledge_base_id"]),
            action="kb.share_permission_changed",
            target_type="knowledge_base_share",
            target_id=share_id,
            details={"organization_id": share["organization_id"], "permission": permission},
            actor_user_id=user_id,
            actor_role=str(getattr(principal, "role", "") or ""),
        )
        await session.commit()
    except AppError:
        await session.rollback()
        raise
    except Exception:
        await session.rollback()
        logger.exception("update kb share permission failed", extra={"share_id": share_id})
        raise

    return {"success": True, "message": "Share permission updated successfully"}


@router.delete("/{kb_id}/shares/{share_id}", summary="取消知识库共享", response_model=None)
async def remove_kb_share(
    kb_id: str,
    share_id: str,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(_write_session),
) -> Any:
    """对齐契约 RemoveShare。

    ## 软删而非物理删

    契约层的 `shareRepo.Delete` 是 GORM 软删（`deleted_at`），因为唯一索引
    `idx_kb_shares_kb_org` 带 `WHERE deleted_at IS NULL` 条件 —— 物理删也能
    重建，但软删保留了「曾经分享给谁」的审计依据。这里写 `deleted_at = now()`。

    ## 再次分享同一组织是「复活旧行」还是「新建行」

    契约层的 `ShareKnowledgeBase` 在唯一冲突时走 `GetByKBAndOrg` + `Update`
    （rebuild 语义）。本实现软删后该行不再命唯一索引，下次分享会新建一行，
    与 契约层的「冲突了就更新」等价可观测结果（都只剩一条有效 share）。
    """
    share = await _load_share(session, share_id)
    if share is None or str(share["knowledge_base_id"]) != kb_id:
        raise not_found("Share not found")

    if not await _can_manage_share(session, principal, share, ""):
        raise forbidden("Permission denied")

    user_id = str((principal.user or {}).get("id") or "")
    try:
        await session.execute(
            text("UPDATE kb_shares SET deleted_at = now() WHERE id = :sid AND deleted_at IS NULL"),
            {"sid": share_id},
        )
        await record_kb_activity(
            session,
            tenant_id=int(share["source_tenant_id"]),
            kb_id=str(share["knowledge_base_id"]),
            action="kb.share_removed",
            target_type="knowledge_base_share",
            target_id=share_id,
            details={
                "organization_id": share["organization_id"],
                "permission": share["permission"],
            },
            actor_user_id=user_id,
            actor_role=str(getattr(principal, "role", "") or ""),
        )
        await session.commit()
    except AppError:
        await session.rollback()
        raise
    except Exception:
        await session.rollback()
        logger.exception("remove kb share failed", extra={"share_id": share_id})
        raise

    return {"success": True, "message": "Share removed successfully"}


__all__ = ["router"]
