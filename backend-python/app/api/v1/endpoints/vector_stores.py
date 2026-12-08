"""向量存储端点（读侧）—— 阶段 C1 能力补齐。

## 为什么由 Python 承担

`vector_stores` 是纯业务元数据表（引擎类型 + 连接配置 + 索引参数），
读它不需要检索驱动、不需要 embedding、不需要对象存储 —— 完全落在
AGENTS.md §2 允许 Python 承担的「业务管理」范围内。

契约侧当前部署对 `/vector-stores` 的注册状态依 coreOnly 而定；本模块的实现
与契约契约定义 的读侧逻辑逐字段对齐，因此无论
Go 是否注册都能独立成立。

## 两个必须保留的语义

### 1. env 存储是"虚拟行"

`RETRIEVE_DRIVER=postgres` 时 Go 不读 `vector_stores` 表就凭空造出一行
`__env_postgres__`（`types.BuildEnvVectorStores`）。这是让前端「系统默认」
选项能显示引擎名的机制。漏掉它，前端的选择器会少一个选项，
用户会以为没配置任何向量库。

env 行的特征：`tenant_id=0`、`source="env"`、`readonly=true`、
`created_at`/`updated_at` 是 Go 零值 `0001-01-01T00:00:00Z`。

### 2. 密钥必须脱敏

`connection_config.password` / `api_key` 在库里是 AES-GCM 密文，
但**密文也不能返回**——它是可解密的凭据。Go `MaskSensitiveFields`
把它们替换成固定占位符而不是删掉键：前端靠"值等于占位符"判断
"这是已保存的密码，不要覆盖"。

## 契约对齐依据

契约定义（ListStores / GetStore / ListStoreTypes）、
数据类型契约（VectorStore / ConnectionConfig /
IndexConfig / NewVectorStoreResponse / BuildEnvVectorStores /
MaskSensitiveFields / GetVectorStoreTypes）。
"""

from __future__ import annotations

import json
import os
from typing import Any

from fastapi import APIRouter, Depends
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import not_found
from app.core.gotime import go_time
from app.core.logging import get_logger
from app.db.session import get_session
from app.middleware.auth import AuthPrincipal, get_principal

logger = get_logger(__name__)

router = APIRouter(prefix="/vector-stores", tags=["向量存储"])

# 对齐契约 types.RedactedSecretPlaceholder
REDACTED = "<<redacted>>"

# Go 零值时间：env 虚拟行没有真实创建时间
_GO_ZERO_TIME = "0001-01-01T00:00:00Z"

# 敏感键：脱敏而非删除（前端靠占位符判断"已保存但不可见"）
_SENSITIVE_KEYS = ("password", "api_key")

# RETRIEVE_DRIVER -> engine_type 映射（对齐契约 RetrieverEngineType 常量）
_DRIVER_TO_ENGINE = {
    "postgres": "postgres",
    "sqlite": "sqlite",
    "elasticsearch_v8": "elasticsearch",
    "elasticsearch_v7": "elasticsearch",
    "opensearch": "opensearch",
    "qdrant": "qdrant",
    "milvus": "milvus",
    "weaviate": "weaviate",
    "doris": "doris",
    "tencent_vectordb": "tencent_vectordb",
}

# 各 driver 的 env 存储展示名（对齐契约 buildEnvStoreForDriver 的 Name 字段）
_ENV_STORE_NAMES = {
    "postgres": "PostgreSQL (pgvector + ParadeDB)",
    "sqlite": "SQLite",
    "elasticsearch_v8": "Elasticsearch v8",
    "elasticsearch_v7": "Elasticsearch v7",
    "opensearch": "OpenSearch",
    "qdrant": "Qdrant",
    "milvus": "Milvus",
    "weaviate": "Weaviate",
    "doris": "Doris",
    "tencent_vectordb": "Tencent VectorDB",
}


def _env_lookup(key: str) -> str:
    return os.environ.get(key, "") or ""


