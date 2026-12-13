# -*- coding: utf-8 -*-
"""后端 A —— 设置中心（SETTINGS_FULL_TASK §3.1 ～ §3.9）。

历史
----
2026-12-07 冒烟修复时这里只有 8 个只读端点（A-13 ～ A-20），设置页因此是"只读展示页"。
本次按任务卡把每个模块改成**可写 + 落库 + 可回读**的配置中心，并补齐解析引擎目录、
存储引擎、系统设置、平台 API Key 四块原本不存在的能力。

端点总览
--------
| 模块 | 端点 |
|---|---|
| §3.1 常规 | GET/PUT  /settings/general |
| §3.2 用户 | GET      /settings/profile ；PATCH /settings/profile（含改密） |
| §3.3 成员 | GET/POST /settings/members ；PATCH/DELETE /settings/members/{user_id} |
| §3.4 默认 | GET/PUT  /settings/defaults |
| §3.5 模型 | 见 `models.py`（CRUD + 连通性测试），本文件提供 /settings/infra 聚合 |
| §3.6 向量 | GET/PUT  /settings/vector、/settings/rerank、/settings/vision |
| §3.7 解析 | GET/POST/PATCH/DELETE /settings/parsers ；GET/PUT /settings/storage |
| §3.8 系统 | GET/PUT  /settings/system |
| §3.9 密钥 | GET/POST /settings/api-keys ；DELETE /settings/api-keys/{id} |

安全边界
--------
- 写操作只允许 `owner` / `admin`；其余角色 403（不静默放行）。
- 密码只写 bcrypt 哈希，API Key 只写 sha256，任何接口都不回显明文或密文。
- 所有查询强制 `tenant_id = 当前可信租户`，跨租户不可见。
"""

from __future__ import annotations

import json

import re
import uuid
from typing import Any

from fastapi import APIRouter, Depends
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import bad_request, conflict, forbidden, not_found
from app.core.security import hash_password, verify_password
from app.db.session import get_session
from app.middleware.auth import AuthPrincipal, get_principal
from app.services import settings_store as store

router = APIRouter(prefix="/settings", tags=["设置"])

_MANAGER_ROLES = ("owner", "admin")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_PARSER_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,63}$")

# 角色别名：前端/旧契约里出现过 editor、member，统一归一到库里的 contributor
_ROLE_ALIAS = {
    "owner": "owner",
    "admin": "admin",
    "contributor": "contributor",
    "member": "contributor",
    "editor": "contributor",
    "viewer": "viewer",
}
_ROLE_LABEL = {
    "owner": "Owner（空间所有者）",
    "admin": "管理员",
    "contributor": "成员（可上传与分析）",
    "viewer": "访客（只读）",
}


def _uid(principal: AuthPrincipal) -> str:
    return str((principal.user or {}).get("id") or "")


def _require_manager(principal: AuthPrincipal) -> None:
    if (principal.role or "") not in _MANAGER_ROLES:
        raise forbidden("仅空间 Owner / 管理员可修改设置")


def _require_platform_admin(principal: AuthPrincipal) -> None:
    """全平台共用设置的写门禁（2026-12-12 审查修复 S2）。

    system_settings / settings_parsers 只按 key 存、不分租户，任一租户的 Owner/Admin
    改了就影响全平台（包括默认对话模型的请求发往哪里），因此只允许系统管理员写。
    按租户存储的设置（成员、存储引擎、API Key）仍用 _require_manager。
    """
    if not bool((principal.user or {}).get("is_system_admin")):
        raise forbidden("该设置对全平台生效，仅系统管理员可修改")


def _ok(data: Any) -> dict[str, Any]:
    return {"success": True, "data": data}


def _iso(value: Any) -> str | None:
    return value.isoformat() if value is not None else None


