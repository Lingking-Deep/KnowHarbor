"""KB 写仓储（M2-08 第六阶段 A：KB 创建迁移）。

对齐契约 契约定义 CreateKnowledgeBase 与
契约定义 CreateKnowledgeBase 的业务行为，
直写 Go 主库（不是 overlay_* 影子表）。

本阶段（第六阶段 A）实现创建路径（与创建者 editor 授权同事务）；第六阶段 B 追加
更新路径（列白名单 UPDATE + 文档计数 + 行锁）；删除/成员管理仍属后续批次。

设计要点（对齐契约 + 负责人已批准决策）：
- 创建 KB 与写入创建者 `kb_members` 授权行（role=editor）处于**同一个数据库事务**；
  任一步失败整个事务回滚，不产生"KB 已建但创建者不可访问"的半完成态；
- 授权角色固定为 editor（负责人已批准，见 PHASE6A 任务书决策 1）；
- 直连 Go 主库 `knowledge_bases` / `kb_members`，复用已有参数化 text() SQL 风格
  （参照 token_repo.py / kb_access_repo.py），不新增 ORM 模型；
- 必填列。关键对齐点（经隔离库 P4A Go 创建行实证，见 M2_08_PHASE5_CREATE_MIGRATION_PREPARATION.md
  与 M2_08_PHASE4_TEST_EVIDENCE.md）：
  * type：默认 document（EnsureDefaults）
  * indexing_strategy：默认 vector_enabled=true + keyword_enabled=true（DefaultIndexingStrategy）
  * chunking_config / image_processing_config / vlm_config / cos_config：**Go 用 struct 零值
    JSON 显式覆盖 DB 列默认**（P4A 行 chunking_config={"chunk_size":0,...} 而非 DB 默认 512），
    本实现必须复刻——否则 Python 建出的 KB 与契约建出的不一致；
  * storage：经 tenant 默认存储后端解析（tenant.default_storage_backend_id → storage_backends 行
    → 绑定 backend_id + provider），与契约`applyAndValidateStorageBackend` 一致。
- 创建者身份与 `creator_id`：仅当调用者是非 synthetic 用户时写入（对齐契约
  `IsSyntheticUserID` 判定：`system-<tenantID>` 前缀）；API Key 合成用户不写 creator_id，
  也不写 kb_members 授权行（系统身份不持有个人授权）。
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

# 对齐契约 数据类型契约 KnowledgeBaseType*
KB_TYPE_DOCUMENT = "document"
KB_TYPE_FAQ = "faq"
KB_TYPE_WIKI = "wiki"

# 创建者自动授权角色（负责人已批准，仅此值）
CREATOR_AUTOGRANT_ROLE = "editor"

# 合成用户前缀（对齐契约 types.IsSyntheticUserID："system-<tenantID>"）
SYNTHETIC_USER_PREFIX = "system-"

# 零值 JSON 常量（对齐契约 值类型 struct 序列化，P4A 黄金行 1a02cdb4 实证）：
# 契约层的 ChunkingConfig/ImageProcessingConfig/VLMConfig/ASRConfig/StorageConfig
# 是值类型（非指针），请求未设置时以零值 struct 序列化写入，**覆盖 DB 列默认**
# （如 chunking_config 默认 512）。Python 必须显式传同样的零值 JSON。
ZERO_CHUNKING_CONFIG: dict[str, Any] = {
    "chunk_size": 0,
    "chunk_overlap": 0,
    "separators": None,
}
ZERO_IMAGE_PROCESSING_CONFIG: dict[str, Any] = {"model_id": ""}
ZERO_VLM_CONFIG: dict[str, Any] = {
    "api_key": "",
    "enabled": False,
    "base_url": "",
    "model_id": "",
    "model_name": "",
    "interface_type": "",
}
ZERO_COS_CONFIG: dict[str, Any] = {
    "app_id": "",
    "region": "",
    "provider": "",
    "secret_id": "",
    "secret_key": "",
    "bucket_name": "",
    "path_prefix": "",
}
ZERO_ASR_CONFIG: dict[str, Any] = {"enabled": False, "language": "", "model_id": ""}


class KBWriteError(Exception):
    """KB 写操作失败（上层映射为 400/500）。"""


def is_synthetic_user_id(user_id: str) -> bool:
    """对齐契约 types.IsSyntheticUserID：`system-` 前缀 + 全数字后缀。"""
    if not user_id.startswith(SYNTHETIC_USER_PREFIX):
        return False
    return user_id[len(SYNTHETIC_USER_PREFIX):].isdigit()


async def get_knowledge_base_by_id(
    session: AsyncSession, kb_id: str
) -> dict[str, Any] | None:
    """按 id 取 KB（不按租户过滤，供交叉验证/审计用；软删过滤）。"""
    result = await session.execute(
        text(
            "SELECT id, name, type, description, tenant_id, creator_id, "
            "embedding_model_id, summary_model_id, vector_store_id, "
            "chunking_config, extract_config, indexing_strategy, "
            "created_at, updated_at, deleted_at "
            "FROM knowledge_bases WHERE id = :kb_id AND deleted_at IS NULL LIMIT 1"
        ),
        {"kb_id": kb_id},
    )
    row = result.mappings().one_or_none()
    return dict(row) if row else None


async def check_kb_member_grant(
    session: AsyncSession, kb_id: str, user_id: str
) -> dict[str, Any] | None:
    """查 kb_members 指定 (kb,user) 的 live 授权行（含软删过滤）。"""
    result = await session.execute(
        text(
            "SELECT id, kb_id, user_id, role, created_at, updated_at, deleted_at "
            "FROM kb_members WHERE kb_id = :kb_id AND user_id = :user_id AND deleted_at IS NULL "
            "LIMIT 1"
        ),
        {"kb_id": kb_id, "user_id": user_id},
    )
    row = result.mappings().one_or_none()
    return dict(row) if row else None


def _json_or_none(value: Any) -> Any:
    """jsonb 列参数：dict 需预序列化为字符串（psycopg3 不支持 dict 直接绑定）。"""
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False)
    return value


async def get_storage_backend_by_id(
    session: AsyncSession, tenant_id: int, backend_id: str
) -> dict[str, Any] | None:
    """按 id + tenant 查存储后端（对齐契约 repo.GetByID + active 校验）。"""
    backend = (
        await session.execute(
            text(
                "SELECT id, provider, name, status FROM storage_backends "
                "WHERE id = :id AND tenant_id = :tenant_id LIMIT 1"
            ),
            {"id": backend_id, "tenant_id": tenant_id},
        )
    ).mappings().first()
    if backend is None or backend.get("status") != "active":
        return None
    return dict(backend)


async def get_model_by_id(
    session: AsyncSession,
    tenant_id: int,
    model_id: str,
) -> dict[str, Any] | None:
    """按 id + 租户查模型行（对齐契约 repo.GetByID：tenant 过滤 + deleted_at 过滤）。

    返回活跃模型（status='active'）与非活跃模型都会返回，由 service 层按
    Go modelService.GetModelByID 语义（status==active 才放行）自行判定，
    以便区分"不存在/非 active"（does not match a model）与"类型不匹配"
    （must be a X model）两种错误文案。
    """
    row = (
        await session.execute(
            text(
                "SELECT id, type, status FROM models "
                "WHERE id = :id AND tenant_id = :tid AND deleted_at IS NULL LIMIT 1"
            ),
            {"id": model_id, "tid": tenant_id},
        )
    ).mappings().first()
    return dict(row) if row is not None else None


async def resolve_default_storage_backend(
    session: AsyncSession, tenant_id: int
) -> dict[str, Any] | None:
    """取租户默认存储后端（对齐契约 storagebackend.ResolveBackend 的默认分支）。

    - tenant.default_storage_backend_id → storage_backends 行（active 才返回）；
    - 无默认/非 active → None（对齐契约 返回 nil，不报错）。
    """
    tenant_row = (
        await session.execute(
            text(
                "SELECT default_storage_backend_id FROM tenants WHERE id = :tenant_id AND deleted_at IS NULL LIMIT 1"
            ),
            {"tenant_id": tenant_id},
        )
    ).mappings().first()
    if tenant_row is None:
        return None
    backend_id = (tenant_row.get("default_storage_backend_id") or "").strip()
    if not backend_id:
        return None
    backend = (
        await session.execute(
            text(
                "SELECT id, provider, name, status FROM storage_backends "
                "WHERE id = :id AND tenant_id = :tenant_id LIMIT 1"
            ),
            {"id": backend_id, "tenant_id": tenant_id},
        )
    ).mappings().first()
    if backend is None or backend.get("status") != "active":
        return None
    return dict(backend)


async def resolve_default_models(
    session: AsyncSession, tenant_id: int
) -> tuple[str | None, str | None]:
    """取租户默认嵌入/摘要模型（对齐契约 PickDefaultModel/PickChatModel）。

    隔离库：models 表仅有 2 条 builtin（tenant_id=10000，is_default=t、status=active），
    因此命中 deploymentDefault 分支。返回 (embedding_model_id, summary_model_id)。
    """
    result = await session.execute(
        text(
            "SELECT id, type, status, is_default FROM models "
            "WHERE tenant_id = :tenant_id AND deleted_at IS NULL"
        ),
        {"tenant_id": tenant_id},
    )
    rows = [dict(r) for r in result.mappings()]

    def pick(model_type: str) -> str | None:
        first: dict[str, Any] | None = None
        deployment_default: dict[str, Any] | None = None
        for m in rows:
            if m.get("status") != "active" or m.get("type") != model_type:
                continue
            if deployment_default is None and m.get("is_default"):
                deployment_default = m
            if first is None:
                first = m
        chosen = deployment_default or first
        return chosen["id"] if chosen else None

    embedding_id = pick("Embedding")
    summary_id = pick("KnowledgeQA")
    return embedding_id, summary_id


async def create_knowledge_base_with_creator_grant(
    session: AsyncSession,
    *,
    name: str,
    description: str,
    kb_type: str,
    tenant_id: int,
    creator_id: str | None,
    embedding_model_id: str | None = None,
    summary_model_id: str | None = None,
    vector_store_id: str | None = None,
    storage_backend_id: str | None = None,
    chunking_config: dict[str, Any] | None = None,
    extract_config: dict[str, Any] | None = None,
    indexing_strategy: dict[str, Any] | None = None,
    image_processing_config: dict[str, Any] | None = None,
    vlm_config: dict[str, Any] | None = None,
    asr_config: dict[str, Any] | None = None,
    cos_config: dict[str, Any] | None = None,
    faq_config: dict[str, Any] | None = None,
    is_temporary: bool = False,
) -> dict[str, Any]:
    """在**一个事务**内创建 KB 并写入创建者 editor 授权。

    事务边界由调用方控制（`async with session.begin()`）；本函数只发射 SQL，
    不自行 commit/rollback。任一步抛异常 → 调用方回滚整个事务。

    零值 JSON 语义（对齐契约，P4A 行实证）：
    - chunking_config：契约层的 ChunkingConfig 是值类型 struct，请求未传时零值
      `{"chunk_size":0,"chunk_overlap":0,"separators":null...}` 被序列化为 JSON 写入
      （**覆盖 DB 列默认 512**）；若调用方显式传 chunking_config 则原样使用。
    - 其余子结构同理（vlm_config/cos_config 等由构建响应时补零值）。

    返回新建 KB 行（含 id/created_at 等）。
    """
    now = datetime.now(timezone.utc)
    kb_id = str(uuid.uuid4())

    # ---- 默认值（对齐契约 EnsureDefaults + DB 列默认）----
    if kb_type == "":
        kb_type = KB_TYPE_DOCUMENT
    if kb_type not in (KB_TYPE_DOCUMENT, KB_TYPE_FAQ, KB_TYPE_WIKI):
        raise KBWriteError(f"invalid knowledge base type: {kb_type!r}")

    if indexing_strategy is None:
        # 对齐 types.DefaultIndexingStrategy()
        indexing_strategy = {
            "vector_enabled": True,
            "keyword_enabled": True,
            "wiki_enabled": False,
            "graph_enabled": False,
        }

    # 对齐契约：jsonb 子结构以零值对象覆盖 DB 列默认（P4A 黄金行实证）。
    if chunking_config is None:
        chunking_config = ZERO_CHUNKING_CONFIG
    if image_processing_config is None:
        image_processing_config = ZERO_IMAGE_PROCESSING_CONFIG
    if vlm_config is None:
        vlm_config = ZERO_VLM_CONFIG
    if cos_config is None:
        cos_config = ZERO_COS_CONFIG
    if asr_config is None:
        asr_config = ZERO_ASR_CONFIG

    # ---- 默认模型回填（对齐契约 PickDefaultModel/PickChatModel）----
    if not embedding_model_id or not summary_model_id:
        emb, summ = await resolve_default_models(session, tenant_id)
        if embedding_model_id == "" or embedding_model_id is None:
            embedding_model_id = emb
        if summary_model_id == "" or summary_model_id is None:
            summary_model_id = summ

    # ---- storage 绑定（对齐契约 applyAndValidateStorageBackend）----
    # 显式 backend_id 优先；否则走租户默认存储后端
    # （tenant.default_storage_backend_id → storage_backends active 行）。
    storage_backend = None
    if storage_backend_id and storage_backend_id.strip():
        storage_backend = await get_storage_backend_by_id(session, tenant_id, storage_backend_id.strip())
        if storage_backend is None:
            raise KBWriteError("storage backend is unavailable")
    else:
        storage_backend = await resolve_default_storage_backend(session, tenant_id)
    if storage_backend is not None:
        storage_backend_id = storage_backend["id"]
        if storage_backend.get("provider"):
            storage_provider_config = {"provider": storage_backend["provider"]}
        else:
            storage_provider_config = None
    else:
        storage_backend_id = None
        storage_provider_config = None

    # ---- INSERT knowledge_bases ----
    insert_sql = text(
        "INSERT INTO knowledge_bases ("
        " id, name, type, description, tenant_id, creator_id, is_temporary, "
        " embedding_model_id, summary_model_id, vector_store_id, "
        " chunking_config, extract_config, indexing_strategy, image_processing_config, "
        " vlm_config, cos_config, asr_config, faq_config, "
        " storage_backend_id, storage_provider_config, "
        " created_at, updated_at"
        ") VALUES ("
        " :id, :name, :type, :description, :tenant_id, :creator_id, :is_temporary, "
        " :embedding_model_id, :summary_model_id, :vector_store_id, "
        " :chunking_config, :extract_config, :indexing_strategy, :image_processing_config, "
        " :vlm_config, :cos_config, :asr_config, :faq_config, "
        " :storage_backend_id, :storage_provider_config, "
        " :created_at, :updated_at"
        ")"
    )
    await session.execute(
        insert_sql,
        {
            "id": kb_id,
            "name": name,
            "type": kb_type,
            "description": description,
            "tenant_id": tenant_id,
            "creator_id": creator_id,
            "is_temporary": is_temporary,
            "embedding_model_id": embedding_model_id,
            "summary_model_id": summary_model_id,
            "vector_store_id": vector_store_id,
            "chunking_config": _json_or_none(chunking_config),
            "extract_config": _json_or_none(extract_config),
            "indexing_strategy": _json_or_none(indexing_strategy),
            "image_processing_config": _json_or_none(image_processing_config),
            "vlm_config": _json_or_none(vlm_config),
            "cos_config": _json_or_none(cos_config),
            "asr_config": _json_or_none(asr_config),
            "faq_config": _json_or_none(faq_config),
            "storage_backend_id": storage_backend_id,
            "storage_provider_config": _json_or_none(storage_provider_config),
            "created_at": now,
            "updated_at": now,
        },
    )

    # ---- 创建者 editor 授权（同事务；仅非 synthetic 用户）----
    # 注意：kb_members.id 是 bigserial 自增，不显式提供（对齐表结构）。
    if creator_id and not is_synthetic_user_id(creator_id):
        await session.execute(
            text(
                "INSERT INTO kb_members (kb_id, user_id, role, created_at, updated_at) "
                "VALUES (:kb_id, :user_id, :role, :created_at, :updated_at)"
            ),
            {
                "kb_id": kb_id,
                "user_id": creator_id,
                "role": CREATOR_AUTOGRANT_ROLE,
                "created_at": now,
                "updated_at": now,
            },
        )

    return {
        "id": kb_id,
        "name": name,
        "type": kb_type,
        "description": description,
        "tenant_id": tenant_id,
        "creator_id": creator_id,
        "is_temporary": is_temporary,
        "embedding_model_id": embedding_model_id,
        "summary_model_id": summary_model_id,
        "vector_store_id": vector_store_id,
        "chunking_config": chunking_config,
        "extract_config": extract_config,
        "indexing_strategy": indexing_strategy,
        "image_processing_config": image_processing_config,
        "vlm_config": vlm_config,
        "cos_config": cos_config,
        "asr_config": asr_config,
        "faq_config": faq_config,
        "storage_backend_id": storage_backend_id,
        "storage_provider_config": storage_provider_config,
        "created_at": now,
        "updated_at": now,
    }


# ---------------------------------------------------------------------------
# M2-08 第六阶段 B：KB 更新
# 对齐契约 契约定义 UpdateKnowledgeBase 的
# 更新语义（列白名单 + 软删过滤 + vector_store_id 不可变 + 有文档禁改 embedding/storage）。
# ---------------------------------------------------------------------------

# 更新白名单（对齐契约 UpdateKnowledgeBaseRequest 可写字段 + service 实际写列）。
# 不含：id / tenant_id / creator_id / type / vector_store_id（不可变契约，
# 对齐契约 DTO 无此字段 + `<-:create` GORM tag / repo Save 全量写的实际行为）。
KB_UPDATE_WHITELIST: frozenset[str] = frozenset(
    {
        "name",
        "description",
        "chunking_config",
        "extract_config",
        "indexing_strategy",
        "image_processing_config",
        "vlm_config",
        "cos_config",
        "asr_config",
        "faq_config",
        "wiki_config",
        "auto_tag_config",
        "profile_config",
        "generated_profile",
        "embedding_model_id",
        "summary_model_id",
        "storage_backend_id",
        "storage_provider_config",
        "question_generation_config",
        "updated_at",
    }
)

# lock_knowledge_base_row 读回后需要归一化为 dict 的 JSON 列
_JSON_COLUMNS: frozenset[str] = frozenset(
    {
        "chunking_config",
        "extract_config",
        "indexing_strategy",
        "image_processing_config",
        "vlm_config",
        "cos_config",
        "asr_config",
        "faq_config",
        "wiki_config",
        "auto_tag_config",
        "profile_config",
        "generated_profile",
        "storage_provider_config",
        "question_generation_config",
    }
)

# 软删过滤：Go CountKnowledgeByKnowledgeBaseID（repository/knowledge.go L802-816）
# 用 parse_status <> 'deleting' 排除删除中行；deleted_at IS NULL 由 GORM 过滤。
# Python 直写 SQL 必须同时复刻两者。
COUNT_KNOWLEDGE_SQL = text(
    "SELECT COUNT(*) FROM knowledges "
    "WHERE knowledge_base_id = :kb_id AND deleted_at IS NULL "
    "AND parse_status <> :deleting_status"
)
_PARSE_STATUS_DELETING = "deleting"


async def count_knowledge_by_kb(
    session: AsyncSession, kb_id: str
) -> int:
    """统计 KB 内活跃文档数（对齐契约 CountKnowledgeByKnowledgeBaseID）。

    - deleted_at IS NULL（软删过滤，对齐 GORM）；
    - parse_status <> 'deleting'（对齐契约定义 显式排除删除中行）。
    用于「有文档时禁止修改 embedding_model_id / storage_backend_id」判定。
    """
    result = await session.execute(
        COUNT_KNOWLEDGE_SQL,
        {"kb_id": kb_id, "deleting_status": _PARSE_STATUS_DELETING},
    )
    row = result.scalar_one()
    return int(row or 0)


async def lock_knowledge_base_row(
    session: AsyncSession, kb_id: str
) -> dict[str, Any] | None:
    """事务内锁定 KB 行（SELECT ... FOR UPDATE），防止并发更新丢失写入。

    - 只锁目标 KB 单行（单表单行锁，无锁顺序冲突/死锁风险）；
    - 软删过滤：deleted_at IS NULL（对齐 GORM First 行为）；
    - 返回当前行；不存在/软删返回 None（调用方映射 404）。
    必须在调用方 `async with session.begin()` 事务内执行；连接为 psycopg3
    （AsyncSession 事务模式），FOR UPDATE 语法受支持。
    - SQLite 方言无行锁（单元测试库）：省略 FOR UPDATE，仍走同一校验代码路径；
      真实行锁只在 Postgres（生产/隔离环境）生效。
    - 读回后对 JSON 列做归一化：Postgres jsonb 原生返回 dict；SQLite TEXT 返回
      字符串，统一解析为 dict，避免 service 层 isinstance(dict) 判定错位。
    """
    bind = session.bind
    dialect = bind.dialect.name if bind is not None else "postgresql"
    lock_clause = " FOR UPDATE" if dialect == "postgresql" else ""
    result = await session.execute(
        text(
            "SELECT id, tenant_id, creator_id, type, name, description, "
            "embedding_model_id, summary_model_id, vector_store_id, "
            "chunking_config, extract_config, indexing_strategy, "
            "image_processing_config, vlm_config, cos_config, asr_config, "
            "faq_config, wiki_config, auto_tag_config, profile_config, "
            "generated_profile, storage_backend_id, storage_provider_config, "
            "question_generation_config, created_at, updated_at, "
            "is_temporary, deleted_at "
            "FROM knowledge_bases WHERE id = :kb_id AND deleted_at IS NULL"
            + lock_clause
        ),
        {"kb_id": kb_id},
    )
    row = result.mappings().one_or_none()
    if row is None:
        return None
    data = dict(row)
    # JSON 列归一化（Postgres jsonb 原生 dict；SQLite TEXT 解析为 dict）
    for key in _JSON_COLUMNS:
        value = data.get(key)
        if isinstance(value, str):
            try:
                data[key] = json.loads(value)
            except (ValueError, TypeError):
                data[key] = None
    return data


async def update_knowledge_base_fields(
    session: AsyncSession, *, kb_id: str, fields: dict[str, Any]
) -> bool:
    """按白名单执行单行 UPDATE（参数化 + 动态 SET；绝不整体覆盖未知字段）。

    - 只允许 KB_UPDATE_WHITELIST 列；白名单外字段直接丢弃（防御）；
    - jsonb 列一律走 _json_or_none（psycopg3 dict 需预序列化）；
    - 强制刷新 updated_at = now（对齐契约定义）；
    - 返回是否真正修改（rowcount==1 → True；行不存在/已软删 → False）。
    调用方负责事务；本函数不 commit/rollback。
    """
    now = datetime.now(timezone.utc)
    merged: dict[str, Any] = dict(fields)
    merged["updated_at"] = now

    clean: dict[str, Any] = {}
    for key, value in merged.items():
        if key not in KB_UPDATE_WHITELIST:
            continue
        clean[key] = _json_or_none(value)

    if not clean:
        return False

    set_sql = ", ".join(f"{key} = :{key}" for key in clean)
    result = await session.execute(
        text(
            f"UPDATE knowledge_bases SET {set_sql} "
            "WHERE id = :kb_id AND deleted_at IS NULL"
        ),
        {**clean, "kb_id": kb_id},
    )
    return result.rowcount == 1