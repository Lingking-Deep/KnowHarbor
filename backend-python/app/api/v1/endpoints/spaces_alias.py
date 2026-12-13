# -*- coding: utf-8 -*-
"""契约别名层：前端用 `spaces` / `documents`，后端实现用 `knowledge-bases` / `knowledge`。

背景（2026-12-07 冒烟修复）
--------------------------
前端 `frontend-vue/src/api/spaces.ts` 严格按合并契约调用 A-02 ～ A-08：

    A-02 GET    /api/v1/spaces
    A-03 GET    /api/v1/spaces/{space_id}
    A-04 GET    /api/v1/spaces/{space_id}/members
    A-05 POST   /api/v1/spaces/{space_id}/documents      （原始字节 + query name）
    A-06 GET    /api/v1/documents/{document_id}
    A-07 GET    /api/v1/documents/{document_id}/parse-status
    A-08 POST   /api/v1/documents/{document_id}/reparse

而 Python 侧实现叫 `/api/v1/knowledge-bases/...`，路径与返回结构都不同，
导致知识空间 / 知识收集两页一进来就 404。

本模块只做「契约 -> 现库」的适配：数据全部真实查询 `knowledge_bases` /
`knowledges` / `kb_members` / `chunks`，上传真实落盘并写 `knowledges` 行。
解析状态保持 pending（后续由解析引擎推进），不伪造"已完成"。
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import FileResponse, JSONResponse

from app.core.exceptions import conflict, forbidden, not_found
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_session
from app.middleware.auth import AuthPrincipal, get_principal
from app.services.kb_authorization import KBAccessDenied, KBAccessNotFound, resolve_kb_access
from app.services.space_visibility import space_grants, space_role
# 为设置项「解析引擎 / 存储引擎」生效而改（SETTINGS_FULL_TASK §3.7）
from app.services import chunk_service, embedding_service, parse_service
from app.services import settings_store as store

router = APIRouter(tags=["空间 / 文档（契约别名）"])

logger = logging.getLogger(__name__)

# 与后端 A 其他上传共用同一个本地存储根
_STORE_ROOT = Path(r"D:\知港系统\backend-python\data\uploads")


def _space_not_accessible() -> JSONResponse:
    """空间不存在 / 跨租户 / 无授权统一 404（同一文案，防枚举）。2026-12-12 审查修复 H4。"""
    return JSONResponse(
        status_code=404,
        content={"success": False, "error": {"code": 1003, "message": "空间不存在或无权访问"}},
    )


async def _space_access_role(
    session: AsyncSession, principal: AuthPrincipal, space_id: str
) -> str | None:
    """空间读权限 + 调用者在该空间的角色；无权返回 None。

    门禁复用 resolve_kb_access（owner 放行，其余必须有 viewer 及以上的 live 授权）。
    """
    try:
        await resolve_kb_access(session, principal, space_id, required_role="viewer")
    except (KBAccessDenied, KBAccessNotFound):
        return None
    return space_role(await space_grants(session, principal), space_id)


# 2026-12-12 审查修复 H5-1：文档读接口统一口径（不存在 / 跨租户 / 无空间授权同为 404，同一文案防枚举）
_DOC_NOT_ACCESSIBLE = "文档不存在或无权访问"


async def _require_doc_read(session: AsyncSession, principal: AuthPrincipal, row: Any) -> None:
    """文档读权限：文档行必须存在，且调用者对其所属空间有 viewer 及以上读权限。

    复用 resolve_kb_access（与 A-03/A-04 同一判定）；API Key 无用户身份会被拒绝（fail-closed）。
    必须在读 chunks / file_path / 拼正文之前调用。
    """
    if row is None:
        raise not_found(_DOC_NOT_ACCESSIBLE)
    try:
        await resolve_kb_access(
            session, principal, row["knowledge_base_id"], required_role="viewer"
        )
    except (KBAccessDenied, KBAccessNotFound):
        raise not_found(_DOC_NOT_ACCESSIBLE) from None


def _status_of(raw: Any) -> str:
    """后端 parse_status -> 前端 DocStatus。"""
    v = str(raw or "").lower()
    if v in ("parsed", "ready", "completed", "success"):
        return "parsed"
    if v in ("parsing", "processing", "running"):
        return "parsing"
    if v in ("failed", "error"):
        return "failed"
    return "pending"


def _doc_model(row: Any, chunk_count: int = 0) -> dict[str, Any]:
    name = row["title"] or row["file_name"] or "(未命名)"
    ext = (row["file_type"] or "")
    if ext and not ext.startswith("."):
        ext = "." + ext
    if not ext and "." in name:
        ext = "." + name.rsplit(".", 1)[-1].lower()
    return {
        "document_id": row["id"],
        "space_id": row["knowledge_base_id"],
        "name": name,
        "doc_type": row["type"] or "document",
        "ext": ext,
        "size": int(row["file_size"] or 0),
        "sha256": row["file_hash"] or "",
        "status": _status_of(row["parse_status"]),
        "parser": None,
        # 2026-12-10：knowledges 表没有尝试次数字段，此前写死的 `attempt=1 / max_attempts=3`
        # 是假数据（所有文档永远是 1/3，与实际重试次数无关），按要求不再返回。
        "chunk_count": chunk_count,
        "error": row["error_message"],
        "created_at": row["created_at"].isoformat() if row["created_at"] else "",
        "updated_at": row["updated_at"].isoformat() if row["updated_at"] else "",
        "parsed_at": row["processed_at"].isoformat() if row["processed_at"] else None,
    }


async def _count_chunks(session: AsyncSession, knowledge_id: str) -> int:
    try:
        return int(
            (await session.execute(
                text("SELECT count(*) FROM chunks WHERE knowledge_id = :k AND deleted_at IS NULL"),
                {"k": knowledge_id},
            )).scalar_one() or 0
        )
    except Exception:
        try:
            await session.rollback()
        except Exception:
            pass
        return 0


# -------------------------------------------------- 为设置项生效而加的解析链路（§3.7）

def _require_upload_role(principal: AuthPrincipal) -> None:
    """上传/写操作的角色门禁（13.docx 第 8 条）。

    产品要求有两个账号：一个**仅查看**（viewer），一个**可上传 + 审阅**（contributor）。
    因此 viewer 必须只读：上传、重解析、删除一律 403，而不是像以前那样只要环境
    开关打开就谁都能写。
    """
    role = (getattr(principal, "role", "") or "").lower()
    if role in ("viewer", "readonly", "read"):
        raise forbidden("查看权限账号不能执行上传 / 重解析 / 删除等写操作")


async def _storage_enabled(session: AsyncSession, tenant_id: int) -> tuple[bool, str]:
    """存储引擎是否可用。`disabled` 时必须让上传返回**明确错误**，而不是 500。"""
    try:
        row = (
            await session.execute(
                text(
                    "SELECT status FROM storage_backends WHERE tenant_id = :tid "
                    "AND deleted_at IS NULL ORDER BY created_at ASC LIMIT 1"
                ),
                {"tid": tenant_id},
            )
        ).first()
    except Exception:
        return True, ""
    if row is None:
        return True, ""
    if str(row[0] or "running").lower() != "running":
        return False, "存储引擎已停用（设置 → 解析引擎 → 存储引擎）"
    return True, ""


async def _storage_root(session: AsyncSession, tenant_id: int) -> Path:
    """上传落盘根目录：以 `storage_backends.config.root` 为准，缺失则用模块默认值。

    设置里改了根目录就必须真的落到新目录，否则这个参数就是纯装饰。
    """
    try:
        row = (
            await session.execute(
                text(
                    "SELECT config FROM storage_backends WHERE tenant_id = :tid "
                    "AND deleted_at IS NULL ORDER BY created_at ASC LIMIT 1"
                ),
                {"tid": tenant_id},
            )
        ).first()
    except Exception:
        return _STORE_ROOT
    if not row or not isinstance(row[0], dict):
        return _STORE_ROOT
    raw = str(row[0].get("root") or "").strip()
    if not raw:
        return _STORE_ROOT
    candidate = Path(raw)
    return candidate if candidate.is_absolute() else _STORE_ROOT


async def _run_parse_pipeline(
    session: AsyncSession, tenant_id: int, knowledge_id: str, space_id: str, file_path: str
) -> dict[str, Any]:
    """按**当前默认解析引擎**解析 → 分片 → 向量化 → 写 chunks。

    全同步执行（演示规模），失败写 `parse_status='failed'` + `error_message`，
    绝不吞异常、绝不假装成功。
    """
    await store.ensure_schema(session)
    parser = await store.default_parser(session)
    if parser is None:
        await _mark_parse_failed(session, knowledge_id, "没有可用的解析引擎，请先在设置中启用一个", tenant_id=tenant_id)
        return {"status": "failed", "chunks": 0, "parser": None}

    parser_id = str(parser["id"])
    path = Path(file_path)
    if not path.exists():
        await _mark_parse_failed(session, knowledge_id, f"源文件不存在：{file_path}", tenant_id=tenant_id)
        return {"status": "failed", "chunks": 0, "parser": parser_id}

    try:
        blocks = parse_service.parse_to_blocks(path, parser_id)
    except parse_service.ParseError as exc:
        await _mark_parse_failed(session, knowledge_id, str(exc)[:480], tenant_id=tenant_id)
        return {"status": "failed", "chunks": 0, "parser": parser_id}
    except Exception as exc:  # noqa: BLE001 - 解析异常必须落库为失败，不冒泡成 500
        await _mark_parse_failed(session, knowledge_id, f"解析异常：{str(exc)[:460]}", tenant_id=tenant_id)
        return {"status": "failed", "chunks": 0, "parser": parser_id}

    pieces = chunk_service.split_blocks(blocks)
    if not pieces:
        await _mark_parse_failed(session, knowledge_id, "解析结果为空（文件无有效文本）", tenant_id=tenant_id)
        return {"status": "failed", "chunks": 0, "parser": parser_id}

    cfg = await store.merged(session, store.KEY_DEFAULTS, store.DEFAULTS_DEFAULT)
    # 为设置项「默认 Embedding」生效而改（WORKBUDDY_NEXT_R2 P2）：
    # 原来这里只读 settings.vector.dim，模型名写死 text-embedding-v3。
    emb_model, emb_dim, emb_source = await store.embedding_target(session)
    vectors = await embedding_service.embed_texts(
        [str(p["content"]) for p in pieces], model=emb_model, dim=emb_dim
    )

    # 重解析时先清掉本文档旧分片（只动本文档，不碰其它文档的 7 条演示 chunk）
    await session.execute(
        text("DELETE FROM chunks WHERE knowledge_id = :k AND tenant_id = :tid"),
        {"k": knowledge_id, "tid": tenant_id},
    )
    for piece, vector in zip(pieces, vectors):
        await session.execute(
            text(
                "INSERT INTO chunks (id, tenant_id, knowledge_base_id, knowledge_id, content, "
                "  chunk_index, start_at, end_at, index_status, embedding, created_at, updated_at) "
                "VALUES (:id, :tid, :kbid, :kid, :content, :idx, :start_at, :end_at, :istatus, "
                "  cast(:emb as jsonb), now(), now())"
            ),
            {
                "id": "ch_" + uuid.uuid4().hex[:20],
                "tid": tenant_id,
                "kbid": space_id,
                "kid": knowledge_id,
                "content": str(piece["content"]),
                "idx": int(piece["chunk_index"]),
                "start_at": int(piece["start_at"]),
                "end_at": int(piece["end_at"]),
                "istatus": "indexed" if vector else "pending",
                "emb": json.dumps(vector) if vector else None,
            },
        )

    await session.execute(
        text(
            "UPDATE knowledges SET parse_status = 'parsed', processed_at = now(), "
            "  error_message = NULL, updated_at = now() WHERE id = :id AND tenant_id = :tid"
        ),
        {"id": knowledge_id, "tid": tenant_id},
    )
    await session.commit()
    return {
        "status": "parsed",
        "chunks": len(pieces),
        "parser": parser_id,
        "vectors": sum(1 for v in vectors if v),
        "default_model": cfg.get("chat"),
    }


async def _mark_parse_failed(
    session: AsyncSession, knowledge_id: str, message: str, *, tenant_id: int
) -> None:
    # 2026-12-12 审查修复 S3：必须带租户条件，避免改到其它租户的同 id 文档
    await session.execute(
        text(
            "UPDATE knowledges SET parse_status = 'failed', error_message = :m, "
            "  updated_at = now() WHERE id = :id AND tenant_id = :tid"
        ),
        {"m": message[:500], "id": knowledge_id, "tid": int(tenant_id)},
    )
    await session.commit()


# ------------------------------------------------- 后台解析调度（上传 / 重试异步化）
#
# 2026-12-10 修复「上传到 100% 后报请求超时」：
# 原实现在上传请求内**同步**跑「解析 → 分片 → 向量化 → 写 chunks」，
# 142KB 的 markdown 切出 139 个分片、逐条向量化约 58 秒，同时越过
# 前端 axios 的 30s 与 nginx proxy_read_timeout 的 60s —— 用户看到超时，
# 而网关断开后后端仍在跑完，于是产生「报失败但后台其实成功」的幽灵文档。
#
# 现在：请求内只落盘 + 写一条 pending 行即返回；解析交给后台任务，
# 由前端已有的 parse-status 轮询推进（CollectView 里的轮询逻辑本就存在）。
#
# 注意：本部署没有 Redis/队列（PYBACKEND_REDIS_ENABLED=false），后台任务是
# 进程内的，**进程重启会中断**。启动时由 main.lifespan 的兜底扫描把长时间
# 停留在 pending 的文档标记为失败，避免永久卡死。

# 持有后台任务的强引用，防止事件循环把运行中的任务当垃圾回收掉。
_BG_PARSE_TASKS: set[asyncio.Task[Any]] = set()


async def _parse_in_background(
    tenant_id: int, knowledge_id: str, space_id: str, file_path: str
) -> None:
    """后台执行解析流水线，使用独立数据库会话（请求会话在响应后已关闭）。"""
    from app.core.config import get_settings
    from app.db.session import get_session_factory

    session = None
    try:
        session = get_session_factory(get_settings())()
        await _run_parse_pipeline(session, tenant_id, knowledge_id, space_id, file_path)
    except Exception as exc:  # noqa: BLE001 - 后台异常必须落库为 failed，绝不静默
        logger.exception("background parse failed", extra={"document_id": knowledge_id})
        if session is not None:
            try:
                await _mark_parse_failed(
                    session,
                    knowledge_id,
                    f"后台解析异常：{type(exc).__name__}: {exc}"[:480],
                    tenant_id=tenant_id,
                )
            except Exception:  # noqa: BLE001
                logger.exception(
                    "mark parse failed also failed", extra={"document_id": knowledge_id}
                )
    finally:
        if session is not None:
            try:
                await session.close()
            except Exception:  # noqa: BLE001
                pass


def schedule_parse(
    tenant_id: int, knowledge_id: str, space_id: str, file_path: str
) -> None:
    """把解析排进后台后立即返回（上传 / 重试端点用）。

    派发失败不影响请求本身：文档保持 pending，由启动兜底扫描兜住，
    用户可以点「重试」重新解析。
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        logger.warning(
            "no running loop, document stays pending", extra={"document_id": knowledge_id}
        )
        return
    task = loop.create_task(
        _parse_in_background(tenant_id, knowledge_id, space_id, file_path)
    )
    _BG_PARSE_TASKS.add(task)
    task.add_done_callback(_BG_PARSE_TASKS.discard)


