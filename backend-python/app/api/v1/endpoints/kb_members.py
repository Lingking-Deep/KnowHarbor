"""KB 成员管理端点（M2-08 第 8 批：KB 成员管理 Python 化）。

三条路由，契约与契约契约定义 逐字段一致：

    GET    /api/v1/knowledge-bases/{kb_id}/members
        200 {"success":true,"data":{"members":[{"user_id","email","username","role"}]}}
    POST   /api/v1/knowledge-bases/{kb_id}/members
        201 {"success":true,"data":{"user_id","email","username","role"}}
    DELETE /api/v1/knowledge-bases/{kb_id}/members/{user_id}
        200 {"success":true,"message":"KB member removed"}

开关：`settings.kb_member_enabled`（默认 false）。关闭时三方法一律 404
"接口不存在"，不读写任何 kb_members 行，流量由网关继续走 Go。

事务边界：授予路径的「成员资格校验 + upsert」在同一 session 事务内完成，
端点成功后显式 commit；任何异常不 commit，session 关闭时自动回滚。
撤销路径同理（软删 + commit）。

审计：与契约一致，**不写 audit_logs 表**（Go handler/service 均无审计调用），
只写结构化应用日志（见 kb_member_service._audit）。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_app_settings
from app.core.config import Settings
from app.core.exceptions import AppError, ErrorCode, not_found
from app.core.logging import get_logger
from app.core.responses import request_id_of, success_body
from app.db.session import get_session
from app.middleware.auth import AuthPrincipal, get_principal
from app.services import kb_member_service as svc
from app.services.kb_member_service import (
    KBMemberDenied,
    KBMemberInvalid,
    KBMemberNotFound,
    KBMemberVerifyUnavailable,
)

logger = get_logger(__name__)

router = APIRouter(prefix="/knowledge-bases", tags=["知识库成员"])

# 对齐契约 handler upload_limit.knowledgeBaseJSONMaxBytes（成员请求体同上限 1 MiB）
MEMBER_BODY_MAX_BYTES = 1 << 20


async def _session(settings: Settings = Depends(get_app_settings)):
    async for s in get_session(settings):
        yield s


def _disabled() -> AppError:
    """开关关闭：fail-closed 404（不触库、不调 Go，与创建/更新/删除同形态）。"""
    return not_found("接口不存在")


async def _read_json_body(request: Request) -> dict[str, Any]:
    """读取并解析 JSON 请求体（上限 1 MiB，对齐契约 body 上限）。

    畸形 JSON -> 400（对齐契约 ShouldBindJSON -> NewValidationError 的对外表现）。
    """
    raw = await request.body()
    if len(raw) > MEMBER_BODY_MAX_BYTES:
        raise KBMemberInvalid("request body too large")
    if not raw:
        return {}
    try:
        import json

        parsed = json.loads(raw)
    except Exception as exc:  # noqa: BLE001
        raise KBMemberInvalid("invalid request body") from exc
    if not isinstance(parsed, dict):
        raise KBMemberInvalid("invalid request body")
    return parsed


def _handle(exc: Exception) -> AppError:
    """服务层异常 -> 统一信封（404/400/403/503 分别映射）。"""
    if isinstance(
        exc, (KBMemberNotFound, KBMemberInvalid, KBMemberDenied, KBMemberVerifyUnavailable)
    ):
        return svc.map_member_error(exc)
    if isinstance(exc, AppError):
        return exc
    logger.error(
        "kb member: unexpected error",
        extra={"error_type": type(exc).__name__},
    )
    return AppError(ErrorCode.INTERNAL_SERVER, "internal error", http_status=500)


@router.get("/{kb_id}/members", summary="列出知识库成员（live 授权 + 用户展示信息）")
async def list_members(
    kb_id: str,
    request: Request,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(_session),
    settings: Settings = Depends(get_app_settings),
) -> JSONResponse:
    if not settings.kb_member_enabled:
        raise _disabled()

    try:
        items = await svc.list_kb_members(session, principal, kb_id, settings=settings)
    except Exception as exc:  # noqa: BLE001 - 统一信封映射
        raise _handle(exc) from None
    finally:
        await session.rollback()  # 只读路径不保留事务

    logger.info(
        "kb members listed",
        extra={
            "request_id": request_id_of(request),
            "kb_id": kb_id,
            "tenant_id": int(getattr(principal, "tenant_id", 0) or 0),
            "count": len(items),
        },
    )
    return JSONResponse(status_code=200, content=success_body({"members": items}))


@router.post("/{kb_id}/members", summary="授予/更新知识库成员角色")
async def grant_member(
    kb_id: str,
    request: Request,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(_session),
    settings: Settings = Depends(get_app_settings),
) -> JSONResponse:
    if not settings.kb_member_enabled:
        raise _disabled()

    try:
        body = await _read_json_body(request)
    except KBMemberInvalid as exc:
        raise _handle(exc) from None

    # Go 请求体：{email (required,email), role (required)}
    email = body.get("email")
    role = body.get("role")
    if not isinstance(email, str) or not email.strip():
        raise AppError(ErrorCode.VALIDATION, "invalid request body",
                       http_status=422,
                       details={"field": "email", "reason": "required"})
    if not isinstance(role, str) or not role.strip():
        raise AppError(ErrorCode.VALIDATION, "invalid request body",
                       http_status=422,
                       details={"field": "role", "reason": "required"})

    try:
        item = await svc.grant_kb_member(
            session, principal, kb_id, email=email, role=role
        )
        await session.commit()
    except Exception as exc:  # noqa: BLE001
        await session.rollback()
        raise _handle(exc) from None

    logger.info(
        "kb member granted",
        extra={
            "request_id": request_id_of(request),
            "kb_id": kb_id,
            "tenant_id": int(getattr(principal, "tenant_id", 0) or 0),
            "target_user_id": item.get("user_id"),
            "role": item.get("role"),
        },
    )
    # Go: c.JSON(http.StatusCreated, {success, data: kbMemberItem})
    return JSONResponse(status_code=201, content=success_body(item))


@router.delete("/{kb_id}/members/{user_id}", summary="撤销知识库成员（软删，幂等）")
async def revoke_member(
    kb_id: str,
    user_id: str,
    request: Request,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(_session),
    settings: Settings = Depends(get_app_settings),
) -> JSONResponse:
    if not settings.kb_member_enabled:
        raise _disabled()

    try:
        await svc.revoke_kb_member(session, principal, kb_id, user_id)
        await session.commit()
    except Exception as exc:  # noqa: BLE001
        await session.rollback()
        raise _handle(exc) from None

    logger.info(
        "kb member revoked",
        extra={
            "request_id": request_id_of(request),
            "kb_id": kb_id,
            "tenant_id": int(getattr(principal, "tenant_id", 0) or 0),
            "target_user_id": user_id,
        },
    )
    # Go: c.JSON(http.StatusOK, {"success": true, "message": "KB member removed"})
    return JSONResponse(
        status_code=200,
        content={"success": True, "message": "KB member removed"},
    )
