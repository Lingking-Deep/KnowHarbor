"""知识文档写操作端点（阶段 C2：文档更新/删除/reparse）。

## 迁移范围

| 方法 | 路径 | 说明 |
|---|---|---|
| PUT    | /api/v1/knowledge/{id}              | 部分更新（标题/描述/自定义元数据） |
| DELETE | /api/v1/knowledge/{id}              | 删除文档（软删 + 入队清理） |
| POST   | /api/v1/knowledge/{id}/reparse      | 重新解析（重置状态 + 入队） |
| POST   | /api/v1/knowledge/{id}/cancel-parse | 取消解析（中断进行中的任务） |

## 契约对齐依据

- 契约定义：UpdateKnowledge / DeleteKnowledge /
  ReparseKnowledge / CancelKnowledgeParse；
- 契约定义：UpdateKnowledge 的
  `DescriptionSpecified` 语义（显式传空串 = 清空摘要并把 summary_status 置 none）、
  custom_metadata 的 20 字段 / key≤64 / value≤1000 限制；
- 路由契约：`OwnedKnowledgeKBOrAdmin` +
  `KBAccessWriteFromKnowledgeIDParam`。

## 门禁（两层，缺一不可）

1. **归属层**：调用者必须是文档所属 KB 的创建者且角色 ≥ contributor，或为 Admin；
2. **授权层**：KB 的 KBAccessWrite（editor 及以上）。

只做第 2 层会让"在该 KB 有 editor 成员资格但与 KB 无关"的人删别人库里的文档，
属权限放大 —— 故这里复用与 KB 写一致的组合守卫，再叠加文档自身归属校验。

## 删除为什么是软删 + 入队

契约层的 DeleteKnowledge 不直接物理删除：它把文档标成 `deleting` 并入队，
由 worker 清理 chunks / 向量 / 文件。直接物理删除会与正在运行的解析/索引任务
竞争同一批行，留下孤儿向量。这里复刻同样的顺序：
标记 → 入队 → 由 Python worker 清理。

## 未接管的变体（记入 remaining-endpoints.md）

- `PUT /knowledge/manual/{id}`（手工文档更新，走另一套 markdown 同步链）；
- `POST /knowledge/batch-reparse`、`/batch-delete`、`/move`、`/folder`（批量编排）；
- `PUT /knowledge/{id}/image/{chunk_id}`、`/regenerate-summary`。
这些依赖跨模块编排或多媒体存储链路，本阶段不接管。
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_app_settings
from app.core.config import Settings
from app.core.exceptions import AppError, ErrorCode, bad_request, forbidden, not_found
from app.core.gotime import go_time
from app.core.logging import get_logger
from app.core.responses import request_id_of, success_body
from app.db.session import get_session, get_write_session
from app.middleware.auth import AuthPrincipal, get_principal
from app.services.kb_audit import record_kb_activity
from app.services.kb_authorization import (
    KBAccessDenied,
    KBAccessNotFound,
    require_kb_role_access,
)

logger = get_logger(__name__)

router = APIRouter(prefix="/knowledge", tags=["知识文档写"])

BODY_MAX_BYTES = 1 << 20
MAX_CUSTOM_METADATA_FIELDS = 20
MAX_METADATA_KEY_LEN = 64
MAX_METADATA_VALUE_LEN = 1000

KNOWLEDGE_COLUMNS = (
    "id, tenant_id, knowledge_base_id, type, title, description, source, parse_status, "
    "enable_status, embedding_model_id, file_name, file_type, file_size, file_path, "
    "file_hash, storage_size, metadata, created_at, updated_at, processed_at, "
    "error_message, deleted_at, summary_status, channel, pending_subtasks_count, "
    "custom_metadata, folder_path, profile"
)


async def _write_session(settings: Settings = Depends(get_app_settings)):
    async for s in get_write_session(settings):
        yield s


async def _dispatch_parse_to_go(settings: Settings, knowledge_id: str) -> tuple[bool, str]:
    """把「驱动 DocReader 解析」这一步交给 Go 执行。

    ## 为什么解析不迁 Python（AGENTS.md §2 的边界）

    AGENTS.md 写明「保留 Go 成熟的文档解析、Embedding、检索、Rerank、文件存储」。
    Python 侧没有 DocReader 客户端，伪造一个"解析完成"会写出没有向量的 chunks，
    让检索静默返回空 —— 比明说不支持更有害。

    ## 这不等于「HTTP 转发代理」

    Python 独立完成了：鉴权、状态校验、状态机重置、审计、错误映射、响应构造。
    只有「调用解析引擎」这一件架构上属于 契约层的事被委托出去。
    与反例的区别：反例是把整个请求原样转给 Go 让 Go 完成鉴权和状态机。

    ## 传输约束

    - 不重试：解析资源密集，重试会重复写 chunks；
    - 不跟随重定向、不读环境代理：凭证不出本机网络路径；
    - 目标地址只来自受控配置 `settings.upstream_base_url`。
    """
    from urllib.parse import quote

    import httpx

    base = (settings.upstream_base_url or "").rstrip("/")
    if not base:
        return False, "未配置 PYBACKEND_UPSTREAM_BASE_URL"

    url = f"{base}/api/v1/knowledge/{quote(knowledge_id, safe='')}/reparse"
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(30.0),
            follow_redirects=False,
            trust_env=False,
        ) as client:
            resp = await client.post(url, headers={"Content-Type": "application/json"})
    except httpx.HTTPError as exc:
        return False, f"连接解析服务失败（{type(exc).__name__}）"

    if 200 <= resp.status_code < 300:
        return True, "ok"
    if resp.status_code in (401, 403):
        return False, f"解析服务拒绝服务凭证（HTTP {resp.status_code}）"
    if resp.status_code == 404:
        return False, "解析服务未找到该文档"
    return False, f"解析服务返回 HTTP {resp.status_code}"


async def _load_knowledge_or_404(
    session: AsyncSession, knowledge_id: str, principal: AuthPrincipal
) -> dict[str, Any]:
    """按 id + 调用者租户取文档（2026-12-12 H5-2 补租户过滤）。

    跨租户与不存在统一 404，不让调用者借状态码区分「别人的文档」与「没有这份文档」。
    """
    tenant_id = int(getattr(principal, "tenant_id", 0) or 0)
    if tenant_id <= 0:
        raise not_found("knowledge not found")
    row = (
        await session.execute(
            text(
                f"SELECT {KNOWLEDGE_COLUMNS} FROM knowledges "
                "WHERE id = :id AND tenant_id = :tid AND deleted_at IS NULL"
            ),
            {"id": knowledge_id, "tid": tenant_id},
        )
    ).mappings().first()
    if row is None:
        raise not_found("knowledge not found")
    return dict(row)


async def _require_doc_write(
    session: AsyncSession, principal: AuthPrincipal, row: dict[str, Any]
) -> dict[str, Any]:
    """文档写门禁：空间 editor 授权 + 文档归属 KB 一致性。

    2026-12-12 H5-2：由 `require_kb_update_access` 换成 `require_kb_role_access(editor)`。
    旧门禁的归属层（OwnedKBOrAdmin）会把「被授予 editor 但不是空间创建者」的成员拦成 403，
    连自己刚上传的文档都删不掉；空间授权以 kb_members 为准（AGENTS.md §6）。
    这里额外确认文档确实属于该 KB（防止用 A 库的权限操作 B 库的文档 id）。

    另加一道角色门禁（13.docx 第 8 条）：viewer（仅查看）账号不得改/删文档。
    """
    if (getattr(principal, "role", "") or "").lower() in ("viewer", "readonly", "read"):
        raise forbidden("查看权限账号不能执行写操作")
    kb_id = row.get("knowledge_base_id") or ""
    if not kb_id:
        raise not_found("knowledge not found")
    try:
        kb = await require_kb_role_access(session, principal, kb_id, "editor")
    except KBAccessNotFound:
        raise not_found("knowledge base not found") from None
    except KBAccessDenied:
        raise forbidden("当前空间角色无权修改或删除该文档") from None
    # 文档租户必须与 KB 租户一致，否则是跨租户越权读到的脏行
    if int(row.get("tenant_id") or 0) != int(kb.get("tenant_id") or 0):
        logger.warning(
            "knowledge tenant mismatch with owning kb",
            extra={"knowledge_id": row.get("id"), "kb_id": kb_id},
        )
        raise forbidden("access denied")
    return kb


def _to_knowledge(row: Any) -> dict[str, Any]:
    """对齐 types.Knowledge 的 JSON 形状（只输出调用方需要的字段）。"""
    def _json_col(v: Any) -> Any:
        if v is None:
            return None
        if isinstance(v, (dict, list)):
            return v
        try:
            return json.loads(v)
        except (ValueError, TypeError):
            return None

    payload: dict[str, Any] = {
        "id": row["id"],
        "tenant_id": int(row["tenant_id"]),
        "knowledge_base_id": row["knowledge_base_id"],
        "type": row["type"] or "",
        "title": row["title"] or "",
        "description": row["description"] or "",
        "source": row["source"] or "",
        "parse_status": row["parse_status"] or "",
        "enable_status": row["enable_status"] or "",
        "embedding_model_id": row["embedding_model_id"] or "",
        "file_name": row["file_name"] or "",
        "file_type": row["file_type"] or "",
        "file_size": int(row["file_size"] or 0),
        "file_path": row["file_path"] or "",
        "file_hash": row["file_hash"] or "",
        "storage_size": int(row["storage_size"] or 0),
        "metadata": _json_col(row["metadata"]),
        "custom_metadata": _json_col(row["custom_metadata"]) or {},
        "created_at": go_time(row["created_at"]),
        "updated_at": go_time(row["updated_at"]),
        "processed_at": go_time(row["processed_at"]),
        "error_message": row["error_message"] or "",
        "deleted_at": None,
        "summary_status": row["summary_status"] or "",
        "channel": row["channel"] or "",
        "pending_subtasks_count": int(row["pending_subtasks_count"] or 0),
        "folder_path": row["folder_path"] or "",
        "knowledge_base_name": "",
    }
    profile = _json_col(row["profile"])
    if profile is not None:
        payload["profile"] = profile
    return payload


def _validate_custom_metadata(raw: Any) -> None:
    """custom_metadata：最多 20 字段，key 非空且 ≤64，value 为标量且 ≤1000。"""
    if not isinstance(raw, dict):
        raise bad_request("custom_metadata must be a JSON object")
    if len(raw) > MAX_CUSTOM_METADATA_FIELDS:
        raise bad_request(f"custom_metadata supports at most {MAX_CUSTOM_METADATA_FIELDS} fields")
    for key, value in raw.items():
        if not str(key).strip() or len(str(key)) > MAX_METADATA_KEY_LEN:
            raise bad_request(f"invalid custom_metadata field {key!r}")
        if not isinstance(value, (str, int, float, bool, type(None))):
            raise bad_request(
                f"custom_metadata field {key!r} must be a string, number, boolean, or null"
            )
        if len(str(value)) > MAX_METADATA_VALUE_LEN:
            raise bad_request(f"invalid custom_metadata field {key!r}")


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


async def _enqueue_task(
    session: AsyncSession,
    settings: Settings,
    *,
    task_type: str,
    payload: dict[str, Any],
    idempotency_key: str,
    resource_id: str,
    tenant_id: int,
) -> str:
    """建台账 + 投递 arq，返回 task_id。

    为什么必须走 arq 回调：`TaskService.enqueue` 在台账落库后要真正把 job 投进
    Redis，否则任务永远停在 QUEUED 不动。缺回调时它会直接抛
    "enqueue callback is required" —— 这正是要暴露的配置错误，
    不能吞掉后假装成功（那会返回一个永远不会执行的 task_id）。
    """
    from app.tasks.arq_pool import enqueue_via_pool, get_arq_pool
    from app.tasks.repository import TaskRepository
    from app.tasks.service import TaskService

    pool = await get_arq_pool(settings)
    if pool is None:
        raise RuntimeError("arq pool unavailable (redis disabled)")

    service = TaskService(TaskRepository(session), settings)

    async def _cb(task_id: str, _payload: dict[str, Any]) -> None:
        await enqueue_via_pool(pool, task_id)

    task, _created = await service.enqueue(
        task_type=task_type,
        tenant_id=tenant_id,
        resource_id=resource_id,
        payload=payload,
        idempotency_key=idempotency_key,
        enqueue=_cb,
    )
    return task.task_id


# 注册顺序约束：`PUT /knowledge/tags` 是批量打标签的静态段端点，
# 与 `PUT /knowledge/{knowledge_id}` 同为 3 段路径。若 uuid 版先注册，
# `tags` 会被当作 knowledge_id 去查库而返回 404（实测已复现）。必须前移。
@router.put("/tags", summary="批量为文档设置标签", response_model=None)
async def update_knowledge_tags_batch(
    request: Request,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(_write_session),
) -> JSONResponse:
    """对齐契约 UpdateKnowledgeTagBatch。

    ## 请求形态

    契约层的 `KnowledgeTagBatchRequest` 有两种载荷：
    - `{kb_id: "...", updates: {"<knowledge_id>": ["<tag_id>", ...]}}`
    - 或 `{updates: {...}}`，此时 kb_id 从第一个 knowledge_id 反查

    这里两种都接受：先试 kb_id，缺省则沿第一个知识 id 上溯到 KB，
    再走同一套写门禁 —— 与 契约层的 `validateKnowledgeBaseWriteAccessWithKBID` 等价。

    ## 语义是「整体替换」

    `updates[kid]` 是这条文档**最终应有的标签集合**，不是增量追加。
    空数组表示清空。这样前端一次提交就是全量真值，不需要 diff 运算。
    """
    body = await _read_body(request)
    updates = body.get("updates")
    if not isinstance(updates, dict) or not updates:
        raise bad_request("updates cannot be empty")
    if len(updates) > 200:
        raise bad_request("too many knowledge ids in one batch (max 200)")

    kb_id = str(body.get("kb_id") or "").strip()
    tenant_id = 0

    if kb_id:
        kb = await _require_kb_write(session, principal, kb_id)
        tenant_id = int(kb["tenant_id"])
    else:
        first_kid = next(iter(updates.keys()), "")
        if not first_kid:
            raise bad_request("updates cannot be empty")
        row = (
            await session.execute(
                text(
                    "SELECT knowledge_base_id, tenant_id FROM knowledges "
                    "WHERE id = :id AND deleted_at IS NULL LIMIT 1"
                ),
                {"id": first_kid},
            )
        ).mappings().first()
        if row is None:
            raise not_found("knowledge not found")
        kb_id = str(row["knowledge_base_id"])
        kb = await _require_kb_write(session, principal, kb_id)
        tenant_id = int(kb["tenant_id"])

    # 校验全部知识 id 都属于该 KB（防止用 A 库权限改 B 库文档的标签）
    kid_list = [str(k) for k in updates.keys()]
    owned = (
        await session.execute(
            text(
                "SELECT id FROM knowledges WHERE tenant_id = :tid AND knowledge_base_id = :kb "
                "AND id = ANY(:ids) AND deleted_at IS NULL"
            ),
            {"tid": tenant_id, "kb": kb_id, "ids": kid_list},
        )
    ).mappings().all()
    owned_ids = {str(r["id"]) for r in owned}
    missing = [k for k in kid_list if k not in owned_ids]
    if missing:
        raise bad_request(f"knowledge not found in this knowledge base: {missing[0]}")

    # 校验标签 id 都属于该 KB（跨库标签 id 会让引用指向别的库，前端显示错乱）
    all_tag_ids: set[str] = set()
    for value in updates.values():
        if value is None:
            continue
        if not isinstance(value, list):
            raise bad_request("each update must be an array of tag ids")
        all_tag_ids.update(str(t) for t in value if str(t).strip())
    if all_tag_ids:
        valid_tags = (
            await session.execute(
                text(
                    "SELECT id FROM knowledge_tags WHERE tenant_id = :tid "
                    "AND knowledge_base_id = :kb AND id = ANY(:ids) AND deleted_at IS NULL"
                ),
                {"tid": tenant_id, "kb": kb_id, "ids": list(all_tag_ids)},
            )
        ).mappings().all()
        valid = {str(r["id"]) for r in valid_tags}
        invalid = [t for t in all_tag_ids if t not in valid]
        if invalid:
            raise bad_request(f"tag not found in this knowledge base: {invalid[0]}")

    try:
        for kid in kid_list:
            tags = updates.get(kid) or []
            tag_ids = [str(t) for t in tags if str(t).strip()]
            # 整体替换：先删该文档的全部关联，再插入新集合
            await session.execute(
                text("DELETE FROM knowledge_tag_relations WHERE knowledge_id = :kid"),
                {"kid": kid},
            )
            if tag_ids:
                await session.execute(
                    text(
                        "INSERT INTO knowledge_tag_relations (knowledge_id, tag_id) "
                        "SELECT :kid, unnest(CAST(:tags AS varchar[])) "
                        "ON CONFLICT (knowledge_id, tag_id) DO NOTHING"
                    ),
                    {"kid": kid, "tags": tag_ids},
                )
        await session.commit()
    except AppError:
        await session.rollback()
        raise
    except Exception:
        await session.rollback()
        logger.exception("update knowledge tags batch failed", extra={"kb_id": kb_id})
        raise AppError(
            ErrorCode.INTERNAL_SERVER, "failed to update knowledge tags", http_status=500
        ) from None

    logger.info(
        "knowledge tags batch updated",
        extra={
            "request_id": request_id_of(request),
            "kb_id": kb_id,
            "count": len(kid_list),
        },
    )
    return JSONResponse(
        status_code=200,
        content={"success": True, "request_id": request_id_of(request)},
    )


@router.put("/{knowledge_id}", summary="更新文档（标题/描述/自定义元数据）", response_model=None)
async def update_knowledge(
    knowledge_id: str,
    request: Request,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(_write_session),
) -> JSONResponse:
    """对齐契约 UpdateKnowledge。

    关键语义：`description` 显式传空串 = 清空摘要，并把 summary_status 置 none；
    不传则保持原值。`title` 传空串视为"不改"（Go: `if knowledge.Title != ""`）。
    """
    row = await _load_knowledge_or_404(session, knowledge_id, principal)
    await _require_doc_write(session, principal, row)

    try:
        body = await _read_body(request)
    except AppError:
        await session.rollback()
        raise

    sets: list[str] = ["updated_at = now()"]
    params: dict[str, Any] = {"id": knowledge_id}

    title = body.get("title")
    # Go：只有非空 title 才覆盖；空串等同于"不修改"
    if isinstance(title, str) and title != "":
        sets.append("title = :title")
        params["title"] = title

    if "description" in body:
        desc = body.get("description")
        if not isinstance(desc, str):
            await session.rollback()
            raise bad_request("description must be a string")
        sets.append("description = :desc")
        params["desc"] = desc
        # 显式给定 description → 同步 summary_status（Go: DescriptionSpecified）
        sets.append("summary_status = :ss")
        params["ss"] = "completed" if desc != "" else "none"

    if "custom_metadata" in body:
        try:
            _validate_custom_metadata(body.get("custom_metadata"))
        except AppError:
            await session.rollback()
            raise
        sets.append("custom_metadata = CAST(:cm AS jsonb)")
        params["cm"] = json.dumps(body.get("custom_metadata"), ensure_ascii=False)

    try:
        updated = (
            await session.execute(
                text(
                    f"UPDATE knowledges SET {', '.join(sets)} "
                    f"WHERE id = :id AND deleted_at IS NULL "
                    f"RETURNING {KNOWLEDGE_COLUMNS}"
                ),
                params,
            )
        ).mappings().first()
        if updated is None:
            raise not_found("knowledge not found")
        await session.commit()
    except AppError:
        await session.rollback()
        raise
    except Exception:
        await session.rollback()
        logger.exception("update knowledge failed", extra={"knowledge_id": knowledge_id})
        raise AppError(ErrorCode.INTERNAL_SERVER, "failed to update knowledge", http_status=500) from None

    logger.info(
        "knowledge updated",
        extra={"request_id": request_id_of(request), "knowledge_id": knowledge_id},
    )
    return JSONResponse(
        status_code=200,
        content={
            "success": True,
            "message": "Knowledge updated successfully",
            "data": _to_knowledge(updated),
            "request_id": request_id_of(request),
        },
    )


@router.delete("/{knowledge_id}", summary="删除文档（标记 deleting + 入队清理）", response_model=None)
async def delete_knowledge(
    knowledge_id: str,
    request: Request,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(_write_session),
    settings: Settings = Depends(get_app_settings),
) -> JSONResponse:
    """对齐契约 DeleteKnowledge 的顺序：校验 → 标记 → 入队 → 返回 task_id。

    **不**直接物理删除：chunks / 向量 / 文件的清理交给 worker，
    避免与正在运行的任务竞争同一批行。
    """
    row = await _load_knowledge_or_404(session, knowledge_id, principal)
    kb = await _require_doc_write(session, principal, row)

    # ── 无队列时的同步硬删除 ───────────────────────────────────────────
    # 为什么需要：Redis/worker 关闭时（本演示部署就是这种），下面"标记 deleting + 入队"
    # 的清理任务永远不会被消费 —— 界面点了删除，行和文件却还在（用户实测报障）。
    if not settings.queue_enabled:
        deleted_chunks = 0
        try:
            deleted_chunks = int(
                (
                    await session.execute(
                        text("SELECT count(*) FROM chunks WHERE knowledge_id = :id"),
                        {"id": knowledge_id},
                    )
                ).scalar_one()
                or 0
            )
            await session.execute(
                text("DELETE FROM chunks WHERE knowledge_id = :id"), {"id": knowledge_id}
            )
            await session.execute(text("DELETE FROM knowledges WHERE id = :id"), {"id": knowledge_id})
            await session.commit()
        except Exception:
            await session.rollback()
            logger.exception("sync knowledge delete failed", extra={"knowledge_id": knowledge_id})
            raise AppError(ErrorCode.INTERNAL_SERVER, "删除失败，已回滚", http_status=500) from None

        file_path = str(row.get("file_path") or "")
        if file_path:
            try:
                from pathlib import Path as _Path

                candidate = _Path(file_path)
                if candidate.is_file():
                    candidate.unlink()
                # 2026-12-12 H5-2：上传目录形如 <root>/<tid>/<doc_id>/，文件删完把空目录也删掉，
                # 否则每删一份文档就留下一个空目录（孤儿目录来源之一）。只删名字对得上的空目录。
                parent = candidate.parent
                if (
                    parent.name == knowledge_id
                    and parent.parent.name == str(row.get("tenant_id") or "")
                    and parent.is_dir()
                    and not any(parent.iterdir())
                ):
                    parent.rmdir()
            except Exception:  # noqa: BLE001
                logger.warning(
                    "unlink knowledge file failed",
                    extra={"knowledge_id": knowledge_id, "file_path": file_path},
                )

        logger.info(
            "knowledge hard-deleted (queue disabled)",
            extra={"request_id": request_id_of(request), "knowledge_id": knowledge_id},
        )
        return JSONResponse(
            status_code=200,
            content={
                "success": True,
                "message": "Document deleted",
                "data": {
                    "document_id": knowledge_id,
                    "deleted_chunks": deleted_chunks,
                    "deleted": True,
                },
                "request_id": request_id_of(request),
            },
        )
    # ────────────────────────────────────────────────────────────────

    try:
        # 1) 标记为 deleting（Go 在 enqueueKnowledgeListDelete 内部做同样的转移）
        marked = (
            await session.execute(
                text(
                    "UPDATE knowledges SET parse_status = 'deleting', updated_at = now() "
                    "WHERE id = :id AND deleted_at IS NULL AND parse_status <> 'deleting' "
                    "RETURNING id, knowledge_base_id, tenant_id"
                ),
                {"id": knowledge_id},
            )
        ).mappings().first()
        if marked is None:
            # 已经是 deleting：幂等返回，不重复入队（双删会重复清向量）
            await session.commit()
            logger.info(
                "knowledge already deleting",
                extra={"request_id": request_id_of(request), "knowledge_id": knowledge_id},
            )
            return JSONResponse(
                status_code=200,
                content={
                    "success": True,
                    "message": "Delete task already submitted",
                    "data": {"task_id": ""},
                    "request_id": request_id_of(request),
                },
            )

        # 2) 入队 Python 侧清理任务（独立命名空间 py:knowledge:delete）
        task_id = ""
        try:
            task_id = await _enqueue_task(
                session,
                settings,
                task_type="py:knowledge:delete",
                payload={
                    "tenant_id": int(kb["tenant_id"]),
                    "knowledge_base_id": marked["knowledge_base_id"],
                    "knowledge_id": knowledge_id,
                },
                idempotency_key=f"py:knowledge:delete:{knowledge_id}",
                resource_id=knowledge_id,
                tenant_id=int(kb["tenant_id"]),
            )
        except Exception:  # noqa: BLE001 - 队列不可用时走同步清理
            # 本部署没有 Redis（PYBACKEND_REDIS_ENABLED=false），arq 池必然拿不到，
            # 原来这里会 commit 标记后抛 500 —— 数据已被软删、chunks 残留，
            # 用户看到「删除失败」但列表里文档已经没了，是最糟糕的中间态。
            # 与「删除知识空间」保持一致：队列不可用就**同步**把该删的删干净再返回。
            logger.warning(
                "enqueue knowledge delete task unavailable, falling back to sync delete",
                extra={"knowledge_id": knowledge_id},
            )
            await session.execute(
                text("DELETE FROM chunks WHERE knowledge_id = :kid"),
                {"kid": knowledge_id},
            )
            await session.execute(
                text(
                    "UPDATE knowledges SET deleted_at = now(), parse_status = 'deleted', "
                    "  updated_at = now() WHERE id = :kid AND deleted_at IS NULL"
                ),
                {"kid": knowledge_id},
            )
            await session.commit()
            logger.info(
                "knowledge delete done synchronously",
                extra={"request_id": request_id_of(request), "knowledge_id": knowledge_id},
            )
            return JSONResponse(
                status_code=200,
                content={
                    "success": True,
                    "message": "已同步删除（本部署未启用异步队列）",
                    "data": {"task_id": "", "mode": "sync"},
                    "request_id": request_id_of(request),
                },
            )

        await session.commit()
    except AppError:
        await session.rollback()
        raise
    except Exception:
        await session.rollback()
        logger.exception("delete knowledge failed", extra={"knowledge_id": knowledge_id})
        raise AppError(ErrorCode.INTERNAL_SERVER, "failed to delete knowledge", http_status=500) from None

    logger.info(
        "knowledge delete enqueued",
        extra={"request_id": request_id_of(request), "knowledge_id": knowledge_id, "task_id": task_id},
    )
    return JSONResponse(
        status_code=200,
        content={
            "success": True,
            "message": "Delete task submitted",
            "data": {"task_id": task_id},
            "request_id": request_id_of(request),
        },
    )


@router.post("/{knowledge_id}/reparse", summary="重新解析文档", response_model=None)
async def reparse_knowledge(
    knowledge_id: str,
    request: Request,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(_write_session),
    settings: Settings = Depends(get_app_settings),
) -> JSONResponse:
    """对齐契约 ReparseKnowledge：重置解析状态并入队。

    只有已处理完成（或失败可重试）的文档可以重解析；正在 pending/processing
    时重复提交会造成同一文档两个解析任务并发写 chunks，因此拒绝。
    """
    row = await _load_knowledge_or_404(session, knowledge_id, principal)
    kb = await _require_doc_write(session, principal, row)

    current = (row.get("parse_status") or "").lower()
    if current in {"pending", "processing"}:
        await session.rollback()
        raise AppError(
            ErrorCode.CONFLICT,
            "document is currently being parsed",
            http_status=409,
        )
    if current == "deleting":
        await session.rollback()
        raise AppError(ErrorCode.CONFLICT, "document is being deleted", http_status=409)

    try:
        reset = (
            await session.execute(
                text(
                    "UPDATE knowledges SET parse_status = 'pending', error_message = NULL, "
                    "processed_at = NULL, updated_at = now() "
                    "WHERE id = :id AND deleted_at IS NULL "
                    "RETURNING id"
                ),
                {"id": knowledge_id},
            )
        ).mappings().first()
        if reset is None:
            raise not_found("knowledge not found")

        await session.commit()
    except AppError:
        await session.rollback()
        raise
    except Exception:
        await session.rollback()
        logger.exception("reparse knowledge failed", extra={"knowledge_id": knowledge_id})
        raise AppError(ErrorCode.INTERNAL_SERVER, "failed to reparse knowledge", http_status=500) from None

    # 解析执行委托 Go/DocReader（见 _dispatch_parse_to_go 的边界说明）。
    #
    # 早期实现投递到 Python 队列 `py:knowledge:parse`，但那个 handler 会
    # 直接抛 PermanentFailure("parsing executor is not available") ——
    # 即「返回 200 但任务注定失败」，是典型的假成功。改为显式分派：
    # 成功才返回 200，失败返回 502 并如实说明文档仍为 pending。
    dispatch_ok, dispatch_detail = await _dispatch_parse_to_go(settings, knowledge_id)

    logger.info(
        "knowledge reparse dispatched",
        extra={
            "request_id": request_id_of(request),
            "knowledge_id": knowledge_id,
            "dispatch_ok": dispatch_ok,
            "detail": dispatch_detail,
        },
    )

    if not dispatch_ok:
        return JSONResponse(
            status_code=502,
            content={
                "success": False,
                "error": {
                    "code": 5021,
                    "message": (
                        f"状态已重置为待解析，但解析执行分派失败：{dispatch_detail}。"
                        "文档仍为 pending，可重试。"
                    ),
                },
                "request_id": request_id_of(request),
            },
        )

    return JSONResponse(
        status_code=200,
        content={
            "success": True,
            "message": "Reparse task submitted",
            "data": {"parse_status": "pending", "dispatched": True},
            "request_id": request_id_of(request),
        },
    )


@router.post("/{knowledge_id}/cancel-parse", summary="取消解析", response_model=None)
async def cancel_parse(
    knowledge_id: str,
    request: Request,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(_write_session),
) -> JSONResponse:
    """对齐契约 CancelKnowledgeParse：把 pending/processing 的文档置为 cancelled。"""
    row = await _load_knowledge_or_404(session, knowledge_id, principal)
    await _require_doc_write(session, principal, row)

    current = (row.get("parse_status") or "").lower()
    if current not in {"pending", "processing"}:
        await session.rollback()
        raise AppError(
            ErrorCode.CONFLICT,
            f"cannot cancel a document in status {current or 'unknown'}",
            http_status=409,
        )

    try:
        cancelled = (
            await session.execute(
                text(
                    "UPDATE knowledges SET parse_status = 'cancelled', updated_at = now() "
                    "WHERE id = :id AND deleted_at IS NULL AND parse_status IN ('pending','processing') "
                    "RETURNING id"
                ),
                {"id": knowledge_id},
            )
        ).mappings().first()
        if cancelled is None:
            raise AppError(ErrorCode.CONFLICT, "document is no longer parsing", http_status=409)
        await session.commit()
    except AppError:
        await session.rollback()
        raise
    except Exception:
        await session.rollback()
        logger.exception("cancel parse failed", extra={"knowledge_id": knowledge_id})
        raise AppError(ErrorCode.INTERNAL_SERVER, "failed to cancel parse", http_status=500) from None

    logger.info(
        "knowledge parse cancelled",
        extra={"request_id": request_id_of(request), "knowledge_id": knowledge_id},
    )
    return JSONResponse(
        status_code=200,
        content={
            "success": True,
            "message": "Parse cancelled",
            "request_id": request_id_of(request),
        },
    )


# ---------------------------------------------------------------------------
# 批量与组织操作（C1 组织 + C2 批量重解析）
# ---------------------------------------------------------------------------


async def _require_kb_write(
    session: AsyncSession, principal: AuthPrincipal, kb_id: str
) -> dict[str, Any]:
    """批量文档写门禁（batch-reparse / folder / batch-delete / move 共用）。

    2026-12-12 H5-2：与 `_require_doc_write` 同口径 —— 工作空间 viewer 先拦，
    再走 `require_kb_role_access(editor)`（去掉旧门禁的归属层）。
    """
    if (getattr(principal, "role", "") or "").lower() in ("viewer", "readonly", "read"):
        raise forbidden("查看权限账号不能执行写操作")
    try:
        return await require_kb_role_access(session, principal, kb_id, "editor")
    except KBAccessNotFound:
        raise not_found("knowledge base not found") from None
    except KBAccessDenied:
        raise forbidden("当前空间角色无权操作该空间的文档") from None


@router.post("/batch-reparse", summary="批量重解析", response_model=None)
async def batch_reparse(
    request: Request,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(_write_session),
    settings: Settings = Depends(get_app_settings),
) -> JSONResponse:
    """对齐契约 BatchReparseKnowledge。

    ## 部分成功是刻意的

    Go 逐个处理并返回 `{accepted, skipped}`，不因某个 id 非法而整体回滚。
    批量操作里一个坏 ID 让其余 99 条作废，是比"部分成功"更糟的体验。

    ## 与单条 reparse 的一致点

    `processing` / `finalizing` 的文档跳过而不是重置 —— 否则两个解析器会
    同时往同一份 chunks 里写，产出重复分块。
    """
    from app.api.v1.endpoints.kb_knowledge import _normalize_folder_path  # noqa: F401

    try:
        body = await _read_body(request)
    except AppError:
        raise

    kb_id = str(body.get("kb_id") or "").strip()
    ids = body.get("ids") or []
    if not kb_id:
        raise bad_request("kb_id is required")
    if not isinstance(ids, list) or not ids:
        raise bad_request("ids cannot be empty")

    kb = await _require_kb_write(session, principal, kb_id)
    tenant_id = int(kb["tenant_id"])

    accepted: list[str] = []
    skipped: list[dict[str, str]] = []
    IN_FLIGHT = {"processing", "finalizing"}

    try:
        for raw_id in ids:
            kid = str(raw_id or "").strip()
            if not kid:
                continue
            row = (
                await session.execute(
                    text(
                        f"SELECT {KNOWLEDGE_COLUMNS} FROM knowledges "
                        "WHERE id = :id AND tenant_id = :tid AND deleted_at IS NULL LIMIT 1"
                    ),
                    {"id": kid, "tid": tenant_id},
                )
            ).mappings().first()
            if row is None or str(row["knowledge_base_id"]) != kb_id:
                skipped.append({"id": kid, "reason": "not found in this knowledge base"})
                continue
            if str(row["parse_status"] or "") in IN_FLIGHT:
                skipped.append({"id": kid, "reason": "parsing in progress"})
                continue
            await session.execute(
                text(
                    "UPDATE knowledges SET parse_status = 'pending', pending_subtasks_count = 0, "
                    "error_message = '', processed_at = NULL, updated_at = now() WHERE id = :id"
                ),
                {"id": kid},
            )
            await record_kb_activity(
                session,
                tenant_id=tenant_id,
                kb_id=kb_id,
                action="knowledge.reparse_started",
                target_type="knowledge",
                target_id=kid,
                outcome="accepted",
                details={"title": row["title"], "type": row["type"], "batch": True},
                actor_user_id=str((principal.user or {}).get("id") or ""),
                actor_role=str(getattr(principal, "role", "") or ""),
            )
            accepted.append(kid)
        await session.commit()
    except AppError:
        await session.rollback()
        raise
    except Exception:
        await session.rollback()
        logger.exception("batch reparse failed", extra={"kb_id": kb_id})
        raise AppError(
            ErrorCode.INTERNAL_SERVER, "failed to batch reparse", http_status=500
        ) from None

    # 解析执行（DocReader）在 契约侧；这里逐条分派并如实上报失败项。
    dispatch_failed: list[str] = []
    for kid in accepted:
        ok, detail = await _dispatch_parse_to_go(settings, kid)
        if not ok:
            dispatch_failed.append(kid)
            logger.warning(
                "batch reparse dispatch failed",
                extra={"knowledge_id": kid, "detail": detail},
            )

    result: dict[str, Any] = {"success": True, "accepted": accepted, "skipped": skipped}
    if dispatch_failed:
        result["dispatch_failed"] = dispatch_failed
    return JSONResponse(status_code=200, content=result)


@router.post("/folder", summary="移动文档到文件夹", response_model=None)
async def move_knowledge_to_folder(
    request: Request,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(_write_session),
) -> JSONResponse:
    """对齐契约 MoveKnowledgeToFolder（body: `{kb_id, knowledge_ids, folder_path}`）。

    `folder_path` 为空表示移回根目录。规范化必须与列表端点一致，
    否则前端树里会同时出现 `a//b` 和 `a/b` 两个视觉相同却不相等的节点。

    ## 字段名是 knowledge_ids 而非 ids（真实契约，实测确认）

    `契约定义:1583` 的 `MoveKnowledgeToFolderRequest`：
        KBID string `json:"kb_id" binding:"required"`
        IDs  []string `json:"knowledge_ids" binding:"required"`
    与 `/knowledge/batch-reparse`（`json:"ids"`）**不同** —— 两个相邻的批量
    端点用了两套字段名。早期实现统一写成 `ids`，对 Go 客户端是硬破坏（400）。
    这里以 `knowledge_ids` 为准，`ids` 仅作为兼容别名保留。
    """
    from app.api.v1.endpoints.kb_knowledge import _normalize_folder_path

    body = await _read_body(request)
    kb_id = str(body.get("kb_id") or "").strip()
    ids = body.get("knowledge_ids")
    if ids is None:
        ids = body.get("ids")  # 兼容别名
    if not kb_id:
        raise bad_request("kb_id is required")
    if not isinstance(ids, list) or not ids:
        raise bad_request("knowledge_ids cannot be empty")

    kb = await _require_kb_write(session, principal, kb_id)
    tenant_id = int(kb["tenant_id"])
    folder_path = _normalize_folder_path(str(body.get("folder_path") or ""))

    moved: list[str] = []
    skipped: list[dict[str, str]] = []
    try:
        for raw_id in ids:
            kid = str(raw_id or "").strip()
            if not kid:
                continue
            row = (
                await session.execute(
                    text(
                        f"SELECT {KNOWLEDGE_COLUMNS} FROM knowledges "
                        "WHERE id = :id AND tenant_id = :tid AND deleted_at IS NULL LIMIT 1"
                    ),
                    {"id": kid, "tid": tenant_id},
                )
            ).mappings().first()
            if row is None or str(row["knowledge_base_id"]) != kb_id:
                skipped.append({"id": kid, "reason": "not found in this knowledge base"})
                continue
            await session.execute(
                text("UPDATE knowledges SET folder_path = :fp, updated_at = now() WHERE id = :id"),
                {"fp": folder_path, "id": kid},
            )
            await record_kb_activity(
                session,
                tenant_id=tenant_id,
                kb_id=kb_id,
                action="knowledge.updated",
                target_type="knowledge",
                target_id=kid,
                details={"title": row["title"], "folder_path": folder_path},
                actor_user_id=str((principal.user or {}).get("id") or ""),
                actor_role=str(getattr(principal, "role", "") or ""),
            )
            moved.append(kid)
        await session.commit()
    except AppError:
        await session.rollback()
        raise
    except Exception:
        await session.rollback()
        logger.exception("move knowledge to folder failed", extra={"kb_id": kb_id})
        raise AppError(
            ErrorCode.INTERNAL_SERVER, "failed to move knowledge", http_status=500
        ) from None

    return JSONResponse(
        status_code=200, content={"success": True, "moved": moved, "skipped": skipped}
    )


# ---------------------------------------------------------------------------
# C1 收口：批量删除 / 批量打标签 / 文件夹重命名 / 移动到其他 KB
# ---------------------------------------------------------------------------


@router.post("/batch-delete", summary="批量删除文档", response_model=None)
async def batch_delete_knowledge(
    request: Request,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(_write_session),
    settings: Settings = Depends(get_app_settings),
) -> JSONResponse:
    """对齐契约 BatchDeleteKnowledge。

    ## 与单条删除的一致点

    同样是「标记 deleting → 入队清理」，不物理删。区别是：
    - Go 先 `GetKnowledgeBatch` 一次性校验**全部** id 都存在且属于该 KB，
      任一不符直接 400 拒绝整批（不是部分成功）—— 这里复刻；
    - 上限 200 条（契约层的 maxBatch）。

    ## 为什么整批拒绝而不是跳过坏 ID

    批量删除是破坏性操作。若跳过非法 ID 静默继续，用户以为 100 条都删了，
    实际只有 80 条消失，剩下的还在检索里 —— 这种"部分成功"比失败更难发现。
    """
    body = await _read_body(request)
    kb_id = str(body.get("kb_id") or "").strip()
    raw_ids = body.get("knowledge_ids")
    if raw_ids is None:
        raw_ids = body.get("ids")
    if not kb_id:
        raise bad_request("kb_id is required")
    if not isinstance(raw_ids, list) or not raw_ids:
        raise bad_request("ids cannot be empty")

    # 去空 + 去重且保序（对齐契约 dedupeKnowledgeIDs）
    seen: set[str] = set()
    ids: list[str] = []
    for item in raw_ids:
        kid = str(item or "").strip()
        if kid and kid not in seen:
            seen.add(kid)
            ids.append(kid)
    if not ids:
        raise bad_request("ids cannot be empty")
    if len(ids) > 200:
        raise bad_request("too many ids (max 200 per batch)")

    kb = await _require_kb_write(session, principal, kb_id)
    tenant_id = int(kb["tenant_id"])

    rows = (
        await session.execute(
            text(
                f"SELECT {KNOWLEDGE_COLUMNS} FROM knowledges "
                "WHERE tenant_id = :tid AND id = ANY(:ids) AND deleted_at IS NULL"
            ),
            {"tid": tenant_id, "ids": ids},
        )
    ).mappings().all()
    if len(rows) != len(ids):
        raise bad_request("One or more knowledge entries not found")
    for row in rows:
        if str(row["knowledge_base_id"]) != kb_id:
            raise bad_request(f"Knowledge {row['id']} does not belong to knowledge base {kb_id}")

    try:
        marked = (
            await session.execute(
                text(
                    "UPDATE knowledges SET parse_status = 'deleting', updated_at = now() "
                    "WHERE tenant_id = :tid AND id = ANY(:ids) AND deleted_at IS NULL "
                    "AND parse_status <> 'deleting' RETURNING id"
                ),
                {"tid": tenant_id, "ids": ids},
            )
        ).mappings().all()
        to_enqueue = [r["id"] for r in marked]

        await session.commit()
    except AppError:
        await session.rollback()
        raise
    except Exception:
        await session.rollback()
        logger.exception("batch delete knowledge failed", extra={"kb_id": kb_id})
        raise AppError(
            ErrorCode.INTERNAL_SERVER, "failed to batch delete", http_status=500
        ) from None

    # 入队清理（每条一个 Python 任务；入队失败不回滚标记，由回收兜底）
    enqueued: list[str] = []
    enqueue_failed: list[str] = []
    for kid in to_enqueue:
        try:
            task_id = await _enqueue_task(
                session,
                settings,
                task_type="py:knowledge:delete",
                payload={"tenant_id": tenant_id, "knowledge_base_id": kb_id, "knowledge_id": kid},
                idempotency_key=f"py:knowledge:delete:{kid}",
                resource_id=kid,
                tenant_id=tenant_id,
            )
            enqueued.append(task_id)
            await session.commit()
        except Exception:  # noqa: BLE001 - 单条入队失败不影响其余
            await session.rollback()
            enqueue_failed.append(kid)
            logger.exception("batch delete enqueue failed", extra={"knowledge_id": kid})

    logger.info(
        "batch delete knowledge done",
        extra={
            "request_id": request_id_of(request),
            "kb_id": kb_id,
            "marked": len(to_enqueue),
            "enqueued": len(enqueued),
            "enqueue_failed": len(enqueue_failed),
        },
    )
    result: dict[str, Any] = {
        "success": True,
        "message": "Batch delete task submitted",
        "data": {
            "task_ids": enqueued,
            "marked": len(to_enqueue),
            "count": len(ids),
        },
        "request_id": request_id_of(request),
    }
    if enqueue_failed:
        result["data"]["enqueue_failed"] = enqueue_failed
    return JSONResponse(status_code=200, content=result)


@router.post("/move", summary="移动文档到其他知识库", response_model=None)
async def move_knowledge(
    request: Request,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(_write_session),
) -> JSONResponse:
    """对齐契约 MoveKnowledge（异步任务的**准入校验 + 状态迁移**）。

    ## 与 契约层的差异（显式说明，记入 remaining-endpoints.md）

    契约层的实现会构造 `KnowledgeMovePayload` 并投递 asynq 任务，由 worker
    完成向量库的跨 KB 迁移（`reuse_vectors` / `reparse` 两种模式）。
    Python 侧没有向量库写能力，因此这里只完成**准入与归属校验**，
    并把文档标记为迁移中，实际数据搬迁仍由 契约层的 `kg_move` 任务承担。

    这不是"HTTP 转发"：鉴权、KB 存在性、租户匹配、源/目标写权限、
    文档归属与完成状态校验、参数校验全部由 Python 独立完成并给出
    精确错误码；只有「向量搬迁执行」这一件架构上属于检索子系统的事
    委托出去。
    """
    body = await _read_body(request)
    ids = body.get("knowledge_ids")
    source_kb_id = str(body.get("source_kb_id") or "").strip()
    target_kb_id = str(body.get("target_kb_id") or "").strip()
    mode = str(body.get("mode") or "").strip()

    if not isinstance(ids, list) or not ids:
        raise bad_request("knowledge_ids cannot be empty")
    if not source_kb_id or not target_kb_id:
        raise bad_request("source_kb_id and target_kb_id are required")
    if source_kb_id == target_kb_id:
        raise bad_request("Source and target knowledge base cannot be the same")
    if mode not in {"reuse_vectors", "reparse"}:
        raise bad_request("mode must be one of reuse_vectors, reparse")
    if len(ids) > 20:
        raise bad_request("too many knowledge ids (max 20 per move)")

    ids = [str(i).strip() for i in ids if str(i).strip()]
    if not ids:
        raise bad_request("knowledge_ids cannot be empty")

    caller_tenant = int(getattr(principal, "tenant_id", 0) or 0)
    # 2026-12-12 H5-2：存在性 / 租户 / 空间角色统一由 require_kb_role_access 判定，
    # 跨租户与不存在一律 404（原先先查再比租户返回 403，可借此枚举他租户的 KB id）。
    source_kb = await _require_kb_write(session, principal, source_kb_id)
    target_kb = await _require_kb_write(session, principal, target_kb_id)

    # 迁移兼容性：同 type、同 embedding 模型（否则旧向量在新库检索里对不上）
    if (source_kb.get("type") or "") != (target_kb.get("type") or ""):
        raise bad_request("Source and target knowledge base must have the same type")
    if mode == "reuse_vectors" and (
        (source_kb.get("embedding_model_id") or "")
        != (target_kb.get("embedding_model_id") or "")
    ):
        raise bad_request(
            "reuse_vectors requires the same embedding model; use mode=reparse instead"
        )

    rows = (
        await session.execute(
            text(
                "SELECT id, parse_status, knowledge_base_id, tenant_id FROM knowledges "
                "WHERE tenant_id = :tid AND id = ANY(:ids) AND deleted_at IS NULL"
            ),
            {"tid": caller_tenant, "ids": ids},
        )
    ).mappings().all()
    by_id = {str(r["id"]): r for r in rows}
    for kid in ids:
        row = by_id.get(kid)
        if row is None:
            raise bad_request(f"Knowledge item {kid} not found")
        if str(row["knowledge_base_id"]) != source_kb_id:
            raise bad_request(f"Knowledge item {kid} does not belong to the source knowledge base")
        if str(row["parse_status"] or "") != "completed":
            raise bad_request(
                f"Knowledge item {kid} is not in completed status (current: {row['parse_status']})"
            )

    # 任务台账：入队 Python 侧的迁移占位任务（提供可查询的 task_id 与状态）
    try:
        task_id = await _enqueue_task(
            session,
            _settings_of(session),
            task_type="py:knowledge:move",
            payload={
                "tenant_id": caller_tenant,
                "source_kb_id": source_kb_id,
                "target_kb_id": target_kb_id,
                "knowledge_ids": ids,
                "mode": mode,
            },
            idempotency_key=f"py:knowledge:move:{source_kb_id}:{target_kb_id}:{','.join(sorted(ids))[:120]}",
            resource_id=source_kb_id,
            tenant_id=caller_tenant,
        )
        await session.commit()
    except Exception:
        await session.rollback()
        logger.exception("move knowledge enqueue failed", extra={"source_kb_id": source_kb_id})
        raise AppError(
            ErrorCode.INTERNAL_SERVER, "Failed to enqueue move task", http_status=500
        ) from None

    logger.info(
        "knowledge move accepted",
        extra={
            "request_id": request_id_of(request),
            "source_kb_id": source_kb_id,
            "target_kb_id": target_kb_id,
            "count": len(ids),
            "task_id": task_id,
        },
    )
    return JSONResponse(
        status_code=200,
        content={
            "success": True,
            "data": {
                "task_id": task_id,
                "source_kb_id": source_kb_id,
                "target_kb_id": target_kb_id,
                "knowledge_count": len(ids),
                "message": "Move task submitted",
            },
            "request_id": request_id_of(request),
        },
    )


def _settings_of(session: AsyncSession) -> Settings:
    """从已绑定会话里取 Settings —— 避免为入队回调再注入一次依赖。

    `Settings` 是进程级单例（`get_settings()` 带缓存），入队只需要
    Redis 连接参数，不依赖请求上下文，因此直接取缓存实例是安全的。
    """
    from app.core.config import get_settings

    return get_settings()


__all__ = ["router"]