# ------------------------------------------------------------------ A-02 列表
def _app_settings() -> Any:
    """读取应用级 Settings（与 knowledge_bases 用的是同一个单例）。"""
    from app.core.config import get_settings

    return get_settings()


@router.get("/spaces", summary="知识空间列表（A-02）")
async def list_spaces(
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    tid = int(principal.tenant_id)
    # 2026-12-12 审查修复 H4：owner 可见本租户全部空间；其余只认 kb_members live 授权
    grants = await space_grants(session, principal)
    params: dict[str, Any] = {"tid": tid}
    grant_filter = ""
    if grants is not None:
        if not grants:
            return {"success": True, "data": {"items": [], "total": 0}}
        grant_filter = "AND kb.id = ANY(:granted_ids) "
        params["granted_ids"] = sorted(grants)
    rows = (
        await session.execute(
            text(
                "SELECT kb.id, kb.name, kb.description, kb.type, kb.created_at, "
                "  (SELECT count(*) FROM knowledges k WHERE k.knowledge_base_id = kb.id "
                "     AND k.deleted_at IS NULL) AS doc_count, "
                "  (SELECT count(*) FROM knowledges k WHERE k.knowledge_base_id = kb.id "
                "     AND k.deleted_at IS NULL AND k.parse_status IN ('parsed','ready','completed')) AS parsed_count, "
                "  (SELECT count(*) FROM knowledges k WHERE k.knowledge_base_id = kb.id "
                "     AND k.deleted_at IS NULL AND k.parse_status IN ('failed','error')) AS failed_count, "
                "  coalesce((kb.profile_config::jsonb) ->> 'source_scope', '') AS source_scope "
                "FROM knowledge_bases kb "
                "WHERE kb.tenant_id = :tid AND kb.deleted_at IS NULL "
                + grant_filter
                + "ORDER BY kb.created_at DESC"
            ),
            params,
        )
    ).mappings().all()

    items = []
    for r in rows:
        role = space_role(grants, r["id"])
        if role is None:
            logger.warning("space skipped: grant role not in vocabulary", extra={"space_id": r["id"]})
            continue
        items.append({
            "space_id": r["id"],
            "name": r["name"],
            "description": r["description"] or "",
            "purpose": r["type"] or "document",
            # 13.docx 第 10 条：law=公开法律文献（法律检索可见）；case=私有案件库（案件管理可见）
            "source_scope": r["source_scope"] or "",
            "role": role,
            "doc_count": int(r["doc_count"] or 0),
            "parsed_count": int(r["parsed_count"] or 0),
            "failed_count": int(r["failed_count"] or 0),
            "created_at": r["created_at"].isoformat() if r["created_at"] else "",
        })
    return {"success": True, "data": {"items": items, "total": len(items)}}


# ------------------------------------------------------------------ A-03 详情
@router.get("/spaces/{space_id}", summary="空间详情（A-03）")
async def get_space(
    space_id: str,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> Any:
    tid = int(principal.tenant_id)
    kb = (
        await session.execute(
            text(
                "SELECT id, name, description, type, created_at FROM knowledge_bases "
                "WHERE id = :id AND tenant_id = :tid AND deleted_at IS NULL LIMIT 1"
            ),
            {"id": space_id, "tid": tid},
        )
    ).mappings().first()
    if kb is None:
        return _space_not_accessible()
    # 2026-12-12 审查修复 H4：空间成员级读权限（非成员与不存在同为 404）
    role = await _space_access_role(session, principal, space_id)
    if role is None:
        return _space_not_accessible()

    docs = (
        await session.execute(
            text(
                "SELECT id, knowledge_base_id, type, title, file_name, file_type, file_size, "
                "       file_hash, parse_status, error_message, created_at, updated_at, processed_at "
                "FROM knowledges WHERE knowledge_base_id = :kid AND deleted_at IS NULL "
                "ORDER BY created_at DESC LIMIT 200"
            ),
            {"kid": space_id},
        )
    ).mappings().all()

    documents = []
    parsed = failed = 0
    for d in docs:
        cc = await _count_chunks(session, d["id"])
        documents.append(_doc_model(d, cc))
        st = _status_of(d["parse_status"])
        if st == "parsed":
            parsed += 1
        elif st == "failed":
            failed += 1

    member_count = 0
    try:
        member_count = int(
            (await session.execute(
                text("SELECT count(*) FROM kb_members WHERE kb_id = :kid AND deleted_at IS NULL"),
                {"kid": space_id},
            )).scalar_one() or 0
        )
    except Exception:
        pass

    return {
        "success": True,
        "data": {
            "space": {
                "space_id": kb["id"],
                "name": kb["name"],
                "description": kb["description"] or "",
                "purpose": kb["type"] or "document",
                "role": role,
                "doc_count": len(documents),
                "parsed_count": parsed,
                "failed_count": failed,
                "created_at": kb["created_at"].isoformat() if kb["created_at"] else "",
            },
            "documents": documents,
            "member_count": member_count,
        },
    }


# ------------------------------------------------------------------ A-04 成员
@router.get("/spaces/{space_id}/members", summary="空间成员（A-04）")
async def get_space_members(
    space_id: str,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> Any:
    # 2026-12-12 审查修复 S3：先确认空间属于调用者租户；
    # 跨租户 / 不存在 / 已删除统一按不存在处理，不再返回别人空间的成员
    tid = int(principal.tenant_id)
    try:
        row = (
            await session.execute(
                text(
                    "SELECT name FROM knowledge_bases "
                    "WHERE id = :id AND tenant_id = :tid AND deleted_at IS NULL LIMIT 1"
                ),
                {"id": space_id, "tid": tid},
            )
        ).first()
    except Exception:  # noqa: BLE001 - 查库失败按不存在处理（fail-closed）
        row = None
    if row is None:
        return _space_not_accessible()
    # 2026-12-12 审查修复 H4：先过成员级读权限，否则任何同租户账号都能读到成员邮箱
    if await _space_access_role(session, principal, space_id) is None:
        return _space_not_accessible()
    name = row[0] or ""

    items: list[dict[str, Any]] = []
    try:
        rows = (
            await session.execute(
                text(
                    "SELECT m.user_id, m.role, u.username, u.email FROM kb_members m "
                    "LEFT JOIN users u ON u.id = m.user_id "
                    "WHERE m.kb_id = :kid AND m.deleted_at IS NULL"
                ),
                {"kid": space_id},
            )
        ).mappings().all()
        for r in rows:
            items.append({
                "user_id": r["user_id"],
                "name": r["username"] or "",
                "email": r["email"] or "",
                "role": r["role"] or "viewer",
            })
    except Exception:
        items = []

    return {
        "success": True,
        "data": {"space_id": space_id, "space_name": name, "items": items, "total": len(items)},
    }


# ------------------------------------------------------------------ A-05 上传
@router.post("/spaces/{space_id}/documents", summary="上传资料（A-05）", status_code=201)
async def upload_document(
    space_id: str,
    request: Request,
    name: str = Query(..., description="文件名"),
    doc_type: str | None = Query(None),
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    _require_upload_role(principal)

    # 目标空间必须存在且未删除：否则会给已删空间造出孤儿文档，
    # 之后删除这些文档会因 KB 归属校验失败而 404（实测踩到过）。
    alive = (
        await session.execute(
            text(
                "SELECT 1 FROM knowledge_bases WHERE id = :id AND tenant_id = :tid "
                "AND deleted_at IS NULL LIMIT 1"
            ),
            {"id": space_id, "tid": int(principal.tenant_id)},
        )
    ).first()
    if not alive:
        raise not_found("知识空间不存在或已删除")

    # 2026-12-12 审查修复 H5-2：空间级写门禁（kb_members editor 及以上，工作空间 owner 直通）。
    # 不用 require_kb_update_access：其归属层会拦掉非创建者的 contributor（误伤可编辑成员）。
    # 必须在读 body / 落盘 / INSERT knowledges 之前，避免出现「文件写了、行没写」。
    try:
        await resolve_kb_access(session, principal, space_id, required_role="editor")
    except KBAccessDenied:
        raise forbidden("当前空间角色无权向该空间上传资料") from None

    raw = await request.body()
    tid = int(principal.tenant_id)
    kid = str(uuid.uuid4())
    safe_name = name.replace("\\", "_").replace("/", "_")[:180] or "upload.bin"

    # 为设置项「存储引擎状态」生效而改（SETTINGS_FULL_TASK §3.7）：
    # 存储被停用时，在上传第一步就返回 400 + 明确原因，不落盘、不写库、不抛 500。
    storage_ok, storage_reason = await _storage_enabled(session, tid)
    if not storage_ok:
        return JSONResponse(
            status_code=400,
            content={
                "success": False,
                # 顶层 message 是前端 extractMessage 读取的字段，必须给，否则只显示通用文案
                "message": storage_reason,
                "error": {"code": 1010, "message": storage_reason},
            },
        )

    target_dir = (await _storage_root(session, tid)) / str(tid) / kid
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        # 根目录不可写（盘符不存在 / 无权限）：明确报错，不写半截文件
        return JSONResponse(
            status_code=400,
            content={
                "success": False,
                "message": f"存储根目录不可写：{exc}（设置 → 解析引擎 → 存储引擎）",
                "error": {"code": 1011, "message": f"存储根目录不可写：{exc}"},
            },
        )
    target = target_dir / safe_name
    target.write_bytes(raw)

    ext = safe_name.rsplit(".", 1)[-1].lower() if "." in safe_name else ""
    ftype = ext or "bin"
    mapped_doc_type = doc_type or ("faq" if ftype in ("faq",) else "document")

    await session.execute(
        text(
            "INSERT INTO knowledges (id, tenant_id, knowledge_base_id, type, title, source, "
            "  parse_status, enable_status, file_name, file_type, file_size, file_path, "
            "  file_hash, storage_size, created_at, updated_at) "
            "VALUES (:id, :tid, :kid, :type, :title, 'upload', 'pending', 'enabled', "
            "  :fname, :ftype, :fsize, :fpath, '', :fsize, now(), now())"
        ),
        {
            "id": kid,
            "tid": tid,
            "kid": space_id,
            "type": mapped_doc_type,
            "title": safe_name,
            "fname": safe_name,
            "ftype": ftype,
            "fsize": len(raw),
            "fpath": str(target),
        },
    )
    await session.commit()

    # 2026-12-10：落盘 + 写 pending 行已经完成，解析交给后台任务后**立即返回**。
    # 同步解析曾让 142KB 的 markdown 耗时约 58 秒（139 分片逐条向量化），
    # 同时越过前端 axios 30s 与 nginx 60s 两个超时阈值，用户只看到「请求超时」。
    schedule_parse(tid, kid, space_id, str(target))

    row = (
        await session.execute(
            text(
                "SELECT id, knowledge_base_id, type, title, file_name, file_type, file_size, "
                "       file_hash, parse_status, error_message, created_at, updated_at, processed_at "
                "FROM knowledges WHERE id = :id LIMIT 1"
            ),
            {"id": kid},
        )
    ).mappings().first()

    chunk_count = await _count_chunks(session, kid)
    return {
        "success": True,
        "data": {
            "document": _doc_model(row, chunk_count),
            "task": {
                "task_id": "task_" + kid[:12],
                "document_id": kid,
                # 后台解析中：前端据此进入 parse-status 轮询（A-07）
                "status": "pending",
                "type": "parse",
                "parser": None,
                "chunk_count": chunk_count,
            },
            "space_id": space_id,
        },
    }


# ------------------------------------------------------------------ A-06 详情
@router.get("/documents/{document_id}", summary="文档详情（A-06）")
async def get_document(
    document_id: str,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    row = (
        await session.execute(
            text(
                "SELECT id, knowledge_base_id, type, title, file_name, file_type, file_size, "
                "       file_hash, parse_status, error_message, created_at, updated_at, processed_at "
                "FROM knowledges WHERE id = :id AND tenant_id = :tid AND deleted_at IS NULL LIMIT 1"
            ),
            {"id": document_id, "tid": int(principal.tenant_id)},
        )
    ).mappings().first()
    await _require_doc_read(session, principal, row)
    cc = await _count_chunks(session, document_id)
    return {"success": True, "data": {"document": _doc_model(row, cc), "task": None}}


# --------------------------------------------- A-06+ 正文 / 原文件（供「查看」用）
#
# 2026-12-10 新增：空间内文档此前只能看到元信息（名称/类型/片段/状态），
# 点不进内容，用户没法确认自己传的是什么。
# 这里补两个只读接口：
#   - /documents/{id}/content：把 chunks 按序号拼成全文。任何格式都能看，
#     因为解析结果已经入库，不需要前端再解析 docx/pdf；
#   - /documents/{id}/raw：原文件字节流，供「下载后用本地程序打开」。
# 两者都强制带 tenant_id 过滤，避免跨租户读到别人的文档。


@router.get("/documents/{document_id}/content", summary="文档正文（chunks 拼接）")
async def get_document_content(
    document_id: str,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    tid = int(principal.tenant_id)
    row = (
        await session.execute(
            text(
                "SELECT id, knowledge_base_id, title, file_name, file_type, file_size, parse_status "
                "FROM knowledges WHERE id = :id AND tenant_id = :tid AND deleted_at IS NULL LIMIT 1"
            ),
            {"id": document_id, "tid": tid},
        )
    ).mappings().first()
    await _require_doc_read(session, principal, row)

    parts = (
        await session.execute(
            text(
                "SELECT content FROM chunks WHERE knowledge_id = :k AND tenant_id = :tid "
                "ORDER BY chunk_index"
            ),
            {"k": document_id, "tid": tid},
        )
    ).all()
    texts = [str(p[0] or "") for p in parts]
    body = "\n".join(t for t in texts if t)
    return {
        "success": True,
        "data": {
            "document_id": row["id"],
            "space_id": row["knowledge_base_id"],
            "name": row["title"] or row["file_name"],
            "file_type": row["file_type"],
            "size": int(row["file_size"] or 0),
            "status": _status_of(row["parse_status"]),
            "chunk_count": len(texts),
            "chars": len(body),
            # 解析后正文：分片按 chunk_index 顺序拼接，保留原始换行
            "text": body,
        },
    }


@router.get("/documents/{document_id}/raw", summary="原文件下载（供本地程序打开）")
async def get_document_raw(
    document_id: str,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
):
    tid = int(principal.tenant_id)
    row = (
        await session.execute(
            text(
                "SELECT id, knowledge_base_id, title, file_name, file_type, file_path FROM knowledges "
                "WHERE id = :id AND tenant_id = :tid AND deleted_at IS NULL LIMIT 1"
            ),
            {"id": document_id, "tid": tid},
        )
    ).mappings().first()
    await _require_doc_read(session, principal, row)

    raw_path = str(row["file_path"] or "").strip()
    if not raw_path:
        raise not_found("该文档没有落盘源文件，无法下载")

    path = Path(raw_path).resolve()
    # 防目录穿越：只允许读存储根目录之内的文件
    root = (await _storage_root(session, tid)).resolve()
    try:
        path.relative_to(root)
    except ValueError:
        raise forbidden("源文件路径非法") from None
    if not path.is_file():
        raise not_found("源文件不存在（可能已被清理）")

    filename = str(row["file_name"] or row["title"] or path.name)
    return FileResponse(str(path), filename=filename)


# ------------------------------------------------------- A-07 解析状态 / A-08 重试
@router.get("/documents/{document_id}/parse-status", summary="解析状态（A-07）")
async def get_parse_status(
    document_id: str,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    row = (
        await session.execute(
            text(
                "SELECT id, knowledge_base_id, parse_status, error_message, updated_at "
                "FROM knowledges WHERE id = :id AND tenant_id = :tid AND deleted_at IS NULL LIMIT 1"
            ),
            {"id": document_id, "tid": int(principal.tenant_id)},
        )
    ).mappings().first()
    await _require_doc_read(session, principal, row)
    return {
        "success": True,
        "data": {
            "document_id": row["id"],
            "space_id": row["knowledge_base_id"],
            "status": _status_of(row["parse_status"]),
            "parser": None,
            # 同上：不返回写死的尝试次数，避免前端展示「尝试 1/3」这种假数据
            "chunk_count": await _count_chunks(session, document_id),
            "error": row["error_message"],
            "task": None,
            "updated_at": row["updated_at"].isoformat() if row["updated_at"] else "",
        },
    }


@router.post("/documents/{document_id}/reparse", summary="重新解析（A-08）")
async def reparse_document(
    document_id: str,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    _require_upload_role(principal)
    # 为设置项「默认解析引擎」生效而改（SETTINGS_FULL_TASK §3.7）：
    # 重解析不再只把状态打回 pending，而是立刻用当前默认引擎重跑一遍，
    # 这样"换引擎 → 重新解析"在演示里能立刻看到分片内容变化。
    tid = int(principal.tenant_id)
    row = (
        await session.execute(
            text(
                "SELECT id, knowledge_base_id, file_path, parse_status FROM knowledges "
                "WHERE id = :id AND tenant_id = :tid AND deleted_at IS NULL LIMIT 1"
            ),
            {"id": document_id, "tid": tid},
        )
    ).mappings().first()
    if row is None:
        raise not_found("文档不存在")
    # 2026-12-12 审查修复 H5-2：空间级写门禁（同 A-05），在探文件 / 改状态 / 排解析之前
    try:
        await resolve_kb_access(
            session, principal, row["knowledge_base_id"], required_role="editor"
        )
    except KBAccessDenied:
        raise forbidden("当前空间角色无权重新解析该文档") from None

    # 演示数据（kn_demo_*）的 file_path 是相对路径且没有落盘文件；直接重解析会把
    # 状态打成 failed，等于把演示文档弄坏。因此先探文件，不存在就原样返回、不改状态。
    # 2026-12-12 H5-3：空 file_path 时 Path('') 即 cwd，exists() 为真，曾把无源文件的文档真的重解析。
    # 改为「必须是实际存在的文件」（相对路径仍按进程 cwd 解析）；判定在改 parse_status / 派后台任务之前。
    file_path = str(row["file_path"] or "").strip()
    if not file_path or not Path(file_path).is_file():
        # 2026-12-12 H5-2：原先 200 + success:false，改为标准 409 / 1005（状态冲突），文案不变。
        raise conflict(
            "原始文件不可用（该文档没有落盘源文件，无法重新解析）",
            details={"document_id": document_id, "status": _status_of(row["parse_status"])},
        )

    await session.execute(
        text(
            "UPDATE knowledges SET parse_status = 'pending', error_message = NULL, "
            "updated_at = now() WHERE id = :id AND tenant_id = :tid"
        ),
        {"id": document_id, "tid": tid},
    )
    await session.commit()

    # 与上传一致：重试也只重置为 pending 并排后台解析，接口立即返回，
    # 避免同一个文档再次因同步向量化而把请求卡到超时。
    schedule_parse(
        tid, document_id, str(row["knowledge_base_id"]), str(row["file_path"] or "")
    )
    return {
        "success": True,
        "data": {
            "document_id": document_id,
            "status": "pending",
            "task": None,
            "parser": None,
            "chunk_count": await _count_chunks(session, document_id),
        },
    }


__all__ = ["router"]


# ---------------------------------------------------------------------------
# A-21/A-22/A-23 写路由别名（前端用的是 /v1/spaces，实现挂在 /v1/knowledge-bases）
#
# 前端 api/spaces.ts 走的是 /v1/spaces：
#   POST   /v1/spaces          新建空间
#   PATCH  /v1/spaces/{id}     改名 / 改描述
#   DELETE /v1/spaces/{id}     删除空间
# 之前只有 GET 挂在这个前缀上，写操作一律 405（点了没反应）。这里补齐三个转发，
# 直接复用 knowledge_bases 里同一套 handler，避免两套逻辑漂移。
# ---------------------------------------------------------------------------


@router.post("/spaces", summary="创建知识空间（A-21）", status_code=201)
async def create_space_alias(
    request: Request,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
    settings: Any = Depends(_app_settings),
):
    from app.api.v1.endpoints import knowledge_bases as kb_mod

    return await kb_mod.create_knowledge_base(
        request=request, principal=principal, session=session, settings=settings
    )


@router.patch("/spaces/{space_id}", summary="更新知识空间（A-22）")
async def update_space_alias(
    space_id: str,
    request: Request,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
    settings: Any = Depends(_app_settings),
):
    from app.api.v1.endpoints import knowledge_bases as kb_mod

    return await kb_mod.update_knowledge_base(
        kb_id=space_id, request=request, principal=principal,
        session=session, settings=settings
    )


@router.delete("/spaces/{space_id}", summary="删除知识空间（A-23）")
async def delete_space_alias(
    space_id: str,
    request: Request,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
    settings: Any = Depends(_app_settings),
):
    from app.api.v1.endpoints import knowledge_bases as kb_mod

    return await kb_mod.delete_knowledge_base(
        kb_id=space_id, request=request, principal=principal,
        session=session, settings=settings
    )
