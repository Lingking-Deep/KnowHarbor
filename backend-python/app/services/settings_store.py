# -*- coding: utf-8 -*-
"""设置中心存储层（SETTINGS_FULL_TASK §3）。

职责
----
1. **幂等建表**：只做 `CREATE TABLE IF NOT EXISTS` / `ALTER TABLE ADD COLUMN IF NOT EXISTS`，
   绝不 DROP / TRUNCATE / 重建（铁律 7）。
2. **键值读写**：所有设置项落在既有 `system_settings` 表（key/value 文本，value 存 JSON），
   不新增"每项一列"的宽表，避免再造一套配置模型。
3. **解析引擎目录**：新增 `settings_parsers` 表，支撑增 / 删 / 改 / 启停 / 设默认。
4. **平台 API Key**：新增 `settings_api_keys` 表，**只存 sha256 哈希 + 前缀 + 后四位**，
   明文仅在创建响应里出现一次（铁律 8）。

为什么设置项用 JSON 存在 `system_settings`
------------------------------------------
`system_settings` 已被 `auth_service`（注册模式 / 密码复杂度）、`kb_images`（图库策略）
共用，写入格式为「JSON 文本」。设置中心沿用同一约定，`auth_service._setting_str`
能直接解析出 `"self_serve"` 这类 JSON 字符串，因此注册模式联动无需改认证代码。
"""

from __future__ import annotations

import hashlib
import json
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

# --------------------------------------------------------------------------- 键名
KEY_GENERAL = "ui.general"
KEY_DEFAULTS = "settings.defaults"
KEY_VECTOR = "settings.vector"
KEY_RERANK = "settings.rerank"
KEY_VISION = "settings.vision"
KEY_SYSTEM = "settings.system"
KEY_PARSER_DEFAULT = "parser.default"

# 与 auth_service 共用的三个键（注册模式 / 密码复杂度 / 自助建空间）
KEY_AUTH_REGISTRATION_MODE = "auth.registration_mode"
KEY_AUTH_COMPLEX_PASSWORD = "auth.complex_password_enabled"
KEY_TENANT_SELF_SERVICE = "tenant.self_service_creation_enabled"

# --------------------------------------------------------------------- 常规设置选项
GENERAL_DEFAULT: dict[str, str] = {
    "language": "zh-CN",
    "theme": "dark",
    "font_family": "system",
    "font_size": "normal",
}

GENERAL_OPTIONS: dict[str, list[dict[str, str]]] = {
    "language": [
        {"value": "zh-CN", "label": "简体中文"},
        {"value": "en-US", "label": "English"},
        {"value": "system", "label": "跟随系统"},
    ],
    "theme": [
        {"value": "light", "label": "浅色"},
        {"value": "dark", "label": "深色"},
        {"value": "system", "label": "跟随系统"},
    ],
    "font_family": [
        {"value": "system", "label": "系统默认"},
        {"value": "microsoft-yahei", "label": "微软雅黑"},
        {"value": "pingfang", "label": "苹方"},
    ],
    "font_size": [
        {"value": "small", "label": "小"},
        {"value": "normal", "label": "正常"},
        {"value": "large", "label": "大"},
    ],
}

# ------------------------------------------------------------------- 各段默认值
MODEL_TYPES = ("chat", "embedding", "rerank", "vision")

DEFAULTS_DEFAULT: dict[str, Any] = {
    "chat": None,
    "embedding": None,
    "rerank": None,
    "vision": None,
    "parser": None,
}

VECTOR_DEFAULT: dict[str, Any] = {
    "engine": "postgresql",
    "collection": "chunks",
    "dim": 1024,
    "metric": "cosine",
}

RERANK_DEFAULT: dict[str, Any] = {
    "enabled": False,
    "model": "",
    "recall_top_n": 10,
    "final_top_k": 5,
}

VISION_DEFAULT: dict[str, Any] = {
    "model": "",
    "provider": "",
    "forbidden_families": [],
}

SYSTEM_DEFAULT: dict[str, Any] = {
    "registration_mode": "self_serve",
    "complex_password_enabled": True,
    "self_service_creation_enabled": True,
    # 注册后如何初始化空间：
    #   create_personal → 自动创建个人空间并授予 Owner
    #   tenantless      → 只建账户，等邀请或自己建
    #   none            → 不创建任何空间
    "space_strategy": "create_personal",
    # 新空间默认存储配额（GB）。0 = 不限（本部署默认，不对空间施加容量上限）。
    "space_quota": 0,
    "default_role": "contributor",
}

# space_quota 的取值范围：0 表示不限，正数为 GB 上限。
SPACE_QUOTA_UNLIMITED = 0
SPACE_QUOTA_MAX_GB = 100000

