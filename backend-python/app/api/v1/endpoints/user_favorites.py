"""我的收藏读端点（阶段 B2）。

## 迁移范围

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | /api/v1/user/favorites | 当前用户收藏列表（可按 type 过滤） |

收藏的增删（POST / DELETE）写 `user_resource_favorites`，属业务写操作，
只读约束下不由 Python 接管，仍走 Go。

## 契约对齐依据

对照 契约定义（ListFavorites）、
契约定义（List）、
数据类型契约（UserResourceFavorite /
IsValidFavoriteResourceType）。

- 信封 `{"success": true, "data": [...]}`；
- `type` 只接受 `kb` / `agent`；非法值 → 400（`invalid favorite resource type`）；
- 响应字段：user_id / tenant_id / resource_type / resource_id / created_at；
- 排序：按 created_at DESC（与仓储 `ORDER BY created_at DESC` 一致）。

## 隔离

`user_id` 与 `tenant_id` 只能取自可信 `AuthPrincipal`；仓储查询强制
`user_id = :uid AND tenant_id = :tid`，绝不接受客户端传入的身份字段。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.gotime import go_time
from app.core.exceptions import bad_request
from app.core.responses import success_body
from app.db.session import get_session
from app.middleware.auth import AuthPrincipal, get_principal

router = APIRouter(prefix="/user", tags=["我的收藏"])

# 对齐契约 types.ResourceTypeKB / ResourceTypeAgent
_VALID_FAVORITE_TYPES = frozenset({"kb", "agent"})


def _go_time(value: Any) -> str | None:
    """Go RFC3339Nano 对齐（时区偏移 + 裁尾零），见 app/core/gotime.py。"""
    return go_time(value)


@router.get("/favorites", summary="我的收藏列表")
async def list_favorites(
    resource_type: str = Query(default="", alias="type", description="kb | agent"),
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict:
    if not _VALID_FAVORITE_TYPES.__contains__(resource_type):
        raise bad_request("invalid favorite resource type")

    rows = (
        await session.execute(
            text(
                "SELECT user_id, tenant_id, resource_type, resource_id, created_at "
                "FROM user_resource_favorites "
                "WHERE user_id = :user_id AND tenant_id = :tenant_id AND resource_type = :resource_type "
                "ORDER BY created_at DESC"
            ),
            {
                "user_id": principal.user["id"],
                "tenant_id": int(principal.tenant_id),
                "resource_type": resource_type,
            },
        )
    ).mappings().all()

    data = [
        {
            "user_id": r["user_id"],
            "tenant_id": int(r["tenant_id"]),
            "resource_type": r["resource_type"],
            "resource_id": r["resource_id"],
            "created_at": _go_time(r["created_at"]),
        }
        for r in rows
    ]
    return success_body(data)


__all__ = ["router"]
