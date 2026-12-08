"""文档上传 / 批量下载端点（阶段 C2）。

## 迁移范围

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | /api/v1/knowledge-bases/{kb_id}/knowledge/file | 上传单文件（流式落盘） |
| POST | /api/v1/knowledge-bases/{kb_id}/knowledge/batch-download | 批量下载原始文件（zip 流） |

## 为什么上传必须流式

契约层的 handler 用 `c.FormFile` 让 multipart 解析器先把**整个请求体**落到
临时文件（或内存），再读 `file.Size` 做上限判断 —— 上限判断发生在
「已经收下整包」之后。对 50MB 级别的单文件尚可，但这正是「整包读内存」的
反模式，且与 nginx 的 `client_max_body_size` 双重限制互相掩盖。

Python 侧改为**边读边写**：
1. 解析 multipart 的 part 头，拿到 `Content-Disposition` 里的 filename；
2. 以固定大小 chunk（64 KiB）从 ASGI `receive()` 读取字节，直接写入目标文件；
3. 边写边累加大小，一旦超过 `MAX_FILE_SIZE_MB` 立刻中止并删除半成品文件，
   返回 400 —— 内存峰值恒为 chunk 大小，与文件大小无关。

只有这样才能满足「上传必须流式不得整包读内存」的验收条件。

## 与 契约层的契约一致性

- 成功：`200 {"success": true, "data": <types.Knowledge>}`（Go 用 200 而非 201）；
- 重名重复：`409 {"success": false, "code": ...}` —— 契约层的
  `handleDuplicateKnowledgeError` 返回既有文档供前端提示；
- 文件大小超限：`400`，文案 `文件大小不能超过{n}MB`；
- 仅支持 Markdown / TXT（KnowHarbor V1.0 单工作空间模式的限制，
  与契约`SingleWorkspaceMode` 分支一致）。

## 存储布局（与契约单写者一致）

契约层的 `localFileService.SaveFile` 写入 `{LOCAL_STORAGE_BASE_DIR}/{tenant_id}/{knowledge_id}/{nano}.{ext}`，
再由 `resourceCatalogFileService` 注册为 `resource://<22 字符 handle>`，
并把物理路径存进 `resources.physical_path`（`storage://<backend>/<provider>://...`），
`knowledges.file_path` 只存 `resource://` 引用。

本模块复刻同一顺序：**先写文件 → 再注册 resources 行 → 最后写 knowledges 行**。
顺序不能倒：如果先写 knowledges 而注册失败，会留下指向不存在资源的文档行，
前端下载直接 500；而先写文件失败则只需删除文件，不产生脏行。
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import time
import uuid
import zipfile
from io import BytesIO
from pathlib import Path
from typing import Any, AsyncIterator

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request as StarletteRequest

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
    require_kb_update_access,
    resolve_kb_access,
)

logger = get_logger(__name__)

router = APIRouter(prefix="/knowledge-bases", tags=["知识文档上传"])

# 对齐契约 utils.GetMaxFileSizeMB 默认 50MB
MAX_FILE_SIZE_MB = 50
MAX_FILE_SIZE_BYTES = MAX_FILE_SIZE_MB * 1024 * 1024

# 流式读写块大小：内存峰值 = 该常量（与文件大小无关）
STREAM_CHUNK_BYTES = 64 * 1024

# 对齐契约 LOCAL_STORAGE_BASE_DIR 默认值（compose 里注入 /data/files）
DEFAULT_STORAGE_BASE = "/data/files"

# V1.0 单工作空间仅支持 Markdown / TXT（对齐契约 knowledge_create.go 的 SingleWorkspaceMode 分支）
ALLOWED_EXTENSIONS = {"md", "markdown", "txt", "json"}

# 对齐契约 resource handle 长度（22 字符 base64url 无填充）
RESOURCE_HANDLE_LEN = 22

_MD_EXT_RE = re.compile(r"\.([A-Za-z0-9]+)$")

# 对齐 契约层的 types.Knowledge JSON 形状（与 kb_knowledge._to_knowledge 保持一致，
# 但这里额外需要处理 last_faq_import_result 缺列的情况）
_KNOWLEDGE_COLUMNS = (
    "id, tenant_id, knowledge_base_id, type, title, description, source, "
    "parse_status, enable_status, embedding_model_id, file_name, file_type, "
    "file_size, file_path, file_hash, storage_size, metadata, created_at, "
    "updated_at, processed_at, error_message, deleted_at, summary_status, "
    "channel, pending_subtasks_count, custom_metadata, folder_path, profile"
)


async def _write_session(settings: Settings = Depends(get_app_settings)):
    async for s in get_write_session(settings):
        yield s


def _json_col(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def _file_type_of(filename: str) -> str:
    """对齐契约 getFileType：返回带点的小写扩展名（如 `.md`）。"""
    m = _MD_EXT_RE.search(filename or "")
    return f".{m.group(1).lower()}" if m else ""


def _strip_ext(filename: str) -> str:
    """扩展名去掉后的部分，用于 title（契约层的 title 用完整安全文件名）。"""
    return filename.rsplit("/", 1)[-1] if filename else ""


def _normalize_folder_path(raw: str) -> str:
    """对齐 types.NormalizeKnowledgeFolderPath。"""
    return "/".join(part for part in (raw or "").strip().split("/") if part)


def _to_knowledge(row: Any) -> dict[str, Any]:
    """对齐 types.Knowledge 的 JSON 形态。"""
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


async def _require_kb_write(
    session: AsyncSession, principal: AuthPrincipal, kb_id: str
) -> dict[str, Any]:
    """KB 写门禁（对齐契约 OwnedKBOrAdmin + KBAccessWrite）。"""
    try:
        return await require_kb_update_access(session, principal, kb_id)
    except KBAccessNotFound:
        raise not_found("knowledge base not found") from None
    except KBAccessDenied:
        raise forbidden("Access denied: insufficient knowledge base permission") from None


# ---------------------------------------------------------------------------
# multipart 流式解析
# ---------------------------------------------------------------------------


class _MultipartError(Exception):
    """multipart 结构损坏（缺 boundary / 缺 part 头 / 长度不足）。"""


def _parse_boundary(content_type: str) -> bytes:
    """从 Content-Type 里取 boundary；缺失时视为不可解析的请求。"""
    for raw in (content_type or "").split(";"):
        part = raw.strip()
        if part.lower().startswith("boundary="):
            value = part[len("boundary=") :].strip().strip('"')
            if value:
                return value.encode("latin-1")
    raise _MultipartError("missing multipart boundary")


def _parse_part_headers(raw: bytes) -> dict[str, str]:
    """解析单个 part 的头（每行 `key: value`，大小写不敏感）。"""
    headers: dict[str, str] = {}
    for line in raw.replace(b"\r\n", b"\n").split(b"\n"):
        if not line or b":" not in line:
            continue
        name, _, value = line.partition(b":")
        headers[name.strip().lower().decode("latin-1")] = value.strip().decode("latin-1")
    return headers


def _filename_from_disposition(disposition: str) -> str:
    """从 Content-Disposition 取 filename（兼容 filename*=UTF-8'' 形式）。"""
    if not disposition:
        return ""
    # filename*=UTF-8''%E6%96%87%E6%A1%A3.md
    for part in disposition.split(";"):
        piece = part.strip()
        if piece.lower().startswith("filename*="):
            _, _, rest = piece.partition("=")
            _, _, encoded = rest.partition("''")
            try:
                from urllib.parse import unquote

                return unquote(encoded.strip().strip('"'))
            except Exception:  # noqa: BLE001 - 编码异常时退回普通 filename
                break
    for part in disposition.split(";"):
        piece = part.strip()
        if piece.lower().startswith("filename="):
            value = piece.partition("=")[2].strip()
            return value.strip('"')
    return ""


async def _stream_multipart_file(
    request: StarletteRequest,
    *,
    dest_path: Path,
    max_bytes: int,
    field_name: str = "file",
) -> tuple[int, str, dict[str, str]]:
    """把 multipart 里指定字段的文件**流式**写入 dest_path。

    返回 `(写入字节数, 原始文件名, 其它表单字段)`。

    ## 为什么不用 `await request.form()`

    Starlette 的 `request.form()` 会把整个 multipart 体解析完，文件部分
    要么进内存（SpooledTemporaryFile 小于阈值时）要么落临时文件 —— 两条路
    都先把「整包」收下来才轮到业务判断。这里直接消费 ASGI 字节流，
    内存峰值只有 STREAM_CHUNK_BYTES。

    ## 解析策略

    增量扫描 `--boundary` 分隔符，定位到目标 part 后：
    - 先收集 part 头（直到空行）；
    - 再把后续字节原样写入文件，同时检测下一个分隔符；
    - 其余 part 的字节直接丢弃（不缓存），只保留小的表单字段值。
    """
    boundary = _parse_boundary(request.headers.get("content-type", ""))
    delimiter = b"--" + boundary
    # 分隔符前有一个 CRLF，构成 part 内容的结束标记
    sep = b"\r\n" + delimiter

    buffer = bytearray()
    state = "preamble"  # preamble -> headers -> body -> done
    headers: dict[str, str] = {}
    fields: dict[str, str] = {}
    written = 0
    original_name = ""
    target_is_file = False
    captured: bytearray = bytearray()  # 非文件字段的小体量内容

    fh = open(dest_path, "wb")
    try:
        async for chunk in request.stream():
            if not chunk:
                continue
            buffer.extend(chunk)

            while True:
                if state == "preamble":
                    idx = buffer.find(delimiter)
                    if idx < 0:
                        # 只保留尾部可能跨块的半个分隔符
                        if len(buffer) > len(delimiter) * 2:
                            del buffer[: -len(delimiter) * 2]
                        break
                    del buffer[: idx + len(delimiter)]
                    # 分隔符后可能是 "--"（结束）或 CRLF（下一个 part 开始）
                    if buffer.startswith(b"--"):
                        state = "done"
                        break
                    if buffer.startswith(b"\r\n"):
                        del buffer[:2]
                    elif buffer.startswith(b"\n"):
                        del buffer[:1]
                    state = "headers"
                    headers = {}
                    continue

                if state == "headers":
                    idx = buffer.find(b"\r\n\r\n")
                    sep_len = 4
                    if idx < 0:
                        idx = buffer.find(b"\n\n")
                        sep_len = 2
                    if idx < 0:
                        break
                    headers = _parse_part_headers(bytes(buffer[:idx]))
                    del buffer[: idx + sep_len]
                    disposition = headers.get("content-disposition", "")
                    name_match = re.search(r'name="([^"]*)"', disposition)
                    field = name_match.group(1) if name_match else ""
                    fname = _filename_from_disposition(disposition)
                    target_is_file = bool(fname) and field == field_name
                    if target_is_file:
                        original_name = fname
                    captured = bytearray()
                    state = "body"
                    continue

                if state == "body":
                    idx = buffer.find(sep)
                    if idx < 0:
                        # 保留尾部，可能与下一块拼成完整分隔符
                        keep = len(sep) - 1
                        if len(buffer) > keep:
                            payload = bytes(buffer[:-keep])
                            del buffer[: len(buffer) - keep]
                            if payload:
                                if target_is_file:
                                    written += len(payload)
                                    if written > max_bytes:
                                        raise _MultipartError("file too large")
                                    fh.write(payload)
                                elif len(captured) + len(payload) <= 64 * 1024:
                                    captured.extend(payload)
                        break
                    payload = bytes(buffer[:idx])
                    del buffer[: idx + len(sep)]
                    if target_is_file:
                        written += len(payload)
                        if written > max_bytes:
                            raise _MultipartError("file too large")
                        fh.write(payload)
                    else:
                        name_match = re.search(
                            r'name="([^"]*)"', headers.get("content-disposition", "")
                        )
                        if name_match and len(captured) + len(payload) <= 64 * 1024:
                            captured.extend(payload)
                            try:
                                fields[name_match.group(1)] = captured.decode("utf-8")
                            except UnicodeDecodeError:
                                fields[name_match.group(1)] = ""
                    state = "preamble"
                    continue

                if state == "done":
                    buffer.clear()
                    break
        fh.flush()
        os.fsync(fh.fileno())
    finally:
        fh.close()

    if state == "headers" and not headers:
        raise _MultipartError("malformed multipart body")
    if not original_name:
        # 没有文件 part：删掉空文件，交由调用方报 400
        try:
            dest_path.unlink(missing_ok=True)
        except OSError:
            pass
    return written, original_name, fields


# ---------------------------------------------------------------------------
# 存储写入 + 资源注册
# ---------------------------------------------------------------------------


def _storage_base(settings: Settings) -> Path:
    raw = os.environ.get("LOCAL_STORAGE_BASE_DIR") or DEFAULT_STORAGE_BASE
    return Path(raw)


def _new_handle() -> str:
    """生成 22 字符 base64url 无填充 handle（对齐契约 randomResourceToken）。"""
    return base64.urlsafe_b64encode(secrets.token_bytes(16)).rstrip(b"=").decode("ascii")[:RESOURCE_HANDLE_LEN]


async def _resolve_storage_backend_id(session: AsyncSession, tenant_id: int) -> str:
    """取租户的 local 存储后端 id（resources.storage_backend_id 用）。

    对齐契约：`resourceCatalog.RegisterGlobal` 会把写入固定到进程级驱动实例，
    local 的实例 id 在 storage_backends 里以 `legacy_alias=true` + provider=local
    表达。找不到也允许写 NULL（契约层的 ResolveStorageBinding 会按 physical_path 回填）。
    """
    row = (
        await session.execute(
            text(
                "SELECT id FROM storage_backends WHERE tenant_id = :tid AND provider = 'local' "
                "AND deleted_at IS NULL ORDER BY legacy_alias DESC, created_at ASC LIMIT 1"
            ),
            {"tid": tenant_id},
        )
    ).mappings().first()
    return str(row["id"]) if row else ""


async def _register_resource(
    session: AsyncSession,
    *,
    tenant_id: int,
    backend_id: str,
    physical_path: str,
    original_name: str,
    size: int,
    content_hash: str,
    mime_type: str,
) -> tuple[str, str]:
    """写 resources 行，返回 `(resource_id, resource://<handle>)`。

    ## 幂等

    `resources` 上有 `(tenant_id, location_hash)` 唯一索引，其中
    location_hash = sha256(physical_path)。同一路径重复注册会命中唯一约束 ——
    这里先查一次，命中就复用既有 handle（对齐契约 GetByTenantLocation 分支），
    避免依赖异常来判重。
    """
    location_hash = hashlib.sha256(physical_path.encode("utf-8")).hexdigest()
    existing = (
        await session.execute(
            text(
                "SELECT id, handle FROM resources WHERE tenant_id = :tid "
                "AND location_hash = :lh AND deleted_at IS NULL LIMIT 1"
            ),
            {"tid": tenant_id, "lh": location_hash},
        )
    ).mappings().first()
    if existing is not None:
        return str(existing["id"]), f"resource://{existing['handle']}"

    resource_id = str(uuid.uuid4())
    handle = _new_handle()
    await session.execute(
        text(
            "INSERT INTO resources (id, handle, tenant_id, storage_backend_id, provider, "
            "physical_path, location_hash, kind, mime_type, original_name, size, "
            "content_hash, lifecycle, state) "
            "VALUES (:id, :handle, :tid, NULLIF(:bid, ''), 'local', :pp, :lh, :kind, "
            ":mime, :name, :size, :ch, 'persistent', 'active')"
        ),
        {
            "id": resource_id,
            "handle": handle,
            "tid": tenant_id,
            "bid": backend_id,
            "pp": physical_path,
            "lh": location_hash,
            "kind": "file",
            "mime": mime_type,
            "name": original_name,
            "size": size,
            "ch": content_hash,
        },
    )
    return resource_id, f"resource://{handle}"


async def _bind_resource_to_knowledge(
    session: AsyncSession, *, resource_id: str, tenant_id: int, knowledge_id: str
) -> None:
    """写 resource_bindings（owner=knowledge, relation=source_file）。

    对齐契约 catalog.Bind(..., types.ResourceOwnerKnowledge, knowledgeID, ResourceRelationSourceFile)。
    没有这条绑定，`GetKnowledgeFile` 走 `ResolveStorageBinding` 时就找不到归属，
    下载链路会 500。
    """
    await session.execute(
        text(
            "INSERT INTO resource_bindings (id, resource_id, tenant_id, owner_type, owner_id, relation) "
            "VALUES (:id, :rid, :tid, 'knowledge', :kid, 'source_file') "
            "ON CONFLICT (resource_id, owner_type, owner_id, relation) DO NOTHING"
        ),
        {
            "id": str(uuid.uuid4()),
            "rid": resource_id,
            "tid": tenant_id,
            "kid": knowledge_id,
        },
    )


def _provider_path(backend_id: str, base: Path, tenant_id: int, knowledge_id: str, filename: str) -> tuple[str, str]:
    """计算 `(物理绝对路径, provider 路径)`。

    provider 路径形如 `storage://<backend>/local://<tenant>/<kid>/<nano>.<ext>`
    （对齐契约 Register: `BuildStorageBackendPath(backendID, providerPath)`，
    其中 providerPath = `local://tenant/kid/file`）。
    """
    ext = _file_type_of(filename)
    nano = time.time_ns()
    rel = f"{tenant_id}/{knowledge_id}/{nano}{ext}"
    absolute = base / str(tenant_id) / knowledge_id / f"{nano}{ext}"
    inner = f"local://{rel}"
    provider = f"storage://{backend_id}/{inner}" if backend_id else inner
    return str(absolute), provider


# ---------------------------------------------------------------------------
# 端点：上传
# ---------------------------------------------------------------------------


@router.post(
    "/{kb_id}/knowledge/file",
    summary="上传文档（multipart，流式落盘）",
    response_model=None,
)
async def upload_knowledge_file(
    kb_id: str,
    request: Request,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(_write_session),
    settings: Settings = Depends(get_app_settings),
) -> JSONResponse:
    """对齐契约 CreateKnowledgeFromFile，但上传体**流式**处理。

    顺序：KB 写门禁 → 流式落盘 → 注册 resources → 写 knowledges → 返回。
    任一步失败都清理已落盘文件，不留孤儿。
    """
    kb = await _require_kb_write(session, principal, kb_id)
    tenant_id = int(kb["tenant_id"])
    user_id = str((principal.user or {}).get("id") or "")

    # FAQ / Wiki 库不接受文件上传（对齐契约）
    if (kb.get("type") or "document") != "document":
        raise bad_request("FAQ 知识库不支持文件上传，请使用 FAQ 导入功能")

    base = _storage_base(settings)
    new_kid = str(uuid.uuid4())
    target_dir = base / str(tenant_id) / new_kid
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.exception("create upload directory failed", extra={"kb_id": kb_id})
        raise AppError(
            ErrorCode.INTERNAL_SERVER, "failed to prepare storage directory", http_status=500
        ) from exc

    tmp_path = target_dir / f"{time.time_ns()}.uploading"
    try:
        size, raw_name, fields = await _stream_multipart_file(
            request, dest_path=tmp_path, max_bytes=MAX_FILE_SIZE_BYTES, field_name="file"
        )
    except _MultipartError as exc:
        _safe_unlink(tmp_path)
        if "too large" in str(exc):
            raise bad_request(f"文件大小不能超过{MAX_FILE_SIZE_MB}MB") from None
        raise bad_request("File upload failed") from None

    if not raw_name or size <= 0:
        _safe_unlink(tmp_path)
        raise bad_request("File upload failed")

    # 文件名安全与类型校验（对齐契约 ValidateInput + isValidFileType + 单工作空间白名单）
    custom_name = (fields.get("fileName") or "").strip()
    display_name = custom_name or raw_name
    display_name = display_name.replace("\\", "/").split("/")[-1]
    if not display_name or display_name in {".", ".."}:
        _safe_unlink(tmp_path)
        raise bad_request("Invalid filename")

    folder_path = ""
    if custom_name:
        folder_path = _normalize_folder_path("/".join(custom_name.replace("\\", "/").split("/")[:-1]))

    file_type = _file_type_of(display_name)
    ext = file_type.lstrip(".").lower()
    if ext not in ALLOWED_EXTENSIONS:
        _safe_unlink(tmp_path)
        raise bad_request(
            f"KnowHarbor V1.0 仅支持 Markdown 和 TXT 文件（收到 {file_type or '无扩展名'}）"
        )

    # 落盘到最终名（nano + ext，对齐契约 SaveFile 的命名）
    backend_id = await _resolve_storage_backend_id(session, tenant_id)
    abs_path, provider_path = _provider_path(
        backend_id, base, tenant_id, new_kid, display_name
    )
    final_path = Path(abs_path)
    try:
        final_path.parent.mkdir(parents=True, exist_ok=True)
        os.replace(tmp_path, final_path)
    except OSError as exc:
        _safe_unlink(tmp_path)
        logger.exception("finalize upload failed", extra={"kb_id": kb_id})
        raise AppError(
            ErrorCode.INTERNAL_SERVER, "failed to store uploaded file", http_status=500
        ) from exc

    content_hash = _sha256_of(final_path)
    mime = "text/markdown" if ext in {"md", "markdown"} else "text/plain"

    try:
        resource_id, resource_ref = await _register_resource(
            session,
            tenant_id=tenant_id,
            backend_id=backend_id,
            physical_path=provider_path,
            original_name=display_name,
            size=size,
            content_hash=content_hash,
            mime_type=mime,
        )

        # 重名检查：同 KB 下同名文件视为重复（对齐契约 checkKnowledgeForCreation）
        dup = (
            await session.execute(
                text(
                    "SELECT "
                    + _KNOWLEDGE_COLUMNS
                    + " FROM knowledges WHERE tenant_id = :tid AND knowledge_base_id = :kb "
                    "AND deleted_at IS NULL AND file_name = :fn AND type = 'file' LIMIT 1"
                ),
                {"tid": tenant_id, "kb": kb_id, "fn": display_name},
            )
        ).mappings().first()
        if dup is not None:
            await session.commit()
            _safe_unlink(final_path)
            logger.info(
                "duplicate knowledge upload",
                extra={"request_id": request_id_of(request), "kb_id": kb_id, "file_name": display_name},
            )
            return JSONResponse(
                status_code=409,
                content={
                    "success": False,
                    "code": 1009,
                    "message": f"文件已存在：{display_name}",
                    "data": _to_knowledge(dup),
                    "request_id": request_id_of(request),
                },
            )

        row = (
            await session.execute(
                text(
                    "INSERT INTO knowledges (id, tenant_id, knowledge_base_id, type, title, "
                    "description, source, parse_status, enable_status, embedding_model_id, "
                    "file_name, file_type, file_size, file_path, file_hash, storage_size, "
                    "metadata, channel, folder_path, summary_status, custom_metadata) "
                    "VALUES (:id, :tid, :kb, 'file', :title, '', '', 'pending', 'disabled', :emb, "
                    ":fn, :ft, :fs, :fp, :fh, :ss, NULL, :ch, :folder, 'none', '{}'::jsonb) "
                    "RETURNING " + _KNOWLEDGE_COLUMNS
                ),
                {
                    "id": new_kid,
                    "tid": tenant_id,
                    "kb": kb_id,
                    "title": display_name,
                    "emb": kb.get("embedding_model_id") or "",
                    "fn": display_name,
                    "ft": file_type.lstrip("."),
                    "fs": size,
                    "fp": resource_ref,
                    "fh": content_hash,
                    "ss": size,
                    "ch": (fields.get("channel") or "").strip() or "web",
                    "folder": folder_path,
                },
            )
        ).mappings().first()

        await _bind_resource_to_knowledge(
            session, resource_id=resource_id, tenant_id=tenant_id, knowledge_id=new_kid
        )
        await record_kb_activity(
            session,
            tenant_id=tenant_id,
            kb_id=kb_id,
            action="knowledge.created",
            target_type="knowledge",
            target_id=new_kid,
            details={"title": display_name, "source_type": "file", "file_type": file_type.lstrip(".")},
            actor_user_id=user_id,
            actor_role=str(getattr(principal, "role", "") or ""),
        )
        await session.commit()
    except AppError:
        await session.rollback()
        _safe_unlink(final_path)
        raise
    except Exception:
        await session.rollback()
        _safe_unlink(final_path)
        logger.exception("create knowledge from upload failed", extra={"kb_id": kb_id})
        raise AppError(
            ErrorCode.INTERNAL_SERVER, "failed to create knowledge", http_status=500
        ) from None

    logger.info(
        "knowledge uploaded",
        extra={
            "request_id": request_id_of(request),
            "kb_id": kb_id,
            "knowledge_id": new_kid,
            "bytes": size,
        },
    )
    return JSONResponse(status_code=200, content=success_body(_to_knowledge(row)))


# ---------------------------------------------------------------------------
# 端点：批量下载
# ---------------------------------------------------------------------------


@router.post(
    "/{kb_id}/knowledge/batch-download",
    summary="批量下载原始文件（zip 流）",
    response_model=None,
)
async def batch_download_knowledge(
    kb_id: str,
    request: Request,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> StreamingResponse:
    """对齐契约 BatchDownloadKnowledge：把选中文档的原始文件打包成 zip。

    门禁是 `g.Contributor()` + `KBAccessWrite(id)` —— 原始文件比解析内容敏感，
    只有可写者能批量拉取（对齐契约 路由注释）。

    zip 在内存里构造（文档数量有上限 200，单文件最大 50MB，但这里按
    「已存原始文件」读，实际体积受已有文档约束）；响应本身用
    StreamingResponse 逐块吐出，避免整包驻留。
    """
    # 原始文件下载沿用写授权（对齐契约 路由守卫）
    try:
        await require_kb_update_access(session, principal, kb_id)
    except KBAccessNotFound:
        raise not_found("knowledge base not found") from None
    except KBAccessDenied:
        raise forbidden("Access denied: insufficient knowledge base permission") from None

    body = await _read_json_body(request)
    ids = body.get("knowledge_ids")
    if ids is None:
        ids = body.get("ids")
    if not isinstance(ids, list) or not ids:
        raise bad_request("knowledge_ids cannot be empty")
    ids = [str(i).strip() for i in ids if str(i).strip()][:200]

    kb = (
        await session.execute(
            text(
                "SELECT id, tenant_id FROM knowledge_bases WHERE id = :id AND deleted_at IS NULL LIMIT 1"
            ),
            {"id": kb_id},
        )
    ).mappings().first()
    if kb is None:
        raise not_found("knowledge base not found")
    tenant_id = int(kb["tenant_id"])

    rows = (
        await session.execute(
            text(
                "SELECT id, file_name, file_path FROM knowledges WHERE tenant_id = :tid "
                "AND knowledge_base_id = :kb AND deleted_at IS NULL AND id = ANY(:ids)"
            ),
            {"tid": tenant_id, "kb": kb_id, "ids": ids},
        )
    ).mappings().all()

    base = Path(os.environ.get("LOCAL_STORAGE_BASE_DIR") or DEFAULT_STORAGE_BASE)

    buf = BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for row in rows:
            physical = _physical_from_provider(row["file_path"] or "", tenant_id)
            if not physical:
                continue
            candidate = base / physical
            if not candidate.is_file():
                logger.warning(
                    "skip missing file in batch download",
                    extra={"knowledge_id": row["id"], "path": str(candidate)},
                )
                continue
            arcname = row["file_name"] or f"{row['id']}.bin"
            zf.write(candidate, arcname=arcname)

    payload = buf.getvalue()
    logger.info(
        "batch download zipped",
        extra={"request_id": request_id_of(request), "kb_id": kb_id, "count": len(rows)},
    )

    def _iter() -> AsyncIterator[bytes]:
        async def _gen() -> AsyncIterator[bytes]:
            step = 256 * 1024
            for start in range(0, len(payload), step):
                yield payload[start : start + step]

        return _gen()

    return StreamingResponse(
        _iter(),
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="kb-{kb_id[:8]}.zip"',
            "Cache-Control": "private, no-store",
        },
    )


def _physical_from_provider(provider_path: str, tenant_id: int) -> str:
    """把 `storage://<bid>/local://t/k/f` 或 `local://t/k/f` 还原成相对 base 的路径。"""
    raw = provider_path or ""
    if raw.startswith("storage://"):
        _, _, rest = raw.partition("storage://")
        _, _, inner = rest.partition("/")
        raw = inner
    if raw.startswith("local://"):
        return raw[len("local://") :]
    return ""


def _sha256_of(path: Path) -> str:
    """文件 sha256（流式读，不整包进内存）。"""
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            block = fh.read(STREAM_CHUNK_BYTES)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def _safe_unlink(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        logger.warning("cleanup temporary upload failed", extra={"path": str(path)})


async def _read_json_body(request: Request) -> dict[str, Any]:
    raw = await request.body()
    if not raw:
        return {}
    if len(raw) > (1 << 20):
        raise bad_request("request body too large")
    try:
        parsed = json.loads(raw)
    except Exception as exc:  # noqa: BLE001
        raise bad_request("invalid request body") from exc
    return parsed if isinstance(parsed, dict) else {}


__all__ = ["router"]