SPACE_STRATEGIES = ("create_personal", "tenantless", "none")

REGISTRATION_MODES = ("self_serve", "invite_only", "closed")
MEMBER_ROLES = ("owner", "admin", "contributor", "viewer")

# --------------------------------------------------------------- 解析引擎内置实现
# 只有这三个实现名是"真的有代码"的；新增引擎时 `impl` 必须落在这里，否则解析阶段
# 会明确报「引擎实现不存在」，而不是静默降级成别的引擎（§3.7.1 防造假）。
PARSER_IMPLS = ("simple", "python-docx", "markitdown")

_SEED_PARSERS: list[dict[str, Any]] = [
    {
        "id": "simple",
        "label": "Simple 纯文本",
        "description": "直接读取纯文本，去掉 Markdown 标记；docx/pdf 只取正文段落。",
        "priority": 10,
        "is_default": True,
    },
    {
        "id": "markitdown",
        "label": "MarkItDown（Markdown）",
        "description": "转换为 Markdown，保留标题 # 与列表 - 标记，适合结构化资料。",
        "priority": 20,
        "is_default": False,
    },
]

_schema_ready = False


async def ensure_schema(session: AsyncSession) -> None:
    """幂等建表 / 加列。

    每次进程内只跑一次；DDL 本身是 `IF NOT EXISTS`，所以即使并发也安全。
    """
    global _schema_ready
    if _schema_ready:
        return

    # chunks.embedding：§3.7.1 要求把向量存在行内 jsonb，不装 pgvector
    await session.execute(text("ALTER TABLE chunks ADD COLUMN IF NOT EXISTS embedding jsonb"))

    await session.execute(
        text(
            "CREATE TABLE IF NOT EXISTS settings_parsers ("
            "  id varchar(64) PRIMARY KEY,"
            "  label varchar(128) NOT NULL DEFAULT '',"
            "  description text NOT NULL DEFAULT '',"
            "  enabled boolean NOT NULL DEFAULT true,"
            "  priority integer NOT NULL DEFAULT 100,"
            "  is_default boolean NOT NULL DEFAULT false,"
            "  created_at timestamptz NOT NULL DEFAULT now(),"
            "  updated_at timestamptz NOT NULL DEFAULT now()"
            ")"
        )
    )

    await session.execute(
        text(
            "CREATE TABLE IF NOT EXISTS settings_api_keys ("
            "  id varchar(64) PRIMARY KEY,"
            "  tenant_id integer NOT NULL,"
            "  name varchar(128) NOT NULL DEFAULT '',"
            "  prefix varchar(16) NOT NULL DEFAULT 'kh_',"
            "  last4 varchar(4) NOT NULL DEFAULT '',"
            "  key_hash varchar(128) NOT NULL,"
            "  scopes text[] NOT NULL DEFAULT '{}',"
            "  expires_at timestamptz NULL,"
            "  last_used_at timestamptz NULL,"
            "  revoked_at timestamptz NULL,"
            "  created_by varchar(64) NOT NULL DEFAULT '',"
            "  created_at timestamptz NOT NULL DEFAULT now()"
            ")"
        )
    )

    # 种子引擎：只在表为空时插入，绝不覆盖用户后来的修改
    for item in _SEED_PARSERS:
        await session.execute(
            text(
                "INSERT INTO settings_parsers (id, label, description, enabled, priority, is_default) "
                "VALUES (:id, :label, :description, true, :priority, :is_default) "
                "ON CONFLICT (id) DO NOTHING"
            ),
            item,
        )

    await session.commit()
    _schema_ready = True


# --------------------------------------------------------------------- 键值读写
async def read_json(session: AsyncSession, key: str, default: Any) -> Any:
    """读 JSON 设置；缺失 / 脏数据一律回落默认值（不让页面因脏值崩掉）。"""
    try:
        row = (
            await session.execute(
                text("SELECT value FROM system_settings WHERE key = :k LIMIT 1"), {"k": key}
            )
        ).first()
    except Exception:
        return json.loads(json.dumps(default))
    if not row or row[0] is None:
        return json.loads(json.dumps(default))
    raw = row[0]
    if isinstance(raw, (dict, list, bool, int, float)):
        return raw
    try:
        return json.loads(str(raw))
    except Exception:
        return json.loads(json.dumps(default))


async def write_json(session: AsyncSession, key: str, value: Any) -> None:
    payload = json.dumps(value, ensure_ascii=False)
    await session.execute(
        text(
            "INSERT INTO system_settings (key, value, value_type, updated_at) "
            "VALUES (:k, :v, 'json', now()) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()"
        ),
        {"k": key, "v": payload},
    )


