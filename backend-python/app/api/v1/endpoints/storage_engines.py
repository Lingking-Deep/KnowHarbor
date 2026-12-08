"""存储引擎状态与解析引擎清单（阶段 B4）。

## 迁移范围

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | /api/v1/system/storage-engine-status | 8 个存储 provider 的 allowed / available 状态 |
| GET | /api/v1/system/parser-engines | 文档解析引擎清单及可用性 |

## 契约对齐依据

### storage-engine-status
对照 契约定义（GetStorageEngineStatus 及
activeBackendProviders / getMinioConfig / isMinioConfigured / isMinioEnvAvailable /
isCOSConfigured / isTOSConfigured / isS3Configured / isOSSConfigured /
isKS3Configured / isOBSConfigured / isTOSEnvAvailable / isOBSEnvAvailable）、
数据类型契约（StorageEngineConfig 及各 provider 子配置）、
`internal/storageallowlist`。

响应形态与其他业务端点**不同** —— 是 契约层的老式三件套：
`{"code": 0, "msg": "success", "data": {...}}`，没有 `success` 字段。
这里逐字段复刻，不做"顺手统一"，否则前端读 `res.code !== 0` 的分支会失效。

`data.engines[]` 的顺序是写死的 8 条（local/minio/cos/tos/s3/oss/ks3/obs），
不是遍历 map —— map 遍历顺序随机，会导致前端列表每次刷新重排。

`available` 的判定分两路：
1. 该租户在 `storage_backends` 里有 `status='active'` 的同名 provider 实例
   （activeBackendProviders，只看 provider 名，不看配置内容）；
2. 沿用的单例配置 `tenants.storage_engine_config` jsonb，或环境变量。
两路是 **OR** 关系，缺一路会让"只用新 UI 配过存储"的工作空间被误报为不可用。

各 provider 的 required 字段不一致（这是 契约层的既有语义，必须逐字照抄）：
- minio: endpoint + access_key_id + secret_access_key，且 mode 必须是 "remote"
  （mode="docker" 时走环境变量）
- cos: secret_id + secret_key + region + bucket_name
- tos: endpoint + region + access_key + secret_key + bucket_name
- s3: region + bucket_name + **access_key 与 secret_key 同时有或同时无**
  （`(a=="")==(b=="")`，允许匿名/实例角色，但不能只给一半）
- oss / ks3: endpoint + region + access_key + secret_key + bucket_name
- obs: 同上，且**另外** OR 上 OBS_* 环境变量

### parser-engines
对照 契约定义（ListParserEngines）与 docparser 的引擎注册表。

该端点依赖 Go 运行期 DocReader 的 gRPC 连通性与远端引擎探测
（`h.resolveDocReader` / `h.fetchRemoteEngines` / `docparser.ListAllEngines`）。
Python 侧没有 DocReader 客户端，也没有远端引擎探测能力，
**无法凭数据库还原 remote 引擎的真实可用性**。

因此本实现只输出 Python 侧能确证的部分：内置（builtin）与本地（simple）两个
in-process 引擎的静态清单，并如实标注 `connected` 的判定来源。
不伪造 anydoc / weknoracloud 等需要远端探测的引擎条目 —— 那些条目的
`available` / `unavailable_reason` 只能由真实探测得到，猜一个值会让
前端"解析引擎选择"下拉出现幽灵选项或隐藏真实可选项。
该缺口已记入 `remaining-endpoints.md`，不计入 E1 的 A 口径。
"""

from __future__ import annotations

import json
import os
from typing import Any

from fastapi import APIRouter, Depends
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.responses import success_body
from app.db.session import get_session
from app.middleware.auth import AuthPrincipal, get_principal

router = APIRouter(prefix="/system", tags=["系统"])

# 对齐 storageallowlist.supported 的声明顺序
_SUPPORTED_PROVIDERS = ("local", "minio", "cos", "tos", "s3", "oss", "ks3", "obs")

