"""存储后端只读端点（阶段 B4）。

## 迁移范围

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | /api/v1/storage-backends | 当前工作空间的存储后端实例列表 |
| GET | /api/v1/storage-backends/{id} | 单个存储后端实例详情 |
| GET | /api/v1/storage-backends/types | 平台内置支持的 provider 名单 |

写操作（POST / PUT / DELETE / 连通性测试）仍由 Go 处理，本模块不注册写路由。

## 契约对齐依据

对照 契约定义（List / Get / Types）、
契约定义（List / GetByID）、
数据类型契约（StorageBackend / NewStorageBackendResponse /
MaskSensitiveFields / RedactedSecretPlaceholder）、
契约定义（Supported / AllowedList）、
路由契约（`RegisterStorageBackendRoutes`）。

- 门禁：全部 `g.Viewer()` —— 只读端点对 viewer 开放；
- `List` 响应：`{"success": true, "data": [...], "default_storage_backend_id": <id|null>}`
  —— 注意 `default_storage_backend_id` 与 `data` **同级**，不是嵌在 data 里；
- `Get` 响应：`{"success": true, "data": {...}}`；
- `Types` 响应：`{"success": true, "data": ["local", ...]}`，且**经过 STORAGE_ALLOW_LIST 过滤**
  （不是 Supported() 全量）。

## 三条必须照抄的易错点

1. **软删除过滤**：Go 用 GORM 的 `Find(&backends)`，模型 `StorageBackend` 带
   `DeletedAt gorm.DeletedAt`，因此自动附加 `deleted_at IS NULL`。Python 用原生 SQL
   **必须显式写出来**，否则会把已删除的后端当成有效实例返回。
2. **排序**：`Order("created_at DESC")` —— 与默认升序相反，必须显式 DESC。
   实测该部署第一条返回 `updated_at = 2026-12-05T18:17:17Z` 的 `System LOCAL`，
   正是 created_at 最新的一条，可作为回归对照。
3. **密钥脱敏**：`NewStorageBackendResponse` 把 `config.access_key_id` /
   `config.secret_access_key` 替换为 `"***"`（`RedactedSecretPlaceholder`），
   但**只在字段原本非空时替换**；原本为空则保持空串。脱敏必须逐字段判断，
   不能无条件写 `"***"`，否则会凭空"变出"一个密钥占位。

## 未知字段的处理

`StorageBackend.Config` 是固定的 13 字段结构体（非 map），JSON 反序列化时
未知键被丢弃。Python 侧从 jsonb 读出的 dict 可能含历史遗留键，必须按
`StorageBackendConfig` 的字段白名单投影，否则会多输出字段，破坏前端严格比较。
"""

from __future__ import annotations

import json
import os
from typing import Any

from fastapi import APIRouter, Depends
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import not_found
from app.core.responses import success_body
from app.db.session import get_session
from app.middleware.auth import AuthPrincipal, get_principal

router = APIRouter(prefix="/storage-backends", tags=["存储后端"])

# 对齐 types.RedactedSecretPlaceholder
_REDACTED = "***"

# 对齐 storageallowlist.supported 的声明顺序（不是字典序）
_SUPPORTED_PROVIDERS = ("local", "minio", "cos", "tos", "s3", "oss", "ks3", "obs")

# 对齐 types.StorageBackendConfig 的字段白名单与顺序
_CONFIG_FIELDS = (
    "mode",
    "endpoint",
    "region",
    "access_key_id",
    "secret_access_key",
    "bucket_name",
    "path_prefix",
    "app_id",
    "use_ssl",
    "force_path_style",
    "use_temp_bucket",
    "temp_bucket_name",
    "temp_region",
)

# StorageBackendConfig 里带 omitempty 的字段（空值时不输出）
_CONFIG_OMITEMPTY = frozenset(_CONFIG_FIELDS)

_STORAGE_BACKEND_COLUMNS = """
    id, tenant_id, name, provider, config, source, status, legacy_alias,
    created_at, updated_at, deleted_at
"""