def _build_env_stores() -> list[dict[str, Any]]:
    """复刻契约 BuildEnvVectorStores：按 RETRIEVE_DRIVER 造虚拟行。

    只填各 driver 真正会用到的字段，且**保持 契约层的 omitempty 语义** ——
    空字符串 / 零值不输出键，否则前端表单会显示一堆空输入框。
    """
    driver_raw = _env_lookup("RETRIEVE_DRIVER")
    if not driver_raw:
        return []

    stores: list[dict[str, Any]] = []
    for raw in driver_raw.split(","):
        driver = raw.strip()
        if not driver:
            continue
        engine = _DRIVER_TO_ENGINE.get(driver)
        if engine is None:
            # 未知 driver 跳过（对齐契约：buildEnvStoreForDriver 返回 nil）
            continue

        conn: dict[str, Any] = {}
        index: dict[str, Any] = {}

        if driver in ("postgres", "sqlite"):
            # 这两个用默认连接（库内同实例），不需要用户填
            if driver == "postgres":
                conn["use_default_connection"] = True
        elif driver in ("elasticsearch_v8", "elasticsearch_v7"):
            for key, env_key in (("addr", "ELASTICSEARCH_ADDR"), ("username", "ELASTICSEARCH_USERNAME"),
                                 ("password", "ELASTICSEARCH_PASSWORD")):
                value = _env_lookup(env_key)
                if value:
                    conn[key] = value
            index_name = _env_lookup("ELASTICSEARCH_INDEX")
            if index_name:
                index["index_name"] = index_name
        elif driver == "opensearch":
            for key, env_key in (("addr", "OPENSEARCH_ADDR"), ("username", "OPENSEARCH_USERNAME"),
                                 ("password", "OPENSEARCH_PASSWORD")):
                value = _env_lookup(env_key)
                if value:
                    conn[key] = value
            if _env_lookup("OPENSEARCH_INSECURE_SKIP_VERIFY").lower() == "true":
                conn["insecure_skip_verify"] = True
            index_name = _env_lookup("OPENSEARCH_INDEX")
            if index_name:
                index["index_name"] = index_name
        elif driver == "qdrant":
            conn["host"] = _env_lookup("QDRANT_HOST") or "localhost"
            port_raw = _env_lookup("QDRANT_PORT")
            try:
                port = int(port_raw) if port_raw else 6334
            except ValueError:
                port = 6334
            conn["port"] = port
            api_key = _env_lookup("QDRANT_API_KEY")
            if api_key:
                conn["api_key"] = api_key
            # Go 约定：非空且不是 false/0 就开启 TLS
            tls_raw = _env_lookup("QDRANT_USE_TLS").strip().lower()
            if tls_raw and tls_raw not in ("false", "0"):
                conn["use_tls"] = True

        # env 行的密钥同样要脱敏（虽然来自环境变量，但仍是凭据）
        for key in _SENSITIVE_KEYS:
            if conn.get(key):
                conn[key] = REDACTED

        stores.append(
            {
                "id": f"__env_{driver}__",
                "tenant_id": 0,
                "name": _ENV_STORE_NAMES.get(driver, driver),
                "engine_type": engine,
                "connection_config": conn,
                "index_config": index,
                # Go 对 env 行不设时间，序列化出来就是零值
                "created_at": _GO_ZERO_TIME,
                "updated_at": _GO_ZERO_TIME,
                "deleted_at": None,
                "source": "env",
                "readonly": True,
            }
        )
    return stores


def _is_env_store_id(store_id: str) -> bool:
    """对齐契约 IsEnvStoreID：`__env_<driver>__` 形态。"""
    return store_id.startswith("__env_") and store_id.endswith("__")


def _jsonb(value: Any) -> dict[str, Any]:
    """json/jsonb 列归一为 dict（psycopg 通常已反序列化）。"""
    if value is None:
        return {}
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, dict) else {}
        except ValueError:
            return {}
    return {}