async def write_raw(session: AsyncSession, key: str, value: str) -> None:
    """写**裸文本**设置（不加 JSON 引号）。

    为什么需要它：`auth_service._setting_str` 直接读原始文本，若把 `self_serve`
    存成 `"self_serve"`（带引号），`/auth/config` 会返回带引号的值，注册模式联动
    就假了。所以与认证共用的三个键必须用裸文本写入。
    """
    await session.execute(
        text(
            "INSERT INTO system_settings (key, value, value_type, updated_at) "
            "VALUES (:k, :v, 'string', now()) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, value_type = 'string', "
            "updated_at = now()"
        ),
        {"k": key, "v": value},
    )


async def merged(session: AsyncSession, key: str, default: dict[str, Any]) -> dict[str, Any]:
    """默认值 + 已存值合并（只取默认值里存在的键，避免脏键泄漏到接口）。"""
    data = dict(default)
    stored = await read_json(session, key, {})
    if isinstance(stored, dict):
        data.update({k: v for k, v in stored.items() if k in default})
    return data


def clamp_int(value: Any, low: int, high: int, fallback: int) -> int:
    try:
        num = int(value)
    except (TypeError, ValueError):
        return fallback
    return max(low, min(high, num))


# ----------------------------------------------------------------- 解析引擎目录
async def list_parsers(session: AsyncSession) -> list[dict[str, Any]]:
    await ensure_schema(session)
    rows = (
        await session.execute(
            text(
                "SELECT id, label, description, enabled, priority, is_default "
                "FROM settings_parsers ORDER BY priority ASC, id ASC"
            )
        )
    ).mappings().all()
    return [dict(r) for r in rows]


async def default_parser(session: AsyncSession) -> dict[str, Any] | None:
    """当前默认引擎：`is_default=true` 且启用的那条；都不可用时回落第一条启用的。"""
    items = await list_parsers(session)
    for item in items:
        if item["is_default"] and item["enabled"]:
            return item
    for item in items:
        if item["enabled"]:
            return item
    return None


async def set_default_parser(session: AsyncSession, parser_id: str) -> None:
    await session.execute(text("UPDATE settings_parsers SET is_default = false, updated_at = now()"))
    await session.execute(
        text(
            "UPDATE settings_parsers SET is_default = true, enabled = true, updated_at = now() "
            "WHERE id = :id"
        ),
        {"id": parser_id},
    )
    # 兼容旧键：A-19 旧实现读 parser.default
    await write_json(session, KEY_PARSER_DEFAULT, parser_id)


async def embedding_target(session: AsyncSession) -> tuple[str | None, int, str]:
    """解析「默认 Embedding」→ `(模型名, 维度, 来源标记)`。

    为什么需要它：`settings.defaults.embedding` 原来只是落库，`embed_texts` 固定用
    `text-embedding-v3`，等于这个设置项没被任何代码消费。这里把
    `defaults.embedding → models.name` 解析出来，供上传入库与检索查询向量共用。

    维度优先级：models.parameters.dim > settings.vector.dim > 1024。
    解析不到模型名时返回 `None`，调用方回落 `embedding_service.DEFAULT_MODEL`。
    """
    name: str | None = None
    dim: int | None = None
    source = "fallback"
    try:
        cfg = await merged(session, KEY_DEFAULTS, DEFAULTS_DEFAULT)
        model_id = cfg.get("embedding")
        if model_id:
            row = (
                await session.execute(
                    text(
                        "SELECT name, parameters FROM models "
                        "WHERE id = :id AND deleted_at IS NULL LIMIT 1"
                    ),
                    {"id": str(model_id)},
                )
            ).mappings().first()
            if row and row["name"]:
                name = str(row["name"])
                source = f"defaults:{model_id}"
                params = row["parameters"] if isinstance(row["parameters"], dict) else {}
                if params.get("dim"):
                    dim = int(params["dim"])
                elif isinstance(params.get("embedding_parameters"), dict):
                    dim = params["embedding_parameters"].get("dimensions")
    except Exception:
        pass
    if dim is None:
        try:
            vector = await merged(session, KEY_VECTOR, VECTOR_DEFAULT)
            dim = int(vector.get("dim") or 0) or None
        except Exception:
            dim = None
    return name, int(dim or 1024), source


# ----------------------------------------------------------------- 平台 API Key
def _hash_key(plain: str) -> str:
    """API Key 只存哈希：sha256(plain)。数据库泄露也拿不到明文。"""
    return hashlib.sha256(plain.encode("utf-8")).hexdigest()


