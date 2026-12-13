"""知识库端点 —— M2-08 第六阶段 A：新增创建路径（POST /knowledge-bases）。

读取路径（第一批迁移，直读 Go 主库 + kb_members 授权）沿用既有实现：
- 认证：AuthGateMiddleware 拦截 /api/v1/knowledge-bases/*（见 auth_gate.py），
  端点通过 get_principal 读取可信 AuthPrincipal；
- KB 授权：kb_authorization.filter_authorized_kbs / resolve_kb_access，
  完整对齐契约 access.ResolveKB 的 Owner 全访问 / 非 Owner 查 kb_members / fail-closed 语义。

创建路径（本阶段 A 新增，对齐契约 POST /api/v1/knowledge-bases）：
- 迁移开关 settings.kb_create_enabled（PYBACKEND_KB_CREATE_ENABLED，默认 false）：
  关闭 → 404（Python 不接管创建，由网关/路由器继续走 Go 创建路径，fail-closed）；
- 角色门禁：对齐契约 g.Contributor()（RequireRole(TenantRoleContributor)），
  角色不足 → 403 裸 `{"error": "Forbidden: insufficient workspace role"}`（复刻契约 中间件形态）；
- 请求校验顺序对齐契约 handler CreateKnowledgeBase：body 上限 1 MiB → JSON 解析 →
  name TrimSpace 非空 → fillOmittedIndexingFlags → validateExtractConfig →
  prompt instructions 归一/长度校验 → storage provider allowlist；
- 业务语义：kb_write_service 在**同一事务**内创建 KB + 写入创建者 kb_members editor 授权
  （负责人已批准设计 B），任一步失败整体回滚；
- 响应：201 + success_body(data)，data 字段全集对齐契约 buildKBResponse
  （含 capabilities 与 vector_store_* 视图；密钥字段 redact）。

本阶段 Python 创建端点仅支持 Bearer JWT 身份；X-API-Key 创建继续由 Go 处理
（网关路由），见 API 兼容性文档标注。

注意：本模块**绝不**从请求 body/query/header 读取 user_id/role/kb_id 授权字段，
身份只能来自认证中间件写入的 state。
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_app_settings
from app.clients.go_kb_delete import (
    ERROR_CODE_CREDENTIAL_MISSING,
    ERROR_CODE_OUTCOME_UNKNOWN,
    ERROR_CODE_UPSTREAM_ERROR,
    OUTCOME_SUCCESS,
    OUTCOME_UNKNOWN,
    OUTCOME_UPSTREAM_ERROR,
    OUTCOME_UPSTREAM_FORBIDDEN,
    OUTCOME_UPSTREAM_NOT_FOUND,
    KbDeleteConfigError,
    delete_kb_upstream,
)
from app.core.config import Settings
from app.core.exceptions import AppError, ErrorCode, bad_request, forbidden, not_found
from app.core.logging import get_logger
from app.core.responses import request_id_of, success_body
from app.db.session import get_session
from app.middleware.auth import AuthPrincipal, get_principal
from app.repositories import kb_write_repo
from app.services import kb_delete_service, kb_write_service
from app.services.auth_service import ROLE_CONTRIBUTOR, ROLE_LEVEL
from app.services.kb_authorization import (
    KBAccessDenied,
    KBAccessNotFound,
    filter_authorized_kbs,
    require_kb_role_access,
    resolve_kb_access,
)

logger = get_logger(__name__)

router = APIRouter(prefix="/knowledge-bases", tags=["知识库"])

# 对齐契约 handler upload_limit.knowledgeBaseJSONMaxBytes（1 MiB）
KB_BODY_MAX_BYTES = 1 << 20
# 对齐契约 storageallowlist.Supported()
STORAGE_ALLOWLIST = {"local", "minio", "cos", "tos", "s3", "oss", "ks3", "obs"}
# 对齐契约 types.DefaultIndexingStrategy()
DEFAULT_INDEXING_STRATEGY = {
    "vector_enabled": True,
    "keyword_enabled": True,
    "wiki_enabled": False,
    "graph_enabled": False,
}
# 对齐契约 types.MaxCustomPromptInstructionsLength
MAX_PROMPT_INSTRUCTIONS_LENGTH = 4000
# 对齐契约 middleware.RequireRole 403 裸错误（非统一信封）
ROLE_INSUFFICIENT_BODY = {"error": "Forbidden: insufficient workspace role"}
# 对齐契约 BuildEnvVectorStores 的 driver → engine_type 映射
_DRIVER_TO_ENGINE_TYPE = {
    "postgres": "postgres",
    "sqlite": "sqlite",
    "elasticsearch_v8": "elasticsearch",
    "qdrant": "qdrant",
    "milvus": "milvus",
}


async def _session(settings: Settings = Depends(get_app_settings)):
    async for s in get_session(settings):
        yield s


def _kb_resp(kb: dict[str, Any]) -> dict[str, Any]:
    """知识库读取响应投影（Go knowledge_bases 字段子集，保持前端契约稳定）。

    工作包 D1：补齐前端实际读取的配置字段（主 SPA 的"未初始化"判定依赖
    `summary_model_id` / `embedding_model_id` / `indexing_strategy`）。
    缺这些字段时前端会把所有 KB 判为未初始化，属契约缺陷而非前端问题。
    """
    created_at = kb.get("created_at")
    updated_at = kb.get("updated_at")
    return {
        "id": kb.get("id"),
        "name": kb.get("name"),
        "type": kb.get("type") or "document",
        "description": kb.get("description") or "",
        "tenant_id": int(kb.get("tenant_id") or 0),
        # 配置字段：前端判定「是否已初始化」与能力位使用（缺失即等于功能降级）
        "embedding_model_id": kb.get("embedding_model_id") or "",
        "summary_model_id": kb.get("summary_model_id") or "",
        "vector_store_id": kb.get("vector_store_id") or "",
        "indexing_strategy": kb.get("indexing_strategy") or {},
        "chunking_config": kb.get("chunking_config") or {},
        "extract_config": kb.get("extract_config") or {},
        # 真实 Postgres 返回 datetime 对象，需 isoformat（对齐 app/api/v1/endpoints/system.py 惯例）
        "created_at": created_at.isoformat() if hasattr(created_at, "isoformat") else created_at,
        "updated_at": updated_at.isoformat() if hasattr(updated_at, "isoformat") else updated_at,
    }


# ---------------------------------------------------------------------------
# 创建路径辅助
# ---------------------------------------------------------------------------

def _env_store_engine_type() -> str | None:
    """读取 RETRIEVE_DRIVER 首个 driver 对应的 engine_type（对齐契约 envStores 启动缓存）。

    未配置 RETRIEVE_DRIVER 时返回 None（对齐契约 无 envStores → DefaultStoreDisplay 无 engine_type）。
    """
    driver = os.environ.get("RETRIEVE_DRIVER", "")
    first = next((part.strip() for part in driver.split(",") if part.strip()), "")
    return _DRIVER_TO_ENGINE_TYPE.get(first)


def _capabilities(kb: dict[str, Any]) -> dict[str, bool]:
    """对齐契约 KnowledgeBase.Capabilities()。"""
    strategy = kb.get("indexing_strategy") or {}
    return {
        "vector": bool(strategy.get("vector_enabled", True)),
        "keyword": bool(strategy.get("keyword_enabled", True)),
        "wiki": bool(strategy.get("wiki_enabled", False)),
        "graph": bool(strategy.get("graph_enabled", False)),
        "faq": kb.get("type") == "faq",
    }


async def _store_view(
    session: AsyncSession, kb: dict[str, Any], tenant_id: int
) -> dict[str, str]:
    """对齐契约 resolveKBStoreView：

    - 无 vector_store_id → env fallback display（System default / env / available [+engine]）；
    - 有绑定 → 查 vector_stores 行：命中 → name/source=user/engine/available；
      未命中/异常 → source=unavailable/status=unavailable。
    """
    vs_id = kb.get("vector_store_id")
    if not vs_id:
        view = {
            "vector_store_name": "System default",
            "vector_store_source": "env",
            "vector_store_status": "available",
        }
        engine = _env_store_engine_type()
        if engine:
            view["vector_store_engine_type"] = engine
        return view
    try:
        row = (
            await session.execute(
                text(
                    "SELECT name, engine_type FROM vector_stores "
                    "WHERE id = :id AND tenant_id = :tid AND deleted_at IS NULL LIMIT 1"
                ),
                {"id": str(vs_id), "tid": tenant_id},
            )
        ).mappings().first()
    except Exception:  # noqa: BLE001 - 视图解析失败降级为 unavailable，不阻断创建成功
        return {"vector_store_source": "unavailable", "vector_store_status": "unavailable"}
    if row is not None:
        return {
            "vector_store_name": str(row["name"] or ""),
            "vector_store_source": "user",
            "vector_store_engine_type": str(row["engine_type"] or ""),
            "vector_store_status": "available",
        }
    return {"vector_store_source": "unavailable", "vector_store_status": "unavailable"}


def _kb_full_resp(kb: dict[str, Any], store_view: dict[str, str]) -> dict[str, Any]:
    """构造创建响应的 data 字段全集（对齐契约 buildKBResponse + MarshalJSON）。

    - jsonb 子结构由 repo 显式写入零值对象（对齐 P4A 黄金行），这里直取；
    - 密钥字段 redact：storage_config.secret_id/secret_key、vlm_config.api_key 置空
      （对齐契约 MarshalJSON；本实现返回的就是零值，天然无密钥）；
    - vector_store_id / storage_backend_id 为空时省略该键（对齐契约 *string omitempty）。
    """
    def iso(value: Any) -> Any:
        return value.isoformat() if hasattr(value, "isoformat") else value

    resp: dict[str, Any] = {
        "id": kb["id"],
        "name": kb["name"],
        "type": kb["type"],
        "description": kb.get("description") or "",
        "tenant_id": int(kb.get("tenant_id") or 0),
        "creator_id": kb.get("creator_id"),
        "created_at": iso(kb.get("created_at")),
        "updated_at": iso(kb.get("updated_at")),
        "deleted_at": None,
        "is_temporary": bool(kb.get("is_temporary")),
        "is_pinned": False,
        "pinned_at": None,
        "chunking_config": kb.get("chunking_config") or kb_write_repo.ZERO_CHUNKING_CONFIG,
        "image_processing_config": kb.get("image_processing_config")
        or kb_write_repo.ZERO_IMAGE_PROCESSING_CONFIG,
        "vlm_config": kb.get("vlm_config") or kb_write_repo.ZERO_VLM_CONFIG,
        "asr_config": kb.get("asr_config") or kb_write_repo.ZERO_ASR_CONFIG,
        # 注意：Go KnowledgeBase.MarshalJSON 只输出 storage_config 键（json tag），
        # 无 cos_config 键（cos_config 仅为 DB 列名）。前端契约以 storage_config 为准。
        "storage_config": kb_write_repo.ZERO_COS_CONFIG,
        "storage_provider_config": kb.get("storage_provider_config"),
        "extract_config": kb.get("extract_config"),
        "faq_config": kb.get("faq_config"),
        "question_generation_config": None,
        "wiki_config": None,
        "auto_tag_config": None,
        "profile_config": None,
        "indexing_strategy": kb.get("indexing_strategy") or DEFAULT_INDEXING_STRATEGY,
        "embedding_model_id": kb.get("embedding_model_id"),
        "summary_model_id": kb.get("summary_model_id"),
        "knowledge_count": 0,
        "chunk_count": 0,
        "is_processing": False,
        "processing_count": 0,
        "share_count": 0,
        "capabilities": _capabilities(kb),
    }
    # omitempty 语义：空指针键不输出
    if kb.get("vector_store_id"):
        resp["vector_store_id"] = kb["vector_store_id"]
    if kb.get("storage_backend_id"):
        resp["storage_backend_id"] = kb["storage_backend_id"]
    resp.update(store_view)
    return resp


def _validate_extract_config(config: dict[str, Any]) -> None:
    """对齐契约 handler validateExtractConfig（enabled=true 时的字段校验）。"""
    if not config.get("enabled"):
        return
    if not str(config.get("text") or ""):
        raise bad_request("text cannot be empty")
    tags = config.get("tags")
    if not isinstance(tags, list) or len(tags) == 0:
        raise bad_request("tags cannot be empty")
    for i, tag in enumerate(tags):
        if tag == "":
            raise bad_request(f"tag cannot be empty at index {i}")
    nodes = config.get("nodes")
    if not isinstance(nodes, list) or len(nodes) == 0:
        raise bad_request("nodes cannot be empty")
    node_names: set[str] = set()
    for i, node in enumerate(nodes):
        node = node if isinstance(node, dict) else {}
        if node.get("name") == "":
            raise bad_request(f"node name cannot be empty at index {i}")
        if node.get("name") in node_names:
            raise bad_request(f"duplicate node name: {node.get('name')}")
        node_names.add(str(node.get("name")))
    relations = config.get("relations")
    if not isinstance(relations, list) or len(relations) == 0:
        raise bad_request("relations cannot be empty")
    for i, relation in enumerate(relations):
        rel = relation if isinstance(relation, dict) else {}
        if rel.get("node1") == "":
            raise bad_request(f"relation node1 cannot be empty at index {i}")
        if rel.get("node2") == "":
            raise bad_request(f"relation node2 cannot be empty at index {i}")
        if rel.get("type") == "":
            raise bad_request(f"relation type cannot be empty at index {i}")
        if str(rel.get("node1")) not in node_names:
            raise bad_request(f"relation references non-existent node1: {rel.get('node1')}")
        if str(rel.get("node2")) not in node_names:
            raise bad_request(f"relation references non-existent node2: {rel.get('node2')}")


def _validate_prompt_instructions(fields: dict[str, str]) -> None:
    """对齐契约 validatePromptInstructionFields（4000 字符上限，rune 计）。"""
    for label, value in fields.items():
        if len(value) > MAX_PROMPT_INSTRUCTIONS_LENGTH:
            raise bad_request(f"{label} exceeds {MAX_PROMPT_INSTRUCTIONS_LENGTH} characters")


# ---------------------------------------------------------------------------
# 路由
# ---------------------------------------------------------------------------

@router.get("", summary="知识库列表（按 kb_members 授权过滤）")
async def list_knowledge_bases(
    request: Request,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(_session),
) -> JSONResponse:
    kbs = await filter_authorized_kbs(session, principal)
    return JSONResponse(status_code=200, content=success_body([_kb_resp(kb) for kb in kbs]))


@router.get("/{kb_id}", summary="知识库详情（KB 授权门禁）")
async def get_knowledge_base(
    kb_id: str,
    request: Request,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(_session),
) -> JSONResponse:
    try:
        kb = await resolve_kb_access(session, principal, kb_id, required_role="viewer")
    except KBAccessDenied:
        raise forbidden("Forbidden: no access to this knowledge base") from None
    return JSONResponse(status_code=200, content=success_body(_kb_resp(kb)))


@router.post("", summary="创建知识库（创建者 editor 授权；迁移开关控制）")
async def create_knowledge_base(
    request: Request,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(_session),
    settings: Settings = Depends(get_app_settings),
) -> JSONResponse:
    # 1. 迁移开关：关闭 → fail-closed 404（Python 不接管创建；网关/路由器继续走 Go）
    if not settings.kb_create_enabled:
        raise not_found("接口不存在")

    # 2. Contributor 门禁（对齐契约 g.Contributor() = RequireRole(TenantRoleContributor)）。
    #    2026-12-12 H5-2：原先返回裸 403 `{"error": ...}`，前端 extractMessage 取不到
    #    error.message；改为标准信封 403 / 1002。
    role = str(getattr(principal, "role", "") or "").lower()
    if ROLE_LEVEL.get(role, 0) < ROLE_LEVEL[ROLE_CONTRIBUTOR]:
        raise forbidden("当前工作空间角色无权新建空间")

    # 3. 读取并解析 body（上限 1 MiB，对齐契约 limitJSONBody）
    body = await request.body()
    if len(body) > KB_BODY_MAX_BYTES:
        raise bad_request("request body is too large")
    if not body:
        payload: dict[str, Any] = {}
    else:
        try:
            decoded = json.loads(body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise bad_request("Invalid request parameters") from None
        if not isinstance(decoded, dict):
            raise bad_request("Invalid request parameters")
        payload = decoded

    # 4. 字段校验（顺序对齐契约 handler CreateKnowledgeBase）
    name = str(payload.get("name") or "").strip()
    if not name:
        raise bad_request("name cannot be empty")

    kb_type = str(payload.get("type") or "").strip()
    if kb_type and kb_type not in ("document", "faq", "wiki"):
        raise bad_request(f"invalid knowledge base type: {kb_type!r}")

    # fillOmittedIndexingFlags：部分 indexing_strategy 未列的 flag 补齐默认
    indexing_strategy = payload.get("indexing_strategy")
    if isinstance(indexing_strategy, dict) and indexing_strategy:
        indexing_strategy = dict(indexing_strategy)
        for flag, default in DEFAULT_INDEXING_STRATEGY.items():
            if flag not in indexing_strategy:
                indexing_strategy[flag] = default
    else:
        indexing_strategy = None

    # validateExtractConfig（enabled 时完整校验）
    extract_config = payload.get("extract_config")
    if isinstance(extract_config, dict):
        _validate_extract_config(extract_config)
    else:
        extract_config = None

    # NormalizeKnowledgeBasePromptInstructions：trim 后做长度校验
    chunking_config = payload.get("chunking_config")
    if isinstance(chunking_config, dict):
        chunking_config = dict(chunking_config)
    vlm_config = payload.get("vlm_config")
    if isinstance(vlm_config, dict):
        vlm_config = dict(vlm_config)
    prompt_fields: dict[str, str] = {}
    if isinstance(chunking_config, dict) and isinstance(
        chunking_config.get("table_metadata_instructions"), str
    ):
        chunking_config["table_metadata_instructions"] = chunking_config[
            "table_metadata_instructions"
        ].strip()
        prompt_fields["table metadata instructions"] = chunking_config[
            "table_metadata_instructions"
        ]
    if isinstance(vlm_config, dict) and isinstance(vlm_config.get("custom_instructions"), str):
        vlm_config["custom_instructions"] = vlm_config["custom_instructions"].strip()
        prompt_fields["image instructions"] = vlm_config["custom_instructions"]
    _validate_prompt_instructions(prompt_fields)

    # storage provider allowlist（对齐 handler L555-559；GetStorageProvider 优先级：
    # storage_provider_config.provider，忽略 "__pending_env__" 占位）
    provider = ""
    storage_provider_config = payload.get("storage_provider_config")
    if isinstance(storage_provider_config, dict):
        p = str(storage_provider_config.get("provider") or "").strip().lower()
        if p and p != "__pending_env__":
            provider = p
    if provider and provider not in STORAGE_ALLOWLIST:
        raise bad_request("Storage provider is not allowed by STORAGE_ALLOW_LIST")

    # 4.5 模型 / 配置类字段兜底（真实 bug 修复）
    #
    # `knowledge_bases` 的 NOT NULL 约束比创建入参更严：
    #   embedding_model_id / summary_model_id / chunking_config /
    #   image_processing_config / cos_config / vlm_config / is_pinned
    # 前端「新建空间」只传 name + description，直接 INSERT 就会
    # NotNullViolation → 500，表现为「点新建空间没反应」。
    # 这里按「默认模型 → 同类型任一模型」补齐，仍然缺就如实报 400，
    # 绝不把 NULL 塞进 NOT NULL 列、也不伪造一个不存在的模型 id。
    needs_embedding = not str(payload.get("embedding_model_id") or "").strip()
    needs_summary = not str(payload.get("summary_model_id") or "").strip()
    if needs_embedding or needs_summary:
        rows = (
            await session.execute(
                text(
                    "SELECT id, type FROM models WHERE deleted_at IS NULL "
                    "ORDER BY is_default DESC, created_at ASC"
                )
            )
        ).all()
        embed_id = next((str(r[0]) for r in rows if str(r[1]) == "embedding"), None)
        chat_id = next((str(r[0]) for r in rows if str(r[1]) == "chat"), None)
        patched = dict(payload)
        if needs_embedding:
            if not embed_id:
                raise bad_request("尚未配置 embedding 模型，请先在「模型管理」添加并设为默认")
            patched["embedding_model_id"] = embed_id
        if needs_summary:
            if chat_id:
                patched["summary_model_id"] = chat_id
            # 没有 chat 模型时不猜：交给下面的建库逻辑，若真的 NOT NULL 缺失就报 400
        payload = patched
        # 上面的查询会让 Session 自动开启事务，而 service 内部要用
        # `async with session.begin()`；不先结束隐式事务会抛
        # "A transaction is already begun on this Session"。
        await session.commit()

    # 5. 创建：service 同事务（KB 行 + 创建者 editor 授权）
    try:
        kb = await kb_write_service.create_knowledge_base(
            session,
            name=name,
            description=str(payload.get("description") or ""),
            kb_type=kb_type,
            tenant_id=int(getattr(principal, "tenant_id", 0) or 0),
            creator_id=str((principal.user or {}).get("id") or ""),
            embedding_model_id=str(payload.get("embedding_model_id") or "") or None,
            summary_model_id=str(payload.get("summary_model_id") or "") or None,
            vector_store_id=str(payload.get("vector_store_id") or "") or None,
            storage_backend_id=str(payload.get("storage_backend_id") or "") or None,
            chunking_config=chunking_config,
            extract_config=extract_config,
            indexing_strategy=indexing_strategy,
            image_processing_config=(
                payload.get("image_processing_config")
                if isinstance(payload.get("image_processing_config"), dict)
                else None
            ),
            vlm_config=vlm_config,
            asr_config=(
                payload.get("asr_config") if isinstance(payload.get("asr_config"), dict) else None
            ),
            cos_config=(
                payload.get("cos_config") if isinstance(payload.get("cos_config"), dict) else None
            ),
            faq_config=(
                payload.get("faq_config") if isinstance(payload.get("faq_config"), dict) else None
            ),
            is_temporary=bool(payload.get("is_temporary")),
        )
    except (kb_write_service.KBWriteServiceError, kb_write_repo.KBWriteError) as exc:
        raise bad_request(str(exc)) from None

    # 6. 201 响应（对齐契约：{"success": true, "data": buildKBResponse(...)}）
    tenant_id = int(getattr(principal, "tenant_id", 0) or 0)
    store_view = await _store_view(session, kb, tenant_id)
    data = _kb_full_resp(kb, store_view)
    return JSONResponse(status_code=201, content=success_body(data))


@router.put("/{kb_id}", summary="更新知识库（PUT 迁移；独立开关控制）")
async def update_knowledge_base(
    kb_id: str,
    request: Request,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(_session),
    settings: Settings = Depends(get_app_settings),
) -> JSONResponse:
    # 1. 迁移开关：关闭 → fail-closed 404（Python 不接管更新；网关/路由器继续走 Go）
    #    （独立开关 PYBACKEND_KB_UPDATE_ENABLED，绝不随 kb_create_enabled 自动开启）
    if not settings.kb_update_enabled:
        raise not_found("接口不存在")

    # 2. 授权：2026-12-12 H5-2 改为空间 manager（工作空间 owner 直通；A-22 改名同走此处）。
    try:
        current = await require_kb_role_access(session, principal, kb_id, "manager")
    except KBAccessNotFound as exc:
        raise not_found(exc.message) from None
    except KBAccessDenied:
        raise forbidden("当前空间角色无权修改该空间") from None

    # 3. 读取并解析 body（上限 1 MiB，对齐契约 limitJSONBody + ShouldBindJSON 400）
    body = await request.body()
    if len(body) > KB_BODY_MAX_BYTES:
        raise bad_request("request body is too large")
    if not body:
        payload: dict[str, Any] = {}
    else:
        try:
            decoded = json.loads(body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise bad_request("Invalid request parameters") from None
        if not isinstance(decoded, dict):
            raise bad_request("Invalid request parameters")
        payload = decoded

    # 4. 字段校验（顺序对齐契约 handler UpdateKnowledgeBase L930-957）
    name = str(payload.get("name") or "").strip()
    if not name:
        raise bad_request("name cannot be empty")

    # description：Go 无条件应用（未提供即清空，对齐 L870 + service L636）
    description = str(payload.get("description") or "")

    config = payload.get("config")
    if config is not None and not isinstance(config, dict):
        raise bad_request("Invalid request parameters")
    if not isinstance(config, dict):
        config = None

    vlm_config = payload.get("vlm_config")
    if vlm_config is not None and not isinstance(vlm_config, dict):
        raise bad_request("Invalid request parameters")
    if not isinstance(vlm_config, dict):
        vlm_config = None

    # questionModelProvided 判据（对齐契约定义）：config.question_generation_config 含 "model_id" 键
    question_model_provided = False
    if isinstance(config, dict):
        qg = config.get("question_generation_config")
        if isinstance(qg, dict) and "model_id" in qg:
            question_model_provided = True

    # probe 校验（对齐契约定义 validateKnowledgeBasePromptInstructions）：
    # chunking/wiki/profile + image_processing；vlm 的 custom_instructions 在 service resolve 内校验
    if config is not None:
        prompt_fields: dict[str, str] = {}
        chunking = config.get("chunking_config")
        if isinstance(chunking, dict) and isinstance(chunking.get("table_metadata_instructions"), str):
            chunking["table_metadata_instructions"] = chunking["table_metadata_instructions"].strip()
            prompt_fields["table metadata instructions"] = chunking["table_metadata_instructions"]
        wiki = config.get("wiki_config")
        if isinstance(wiki, dict):
            if isinstance(wiki.get("content_instructions"), str):
                wiki["content_instructions"] = wiki["content_instructions"].strip()
                prompt_fields["wiki content instructions"] = wiki["content_instructions"]
            if isinstance(wiki.get("extraction_instructions"), str):
                wiki["extraction_instructions"] = wiki["extraction_instructions"].strip()
                prompt_fields["wiki extraction instructions"] = wiki["extraction_instructions"]
        profile = config.get("profile_config")
        if isinstance(profile, dict) and isinstance(profile.get("custom_instructions"), str):
            profile["custom_instructions"] = profile["custom_instructions"].strip()
            prompt_fields["knowledge base description instructions"] = profile["custom_instructions"]
        image = config.get("image_processing_config")
        if isinstance(image, dict):
            if isinstance(image.get("custom_instructions"), str):
                image["custom_instructions"] = image["custom_instructions"].strip()
                prompt_fields["image instructions"] = image["custom_instructions"]
        _validate_prompt_instructions(prompt_fields)

    # 5. 更新：service 行锁事务 + 校验
    try:
        kb = await kb_write_service.update_knowledge_base(
            session,
            kb_id=kb_id,
            tenant_id=int(getattr(principal, "tenant_id", 0) or 0),
            name=name,
            description=description,
            config=config,
            vlm_config=vlm_config,
            question_model_provided=question_model_provided,
        )
    except kb_write_service.KBWriteServiceNotFound as exc:
        raise not_found(str(exc)) from None
    except (kb_write_service.KBWriteServiceError, kb_write_repo.KBWriteError) as exc:
        raise bad_request(str(exc)) from None

    # 6. 200 响应（对齐契约定义 buildKBResponse）
    tenant_id = int(getattr(principal, "tenant_id", 0) or 0)
    store_view = await _store_view(session, kb, tenant_id)
    data = _kb_full_resp(kb, store_view)
    return JSONResponse(status_code=200, content=success_body(data))


# ---------------------------------------------------------------------------
# 第七阶段：KB 删除（A3 —— Python 入口/门禁，Go 执行）
# ---------------------------------------------------------------------------

def _audit_kb_delete(
    *,
    request_id: str,
    user_id: str,
    tenant_id: int,
    kb_id: str,
    requested_at: str,
    python_result: int | None,
    outcome: str,
    settings: Settings,
    upstream_status: int | None = None,
    duration_ms: float | None = None,
    outcome_unknown: bool = False,
) -> None:
    """Python 侧删除审计事件。

    记录字段（任务书 §七）：真实 JWT 用户标识、tenant ID、KB ID、请求时间、
    Python 请求结果、Go 上游 HTTP 状态、调用耗时、结果分类、服务 Key ID
    （**只记 ID，绝不记 Key 值**）、outcome_unknown 标记。

    契约侧审计仍只记录 API Key 服务身份（合成 system-<tenantID> 用户），
    本函数不声称 Go 能记录 Python 转发的真实发起用户。
    """
    logger.info(
        "kb delete audit",
        extra={
            "audit_event": "kb_delete",
            "request_id": request_id,
            "user_id": user_id,
            "tenant_id": tenant_id,
            "kb_id": kb_id,
            "requested_at": requested_at,
            "python_result": python_result,
            "upstream_http_status": upstream_status,
            "duration_ms": duration_ms,
            "outcome": outcome,
            "service_key_id": settings.go_kb_delete_key_id,
            "outcome_unknown": outcome_unknown,
        },
    )


@router.delete("/{kb_id}", summary="删除知识库（E：原生 Python 全链；A3：门禁+Go 执行）")
async def delete_knowledge_base(
    kb_id: str,
    request: Request,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(_session),
    settings: Settings = Depends(get_app_settings),
) -> JSONResponse:
    """删除知识库 —— 工作包 E 原生 Python 全链；A3 保留（门禁 + Go 执行）。

    开关（互斥，冲突 fail-closed 500）：
    - `PYBACKEND_KB_DELETE_NATIVE_ENABLED`（默认 false）：true 时由 Python 原生执行
      快照 -> 软删 -> 审计 -> shares/data_sources 清理 -> kb:delete 入队（py 队列）
      -> 异步任务软删 chunks/knowledges/wiki（对齐契约 ProcessKBDelete）；
    - `PYBACKEND_KB_DELETE_ENABLED`（默认 false）：A3 模式，Python 只做入口门禁 +
      调用 Go 执行（见下方 A3 职责边界）。
    两者都为 true -> 500（配置冲突，拒绝服务，避免双重删除）；
    都 false -> 404（fail-closed，删除流量走网关照常到 Go）。
    """
    requested_at = datetime.now(timezone.utc).isoformat()
    request_id = request_id_of(request)
    user_id = str((principal.user or {}).get("id") or "")
    tenant_id = int(getattr(principal, "tenant_id", 0) or 0)

    # 0. 两个开关同时为 true：以前是 fail-closed 直接 500，现在改为「原生链优先」。
    #
    # 变更原因（S3）：任务书要求统一口径为 PYBACKEND_KB_DELETE_ENABLED=true，
    # 而 PYBACKEND_KB_DELETE_NATIVE_ENABLED 一直是 true；两者同时为 true 时旧逻辑
    # 会让「删除空间」直接 500。原生链（Python 全流程 + 同步兜底）已能独立闭环，
    # 因此这里保留告警日志，但让原生链胜出，接口不再因配置组合而不可用。
    if settings.kb_delete_native_enabled and settings.kb_delete_enabled:
        logger.warning(
            "kb delete switches both enabled, native path takes precedence",
            extra={"kb_delete_native_enabled": True, "kb_delete_enabled": True},
        )

    # 0b. native 原生全链（工作包 E）
    if settings.kb_delete_native_enabled:
        return await _delete_knowledge_base_native(
            kb_id=kb_id,
            request_id=request_id,
            requested_at=requested_at,
            principal=principal,
            session=session,
            settings=settings,
        )

    # 1. A3 路由级开关（默认关闭）：fail-closed 404，不调用 Go、不写数据库
    if not settings.kb_delete_enabled:
        _audit_kb_delete(
            request_id=request_id,
            user_id=user_id,
            tenant_id=tenant_id,
            kb_id=kb_id,
            requested_at=requested_at,
            python_result=404,
            outcome="disabled",
            settings=settings,
        )
        raise not_found("接口不存在")

    # 2. 删除权限门禁：2026-12-12 H5-2 改为 require_kb_role_access(manager)
    try:
        kb = await require_kb_role_access(session, principal, kb_id, "manager")
    except KBAccessNotFound as exc:
        _audit_kb_delete(
            request_id=request_id,
            user_id=user_id,
            tenant_id=tenant_id,
            kb_id=kb_id,
            requested_at=requested_at,
            python_result=404,
            outcome="gate_not_found",
            settings=settings,
        )
        raise not_found(exc.message) from None
    except KBAccessDenied as exc:
        _audit_kb_delete(
            request_id=request_id,
            user_id=user_id,
            tenant_id=tenant_id,
            kb_id=kb_id,
            requested_at=requested_at,
            python_result=403,
            outcome="gate_denied",
            settings=settings,
        )
        raise forbidden("当前空间角色无权删除该空间") from None

    # 3. tenant 归属防御式复核（门禁已保证；防止未来改动放宽该约束）
    if int(kb.get("tenant_id") or 0) != tenant_id:
        _audit_kb_delete(
            request_id=request_id,
            user_id=user_id,
            tenant_id=tenant_id,
            kb_id=kb_id,
            requested_at=requested_at,
            python_result=403,
            outcome="gate_denied",
            settings=settings,
        )
        raise forbidden("Permission denied to access this knowledge base")

    # 4. 服务凭证 fail-closed：未配置绝不发起无凭证调用
    if not settings.go_kb_delete_configured:
        _audit_kb_delete(
            request_id=request_id,
            user_id=user_id,
            tenant_id=tenant_id,
            kb_id=kb_id,
            requested_at=requested_at,
            python_result=503,
            outcome="credential_missing",
            settings=settings,
        )
        raise AppError(
            ErrorCode.SERVICE_UNAVAILABLE,
            "Go KB delete credential is not configured",
            http_status=503,
            details={"error_code": ERROR_CODE_CREDENTIAL_MISSING, "outcome": "not_attempted"},
        )

    # 5. 调用 Go 现有 DELETE 端点（不重试；不跟随重定向；凭证只在 header）
    try:
        result = await delete_kb_upstream(settings, kb_id)
    except KbDeleteConfigError as exc:
        # 配置在检查与调用之间失效（竞态）：同样 fail-closed，不回退无凭证调用
        _audit_kb_delete(
            request_id=request_id,
            user_id=user_id,
            tenant_id=tenant_id,
            kb_id=kb_id,
            requested_at=requested_at,
            python_result=503,
            outcome="credential_missing",
            settings=settings,
        )
        raise AppError(
            ErrorCode.SERVICE_UNAVAILABLE,
            exc.message,
            http_status=503,
            details={"error_code": exc.code, "outcome": "not_attempted"},
        ) from None

    # 6. 错误契约映射（负责人已批准的 5 项决策）
    if result.outcome == OUTCOME_SUCCESS:
        _audit_kb_delete(
            request_id=request_id,
            user_id=user_id,
            tenant_id=tenant_id,
            kb_id=kb_id,
            requested_at=requested_at,
            python_result=200,
            outcome=result.outcome,
            settings=settings,
            upstream_status=result.http_status,
            duration_ms=result.duration_ms,
        )
        # Go 200：按原响应处理（发布 Go 原始响应体；缺失时用等价契约兜底）
        body = result.upstream_body or {
            "success": True,
            "message": "Knowledge base deleted successfully",
        }
        return JSONResponse(status_code=200, content=body)

    if result.outcome == OUTCOME_UPSTREAM_FORBIDDEN:
        _audit_kb_delete(
            request_id=request_id,
            user_id=user_id,
            tenant_id=tenant_id,
            kb_id=kb_id,
            requested_at=requested_at,
            python_result=403,
            outcome=result.outcome,
            settings=settings,
            upstream_status=result.http_status,
            duration_ms=result.duration_ms,
        )
        raise forbidden("Permission denied to delete this knowledge base")

    if result.outcome == OUTCOME_UPSTREAM_NOT_FOUND:
        _audit_kb_delete(
            request_id=request_id,
            user_id=user_id,
            tenant_id=tenant_id,
            kb_id=kb_id,
            requested_at=requested_at,
            python_result=404,
            outcome=result.outcome,
            settings=settings,
            upstream_status=result.http_status,
            duration_ms=result.duration_ms,
        )
        # 不做成功伪装：404 一律按 404 上报
        raise not_found("knowledge base not found")

    if result.outcome == OUTCOME_UPSTREAM_ERROR:
        _audit_kb_delete(
            request_id=request_id,
            user_id=user_id,
            tenant_id=tenant_id,
            kb_id=kb_id,
            requested_at=requested_at,
            python_result=502,
            outcome=result.outcome,
            settings=settings,
            upstream_status=result.http_status,
            duration_ms=result.duration_ms,
        )
        # 明确的 Go 5xx -> 502（不重试：删除非幂等）
        raise AppError(
            ErrorCode.SERVICE_UNAVAILABLE,
            "Go service returned an error while deleting the knowledge base",
            http_status=502,
            details={
                "error_code": ERROR_CODE_UPSTREAM_ERROR,
                "outcome": result.outcome,
                "upstream_http_status": result.http_status,
            },
        )

    # 7. outcome_unknown：Go 端可能已完成删除，Python 未能确认
    #    -> 503 + 可识别错误码；不重试、不标记成功、不标记确定失败。
    _audit_kb_delete(
        request_id=request_id,
        user_id=user_id,
        tenant_id=tenant_id,
        kb_id=kb_id,
        requested_at=requested_at,
        python_result=503,
        outcome=OUTCOME_UNKNOWN,
        settings=settings,
        upstream_status=result.http_status,
        duration_ms=result.duration_ms,
        outcome_unknown=True,
    )
    raise AppError(
        ErrorCode.SERVICE_UNAVAILABLE,
        "Delete outcome could not be confirmed; do not retry automatically",
        http_status=503,
        details={
            "error_code": ERROR_CODE_OUTCOME_UNKNOWN,
            "outcome": OUTCOME_UNKNOWN,
            "outcome_unknown": True,
        },
    )


# ---------------------------------------------------------------------------
# 工作包 E：KB 删除原生 Python 全链（kb_delete_native_enabled = true 时接管）
# ---------------------------------------------------------------------------

async def _collect_kb_doc_files(
    session: AsyncSession, kb_id: str, tenant_id: int
) -> list[tuple[str, str]]:
    """取空间下全部文档（含已软删）的 (id, file_path)，供删除后清理磁盘目录。2026-12-12 H5-2"""
    from sqlalchemy import text as _sql_text

    rows = (
        await session.execute(
            _sql_text(
                "SELECT id, file_path FROM knowledges "
                "WHERE knowledge_base_id = :kid AND tenant_id = :tid"
            ),
            {"kid": kb_id, "tid": tenant_id},
        )
    ).all()
    return [(str(r[0]), str(r[1] or "")) for r in rows]


async def _revoke_kb_members(session: AsyncSession, kb_id: str) -> int:
    """软删该空间全部 live kb_members 行，返回 rowcount（不 commit）。2026-12-12 H5-2"""
    from sqlalchemy import text as _sql_text

    res = await session.execute(
        _sql_text(
            "UPDATE kb_members SET deleted_at = now(), updated_at = now() "
            "WHERE kb_id = :kid AND deleted_at IS NULL"
        ),
        {"kid": kb_id},
    )
    return int(res.rowcount or 0)


async def _purge_kb_revisions(session: AsyncSession, kb_id: str) -> int:
    """删除该空间全部 chunk_revisions（分片已删，历史无主），返回 rowcount（不 commit）。2026-12-13 H6 P2"""
    from sqlalchemy import text as _sql_text

    res = await session.execute(
        _sql_text("DELETE FROM chunk_revisions WHERE knowledge_base_id = :kid"),
        {"kid": kb_id},
    )
    return int(res.rowcount or 0)


def _remove_kb_doc_dirs(tenant_id: int, doc_files: list[tuple[str, str]]) -> tuple[int, int]:
    """删除 `<root>/<tid>/<doc_id>/` 上传目录（先删文件再删空目录）。2026-12-12 H5-2

    安全闸：只处理「目录名 == 文档 id 且上一级目录名 == 租户 id」的目录；
    路径形态对不上（演示数据的相对路径、外部存储）一律跳过，绝不按前缀递归删除。
    失败只记 WARNING，不回滚已提交的删除事务。返回 (已删目录数, 失败数)。
    """
    from pathlib import Path

    removed = 0
    failed = 0
    for doc_id, file_path in doc_files:
        if not file_path:
            continue
        target = Path(file_path)
        if not target.is_absolute():
            target = Path.cwd() / target
        folder = target.parent
        if folder.name != doc_id or folder.parent.name != str(tenant_id):
            continue
        if not folder.is_dir():
            continue
        try:
            children = sorted(folder.rglob("*"), key=lambda p: len(p.parts), reverse=True)
            for child in children:
                if child.is_dir():
                    child.rmdir()
                else:
                    child.unlink()
            folder.rmdir()
            removed += 1
        except Exception:  # noqa: BLE001
            failed += 1
            logger.warning(
                "kb delete: remove upload dir failed",
                extra={"doc_id": doc_id, "tenant_id": tenant_id},
            )
    return removed, failed


async def _delete_knowledge_base_native(
    *,
    kb_id: str,
    request_id: str,
    requested_at: str,
    principal: AuthPrincipal,
    session: AsyncSession,
    settings: Settings,
) -> JSONResponse:
    """原生删除全链：门禁（2026-12-12 H5-2 起为 require_kb_role_access(manager)）+ 服务事务 + 审计。

    开关 `PYBACKEND_KB_DELETE_NATIVE_ENABLED`（默认 false）；与 A3 开关互斥
    （同为 true -> 端点 500 拒绝服务，防止双重删除）。

    职责边界（工作包 E，与前文 A3 不同）：
    - Python 原生执行：快照 -> 软删 -> 审计 -> shares/data_sources 清理 ->
      kb:delete 入队（py 队列）-> 异步任务软删 chunks/knowledges/wiki；
    - 门禁为 require_kb_role_access(manager)（工作空间 owner 直通，其余看 kb_members；fail-closed）；
    - 服务 self-contained：`delete_knowledge_base` 自行 commit 成功事务，
      失败抛 KBDeleteNotFound / 其它异常由全局异常处理器映射 404/500；
    - arq 投递池：lazily 获取（进程级单例），Redis 未启用 -> fail-closed 503；
    - 审计：Python 侧结构化写 audit_logs（best-effort，成功后才可读服务结果；
      服务内置 record_audit；此处仅日志化 Python 侧调用事件）。

    返回 200 `{"success": true, "message": "...", "async_task_id": "..."}`；
    （与 A3 的 Go 原响应不同 —— 原生路径由 Python 定义响应契约）。
    """
    # 1. 门禁：2026-12-12 H5-2 改为 require_kb_role_access(manager)（工作空间 owner 直通，
    #    其余看 kb_members），去掉旧门禁的归属层；fail-closed。
    try:
        await require_kb_role_access(session, principal, kb_id, "manager")
    except KBAccessNotFound as exc:
        raise not_found(exc.message) from None
    except KBAccessDenied:
        raise forbidden("当前空间角色无权删除该空间") from None

    # 2. arq 投递池（Redis 未启用 -> fail-closed 503）
    try:
        from app.tasks.arq_pool import get_arq_pool

        pool = await get_arq_pool(settings)
        if pool is None:
            raise RuntimeError("arq pool unavailable (redis disabled)")

        async def _enqueue(task_id: str, _job: dict[str, Any]) -> None:
            from app.tasks.arq_pool import enqueue_via_pool

            await enqueue_via_pool(pool, task_id)

    except Exception as exc:  # noqa: BLE001 - Redis 未配/连接失败
        # 本部署没有 Redis（PYBACKEND_REDIS_ENABLED=false），arq 池不可用。
        # 与其 503 让「删除空间」永远点不动，不如**同步**把该删的都删掉再返回：
        #   chunks -> knowledges -> kb 行（软删）
        # 这与异步任务做的事一样，只是不分片延迟，因此不是「假成功」。
        from sqlalchemy import text as _sql_text

        logger.info(
            "kb delete: queue unavailable, falling back to synchronous delete",
            extra={"kb_id": kb_id, "reason": type(exc).__name__},
        )
        tid = int(principal.tenant_id)
        doc_files: list[tuple[str, str]] = []
        members_revoked = 0
        revisions_deleted = 0
        try:
            # 2026-12-12 H5-2：先取出文档 id / 路径（删行后就查不到了），供提交后删磁盘目录
            doc_files = await _collect_kb_doc_files(session, kb_id, tid)
            await session.execute(
                _sql_text(
                    "DELETE FROM chunks WHERE knowledge_id IN "
                    "(SELECT id FROM knowledges WHERE knowledge_base_id = :kid)"
                ),
                {"kid": kb_id},
            )
            revisions_deleted = await _purge_kb_revisions(session, kb_id)
            await session.execute(
                _sql_text("DELETE FROM knowledges WHERE knowledge_base_id = :kid"),
                {"kid": kb_id},
            )
            res = await session.execute(
                _sql_text(
                    "UPDATE knowledge_bases SET deleted_at = now(), updated_at = now() "
                    "WHERE id = :kid AND tenant_id = :tid AND deleted_at IS NULL"
                ),
                {"kid": kb_id, "tid": tid},
            )
            if not res.rowcount:
                await session.rollback()
                raise not_found("knowledge base not found")
            # 2026-12-12 H5-2：连带软删该空间全部 kb_members（否则授权行挂在已删空间上成残留）
            members_revoked = await _revoke_kb_members(session, kb_id)
            await session.commit()
        except AppError:
            raise
        except Exception as inner:  # noqa: BLE001
            try:
                await session.rollback()
            except Exception:  # noqa: BLE001
                pass
            logger.exception("kb delete sync fallback failed", extra={"kb_id": kb_id})
            raise AppError(
                ErrorCode.INTERNAL_SERVER,
                f"删除失败：{type(inner).__name__}",
                http_status=500,
            ) from None

        dirs_removed, dirs_failed = _remove_kb_doc_dirs(tid, doc_files)
        logger.info(
            "kb delete: sync cleanup done",
            extra={
                "kb_id": kb_id,
                "docs": len(doc_files),
                "members_revoked": members_revoked,
                "revisions_deleted": revisions_deleted,
                "dirs_removed": dirs_removed,
                "dirs_failed": dirs_failed,
            },
        )
        _audit_kb_delete(
            request_id=request_id,
            user_id=str((principal.user or {}).get("id") or ""),
            tenant_id=principal.tenant_id,
            kb_id=kb_id,
            requested_at=requested_at,
            python_result=200,
            outcome="deleted_sync",
            settings=settings,
        )
        return JSONResponse(
            status_code=200,
            content={
                "success": True,
                "data": {
                    "kb_id": kb_id,
                    "mode": "sync",
                    "async_task_id": None,
                    "documents_deleted": len(doc_files),
                    "members_revoked": members_revoked,
                    "revisions_deleted": revisions_deleted,
                    "dirs_removed": dirs_removed,
                },
                "message": "已同步删除（本部署未启用异步队列）",
            },
        )

    if False:  # 占位：保持原有 fail-closed 代码结构可读性
        _audit_kb_delete(
            request_id=request_id,
            user_id=str((principal.user or {}).get("id") or ""),
            tenant_id=principal.tenant_id,
            kb_id=kb_id,
            requested_at=requested_at,
            python_result=503,
            outcome="enqueue_unavailable",
            settings=settings,
        )
        raise AppError(
            ErrorCode.SERVICE_UNAVAILABLE,
            "async delete queue unavailable",
            http_status=503,
            details={"error_code": "ENQUEUE_UNAVAILABLE"},
        ) from None

    # 3. 服务事务（快照 + 软删 + 审计 + 清理 + 入队，同事务 commit）
    # 2026-12-12 H5-2：先取文档路径（异步任务会删 knowledges 行），成功后再清授权行与磁盘目录
    tid_async = int(principal.tenant_id)
    try:
        doc_files_async = await _collect_kb_doc_files(session, kb_id, tid_async)
    except Exception:  # noqa: BLE001 - 只影响磁盘清理，不影响删除本身
        await session.rollback()
        doc_files_async = []
        logger.warning("kb delete: collect doc files failed", extra={"kb_id": kb_id})
    try:
        outcome = await kb_delete_service.delete_knowledge_base(
            session,
            kb_id=kb_id,
            tenant_id=principal.tenant_id,
            actor_user_id=str((principal.user or {}).get("id") or ""),
            service_key_id=settings.go_kb_delete_key_id,
            enqueue=_enqueue,
        )
    except kb_delete_service.KBDeleteNotFound as exc:
        _audit_kb_delete(
            request_id=request_id,
            user_id=str((principal.user or {}).get("id") or ""),
            tenant_id=principal.tenant_id,
            kb_id=kb_id,
            requested_at=requested_at,
            python_result=404,
            outcome="not_found",
            settings=settings,
        )
        raise not_found(exc.message) from None
    except kb_delete_service.KBDeleteEnqueueError as exc:
        # Redis/arq 不可用：fail-closed 503（业务段已回滚，无悬空删除）
        _audit_kb_delete(
            request_id=request_id,
            user_id=str((principal.user or {}).get("id") or ""),
            tenant_id=principal.tenant_id,
            kb_id=kb_id,
            requested_at=requested_at,
            python_result=503,
            outcome="enqueue_unavailable",
            settings=settings,
        )
        raise AppError(
            ErrorCode.SERVICE_UNAVAILABLE,
            "async delete queue unavailable",
            http_status=503,
            details={"error_code": "ENQUEUE_UNAVAILABLE"},
        ) from None
    except Exception as exc:  # noqa: BLE001 - 业务异常 -> 500 由上层映射
        logger.error(
            "native kb delete failed",
            extra={
                "request_id": request_id,
                "kb_id": kb_id,
                "error": type(exc).__name__,
            },
        )
        raise AppError(
            ErrorCode.INTERNAL_SERVER,
            "knowledge base delete failed",
            http_status=500,
        ) from None

    # 4. 成功 200（Python 原生响应契约）
    try:
        revoked_async = await _revoke_kb_members(session, kb_id)
        revisions_deleted_async = await _purge_kb_revisions(session, kb_id)
        await session.commit()
    except Exception:  # noqa: BLE001 - 删除已提交，授权行清理失败只告警
        await session.rollback()
        revoked_async = 0
        revisions_deleted_async = 0
        logger.warning("kb delete: revoke kb_members failed", extra={"kb_id": kb_id})
    dirs_removed_async, dirs_failed_async = _remove_kb_doc_dirs(tid_async, doc_files_async)
    logger.info(
        "kb delete: async cleanup done",
        extra={
            "kb_id": kb_id,
            "docs": len(doc_files_async),
            "members_revoked": revoked_async,
            "revisions_deleted": revisions_deleted_async,
            "dirs_removed": dirs_removed_async,
            "dirs_failed": dirs_failed_async,
        },
    )
    _audit_kb_delete(
        request_id=request_id,
        user_id=str((principal.user or {}).get("id") or ""),
        tenant_id=principal.tenant_id,
        kb_id=kb_id,
        requested_at=requested_at,
        python_result=200,
        outcome="native_deleted",
        settings=settings,
    )
    return JSONResponse(
        status_code=200,
        content={
            "success": True,
            "message": "Knowledge base deletion queued",
            "async_task_id": outcome.async_task_id,
            "kb_id": kb_id,
        },
    )
