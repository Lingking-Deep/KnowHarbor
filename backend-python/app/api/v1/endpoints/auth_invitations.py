"""共享邀请链接 token 解析（阶段 B1）。

## 迁移范围

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | /api/v1/auth/invitations/lookup | 用邀请链接 token 换取邀请上下文（空间名/角色/过期时间） |

## 契约对齐依据

- 契约定义：LookupInvitationByToken；
- 契约定义：LookupByToken；
- 契约定义：GetActiveByToken
  （`WHERE token = ? AND status = 'pending'`，token 明文存储，非哈希）；
- 数据类型契约：IsExpired（`expires_at < now`）。

## 响应与失败语义（照抄，不"优化"）

- 成功 200：`{"success": true, "data": {tenant_id, tenant_name?, role, expires_at}}`；
  `tenant_name` 为 omitempty（查不到租户时直接不出现，不是空串）。
- 失败一律 **410 Gone**：未知 / 已撤销 / 已过期 三种情况**合并**为同一响应，
  避免用状态码差异探测"这个 token 曾经占用过哪个位置"。这是安全设计，
  不是偷懒 —— 分开返回会让攻击者能枚举 token 生命周期。
- token 缺失/为空 → 400 校验错误（Go: `token is required`）。

## 为什么用 POST 读数据

token 是注册的唯一凭据。放 URL path 会进访问日志、浏览器历史与 tracing span；
Go 用 POST + body 正是为了把 token 从这些面移开。这里沿用，不改 GET。

## 免认证

契约层的 `noAuthAPI` 明确列入该路径：点分享链接的人还没注册、没有 token。
若加认证，新用户永远进不来。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.gotime import go_time
from app.core.logging import get_logger
from app.core.responses import request_id_var
from app.db.session import get_session

logger = get_logger(__name__)

router = APIRouter(prefix="/auth/invitations", tags=["认证"])

_INVITATION_INVALID_MESSAGE = "invitation link is invalid or has been revoked"


def _gone() -> JSONResponse:
    """410：未知/撤销/过期三合一（对齐 契约层的 AppError{Code: NotFound, HTTPCode: 410}）。"""
    return JSONResponse(
        status_code=410,
        content={
            "success": False,
            "error": {"code": 1003, "message": _INVITATION_INVALID_MESSAGE},
            "request_id": request_id_var.get(),
        },
    )


@router.post("/lookup", summary="解析共享邀请 token（公开）", response_model=None)
async def lookup_invitation(
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> JSONResponse:
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 - 非法 JSON 按参数错误处理
        body = None
    if not isinstance(body, dict):
        return JSONResponse(
            status_code=400,
            content={
                "success": False,
                "error": {"code": 1010, "message": "token is required"},
                "request_id": request_id_var.get(),
            },
        )

    token = str(body.get("token") or "").strip()
    if not token:
        return JSONResponse(
            status_code=400,
            content={
                "success": False,
                "error": {"code": 1010, "message": "token is required"},
                "request_id": request_id_var.get(),
            },
        )

    row = (
        await session.execute(
            text(
                "SELECT inv.tenant_id, inv.role, inv.expires_at, t.name AS tenant_name "
                "FROM tenant_invitations inv "
                "LEFT JOIN tenants t ON t.id = inv.tenant_id AND t.deleted_at IS NULL "
                "WHERE inv.token = :token "
                "  AND inv.status = 'pending' "
                "  AND inv.deleted_at IS NULL "
                "LIMIT 1"
            ),
            {"token": token},
        )
    ).mappings().first()

    if row is None:
        logger.info("invitation lookup rejected", extra={"reason": "unknown_or_revoked"})
        return _gone()

    # IsExpired：expires_at IS NULL 视为永不过期（Go: IsZero() → false）。
    expires_raw = row["expires_at"]
    if expires_raw is not None and expires_raw < datetime.now(timezone.utc):
        logger.info("invitation lookup rejected", extra={"reason": "expired"})
        return _gone()

    data: dict[str, Any] = {
        "tenant_id": int(row["tenant_id"]),
        "role": row["role"],
        "expires_at": go_time(expires_raw),
    }
    # omitempty：tenant_name 查不到时不出现。
    if row["tenant_name"]:
        data["tenant_name"] = row["tenant_name"]

    return JSONResponse(
        status_code=200,
        content={"success": True, "data": data, "request_id": request_id_var.get()},
    )


__all__ = ["router"]
