# -*- coding: utf-8 -*-
"""空间（知识库）可见性判定（2026-12-12 · 审查修复 H4）。

规则（与 kb_authorization.resolve_kb_access 现行语义一致，不新增代码特例）：

- 工作空间 owner：可见本租户全部空间，空间角色记为 owner；
- 其余角色（admin / contributor / viewer / 无角色）：只认 kb_members 的 live 行，
  且角色必须在 viewer / editor / manager 词表内；不在词表内视为无授权
  （记 warning，不擅自映射）。

工作空间角色与空间授权是两个正交维度：这里不因 admin 身份放行。

纯函数（不依赖数据库，可单测）：
    principal_role / is_workspace_owner / sanitize_grants / space_role / narrow_space_ids
数据库读取：
    space_grants —— 查询失败 fail-closed，返回空授权（而不是放行）。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.repositories.kb_access_repo import list_kb_roles_by_user

logger = get_logger(__name__)

WORKSPACE_OWNER_ROLE = "owner"
VALID_KB_ROLES = frozenset({"viewer", "editor", "manager"})


def principal_role(principal: Any) -> str:
    """调用者的工作空间角色（兼容枚举值），统一小写。"""
    role = getattr(principal, "role", None)
    value = getattr(role, "value", role)
    return str(value or "").strip().lower()


def is_workspace_owner(role: str | None) -> bool:
    return str(role or "").strip().lower() == WORKSPACE_OWNER_ROLE


def sanitize_grants(raw: Mapping[Any, Any] | None) -> tuple[dict[str, str], list[str]]:
    """拆出合法授权 {kb_id: role} 与词表外角色对应的 kb_id 列表（精确匹配，不做大小写映射）。"""
    valid: dict[str, str] = {}
    invalid: list[str] = []
    for kb_id, role in (raw or {}).items():
        value = str(role or "")
        if value in VALID_KB_ROLES:
            valid[str(kb_id)] = value
        else:
            invalid.append(str(kb_id))
    return valid, invalid


def space_role(grants: Mapping[str, str] | None, kb_id: Any) -> str | None:
    """空间对调用者呈现的角色。

    grants 为 None 表示工作空间 owner（不受限）→ owner；
    否则取授权行角色，不在词表内或无授权 → None（无权）。
    """
    if grants is None:
        return WORKSPACE_OWNER_ROLE
    role = grants.get(str(kb_id))
    return role if role in VALID_KB_ROLES else None


def narrow_space_ids(
    requested: Any, *pools: Iterable[Any] | None
) -> tuple[list[str] | None, list[str]]:
    """把请求的空间 id 与若干「允许集合」取交集，返回 (kept, dropped)。

    - pool 为 None 表示该维度不限制；
    - 所有 pool 都不限制：kept = 请求列表；请求为空时 kept = None（= 不加空间过滤）；
    - 有任一限制：请求非空 → 交集（dropped 为被丢弃的 id）；请求为空 → 允许集合本身。
      kept == [] 表示「受限且无可用空间」，调用方必须返回空结果，绝不能退化成全租户。
    """
    raw = requested if isinstance(requested, list) else []
    req = list(dict.fromkeys(str(s).strip() for s in raw if s is not None and str(s).strip()))
    active = [{str(x) for x in pool} for pool in pools if pool is not None]
    if not active:
        return (req or None), []
    allowed = set.intersection(*active)
    if req:
        return [s for s in req if s in allowed], [s for s in req if s not in allowed]
    return sorted(allowed), []


async def space_grants(session: AsyncSession, principal: Any) -> dict[str, str] | None:
    """调用者的空间授权：owner → None（不受限）；其余 → {kb_id: role}（只含词表内角色）。

    注意：kb_members 本身不分租户，调用方的 SQL 仍必须带 tenant_id 条件。
    """
    if is_workspace_owner(principal_role(principal)):
        return None
    user_id = str((getattr(principal, "user", None) or {}).get("id") or "")
    if not user_id:
        return {}
    try:
        raw = await list_kb_roles_by_user(session, user_id)
    except Exception:  # noqa: BLE001 - 授权查询失败一律 fail-closed
        logger.warning("space grants lookup failed; fail-closed with no access")
        try:
            await session.rollback()
        except Exception:  # noqa: BLE001
            pass
        return {}
    valid, invalid = sanitize_grants(raw)
    if invalid:
        logger.warning(
            "kb grant role outside viewer/editor/manager; treated as no access",
            extra={"kb_ids": invalid[:20]},
        )
    return valid


__all__ = [
    "VALID_KB_ROLES",
    "WORKSPACE_OWNER_ROLE",
    "is_workspace_owner",
    "narrow_space_ids",
    "principal_role",
    "sanitize_grants",
    "space_grants",
    "space_role",
]