# ===================================================================== §3.1 常规
@router.get("/general", summary="常规设置（A-13）")
async def get_general(
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    values = await store.merged(session, store.KEY_GENERAL, store.GENERAL_DEFAULT)
    return _ok(
        {
            "panel": "general",
            "values": values,
            "options": store.GENERAL_OPTIONS,
            "editable": True,
        }
    )


@router.put("/general", summary="保存常规设置（A-14）")
async def put_general(
    payload: dict[str, Any],
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    _require_platform_admin(principal)
    data = await store.merged(session, store.KEY_GENERAL, store.GENERAL_DEFAULT)
    for key, raw in (payload or {}).items():
        if key not in store.GENERAL_DEFAULT:
            continue
        allowed = {opt["value"] for opt in store.GENERAL_OPTIONS[key]}
        value = str(raw)
        if value not in allowed:
            raise bad_request(f"{key} 取值非法：{value}")
        data[key] = value
    await store.write_json(session, store.KEY_GENERAL, data)
    await session.commit()
    return _ok({"panel": "general", "values": data, "options": store.GENERAL_OPTIONS, "editable": True})


# ===================================================================== §3.2 用户
async def _profile_payload(session: AsyncSession, principal: AuthPrincipal) -> dict[str, Any]:
    uid = _uid(principal)
    row = (
        await session.execute(
            text(
                "SELECT id, username, email, avatar, tenant_id, is_active, is_system_admin, created_at "
                "FROM users WHERE id = :uid LIMIT 1"
            ),
            {"uid": uid},
        )
    ).mappings().first()

    tenant = (
        await session.execute(
            text("SELECT id, name FROM tenants WHERE id = :tid LIMIT 1"), {"tid": int(principal.tenant_id)}
        )
    ).mappings().first()

    spaces: list[dict[str, Any]] = []
    try:
        rows = (
            await session.execute(
                text(
                    "SELECT id, name FROM knowledge_bases "
                    "WHERE tenant_id = :tid AND deleted_at IS NULL ORDER BY created_at ASC"
                ),
                {"tid": int(principal.tenant_id)},
            )
        ).mappings().all()
        spaces = [{"space_id": r["id"], "space_name": r["name"]} for r in rows]
    except Exception:
        spaces = []

    role = principal.role or "viewer"
    user = {
        "user_id": str(row["id"]) if row else uid,
        "name": (row["username"] if row else (principal.user or {}).get("username") or ""),
        "email": (row["email"] if row else (principal.user or {}).get("email") or ""),
        "avatar": (row["avatar"] if row else "") or "",
        "role": role,
        "is_active": bool(row["is_active"]) if row else True,
        "is_system_admin": bool(row["is_system_admin"]) if row else False,
        "created_at": _iso(row["created_at"]) if row else None,
        "tenant_name": tenant["name"] if tenant else "",
    }
    return {
        "panel": "profile",
        "user": user,
        "tenant": dict(tenant) if tenant else None,
        "role": role,
        "spaces": spaces,
        "capabilities": {
            "can_upload": role in ("owner", "admin", "contributor"),
            "can_manage_members": role in _MANAGER_ROLES,
            "can_ask": True,
        },
        # 头像不提供上传，只允许 URL 或内置色块（任务卡 §3.2）
        "avatar_presets": ["#1fa06a", "#2ed095", "#3b82f6", "#8b5cf6", "#d3a047", "#e06b60"],
        "editable": True,
    }


@router.get("/profile", summary="用户信息（A-15）")
async def get_profile(
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    return _ok(await _profile_payload(session, principal))


@router.patch("/profile", summary="修改资料 / 修改密码（§3.2）")
async def patch_profile(
    payload: dict[str, Any],
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """改显示名 / 头像；带 `old_password` + `new_password` 时顺带改密码。

    任务卡原本要求 `POST /auth/change-password`，但 `auth.py` 不在白名单内。
    合并到本端点后，`auth.py` / `auth_service.py` 都无需改动（§2.1 优先走小改动）。
    """
    uid = _uid(principal)
    display_name = payload.get("display_name")
    avatar = payload.get("avatar")
    old_password = payload.get("old_password")
    new_password = payload.get("new_password")

    if display_name is None and avatar is None and not new_password:
        raise bad_request("没有需要保存的字段")

    if new_password:
        if not old_password:
            raise bad_request("修改密码需要提供当前密码")
        # 简化账号规则（13.docx 第 9 条）：改密下限与登录校验保持一致（6 位），
        # 否则 owner 用 6 位密码登录得进、却改不回 6 位密码，规则自相矛盾。
        if len(str(new_password)) < 6:
            raise bad_request("新密码至少 6 位")
        row = (
            await session.execute(
                text("SELECT password_hash FROM users WHERE id = :uid LIMIT 1"), {"uid": uid}
            )
        ).first()
        if row is None:
            raise not_found("用户不存在")
        if not verify_password(str(old_password), row[0] or ""):
            raise bad_request("当前密码不正确")

    if display_name is not None:
        name = str(display_name).strip()
        if not name:
            raise bad_request("显示名不能为空")
        if len(name) > 64:
            raise bad_request("显示名不能超过 64 个字符")
        await session.execute(
            text("UPDATE users SET username = :n, updated_at = now() WHERE id = :uid"),
            {"n": name, "uid": uid},
        )

    if avatar is not None:
        value = str(avatar).strip()
        if len(value) > 512:
            raise bad_request("头像地址过长")
        await session.execute(
            text("UPDATE users SET avatar = :a, updated_at = now() WHERE id = :uid"),
            {"a": value or None, "uid": uid},
        )

    if new_password:
        await session.execute(
            text("UPDATE users SET password_hash = :h, updated_at = now() WHERE id = :uid"),
            {"h": hash_password(str(new_password)), "uid": uid},
        )

    await session.commit()

    data = await _profile_payload(session, principal)
    data["password_changed"] = bool(new_password)
    return _ok(data)


# ===================================================================== §3.3 成员
async def _member_rows(session: AsyncSession, tenant_id: int) -> list[dict[str, Any]]:
    rows = (
        await session.execute(
            text(
                "SELECT tm.user_id, tm.role, tm.status, tm.joined_at, u.username, u.email, u.avatar "
                "FROM tenant_members tm LEFT JOIN users u ON u.id = tm.user_id "
                "WHERE tm.tenant_id = :tid AND tm.deleted_at IS NULL "
                "ORDER BY CASE tm.role WHEN 'owner' THEN 0 WHEN 'admin' THEN 1 "
                "         WHEN 'contributor' THEN 2 ELSE 3 END, tm.joined_at ASC"
            ),
            {"tid": tenant_id},
        )
    ).mappings().all()
    return [
        {
            "user_id": str(r["user_id"]),
            "name": r["username"] or "",
            "email": r["email"] or "",
            "role": r["role"] or "contributor",
            "status": r["status"] or "active",
            "joined_at": _iso(r["joined_at"]),
            "avatar": r["avatar"] or "",
        }
        for r in rows
    ]


async def _members_payload(session: AsyncSession, principal: AuthPrincipal) -> dict[str, Any]:
    tid = int(principal.tenant_id)
    members = await _member_rows(session, tid)
    tenant = (
        await session.execute(text("SELECT name FROM tenants WHERE id = :tid LIMIT 1"), {"tid": tid})
    ).first()
    space_name = tenant[0] if tenant else "当前空间"

    pending = [m for m in members if m["status"] != "active"]
    return {
        "panel": "members",
        # 库里的成员关系是"租户级"的，没有按空间拆表；这里如实呈现为一组，
        # 空间名取租户名，不伪造多个空间分组。
        "spaces": [
            {
                "space_id": tid,
                "space_name": space_name,
                "members": [m for m in members if m["status"] == "active"],
            }
        ],
        "items": members,
        "total": len([m for m in members if m["status"] == "active"]),
        "invitations": [
            {"email": m["email"], "role": m["role"], "status": m["status"], "created_at": m["joined_at"]}
            for m in pending
        ],
        "roles": [{"value": v, "label": _ROLE_LABEL[v]} for v in ("admin", "contributor", "viewer")],
        "can_manage": (principal.role or "") in _MANAGER_ROLES,
        "self_user_id": _uid(principal),
        "editable": True,
    }


@router.get("/members", summary="成员管理（A-16）")
async def get_members(
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    return _ok(await _members_payload(session, principal))


@router.post("/members", summary="邀请成员（§3.3）")
async def post_member(
    payload: dict[str, Any],
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """邀请成员：直接建账号 + 成员关系，状态 `invited`。

    为什么不留"悬空邀请表"：任务卡的自测要求「邀请 → 列表出现 → 改角色 → 移除」，
    只有真实 user + membership 行才能走完这条链。被邀请账号 `password_hash` 为空，
    `verify_password` 恒为假，因此在对方设置密码前**无法登录**（不会留后门）。
    """
    _require_manager(principal)
    email = str((payload or {}).get("email") or "").strip().lower()
    role_raw = str((payload or {}).get("role") or "contributor").strip().lower()
    if not _EMAIL_RE.match(email):
        raise bad_request("邮箱格式不正确")
    role = _ROLE_ALIAS.get(role_raw)
    if role not in ("admin", "contributor", "viewer"):
        raise bad_request("角色只能是 admin / contributor(member) / viewer")

    tid = int(principal.tenant_id)
    existing = (
        await session.execute(
            text("SELECT id, username FROM users WHERE lower(email) = :e AND deleted_at IS NULL LIMIT 1"),
            {"e": email},
        )
    ).mappings().first()

    if existing:
        uid = str(existing["id"])
        dup = (
            await session.execute(
                text(
                    "SELECT 1 FROM tenant_members WHERE tenant_id = :tid AND user_id = :uid "
                    "AND deleted_at IS NULL LIMIT 1"
                ),
                {"tid": tid, "uid": uid},
            )
        ).first()
        if dup:
            raise conflict("该邮箱已经是本空间成员")
        await session.execute(
            text(
                "INSERT INTO tenant_members (user_id, tenant_id, role, status, invited_by) "
                "VALUES (:uid, :tid, :role, 'invited', :by)"
            ),
            {"uid": uid, "tid": tid, "role": role, "by": _uid(principal)},
        )
    else:
        uid = str(uuid.uuid4())
        username = email.split("@")[0][:32] or "member"
        # 同名冲突时补随机后缀，保证 username 唯一
        clash = (
            await session.execute(
                text("SELECT 1 FROM users WHERE username = :u LIMIT 1"), {"u": username}
            )
        ).first()
        if clash:
            username = f"{username}-{uuid.uuid4().hex[:4]}"
        await session.execute(
            text(
                "INSERT INTO users (id, username, email, password_hash, tenant_id, is_active) "
                "VALUES (:id, :u, :e, '', :tid, true)"
            ),
            {"id": uid, "u": username, "e": email, "tid": tid},
        )
        await session.execute(
            text(
                "INSERT INTO tenant_members (user_id, tenant_id, role, status, invited_by) "
                "VALUES (:uid, :tid, :role, 'invited', :by)"
            ),
            {"uid": uid, "tid": tid, "role": role, "by": _uid(principal)},
        )
    await session.commit()

    payload_out = await _members_payload(session, principal)
    payload_out["member"] = next((m for m in payload_out["items"] if m["user_id"] == uid), None)
    return _ok(payload_out)


@router.post("/members/create", summary="创建成员（仅 Owner）")
async def create_member(
    payload: dict[str, Any],
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """**创建成员**（与「邀请成员」不同）：直接建号并设置初始密码，状态 `active`，可立即登录。

    产品要求（12.docx 润色版 Page 2 图4）：成员管理新增「创建成员」入口，
    并实施 RBAC —— **仅 Owner** 可调用；admin / contributor / viewer 一律 403。

    与邀请的区别：
      - 邀请：`password_hash=''`、`status='invited'`，对方设置密码前无法登录；
      - 创建：带初始密码、`status='active'`，账号当场可用。
    """
    # 严格 Owner 判定（比 _require_manager 更窄：admin 不允许创建账号）
    if (principal.role or "") != "owner":
        raise forbidden("仅空间 Owner 可创建成员")

    body = payload or {}
    email = str(body.get("email") or "").strip().lower()
    password = str(body.get("password") or "")
    name = str(body.get("name") or "").strip()
    role_raw = str(body.get("role") or "contributor").strip().lower()

    if not _EMAIL_RE.match(email):
        raise bad_request("邮箱格式不正确")
    if len(password) < 8:
        raise bad_request("初始密码至少 8 位")
    role = _ROLE_ALIAS.get(role_raw)
    if role not in ("admin", "contributor", "viewer"):
        raise bad_request("角色只能是 admin / contributor(member) / viewer")

    tid = int(principal.tenant_id)
    existing = (
        await session.execute(
            text("SELECT id FROM users WHERE lower(email) = :e AND deleted_at IS NULL LIMIT 1"),
            {"e": email},
        )
    ).mappings().first()
    if existing:
        raise conflict("该邮箱已存在账号，请改用「邀请成员」")

    uid = str(uuid.uuid4())
    username = (name or email.split("@")[0])[:32] or "member"
    clash = (
        await session.execute(text("SELECT 1 FROM users WHERE username = :u LIMIT 1"), {"u": username})
    ).first()
    if clash:
        username = f"{username}-{uuid.uuid4().hex[:4]}"

    await session.execute(
        text(
            "INSERT INTO users (id, username, email, password_hash, tenant_id, is_active) "
            "VALUES (:id, :u, :e, :pwd, :tid, true)"
        ),
        {"id": uid, "u": username, "e": email, "pwd": hash_password(password), "tid": tid},
    )
    await session.execute(
        text(
            "INSERT INTO tenant_members (user_id, tenant_id, role, status, invited_by) "
            "VALUES (:uid, :tid, :role, 'active', :by)"
        ),
        {"uid": uid, "tid": tid, "role": role, "by": _uid(principal)},
    )
    await session.commit()

    out = await _members_payload(session, principal)
    out["member"] = next((m for m in out["items"] if m["user_id"] == uid), None)
    return _ok(out)


@router.get("/audit", summary="审计日志（真实表）")
async def get_audit(
    limit: int = 50,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """读 `overlay_audit_events`（按 workspace_id = 当前租户过滤，倒序）。"""
    _require_manager(principal)
    limit = max(1, min(int(limit or 50), 200))
    rows = (
        await session.execute(
            text(
                "SELECT id, actor_user_id, action, target_type, target_id, detail, created_at "
                "FROM overlay_audit_events WHERE workspace_id = :ws "
                "ORDER BY created_at DESC, id DESC LIMIT :lim"
            ),
            {"ws": str(int(principal.tenant_id)), "lim": limit},
        )
    ).mappings().all()
    items = [
        {
            "id": int(r["id"]),
            "actor": str(r["actor_user_id"] or ""),
            "action": str(r["action"] or ""),
            "target_type": str(r["target_type"] or ""),
            "target_id": str(r["target_id"] or ""),
            "detail": r["detail"] if isinstance(r["detail"], dict) else {},
            "created_at": r["created_at"].isoformat() if r["created_at"] else None,
        }
        for r in rows
    ]
    return _ok({"items": items, "total": len(items)})


@router.post("/audit", summary="写入一条审计日志")
async def post_audit(
    payload: dict[str, Any],
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """记录一次真实操作（成员增减、角色变更、设置修改等）。

    只写真实发生的事；`action` 必填，其余可选。
    """
    _require_manager(principal)
    action = str((payload or {}).get("action") or "").strip()
    if not action:
        raise bad_request("action 不能为空")
    await session.execute(
        text(
            "INSERT INTO overlay_audit_events "
            "(workspace_id, actor_user_id, action, target_type, target_id, detail, created_at) "
            "VALUES (:ws, :actor, :action, :tt, :ti, cast(:detail as json), now())"
        ),
        {
            "ws": str(int(principal.tenant_id)),
            "actor": str(
                (principal.user or {}).get("username")
                or (principal.user or {}).get("name")
                or (principal.user or {}).get("email")
                or (principal.user or {}).get("id")
                or ""
            ),
            "action": action[:200],
            "tt": str((payload or {}).get("target_type") or "")[:64] or None,
            "ti": str((payload or {}).get("target_id") or "")[:128] or None,
            "detail": json.dumps((payload or {}).get("detail") or {}, ensure_ascii=False),
        },
    )
    await session.commit()
    return _ok({"recorded": True})


@router.patch("/members/{user_id}", summary="修改成员角色（§3.3）")
async def patch_member(
    user_id: str,
    payload: dict[str, Any],
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    _require_manager(principal)
    role = _ROLE_ALIAS.get(str((payload or {}).get("role") or "").strip().lower())
    if role not in ("owner", "admin", "contributor", "viewer"):
        raise bad_request("角色只能是 owner / admin / contributor(member) / viewer")

    tid = int(principal.tenant_id)
    row = (
        await session.execute(
            text(
                "SELECT role, status FROM tenant_members WHERE tenant_id = :tid AND user_id = :uid "
                "AND deleted_at IS NULL LIMIT 1"
            ),
            {"tid": tid, "uid": user_id},
        )
    ).mappings().first()
    if row is None:
        raise not_found("成员不存在")

    # Owner 至少保留一个：把最后一个 owner 降级要拦住
    if row["role"] == "owner" and role != "owner":
        owners = (
            await session.execute(
                text(
                    "SELECT count(*) FROM tenant_members WHERE tenant_id = :tid AND role = 'owner' "
                    "AND status = 'active' AND deleted_at IS NULL"
                ),
                {"tid": tid},
            )
        ).scalar_one()
        if int(owners) <= 1:
            raise bad_request("空间至少保留一个 Owner，不能降级最后一个 Owner")

    await session.execute(
        text(
            "UPDATE tenant_members SET role = :role, updated_at = now() "
            "WHERE tenant_id = :tid AND user_id = :uid AND deleted_at IS NULL"
        ),
        {"role": role, "tid": tid, "uid": user_id},
    )
    await session.commit()

    payload_out = await _members_payload(session, principal)
    payload_out["member"] = next((m for m in payload_out["items"] if m["user_id"] == user_id), None)
    return _ok(payload_out)


@router.delete("/members/{user_id}", summary="移除成员（§3.3）")
async def delete_member(
    user_id: str,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    _require_manager(principal)
    if user_id == _uid(principal):
        raise bad_request("不能移除自己")

    tid = int(principal.tenant_id)
    row = (
        await session.execute(
            text(
                "SELECT role FROM tenant_members WHERE tenant_id = :tid AND user_id = :uid "
                "AND deleted_at IS NULL LIMIT 1"
            ),
            {"tid": tid, "uid": user_id},
        )
    ).mappings().first()
    if row is None:
        raise not_found("成员不存在")
    if row["role"] == "owner":
        owners = (
            await session.execute(
                text(
                    "SELECT count(*) FROM tenant_members WHERE tenant_id = :tid AND role = 'owner' "
                    "AND status = 'active' AND deleted_at IS NULL"
                ),
                {"tid": tid},
            )
        ).scalar_one()
        if int(owners) <= 1:
            raise bad_request("空间至少保留一个 Owner，不能移除最后一个 Owner")

    await session.execute(
        text(
            "UPDATE tenant_members SET deleted_at = now(), updated_at = now() "
            "WHERE tenant_id = :tid AND user_id = :uid AND deleted_at IS NULL"
        ),
        {"tid": tid, "uid": user_id},
    )
    await session.commit()

    payload_out = await _members_payload(session, principal)
    payload_out["removed"] = user_id
    return _ok(payload_out)


# ===================================================================== §3.4 默认
async def _model_rows(session: AsyncSession, tenant_id: int) -> list[dict[str, Any]]:
    # 注意：`provider` / `base_url` / `dim` 都不是独立列，存在 parameters(jsonb) 里
    rows = (
        await session.execute(
            text(
                "SELECT id, name, display_name, type, parameters, is_default, status "
                "FROM models WHERE tenant_id = :tid AND deleted_at IS NULL ORDER BY type, name"
            ),
            {"tid": tenant_id},
        )
    ).mappings().all()
    items: list[dict[str, Any]] = []
    for r in rows:
        params = r["parameters"] if isinstance(r["parameters"], dict) else {}
        embed_params = params.get("embedding_parameters")
        dim = params.get("dim")
        if dim is None and isinstance(embed_params, dict):
            dim = embed_params.get("dimensions")
        items.append(
            {
                "id": str(r["id"]),
                "name": r["name"],
                "display_name": r["display_name"] or r["name"],
                "type": r["type"] or "chat",
                "provider": params.get("provider") or "",
                "base_url": params.get("base_url") or "",
                "dim": dim,
                "status": r["status"] or "active",
                "is_default": bool(r["is_default"]),
            }
        )
    return items


def _model_options(items: list[dict[str, Any]]) -> dict[str, list[dict[str, str]]]:
    out: dict[str, list[dict[str, str]]] = {t: [] for t in store.MODEL_TYPES}
    for item in items:
        bucket = out.get(item["type"])
        if bucket is not None:
            bucket.append({"value": item["id"], "label": item["display_name"] or item["name"]})
    return out


async def _defaults_payload(session: AsyncSession, tenant_id: int) -> dict[str, Any]:
    values = await store.merged(session, store.KEY_DEFAULTS, store.DEFAULTS_DEFAULT)
    items = await _model_rows(session, tenant_id)
    parsers = await store.list_parsers(session)
    current_parser = await store.default_parser(session)
    if not values.get("parser") and current_parser:
        values["parser"] = current_parser["id"]
    return {
        "panel": "defaults",
        "values": values,
        "options": {
            "models": _model_options(items),
            "parsers": [
                {"value": p["id"], "label": p["label"], "enabled": p["enabled"], "is_default": p["is_default"]}
                for p in parsers
            ],
        },
        "editable": True,
    }


@router.get("/defaults", summary="默认配置（A-17）")
async def get_defaults(
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    return _ok(await _defaults_payload(session, int(principal.tenant_id)))


@router.put("/defaults", summary="保存默认配置（§3.4）")
async def put_defaults(
    payload: dict[str, Any],
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    _require_platform_admin(principal)
    tid = int(principal.tenant_id)
    values = await store.merged(session, store.KEY_DEFAULTS, store.DEFAULTS_DEFAULT)
    items = await _model_rows(session, tid)
    by_id = {i["id"]: i for i in items}

    for key in ("chat", "embedding", "rerank", "vision"):
        if key not in (payload or {}):
            continue
        raw = payload.get(key)
        if raw in (None, ""):
            values[key] = None
            continue
        model = by_id.get(str(raw))
        if model is None:
            raise bad_request(f"模型不存在或不属于当前租户：{raw}")
        if model["type"] != key:
            raise bad_request(f"模型类型不匹配：{model['name']} 是 {model['type']}，不能当 {key} 用")
        values[key] = model["id"]

    if "parser" in (payload or {}):
        parser_id = payload.get("parser")
        if parser_id in (None, ""):
            values["parser"] = None
        else:
            parsers = {p["id"]: p for p in await store.list_parsers(session)}
            if parser_id not in parsers:
                raise bad_request(f"解析引擎不存在：{parser_id}")
            if not parsers[parser_id]["enabled"]:
                raise bad_request("该解析引擎已停用，不能设为默认")
            values["parser"] = parser_id
            await store.set_default_parser(session, parser_id)

    await store.write_json(session, store.KEY_DEFAULTS, values)

    # 同步 models.is_default，让 /models 与模型面板看到的是同一个"默认"
    for model_type in ("chat", "embedding", "rerank", "vision"):
        chosen = values.get(model_type)
        await session.execute(
            text(
                "UPDATE models SET is_default = (id = :cid), updated_at = now() "
                "WHERE tenant_id = :tid AND type = :t AND deleted_at IS NULL"
            ),
            {"cid": chosen or "", "tid": tid, "t": model_type},
        )
    await session.commit()
    return _ok(await _defaults_payload(session, tid))


# ===================================================================== §3.5 infra
@router.get("/infra", summary="模型与向量库聚合（A-18）")
async def get_infra(
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    tid = int(principal.tenant_id)
    items = await _model_rows(session, tid)
    vector = await store.merged(session, store.KEY_VECTOR, store.VECTOR_DEFAULT)
    rerank = await store.merged(session, store.KEY_RERANK, store.RERANK_DEFAULT)
    vision = await store.merged(session, store.KEY_VISION, store.VISION_DEFAULT)

    stats = {"vectors": 0, "chunks": 0}
    try:
        row = (
            await session.execute(
                text(
                    "SELECT count(*) AS total, count(embedding) AS with_vector "
                    "FROM chunks WHERE tenant_id = :tid AND deleted_at IS NULL"
                ),
                {"tid": tid},
            )
        ).mappings().first()
        stats = {"chunks": int(row["total"] or 0), "vectors": int(row["with_vector"] or 0)}
    except Exception:
        stats = {"vectors": 0, "chunks": 0}

    return _ok(
        {
            "panel": "infra",
            "models": {"items": items},
            "vector": {**vector, "vectors": stats["vectors"], "chunks": stats["chunks"]},
            "rerank": rerank,
            "vision": vision,
            "readonly": False,
        }
    )


# ================================================================== §3.6 向量/重排/视觉
_VECTOR_ENGINES = ["postgresql"]
_VECTOR_METRICS = ["cosine", "l2", "ip"]


@router.get("/vector", summary="向量引擎连接参数（§3.6）")
async def get_vector(
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    tid = int(principal.tenant_id)
    values = await store.merged(session, store.KEY_VECTOR, store.VECTOR_DEFAULT)
    stats = {"vectors": 0, "chunks": 0}
    try:
        row = (
            await session.execute(
                text(
                    "SELECT count(*) AS total, count(embedding) AS with_vector FROM chunks "
                    "WHERE tenant_id = :tid AND deleted_at IS NULL"
                ),
                {"tid": tid},
            )
        ).mappings().first()
        stats = {"chunks": int(row["total"] or 0), "vectors": int(row["with_vector"] or 0)}
    except Exception:
        pass
    return _ok(
        {
            "panel": "vector",
            "values": {**values, **stats},
            "options": {"engine": _VECTOR_ENGINES, "metric": _VECTOR_METRICS},
            "editable": True,
        }
    )


@router.put("/vector", summary="保存向量引擎连接参数（§3.6）")
async def put_vector(
    payload: dict[str, Any],
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    _require_platform_admin(principal)
    values = await store.merged(session, store.KEY_VECTOR, store.VECTOR_DEFAULT)
    for key in ("engine", "collection", "metric"):
        if key in (payload or {}):
            values[key] = str(payload.get(key) or "").strip()
    if "dim" in (payload or {}):
        values["dim"] = store.clamp_int(payload.get("dim"), 1, 8192, store.VECTOR_DEFAULT["dim"])
    if values["engine"] not in _VECTOR_ENGINES:
        raise bad_request("引擎类型只能是 postgresql（当前部署未接入其它向量库）")
    if values["metric"] not in _VECTOR_METRICS:
        raise bad_request("相似度度量只能是 cosine / l2 / ip")
    await store.write_json(session, store.KEY_VECTOR, values)
    await session.commit()
    return _ok({"panel": "vector", "values": values, "editable": True})


async def _rerank_payload(session: AsyncSession, tenant_id: int) -> dict[str, Any]:
    values = await store.merged(session, store.KEY_RERANK, store.RERANK_DEFAULT)
    items = [i for i in await _model_rows(session, tenant_id) if i["type"] == "rerank"]
    return {
        "panel": "rerank",
        "values": values,
        "options": {"models": [{"value": i["id"], "label": i["display_name"]} for i in items]},
        "editable": True,
    }


@router.get("/rerank", summary="重排参数（§3.6）")
async def get_rerank(
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    return _ok(await _rerank_payload(session, int(principal.tenant_id)))


@router.put("/rerank", summary="保存重排参数（§3.6）")
async def put_rerank(
    payload: dict[str, Any],
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    _require_platform_admin(principal)
    values = await store.merged(session, store.KEY_RERANK, store.RERANK_DEFAULT)
    if "enabled" in (payload or {}):
        values["enabled"] = bool(payload.get("enabled"))
    if "model" in (payload or {}):
        values["model"] = str(payload.get("model") or "").strip()
    if "recall_top_n" in (payload or {}):
        values["recall_top_n"] = store.clamp_int(payload.get("recall_top_n"), 1, 50, 10)
    if "final_top_k" in (payload or {}):
        values["final_top_k"] = store.clamp_int(payload.get("final_top_k"), 1, 20, 5)
    if values["recall_top_n"] < values["final_top_k"]:
        raise bad_request("召回条数不能小于最终条数")
    await store.write_json(session, store.KEY_RERANK, values)
    await session.commit()
    return _ok(await _rerank_payload(session, int(principal.tenant_id)))


async def _vision_payload(session: AsyncSession, tenant_id: int) -> dict[str, Any]:
    values = await store.merged(session, store.KEY_VISION, store.VISION_DEFAULT)
    items = [i for i in await _model_rows(session, tenant_id) if i["type"] == "vision"]
    return {
        "panel": "vision",
        "values": values,
        "options": {
            "models": [{"value": i["id"], "label": i["display_name"]} for i in items],
            "providers": ["dashscope", "siliconflow", "openai"],
        },
        "editable": True,
    }


@router.get("/vision", summary="视觉解析参数（§3.6）")
async def get_vision(
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    return _ok(await _vision_payload(session, int(principal.tenant_id)))


@router.put("/vision", summary="保存视觉解析参数（§3.6）")
async def put_vision(
    payload: dict[str, Any],
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    _require_platform_admin(principal)
    values = await store.merged(session, store.KEY_VISION, store.VISION_DEFAULT)
    if "model" in (payload or {}):
        values["model"] = str(payload.get("model") or "").strip()
    if "provider" in (payload or {}):
        values["provider"] = str(payload.get("provider") or "").strip()
    if "forbidden_families" in (payload or {}):
        raw = payload.get("forbidden_families") or []
        if isinstance(raw, str):
            raw = [p.strip() for p in raw.split(",")]
        values["forbidden_families"] = [str(p).strip() for p in raw if str(p).strip()]
    await store.write_json(session, store.KEY_VISION, values)
    await session.commit()
    return _ok(await _vision_payload(session, int(principal.tenant_id)))


# ================================================================== §3.7 解析引擎
async def _storage_rows(session: AsyncSession, tenant_id: int) -> list[dict[str, Any]]:
    rows = (
        await session.execute(
            text(
                "SELECT id, name, provider, config, status FROM storage_backends "
                "WHERE tenant_id = :tid AND deleted_at IS NULL ORDER BY created_at ASC"
            ),
            {"tid": tenant_id},
        )
    ).mappings().all()
    items: list[dict[str, Any]] = []
    for r in rows:
        config = r["config"] if isinstance(r["config"], dict) else {}
        items.append(
            {
                "id": r["id"],
                "name": r["name"],
                "provider": r["provider"],
                "root": config.get("root") or "",
                "status": r["status"],
            }
        )
    return items


async def _parsers_payload(session: AsyncSession, tenant_id: int) -> dict[str, Any]:
    items = await store.list_parsers(session)
    current = await store.default_parser(session)
    storage = await _storage_rows(session, tenant_id)
    return {
        "panel": "parsers",
        "options": items,
        "selected": current["id"] if current else None,
        "available": [i["id"] for i in items if i["enabled"]],
        "doc_types": ["docx", "pdf", "txt", "md"],
        "impls": list(store.PARSER_IMPLS),
        "storage": {"instances": storage},
        "editable": True,
    }


@router.get("/parsers", summary="解析引擎列表（A-19）")
async def get_parsers(
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    return _ok(await _parsers_payload(session, int(principal.tenant_id)))


@router.post("/parsers", summary="新增解析引擎（§3.7）")
async def post_parser(
    payload: dict[str, Any],
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    _require_platform_admin(principal)
    await store.ensure_schema(session)
    pid = str((payload or {}).get("id") or "").strip().lower()
    if not _PARSER_ID_RE.match(pid):
        raise bad_request("引擎 ID 只能是小写字母/数字/.-_，长度 2-64")
    if pid not in store.PARSER_IMPLS:
        raise bad_request(f"引擎实现不存在，可选：{' / '.join(store.PARSER_IMPLS)}")
    dup = (
        await session.execute(text("SELECT 1 FROM settings_parsers WHERE id = :id"), {"id": pid})
    ).first()
    if dup:
        raise conflict("该引擎已存在")
    label = str((payload or {}).get("label") or pid).strip()[:128]
    description = str((payload or {}).get("description") or "").strip()[:500]
    priority = store.clamp_int((payload or {}).get("priority"), 1, 999, 100)
    enabled = bool((payload or {}).get("enabled", True))
    await session.execute(
        text(
            "INSERT INTO settings_parsers (id, label, description, enabled, priority, is_default) "
            "VALUES (:id, :label, :description, :enabled, :priority, false)"
        ),
        {"id": pid, "label": label, "description": description, "enabled": enabled, "priority": priority},
    )
    await session.commit()
    return _ok(await _parsers_payload(session, int(principal.tenant_id)))


@router.patch("/parsers/{parser_id}", summary="修改解析引擎（§3.7）")
async def patch_parser(
    parser_id: str,
    payload: dict[str, Any],
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    _require_platform_admin(principal)
    await store.ensure_schema(session)
    row = (
        await session.execute(
            text("SELECT id, enabled, is_default FROM settings_parsers WHERE id = :id"), {"id": parser_id}
        )
    ).mappings().first()
    if row is None:
        raise not_found("解析引擎不存在")

    body = payload or {}
    sets: list[str] = []
    params: dict[str, Any] = {"id": parser_id}

    if "label" in body:
        sets.append("label = :label")
        params["label"] = str(body.get("label") or "").strip()[:128] or parser_id
    if "description" in body:
        sets.append("description = :description")
        params["description"] = str(body.get("description") or "").strip()[:500]
    if "priority" in body:
        sets.append("priority = :priority")
        params["priority"] = store.clamp_int(body.get("priority"), 1, 999, 100)
    if "enabled" in body:
        enabled = bool(body.get("enabled"))
        if not enabled and row["is_default"]:
            raise bad_request("默认引擎不能停用，请先把默认引擎换成其它引擎")
        sets.append("enabled = :enabled")
        params["enabled"] = enabled
    if body.get("is_default"):
        others = (
            await session.execute(
                text("SELECT count(*) FROM settings_parsers WHERE enabled = true")
            )
        ).scalar_one()
        if int(others) < 1:
            raise bad_request("没有启用的引擎可设为默认")
        await store.set_default_parser(session, parser_id)
        sets = [s for s in sets if not s.startswith("is_default")]

    if sets:
        sets.append("updated_at = now()")
        await session.execute(
            text(f"UPDATE settings_parsers SET {', '.join(sets)} WHERE id = :id"), params
        )
    await session.commit()
    return _ok(await _parsers_payload(session, int(principal.tenant_id)))


@router.delete("/parsers/{parser_id}", summary="删除解析引擎（§3.7）")
async def delete_parser(
    parser_id: str,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    _require_platform_admin(principal)
    await store.ensure_schema(session)
    items = await store.list_parsers(session)
    if not any(i["id"] == parser_id for i in items):
        raise not_found("解析引擎不存在")
    if len(items) <= 1:
        raise bad_request("至少保留一个解析引擎")

    await session.execute(text("DELETE FROM settings_parsers WHERE id = :id"), {"id": parser_id})
    # 删掉的是默认引擎 → 自动提升优先级最高的启用引擎，保证"删除后恢复原默认"可验证
    remain = await store.list_parsers(session)
    if not any(i["is_default"] for i in remain):
        for item in remain:
            if item["enabled"]:
                await store.set_default_parser(session, item["id"])
                break
    await session.commit()
    return _ok(await _parsers_payload(session, int(principal.tenant_id)))


@router.put("/parsers", summary="切换默认解析引擎（A-20 兼容）")
async def put_parsers(
    payload: dict[str, Any],
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    _require_platform_admin(principal)
    await store.ensure_schema(session)
    parser_id = str((payload or {}).get("parser") or "").strip()
    items = {i["id"]: i for i in await store.list_parsers(session)}
    if parser_id not in items:
        raise bad_request(f"解析引擎不存在：{parser_id}")
    if not items[parser_id]["enabled"]:
        raise bad_request("该引擎已停用")
    await store.set_default_parser(session, parser_id)
    await session.commit()
    return _ok(await _parsers_payload(session, int(principal.tenant_id)))


@router.get("/storage", summary="存储引擎（§3.7）")
async def get_storage(
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    instances = await _storage_rows(session, int(principal.tenant_id))
    return _ok(
        {
            "panel": "storage",
            "values": instances[0] if instances else None,
            "instances": instances,
            "editable": True,
        }
    )


@router.put("/storage", summary="保存存储引擎（§3.7）")
async def put_storage(
    payload: dict[str, Any],
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """编辑 provider / 根目录 / 状态。

    `status=disabled` 会真的让上传返回明确错误（见 `spaces_alias.upload_document`），
    不是只改一个展示字段。
    """
    _require_manager(principal)
    tid = int(principal.tenant_id)
    body = payload or {}
    provider = str(body.get("provider") or "local").strip()
    if provider not in ("local", "s3"):
        raise bad_request("provider 只能是 local / s3")
    root = str(body.get("root") or "").strip()
    status = str(body.get("status") or "running").strip()
    if status not in ("running", "disabled"):
        raise bad_request("状态只能是 running / disabled")
    if provider == "local" and not root:
        raise bad_request("本地存储必须填写根目录")

    instances = await _storage_rows(session, tid)
    if instances:
        target = str(body.get("id") or instances[0]["id"])
        if not any(i["id"] == target for i in instances):
            raise not_found("存储实例不存在")
        await session.execute(
            text(
                "UPDATE storage_backends SET provider = :p, "
                "  config = jsonb_set(coalesce(config, '{}'::jsonb), '{root}', to_jsonb(cast(:r as text))), "
                "  status = :s, updated_at = now() WHERE id = :id AND tenant_id = :tid"
            ),
            {"p": provider, "r": root, "s": status, "id": target, "tid": tid},
        )
    else:
        await session.execute(
            text(
                "INSERT INTO storage_backends (id, tenant_id, name, provider, config, source, status) "
                "VALUES (:id, :tid, 'System LOCAL', :p, jsonb_build_object('root', cast(:r as text)), 'system', :s)"
            ),
            {"id": "sb_" + uuid.uuid4().hex[:12], "tid": tid, "p": provider, "r": root, "s": status},
        )
    await session.commit()
    rows = await _storage_rows(session, tid)
    return _ok({"panel": "storage", "values": rows[0] if rows else None, "instances": rows, "editable": True})


# ===================================================================== §3.8 系统
async def _system_payload(session: AsyncSession) -> dict[str, Any]:
    values = await store.merged(session, store.KEY_SYSTEM, store.SYSTEM_DEFAULT)
    return {
        "panel": "system",
        "values": values,
        "options": {
            "registration_mode": [
                {"value": "self_serve", "label": "开放注册"},
                {"value": "invite_only", "label": "仅限邀请"},
                {"value": "closed", "label": "关闭注册"},
            ],
            "default_role": [
                {"value": "admin", "label": "管理员"},
                {"value": "contributor", "label": "成员（可上传与分析）"},
                {"value": "viewer", "label": "访客（只读）"},
            ],
        },
        "editable": True,
    }


@router.get("/system", summary="系统设置（§3.8）")
async def get_system(
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    return _ok(await _system_payload(session))


@router.put("/system", summary="保存系统设置（§3.8）")
async def put_system(
    payload: dict[str, Any],
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """保存系统设置，并把三个与认证共用的键同步成**裸文本**。

    注册模式联动要求：改成 `closed` 后 `/auth/config` 立刻返回 `closed`。
    `auth_service` 读的是 `auth.registration_mode` 原始文本，所以这里用 `write_raw`，
    写成 JSON 会带上引号导致联动失败。
    """
    _require_platform_admin(principal)
    body = payload or {}
    values = await store.merged(session, store.KEY_SYSTEM, store.SYSTEM_DEFAULT)

    if "registration_mode" in body:
        mode = str(body.get("registration_mode") or "").strip()
        if mode not in store.REGISTRATION_MODES:
            raise bad_request("注册模式只能是 self_serve / invite_only / closed")
        values["registration_mode"] = mode
    if "complex_password_enabled" in body:
        values["complex_password_enabled"] = bool(body.get("complex_password_enabled"))
    if "self_service_creation_enabled" in body:
        values["self_service_creation_enabled"] = bool(body.get("self_service_creation_enabled"))
    if "space_strategy" in body:
        strategy = str(body.get("space_strategy") or "").strip()
        if strategy not in store.SPACE_STRATEGIES:
            raise bad_request(
                "注册默认空间策略只能是 create_personal / tenantless / none"
            )
        values["space_strategy"] = strategy
    if "space_quota" in body:
        # 0 = 不限；正数为 GB 上限。旧值 10 会被 clamp 到 [0, SPACE_QUOTA_MAX_GB]。
        values["space_quota"] = store.clamp_int(
            body.get("space_quota"),
            store.SPACE_QUOTA_UNLIMITED,
            store.SPACE_QUOTA_MAX_GB,
            store.SPACE_QUOTA_UNLIMITED,
        )
    if "default_role" in body:
        role = _ROLE_ALIAS.get(str(body.get("default_role") or "").strip().lower())
        if role not in ("admin", "contributor", "viewer"):
            raise bad_request("默认成员角色只能是 admin / contributor / viewer")
        values["default_role"] = role

    await store.write_json(session, store.KEY_SYSTEM, values)
    # 与认证服务共用（裸文本，勿改成 JSON）
    await store.write_raw(session, store.KEY_AUTH_REGISTRATION_MODE, values["registration_mode"])
    await store.write_raw(
        session, store.KEY_AUTH_COMPLEX_PASSWORD, "true" if values["complex_password_enabled"] else "false"
    )
    await store.write_raw(
        session,
        store.KEY_TENANT_SELF_SERVICE,
        "true" if values["self_service_creation_enabled"] else "false",
    )
    await session.commit()
    return _ok(await _system_payload(session))


# ================================================================== §3.9 API Key
@router.get("/api-keys", summary="平台 API Key 列表（§3.9）")
async def get_api_keys(
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    items = await store.list_api_keys(session, int(principal.tenant_id))
    return _ok(
        {
            "panel": "api-keys",
            "items": items,
            "total": len(items),
            "scopes": ["read", "write", "admin"],
            "editable": True,
        }
    )


@router.post("/api-keys", summary="创建平台 API Key（§3.9）")
async def post_api_key(
    payload: dict[str, Any],
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """明文只在本响应里出现一次，之后列表只有 `kh_****xxxx`。"""
    _require_manager(principal)
    body = payload or {}
    name = str(body.get("name") or "").strip()
    if not name:
        raise bad_request("请填写 Key 名称")
    if len(name) > 64:
        raise bad_request("名称不能超过 64 个字符")
    scopes = body.get("scopes") or ["read"]
    if isinstance(scopes, str):
        scopes = [s.strip() for s in scopes.split(",") if s.strip()]
    scopes = [str(s) for s in scopes if str(s) in ("read", "write", "admin")] or ["read"]
    days = body.get("days")
    days_int = store.clamp_int(days, 1, 3650, 0) if days not in (None, "", 0) else None

    record, plain = await store.create_api_key(
        session, int(principal.tenant_id), name, scopes, days_int, _uid(principal)
    )
    return _ok(
        {
            "panel": "api-keys",
            "key": record,
            "plaintext": plain,
            # 前端只在这里展示一次明文，刷新后无从获取
            "notice": "明文仅显示这一次，请立即复制保存；之后列表只显示掩码。",
        }
    )


@router.delete("/api-keys/{key_id}", summary="吊销平台 API Key（§3.9）")
async def delete_api_key(
    key_id: str,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    _require_manager(principal)
    ok = await store.revoke_api_key(session, int(principal.tenant_id), key_id)
    if not ok:
        raise not_found("Key 不存在或已吊销")
    items = await store.list_api_keys(session, int(principal.tenant_id))
    return _ok({"panel": "api-keys", "items": items, "total": len(items), "revoked": key_id})


__all__ = ["router"]