def _mask(conn: dict[str, Any]) -> dict[str, Any]:
    """对齐契约 MaskSensitiveFields：有值才替换成占位符，空值保持空。"""
    masked = dict(conn)
    for key in _SENSITIVE_KEYS:
        if masked.get(key):
            masked[key] = REDACTED
    return masked


def _to_response(row: Any) -> dict[str, Any]:
    """DB 行 -> VectorStoreResponse（source=user，readonly=false）。"""
    return {
        "id": row["id"],
        "tenant_id": int(row["tenant_id"] or 0),
        "name": row["name"],
        "engine_type": row["engine_type"],
        "connection_config": _mask(_jsonb(row["connection_config"])),
        "index_config": _jsonb(row["index_config"]),
        "created_at": go_time(row["created_at"]),
        "updated_at": go_time(row["updated_at"]),
        "deleted_at": None,
        "source": "user",
        "readonly": False,
    }


@router.get("", summary="向量存储列表（env + 用户）", response_model=None)
async def list_vector_stores(
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """对齐契约 ListStores。

    ## 顺序：env 在前，用户在后

    Go 是 `append(envStores, dbStores...)`。这个顺序有意义 —— 前端把第一项
    当作默认选中项，而「系统默认」应该排在用户自建库之前。
    """
    tenant_id = int(getattr(principal, "tenant_id", 0) or 0)
    if tenant_id <= 0:
        from app.core.exceptions import AppError, ErrorCode

        raise AppError(ErrorCode.UNAUTHORIZED, "unauthorized: workspace context missing", http_status=401)

    rows = (
        await session.execute(
            text(
                "SELECT id, tenant_id, name, engine_type, connection_config, index_config, "
                "created_at, updated_at FROM vector_stores "
                "WHERE tenant_id = :tid AND deleted_at IS NULL "
                "ORDER BY created_at DESC"
            ),
            {"tid": tenant_id},
        )
    ).mappings().all()

    data = _build_env_stores() + [_to_response(r) for r in rows]
    return {"success": True, "data": data}


@router.get("/types", summary="支持的向量引擎类型及其配置项", response_model=None)
async def list_vector_store_types() -> dict[str, Any]:
    """引擎类型元数据 —— 供前端「注册向量库」表单动态渲染。

    ## 为什么这份 schema 必须由后端提供

    契约层的注释写明了：前端不硬编码引擎字段列表，新增引擎是纯后端改动 ——
    字段描述会自己出现在这里，UI 代码不需要提到引擎名。把 schema 硬编码到
    前端会让"加一个向量引擎"变成前后端联动发布。

    ## 只描述本部署真正可用的引擎

    `RETRIEVE_DRIVER` 决定实际能连哪些引擎。全部列出会让用户能注册一个
    当前进程根本加载不了驱动的库，注册成功但检索时才发现不可用。
    这里按 `RETRIEVE_DRIVER` 过滤；未配置时返回全部（便于纯前端预览表单）。
    """
    driver_raw = _env_lookup("RETRIEVE_DRIVER")
    enabled = {d.strip() for d in driver_raw.split(",") if d.strip()} if driver_raw else set()

    def keep(drivers: tuple[str, ...]) -> bool:
        return not enabled or bool(enabled & set(drivers))

    schema: list[dict[str, Any]] = []

    if keep(("elasticsearch_v8", "elasticsearch_v7")):
        schema.append(
            {
                "type": "elasticsearch",
                "display_name": "Elasticsearch",
                "connection_fields": [
                    {"name": "addr", "type": "string", "required": True,
                     "default": "http://localhost:9200", "description": "URL"},
                    {"name": "username", "type": "string", "required": False,
                     "default": "elastic", "description": "Username"},
                    {"name": "password", "type": "string", "required": False,
                     "sensitive": True, "description": "Password"},
                ],
                "index_fields": [
                    {"name": "index_name", "type": "string", "required": False,
                     "default": "weknora", "description": "Index Name"},
                    {"name": "number_of_shards", "type": "number", "required": False,
                     "default": 4, "description": "Shards"},
                    {"name": "number_of_replicas", "type": "number", "required": False,
                     "default": 1, "description": "Replicas"},
                ],
            }
        )
    if keep(("qdrant",)):
        schema.append(
            {
                "type": "qdrant",
                "display_name": "Qdrant",
                "connection_fields": [
                    {"name": "host", "type": "string", "required": True,
                     "default": "localhost", "description": "Host"},
                    {"name": "port", "type": "number", "required": False,
                     "default": 6334, "description": "gRPC Port"},
                    {"name": "api_key", "type": "string", "required": False,
                     "sensitive": True, "description": "API Key"},
                    {"name": "use_tls", "type": "boolean", "required": False, "description": "Use TLS"},
                ],
                "index_fields": [
                    {"name": "collection_prefix", "type": "string", "required": False,
                     "default": "weknora", "description": "Collection Prefix"},
                    {"name": "shard_number", "type": "number", "required": False,
                     "description": "Shards per collection"},
                ],
            }
        )
    if keep(("opensearch",)):
        schema.append(
            {
                "type": "opensearch",
                "display_name": "OpenSearch",
                "connection_fields": [
                    {"name": "addr", "type": "string", "required": True,
                     "default": "http://localhost:9200", "description": "URL"},
                    {"name": "username", "type": "string", "required": False,
                     "description": "Username"},
                    {"name": "password", "type": "string", "required": False,
                     "sensitive": True, "description": "Password"},
                    {"name": "insecure_skip_verify", "type": "boolean", "required": False,
                     "description": "Skip TLS verification"},
                ],
            }
        )
    if keep(("postgres",)):
        schema.append(
            {
                "type": "postgres",
                "display_name": "PostgreSQL (pgvector + ParadeDB)",
                "connection_fields": [
                    {"name": "use_default_connection", "type": "boolean", "required": False,
                     "default": True, "description": "Use the deployment database"},
                ],
            }
        )
    if keep(("milvus",)):
        schema.append(
            {
                "type": "milvus",
                "display_name": "Milvus",
                "connection_fields": [
                    {"name": "addr", "type": "string", "required": True,
                     "default": "localhost:19530", "description": "Address"},
                    {"name": "username", "type": "string", "required": False, "description": "Username"},
                    {"name": "password", "type": "string", "required": False,
                     "sensitive": True, "description": "Password"},
                    {"name": "database", "type": "string", "required": False, "description": "Database"},
                ],
            }
        )
    if keep(("weaviate",)):
        schema.append(
            {
                "type": "weaviate",
                "display_name": "Weaviate",
                "connection_fields": [
                    {"name": "addr", "type": "string", "required": True,
                     "default": "http://localhost:8080", "description": "URL"},
                    {"name": "api_key", "type": "string", "required": False,
                     "sensitive": True, "description": "API Key"},
                ],
            }
        )

    return {"success": True, "data": schema}


@router.get("/{store_id}", summary="向量存储详情", response_model=None)
async def get_vector_store(
    store_id: str,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """对齐契约 GetStore（支持 env 虚拟行与 DB 行两种 id）。"""
    tenant_id = int(getattr(principal, "tenant_id", 0) or 0)

    if _is_env_store_id(store_id):
        for store in _build_env_stores():
            if store["id"] == store_id:
                return {"success": True, "data": store}
        raise not_found("vector store not found")

    row = (
        await session.execute(
            text(
                "SELECT id, tenant_id, name, engine_type, connection_config, index_config, "
                "created_at, updated_at FROM vector_stores "
                "WHERE id = :id AND tenant_id = :tid AND deleted_at IS NULL LIMIT 1"
            ),
            {"id": store_id, "tid": tenant_id},
        )
    ).mappings().first()
    if row is None:
        raise not_found("vector store not found")

    return {"success": True, "data": _to_response(row)}


__all__ = ["router"]