def _json_col(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return None


def _iso(value: Any) -> str | None:
    """时间序列化。

    `storage_backends.created_at/updated_at/deleted_at` 是 **timestamp without
    time zone**（见 `\\d storage_backends`）。psycopg 返回的是 naive datetime，
    直接 isoformat 会得到 `2026-11-29T06:01:17.177588` —— 少了 `Z`。
    契约侧的 `time.Time` 由驱动按 UTC 装载，JSON 编码为 RFC3339 带 `Z`
    （实测 Go 输出 `2026-11-29T06:01:17.177588Z`）。
    为了让两侧逐字符一致，naive 值必须显式按 UTC 补 `Z`。
    """
    if value is None:
        return None
    try:
        text = value.isoformat()
    except AttributeError:
        return str(value)
    if value.tzinfo is None:
        return f"{text}Z"
    return text.replace("+00:00", "Z")


def _mask_config(raw: Any) -> dict[str, Any]:
    """对齐 StorageBackendConfig.MaskSensitiveFields + 结构体字段白名单。

    两个语义都必须复刻：
    - 只输出白名单字段（结构体没有的键在 JSON 反序列化时就被丢弃了）；
    - `access_key_id` / `secret_access_key` **非空才**替换为 "***"。
    另外这些字段都带 `omitempty`，空串/零值必须整个键消失。
    """
    source = raw if isinstance(raw, dict) else {}
    out: dict[str, Any] = {}
    for key in _CONFIG_FIELDS:
        if key not in source:
            continue
        value = source[key]
        if key in ("access_key_id", "secret_access_key"):
            # 非空才脱敏；空值走下面的 omitempty 分支被省略
            if isinstance(value, str) and value != "":
                out[key] = _REDACTED
            continue
        if key in ("use_ssl", "force_path_style", "use_temp_bucket"):
            # bool 带 omitempty：false 时省略
            if bool(value):
                out[key] = True
            continue
        if isinstance(value, str):
            if value != "":
                out[key] = value
            continue
        if value is not None:
            out[key] = value
    return out


def _to_storage_backend(row: Any) -> dict[str, Any]:
    """对齐 types.StorageBackend 的 JSON 形态（脱敏后）。"""
    return {
        "id": row["id"],
        "tenant_id": int(row["tenant_id"]),
        "name": row["name"],
        "provider": row["provider"],
        "config": _mask_config(_json_col(row["config"])),
        "source": row["source"],
        "status": row["status"],
        "legacy_alias": bool(row["legacy_alias"]),
        "created_at": _iso(row["created_at"]),
        "updated_at": _iso(row["updated_at"]),
        "deleted_at": _iso(row["deleted_at"]),
    }


def _allowed_providers() -> list[str]:
    """对齐 storageallowlist.AllowedList：按 STORAGE_ALLOW_LIST 过滤。

    分隔符集合与契约一致（逗号/分号/竖线/换行/制表/空格），
    大小写归一后只接受已知 provider，其它忽略。
    """
    raw = (os.getenv("STORAGE_ALLOW_LIST") or "").strip()
    if not raw:
        return list(_SUPPORTED_PROVIDERS)

    tokens: list[str] = []
    current = ""
    for ch in raw:
        if ch in ",;|\n\t ":
            if current:
                tokens.append(current)
                current = ""
            continue
        current += ch
    if current:
        tokens.append(current)

    wanted = {t.strip().lower() for t in tokens if t.strip()}
    return [p for p in _SUPPORTED_PROVIDERS if p in wanted]


@router.get("", summary="存储后端实例列表")
async def list_storage_backends(
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """对齐契约 StorageBackendHandler.List。

    `default_storage_backend_id` 来自 tenants 表的同名可空列，
    与后端列表**同级**返回；tenant 行缺失时 Go 给 null，这里同样给 null。
    """
    tenant_id = int(principal.tenant_id)

    rows = (
        await session.execute(
            text(
                f"SELECT {_STORAGE_BACKEND_COLUMNS} FROM storage_backends "
                "WHERE tenant_id = :tenant_id AND deleted_at IS NULL "
                "ORDER BY created_at DESC"
            ),
            {"tenant_id": tenant_id},
        )
    ).mappings().all()

    default_row = (
        await session.execute(
            text(
                "SELECT default_storage_backend_id FROM tenants "
                "WHERE id = :tenant_id AND deleted_at IS NULL"
            ),
            {"tenant_id": tenant_id},
        )
    ).mappings().first()

    default_id: str | None = None
    if default_row is not None:
        raw_default = default_row["default_storage_backend_id"]
        default_id = str(raw_default) if raw_default else None

    data = [_to_storage_backend(r) for r in rows]
    # Go 用 gin.H 平铺，default_storage_backend_id 与 success/data 同级
    body = success_body(data)
    body["default_storage_backend_id"] = default_id
    return body


@router.get("/types", summary="平台支持的存储 provider 名单")
async def list_storage_backend_types(
    principal: AuthPrincipal = Depends(get_principal),
) -> dict[str, Any]:
    """对齐契约 StorageBackendHandler.Types（经 STORAGE_ALLOW_LIST 过滤）。

    该路由必须注册在 `/{backend_id}` **之前** —— 否则 "types" 会被当成 id。
    """
    return success_body(_allowed_providers())


@router.get("/{backend_id}", summary="存储后端实例详情")
async def get_storage_backend(
    backend_id: str,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """对齐契约 StorageBackendHandler.Get：租户内查不到即 404（不区分跨租户）。"""
    row = (
        await session.execute(
            text(
                f"SELECT {_STORAGE_BACKEND_COLUMNS} FROM storage_backends "
                "WHERE tenant_id = :tenant_id AND id = :id AND deleted_at IS NULL"
            ),
            {"tenant_id": int(principal.tenant_id), "id": backend_id},
        )
    ).mappings().first()

    if row is None:
        raise not_found("storage backend not found")

    return success_body(_to_storage_backend(row))


__all__ = ["router"]