# 写死的 description（契约定义是硬编码中文字面量，不能"优化"成 i18n）
_ENGINE_DESCRIPTIONS: dict[str, str] = {
    "local": "本地文件系统存储，仅适合单机部署",
    "minio": "S3 兼容的自托管对象存储，适合内网和私有云部署",
    "cos": "腾讯云对象存储服务，适合公有云部署，支持 CDN 加速",
    "tos": "火山引擎对象存储服务，适合公有云部署",
    "s3": "AWS S3 与兼容对象存储服务，适合公有云与混合云部署",
    "oss": "阿里云对象存储服务，适合公有云部署，支持 S3 兼容协议",
    "ks3": "金山云对象存储服务，适合公有云部署",
    "obs": "华为云对象存储服务，适合公有云部署",
}

# 环境变量兜底所需的键（与 契约层的 isXxxEnvAvailable 逐字一致）
_MINIO_ENV = ("MINIO_ENDPOINT", "MINIO_ACCESS_KEY_ID", "MINIO_SECRET_ACCESS_KEY")
_TOS_ENV = ("TOS_ENDPOINT", "TOS_REGION", "TOS_ACCESS_KEY", "TOS_SECRET_KEY", "TOS_BUCKET_NAME")
_OBS_ENV = ("OBS_ENDPOINT", "OBS_REGION", "OBS_ACCESS_KEY", "OBS_SECRET_KEY", "OBS_BUCKET_NAME")