def new_api_key(prefix: str = "kh_") -> tuple[str, str, str]:
    """生成 `(明文, 前缀, 后四位)`；明文只用于当次响应。"""
    body = secrets.token_urlsafe(24).replace("-", "").replace("_", "")[:32]
    plain = prefix + body
    return plain, prefix, plain[-4:]


def api_key_id() -> str:
    return "key_" + uuid.uuid4().hex[:16]


async def list_api_keys(session: AsyncSession, tenant_id: int) -> list[dict[str, Any]]:
    await ensure_schema(session)
    rows = (
        await session.execute(
            text(
                "SELECT id, name, prefix, last4, scopes, expires_at, last_used_at, revoked_at, created_at "
                "FROM settings_api_keys WHERE tenant_id = :tid ORDER BY created_at DESC"
            ),
            {"tid": tenant_id},
        )
    ).mappings().all()
    items: list[dict[str, Any]] = []
    for r in rows:
        items.append(
            {
                "id": r["id"],
                "name": r["name"],
                # 脱敏：只给前缀 + 后四位，中间恒为 ****
                "masked": f"{r['prefix']}****{r['last4']}",
                "prefix": r["prefix"],
                "last4": r["last4"],
                "scopes": list(r["scopes"] or []),
                "expires_at": r["expires_at"].isoformat() if r["expires_at"] else None,
                "last_used_at": r["last_used_at"].isoformat() if r["last_used_at"] else None,
                "revoked": r["revoked_at"] is not None,
                "revoked_at": r["revoked_at"].isoformat() if r["revoked_at"] else None,
                "created_at": r["created_at"].isoformat() if r["created_at"] else "",
            }
        )
    return items


async def create_api_key(
    session: AsyncSession, tenant_id: int, name: str, scopes: list[str], days: int | None, created_by: str
) -> tuple[dict[str, Any], str]:
    """创建 Key，返回 `(脱敏记录, 明文)`；明文只在这一次出现。"""
    await ensure_schema(session)
    plain, prefix, last4 = new_api_key()
    kid = api_key_id()
    # 有效期在 Python 侧算好再传，避免 SQL 里对 NULL 做类型推断（psycopg 会报无法确定类型）
    expires_at = (
        datetime.now(timezone.utc) + timedelta(days=int(days)) if days else None
    )
    await session.execute(
        text(
            "INSERT INTO settings_api_keys (id, tenant_id, name, prefix, last4, key_hash, scopes, "
            "  expires_at, created_by) "
            "VALUES (:id, :tid, :name, :prefix, :last4, :hash, :scopes, :expires_at, :by)"
        ),
        {
            "id": kid,
            "tid": tenant_id,
            "name": name,
            "prefix": prefix,
            "last4": last4,
            "hash": _hash_key(plain),
            "scopes": scopes,
            "expires_at": expires_at,
            "by": created_by,
        },
    )
    await session.commit()
    items = await list_api_keys(session, tenant_id)
    record = next((i for i in items if i["id"] == kid), {})
    return record, plain


async def revoke_api_key(session: AsyncSession, tenant_id: int, key_id: str) -> bool:
    result = await session.execute(
        text(
            "UPDATE settings_api_keys SET revoked_at = now() "
            "WHERE id = :id AND tenant_id = :tid AND revoked_at IS NULL"
        ),
        {"id": key_id, "tid": tenant_id},
    )
    await session.commit()
    return (result.rowcount or 0) > 0


__all__ = [
    "KEY_GENERAL",
    "KEY_DEFAULTS",
    "KEY_VECTOR",
    "KEY_RERANK",
    "KEY_VISION",
    "KEY_SYSTEM",
    "KEY_PARSER_DEFAULT",
    "KEY_AUTH_REGISTRATION_MODE",
    "KEY_AUTH_COMPLEX_PASSWORD",
    "KEY_TENANT_SELF_SERVICE",
    "GENERAL_DEFAULT",
    "GENERAL_OPTIONS",
    "DEFAULTS_DEFAULT",
    "VECTOR_DEFAULT",
    "RERANK_DEFAULT",
    "VISION_DEFAULT",
    "SYSTEM_DEFAULT",
    "MODEL_TYPES",
    "MEMBER_ROLES",
    "REGISTRATION_MODES",
    "SPACE_STRATEGIES",
    "PARSER_IMPLS",
    "ensure_schema",
    "read_json",
    "write_json",
    "write_raw",
    "merged",
    "clamp_int",
    "list_parsers",
    "default_parser",
    "set_default_parser",
    "embedding_target",
    "list_api_keys",
    "create_api_key",
    "revoke_api_key",
]
