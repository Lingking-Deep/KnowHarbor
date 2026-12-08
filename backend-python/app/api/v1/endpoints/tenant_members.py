"""空间成员读端点（阶段 B2）。

## 迁移范围

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | /api/v1/tenants/{id}/members | 空间成员名册（分页 + 关键字搜索） |

加/改/删成员与 leave 均为写操作，只读约束下仍走 Go。

## 契约对齐依据

对照 契约定义（ListMembers）、
数据类型契约（TenantMemberResponse）、
契约定义（parseListPagination）、
契约定义（ListMembersPage）、
契约定义（ListPagedByTenant / CountFilteredByTenant）。

- 门禁：coreOnly 下 `g.PathTenantMatch()` + `g.Viewer()`。`PathTenantMatch`
  的语义是「URL 里的 :id 必须等于调用者的租户 id」，否则拒绝 ——
  本模块用 `int(principal.tenant_id) != path tenant_id → 403` 复刻，
  这一条**必须**有，否则任何人都能拉取其它空间的成员邮箱名册；
- 响应形态：`{"success": true, "data": {"members": [...], "total", "page", "page_size"}}`
  —— data 是对象且 members 是嵌套键，不是扁平分页；
- 分页：默认 page=1、page_size=20，上限 100；
- 排序：`joined_at ASC, tenant_members.id ASC`（稳定排序，保证 OFFSET 分页不跳行）；
- 关键字搜索：在 **email / username** 上做大小写不敏感模糊匹配（`LOWER(...) LIKE LOWER(...)`），
  并转义 LIKE 通配符。注意 契约层的实现里，一旦传了 q 就 INNER JOIN users，
  因此**用户已删除的成员会从搜索结果里消失**，但不搜索时仍会出现 ——
  这个不对称是 契约层的既有行为，此处如实复刻，不做"顺手修正"。

## 租户隔离

`tenant_members.tenant_id` 与 `users` 关联均显式加删过滤；
响应中的 `user_id`/`email`/`username` 只来自 join 结果，不接受客户端输入。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.gotime import go_time
from app.core.exceptions import forbidden
from app.db.session import get_session
from app.middleware.auth import AuthPrincipal, get_principal

router = APIRouter(prefix="/tenants", tags=["空间成员"])

DEFAULT_PAGE_SIZE = 20
MAX_PAGE_SIZE = 100


def _iso(value: Any) -> str | None:
    """Go RFC3339Nano 对齐（时区偏移 + 裁尾零），见 app/core/gotime.py。"""
    return go_time(value)


def _escape_like(raw: str) -> str:
    """转义 LIKE 通配符，对齐 契约层的 escapeLikePattern。"""
    return raw.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


@router.get("/{tenant_id}/members", summary="空间成员名册")
async def list_members(
    tenant_id: int,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
    q: str = Query(default=""),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE),
) -> dict[str, Any]:
    # 复刻 g.PathTenantMatch()：URL 中的租户必须就是调用者所在租户。
    if int(principal.tenant_id) != tenant_id:
        raise forbidden("tenant mismatch")

    search = (q or "").strip()
    base_where = "tenant_members.tenant_id = :tenant_id AND tenant_members.deleted_at IS NULL"

    if search:
        like = f"%{_escape_like(search)}%"
        # 带 q 时必须 INNER JOIN users（与契约一致，已删用户会从结果中消失）
        join_sql = (
            "INNER JOIN users u ON u.id = tenant_members.user_id AND u.deleted_at IS NULL "
        )
        filter_sql = (
            " AND (LOWER(u.email) LIKE LOWER(:like) ESCAPE '\\' "
            "OR LOWER(u.username) LIKE LOWER(:like) ESCAPE '\\')"
        )
        params: dict[str, Any] = {"tenant_id": tenant_id, "like": like}
    else:
        join_sql = "LEFT JOIN users u ON u.id = tenant_members.user_id AND u.deleted_at IS NULL "
        filter_sql = ""
        params = {"tenant_id": tenant_id}

    total = (
        await session.execute(
            text(
                f"SELECT count(*) FROM tenant_members {join_sql}"
                f"WHERE {base_where}{filter_sql}"
            ),
            params,
        )
    ).scalar_one()

    rows = (
        await session.execute(
            text(
                "SELECT tenant_members.user_id, tenant_members.role, "
                "       tenant_members.status, tenant_members.invited_by, "
                "       tenant_members.joined_at, "
                "       u.email, u.username, u.avatar "
                f"FROM tenant_members {join_sql}"
                f"WHERE {base_where}{filter_sql} "
                # 稳定排序：joined_at ASC, id ASC（避免 OFFSET 分页跳行）
                "ORDER BY tenant_members.joined_at ASC, tenant_members.id ASC "
                "LIMIT :limit OFFSET :offset"
            ),
            {**params, "limit": page_size, "offset": (page - 1) * page_size},
        )
    ).mappings().all()

    members = []
    for r in rows:
        item: dict[str, Any] = {
            "user_id": r["user_id"],
            "email": r["email"] or "",
            "username": r["username"] or "",
            "role": r["role"],
            "status": r["status"],
            "joined_at": _iso(r["joined_at"]),
        }
        if r["avatar"]:
            item["avatar"] = r["avatar"]
        if r["invited_by"]:
            item["invited_by"] = r["invited_by"]
        members.append(item)

    return {
        "success": True,
        "data": {
            "members": members,
            "total": int(total),
            "page": page,
            "page_size": page_size,
        },
    }


__all__ = ["router"]
