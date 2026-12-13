"""知识库标签 CRUD（阶段 C1：KB 写操作 Python 化）。

## 迁移范围

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | /api/v1/knowledge-bases/{id}/tags | 标签页列表（分页 + 关键词） |
| POST | /api/v1/knowledge-bases/{id}/tags | 创建标签 |
| PUT | /api/v1/knowledge-bases/{id}/tags/{tag_id} | 更新标签（名称/颜色/排序） |
| DELETE | /api/v1/knowledge-bases/{id}/tags/{tag_id} | 删除标签（无引用时才允许） |

## 契约对齐依据

- 契约定义：ListTags / CreateTag / UpdateTag / DeleteTag；
- 契约定义：同名冲突 → 409「标签名称已存在」；
  `未分类` 标签强制 `sort_order = -1`；名称 trim 后为空 → 400；
- 数据类型契约：KnowledgeTag 字段（id/seq_id/tenant_id/knowledge_base_id/
  name/color/sort_order/created_at/updated_at）；
- 路由契约：读 `Viewer + KBAccessRead`，
  写 `OwnedKBOrAdmin + KBAccessWrite`。

## 授权矩阵（与 KB 主体一致，别"顺手放宽"）

标签改动会改变 KB 内容的检索分类，因此写操作**不**沿用"Contributor 即可"，
而是与 KB 主体一致：`OwnedKBOrAdmin` + `KBAccessWrite`。一个与 KB 无关的
Contributor 不能在别人的库里建/删标签。

## 删除语义（刻意保守）

契约层的 DeleteTag 支持 `force` / `content_only` / `exclude_ids`：force 会连带删掉
该标签下的 chunks 乃至文档文件。那是一串跨表级联删除，本阶段**不接管**：
- 未带引用检查的强制级联删除一旦在 Python 侧漏掉某张表，会留下孤儿行；
- 本实现只允许删除**当前无任何 chunk/文档引用**的标签，有引用则 409 并提示
  先用 `force` 走 Go 路径。把"能做对的部分做对"，而不是把一个半对的级联
  删除挂在生产入口上。
该缺口记入 `remaining-endpoints.md`（DELETE force/content_only 变体）。
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_app_settings
from app.core.config import Settings
from app.core.exceptions import AppError, ErrorCode, bad_request, conflict, not_found
from app.core.gotime import go_time
from app.core.logging import get_logger
from app.core.responses import request_id_of, success_body
from app.db.session import get_write_session
from app.middleware.auth import AuthPrincipal, get_principal
from app.services.kb_authorization import (
    KBAccessDenied,
    KBAccessNotFound,
    require_kb_role_access,
    resolve_kb_access,
)

logger = get_logger(__name__)

router = APIRouter(prefix="/knowledge-bases", tags=["知识库标签"])

DEFAULT_PAGE = 1
DEFAULT_PAGE_SIZE = 20
MAX_PAGE_SIZE = 50
BODY_MAX_BYTES = 1 << 20
UNTAGGED_TAG_NAME = "未分类"


async def _write_session(settings: Settings = Depends(get_app_settings)):
    async for s in get_write_session(settings):
        yield s


async def _require_kb(
    session: AsyncSession, principal: AuthPrincipal, kb_id: str, *, write: bool
) -> dict[str, Any]:
    """KB 门禁。

    写路径（2026-12-12 H5-3）：工作空间 viewer 先拦，再走 `require_kb_role_access(editor)`。
    原先复用的旧门禁带归属层（OwnedKBOrAdmin），会把 kb_members 明确授予 editor、
    但不是空间创建者的成员拦成 403；空间授权以 kb_members 为准（AGENTS.md §6）。
    读路径沿用 viewer 级 KB 授权（Go: Viewer + KBAccessRead）。
    """
    if write:
        from app.core.exceptions import forbidden

        if (getattr(principal, "role", "") or "").lower() in ("viewer", "readonly", "read"):
            raise forbidden("查看权限账号不能执行写操作")
        try:
            return await require_kb_role_access(session, principal, kb_id, "editor")
        except KBAccessNotFound:
            raise not_found("knowledge base not found") from None
        except KBAccessDenied:
            raise forbidden("当前空间角色无权执行该操作") from None

    try:
        return await resolve_kb_access(session, principal, kb_id, required_role="viewer")
    except KBAccessNotFound:
        raise not_found("knowledge base not found") from None
    except KBAccessDenied:
        from app.core.exceptions import forbidden

        raise forbidden("access denied") from None


def _tag_payload(row: Any) -> dict[str, Any]:
    """对齐 types.KnowledgeTag 的 JSON 形状。"""
    return {
        "id": row["id"],
        "seq_id": int(row["seq_id"] or 0),
        "tenant_id": int(row["tenant_id"]),
        "knowledge_base_id": row["knowledge_base_id"],
        "name": row["name"],
        "color": row["color"] or "",
        "sort_order": int(row["sort_order"] or 0),
        "created_at": go_time(row["created_at"]),
        "updated_at": go_time(row["updated_at"]),
    }


async def _read_body(request: Request) -> dict[str, Any]:
    raw = await request.body()
    if len(raw) > BODY_MAX_BYTES:
        raise bad_request("request body too large")
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except Exception as exc:  # noqa: BLE001
        raise bad_request("invalid request body") from exc
    if not isinstance(parsed, dict):
        raise bad_request("invalid request body")
    return parsed


async def _resolve_tag_id(session: AsyncSession, tenant_id: int, raw: str) -> str:
    """tag_id 既可能是 UUID 也可能是 seq_id（对齐契约 resolveTagID）。"""
    if raw.isdigit():
        row = (
            await session.execute(
                text(
                    "SELECT id FROM knowledge_tags "
                    "WHERE tenant_id = :t AND seq_id = :s AND deleted_at IS NULL"
                ),
                {"t": tenant_id, "s": int(raw)},
            )
        ).mappings().first()
        if row is None:
            raise not_found("标签不存在")
        return row["id"]
    return raw


@router.post("/{kb_id}/tags", summary="创建标签", response_model=None)
async def create_tag(
    kb_id: str,
    request: Request,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(_write_session),
) -> JSONResponse:
    kb = await _require_kb(session, principal, kb_id, write=True)
    tenant_id = int(kb["tenant_id"])

    try:
        body = await _read_body(request)
    except AppError:
        await session.rollback()
        raise

    name = str(body.get("name") or "").strip()
    if not name:
        await session.rollback()
        raise bad_request("知识库ID和标签名称不能为空")
    color = str(body.get("color") or "").strip()
    raw_sort = body.get("sort_order", 0)
    sort_order = int(raw_sort) if isinstance(raw_sort, (int, str)) and str(raw_sort).lstrip("-").isdigit() else 0

    try:
        dup = (
            await session.execute(
                text(
                    "SELECT id FROM knowledge_tags "
                    "WHERE tenant_id = :t AND knowledge_base_id = :kb AND name = :n AND deleted_at IS NULL"
                ),
                {"t": tenant_id, "kb": kb_id, "n": name},
            )
        ).mappings().first()
        if dup is not None:
            raise conflict("标签名称已存在")

        # "未分类" 置顶（对齐契约 service 的硬编码 -1）
        if name == UNTAGGED_TAG_NAME:
            sort_order = -1

        tag_id = str(uuid.uuid4())
        row = (
            await session.execute(
                text(
                    "INSERT INTO knowledge_tags "
                    "(id, tenant_id, knowledge_base_id, name, color, sort_order, created_at, updated_at) "
                    "VALUES (:id, :t, :kb, :n, :c, :so, now(), now()) "
                    "RETURNING id, seq_id, tenant_id, knowledge_base_id, name, color, sort_order, "
                    "created_at, updated_at"
                ),
                {"id": tag_id, "t": tenant_id, "kb": kb_id, "n": name, "c": color, "so": sort_order},
            )
        ).mappings().first()
        if row is None:  # pragma: no cover - RETURNING 必然有行
            raise AppError(ErrorCode.INTERNAL_SERVER, "failed to create tag", http_status=500)

        await session.commit()
    except AppError:
        await session.rollback()
        raise
    except Exception:
        await session.rollback()
        logger.exception("create tag failed", extra={"kb_id": kb_id})
        raise AppError(ErrorCode.INTERNAL_SERVER, "failed to create tag", http_status=500) from None

    logger.info(
        "kb tag created",
        # 注意：`extra` 不能含 LogRecord 保留字段（name/message/level/module/args 等），
        # 否则 logging 会抛 KeyError("Attempt to overwrite 'name' in LogRecord")。
        # 这里统一加 tag_name 前缀。
        extra={
            "request_id": request_id_of(request),
            "kb_id": kb_id,
            "tag_id": tag_id,
            "tag_name": name,
        },
    )
    return JSONResponse(status_code=200, content=success_body(_tag_payload(row)))


@router.put("/{kb_id}/tags/{tag_id}", summary="更新标签", response_model=None)
async def update_tag(
    kb_id: str,
    tag_id: str,
    request: Request,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(_write_session),
) -> JSONResponse:
    kb = await _require_kb(session, principal, kb_id, write=True)
    tenant_id = int(kb["tenant_id"])

    try:
        body = await _read_body(request)
    except AppError:
        await session.rollback()
        raise

    try:
        real_id = await _resolve_tag_id(session, tenant_id, tag_id)

        # 名称：出现且非空才改；显式给空串是错误（不能把标签改成无名）
        new_name_marker = "name" in body
        new_name = str(body.get("name") or "").strip() if new_name_marker else None
        if new_name_marker and not new_name:
            raise bad_request("标签名称不能为空")

        sets = ["updated_at = now()"]
        params: dict[str, Any] = {"t": tenant_id, "kb": kb_id, "id": real_id}
        if new_name is not None:
            dup = (
                await session.execute(
                    text(
                        "SELECT id FROM knowledge_tags WHERE tenant_id = :t AND knowledge_base_id = :kb "
                        "AND name = :n AND id <> :id AND deleted_at IS NULL"
                    ),
                    {"t": tenant_id, "kb": kb_id, "n": new_name, "id": real_id},
                )
            ).mappings().first()
            if dup is not None:
                raise conflict("标签名称已存在")
            sets.append("name = :n")
            params["n"] = new_name
        if "color" in body:
            sets.append("color = :c")
            params["c"] = str(body.get("color") or "").strip()
        if "sort_order" in body:
            raw = body.get("sort_order")
            sets.append("sort_order = :so")
            params["so"] = int(raw) if isinstance(raw, int) else 0

        row = (
            await session.execute(
                text(
                    f"UPDATE knowledge_tags SET {', '.join(sets)} "
                    f"WHERE id = :id AND tenant_id = :t AND knowledge_base_id = :kb AND deleted_at IS NULL "
                    f"RETURNING id, seq_id, tenant_id, knowledge_base_id, name, color, sort_order, "
                    f"created_at, updated_at"
                ),
                params,
            )
        ).mappings().first()
        if row is None:
            raise not_found("标签不存在")

        await session.commit()
    except AppError:
        await session.rollback()
        raise
    except Exception:
        await session.rollback()
        logger.exception("update tag failed", extra={"kb_id": kb_id, "tag_id": tag_id})
        raise AppError(ErrorCode.INTERNAL_SERVER, "failed to update tag", http_status=500) from None

    logger.info(
        "kb tag updated",
        extra={"request_id": request_id_of(request), "kb_id": kb_id, "tag_id": tag_id},
    )
    return JSONResponse(status_code=200, content=success_body(_tag_payload(row)))


@router.delete("/{kb_id}/tags/{tag_id}", summary="删除标签（仅无引用时）", response_model=None)
async def delete_tag(
    kb_id: str,
    tag_id: str,
    request: Request,
    force: bool = Query(default=False),
    content_only: bool = Query(default=False),
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(_write_session),
) -> JSONResponse:
    kb = await _require_kb(session, principal, kb_id, write=True)
    tenant_id = int(kb["tenant_id"])

    # 级联删除变体（force / content_only）不接管：见模块 docstring。
    if force or content_only:
        await session.rollback()
        raise bad_request(
            "force/content_only 变体暂未由 Python 接管，请走 Go 路径（DELETE 无参数版本可删除无引用标签）"
        )

    try:
        real_id = await _resolve_tag_id(session, tenant_id, tag_id)

        refs = (
            await session.execute(
                text(
                    "SELECT count(*) AS c FROM chunks "
                    "WHERE tenant_id = :t AND knowledge_base_id = :kb AND tag_id = :id AND deleted_at IS NULL"
                ),
                {"t": tenant_id, "kb": kb_id, "id": real_id},
            )
        ).mappings().first()["c"]
        if int(refs) > 0:
            raise conflict(f"标签下仍有 {refs} 个分块引用，需 force=true 走 Go 路径级联删除")

        deleted = (
            await session.execute(
                text(
                    "UPDATE knowledge_tags SET deleted_at = now(), updated_at = now() "
                    "WHERE id = :id AND tenant_id = :t AND knowledge_base_id = :kb AND deleted_at IS NULL "
                    "RETURNING id"
                ),
                {"id": real_id, "t": tenant_id, "kb": kb_id},
            )
        ).mappings().first()
        if deleted is None:
            raise not_found("标签不存在")

        await session.commit()
    except AppError:
        await session.rollback()
        raise
    except Exception:
        await session.rollback()
        logger.exception("delete tag failed", extra={"kb_id": kb_id, "tag_id": tag_id})
        raise AppError(ErrorCode.INTERNAL_SERVER, "failed to delete tag", http_status=500) from None

    logger.info(
        "kb tag deleted",
        extra={"request_id": request_id_of(request), "kb_id": kb_id, "tag_id": tag_id},
    )
    # Go DeleteTag 的响应体只有 {"success": true}，没有 message。
    # 多输出 message 会让严格的前端契约测试失败（且 Go 客户端解析器可能判为未知字段）。
    return JSONResponse(status_code=200, content={"success": True})


__all__ = ["router"]