def _json_col(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except ValueError:
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _all_env_set(keys: tuple[str, ...]) -> bool:
    return all((os.getenv(k) or "") != "" for k in keys)


def _allowed_map() -> dict[str, bool]:
    """对齐 storageallowlist.AllowedMap（分隔符集合与大小写归一一致）。"""
    raw = (os.getenv("STORAGE_ALLOW_LIST") or "").strip()
    if not raw:
        return {p: True for p in _SUPPORTED_PROVIDERS}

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
    return {p: (p in wanted) for p in _SUPPORTED_PROVIDERS}


def _provider_configured(provider: str, legacy: dict[str, Any]) -> bool:
    """按 Go 各 isXxxConfigured 的 required 字段逐一判定。

    注意 s3 那条是"同为真或同为假"，不是"都非空" —— 照抄，别顺手"修正"。
    """
    conf = _dict(legacy.get(provider))

    if provider in ("cos",):
        return all(
            (conf.get(k) or "") != ""
            for k in ("secret_id", "secret_key", "region", "bucket_name")
        )
    if provider == "s3":
        access = (conf.get("access_key") or "") != ""
        secret = (conf.get("secret_key") or "") != ""
        return (
            (conf.get("region") or "") != ""
            and (conf.get("bucket_name") or "") != ""
            and access == secret
        )
    if provider == "tos":
        if all(
            (conf.get(k) or "") != ""
            for k in ("endpoint", "region", "access_key", "secret_key", "bucket_name")
        ):
            return True
        return _all_env_set(_TOS_ENV)
    if provider == "obs":
        if all(
            (conf.get(k) or "") != ""
            for k in ("endpoint", "region", "access_key", "secret_key", "bucket_name")
        ):
            return True
        return _all_env_set(_OBS_ENV)
    if provider in ("oss", "ks3"):
        return all(
            (conf.get(k) or "") != ""
            for k in ("endpoint", "region", "access_key", "secret_key", "bucket_name")
        )
    if provider == "minio":
        # getMinioConfig：mode 必须是 "remote" 才用租户配置，否则走环境变量
        mode = (conf.get("mode") or "")
        if mode == "remote":
            return all(
                (conf.get(k) or "") != ""
                for k in ("endpoint", "access_key_id", "secret_access_key")
            )
        return _all_env_set(_MINIO_ENV)
    return False


@router.get("/storage-engine-status", summary="存储引擎可用状态")
async def get_storage_engine_status(
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """对齐契约 GetStorageEngineStatus。

    响应刻意使用 契约层的老式 `{code, msg, data}` 形态而非统一信封 —— 见模块 docstring。
    """
    tenant_id = int(principal.tenant_id)

    tenant_row = (
        await session.execute(
            text(
                "SELECT storage_engine_config FROM tenants "
                "WHERE id = :tenant_id AND deleted_at IS NULL"
            ),
            {"tenant_id": tenant_id},
        )
    ).mappings().first()

    legacy = _json_col(tenant_row["storage_engine_config"]) if tenant_row else None
    legacy = legacy or {}

    # activeBackendProviders：只看 provider 名，只看 status='active'
    backend_rows = (
        await session.execute(
            text(
                "SELECT provider FROM storage_backends "
                "WHERE tenant_id = :tenant_id AND status = 'active' AND deleted_at IS NULL"
            ),
            {"tenant_id": tenant_id},
        )
    ).mappings().all()
    active_providers = {
        (r["provider"] or "").strip().lower() for r in backend_rows if r["provider"]
    }

    allowed = _allowed_map()
    minio_env_available = _all_env_set(_MINIO_ENV)

    def available(provider: str) -> bool:
        if provider == "local":
            # Go 硬编码 Available: true，与配置无关
            return True
        if provider == "minio" and minio_env_available:
            return True
        if provider in active_providers:
            return True
        return _provider_configured(provider, legacy)

    engines = [
        {
            "name": provider,
            "allowed": allowed[provider],
            "available": available(provider),
            "description": _ENGINE_DESCRIPTIONS[provider],
        }
        for provider in _SUPPORTED_PROVIDERS
    ]
    allowed_providers = [p for p in _SUPPORTED_PROVIDERS if allowed[p]]

    return {
        "code": 0,
        "msg": "success",
        "data": {
            "engines": engines,
            "allowed_providers": allowed_providers,
            "minio_env_available": minio_env_available,
        },
    }


# 内置引擎的静态能力清单 —— 来自 docparser 注册表的编译期常量。
# 这些值是引擎自身的声明能力，与运行期连通性无关，因此可以安全地静态复刻。
_BUILTIN_ENGINES: list[dict[str, Any]] = [
    {
        "name": "builtin",
        "description": "内置解析引擎",
        "file_types": [
            "bmp", "doc", "docx", "epub", "gif", "htm", "html", "jpeg", "jpg",
            "markdown", "md", "mhtml", "pdf", "png", "ppt", "pptx", "tiff",
            "webp", "xls", "xlsx", "xmind",
        ],
        "available": True,
        "unavailable_reason": "",
    },
    {
        "name": "simple",
        "description": "Simple format & image parsing (no external service required)",
        "file_types": [
            "md", "markdown", "txt", "csv", "json", "jpg", "jpeg", "png", "gif",
            "bmp", "tiff", "webp", "mp3", "wav", "m4a", "flac", "ogg",
        ],
        "available": True,
        "unavailable_reason": "",
    },
]


@router.get("/parser-engines", summary="解析引擎清单（仅 in-process 引擎）")
async def list_parser_engines(
    principal: AuthPrincipal = Depends(get_principal),
) -> dict[str, Any]:
    """对齐契约 ListParserEngines 的响应外壳，但只输出可确证的 in-process 引擎。

    见模块 docstring：远端引擎（anydoc / weknoracloud 等）的可用性只能由
    DocReader 真实探测得出，Python 侧不复刻。`connected` 恒为 false，
    因为 Python 进程没有 DocReader 连接 —— 这是事实陈述，不是占位默认值。
    """
    return {
        "code": 0,
        "msg": "success",
        "data": [dict(item) for item in _BUILTIN_ENGINES],
        "docreader_addr": "",
        "docreader_transport": "",
        "connected": False,
    }


__all__ = ["router"]
