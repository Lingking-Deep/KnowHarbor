"""知识库复制端点 —— 阶段 C1（duplicate / copy·progress）。

## 这组端点为什么由 Python 独立承担

`POST /knowledge-bases/{id}/duplicate` 与 `GET /knowledge-bases/copy/progress/{task_id}`
在 契约侧 `coreOnly` 模式下**未注册路由**，实测返回 gin 裸 `404 page not found`。
它们是真实功能缺口，属「能力补齐」，按任务书 §E1 口径**不计入 A 口径**。

## duplicate 的语义：只复制设置，不复制内容

Go `DuplicateKnowledgeBase`（`契约定义:1549`）
的注释写得非常明确：

    creates a new KB from the source KB's settings only.
    Runtime/content state is deliberately reset so this path never copies
    knowledge entries, chunks, FAQ content, wiki pages, indexes, shares or pins.

这使它**天然是纯 PostgreSQL 操作** —— 读源行、写新行，不触 embedding、
不碰 DocReader、不读对象存储，完全落在 AGENTS.md §2「Python 承担业务管理」
的边界内。若换成 `POST /knowledge-bases/copy`（异步全量克隆），
就必须复制文件与向量索引，那**不可**由 Python 承接。

## 为什么这不等于「把没迁移的端点转发给 Go」

这里没有任何 Go HTTP 调用：路由由 Python 注册、鉴权由 Python 做、
SQL 由 Python 发、响应由 Python 拼。真空缺不是转发。

## 契约对齐依据

- 路由与中间件：`路由契约:359-364`
  （`g.Contributor()` + `g.KBAccessRead("id")`）
- Handler：`契约定义:1682`（`DuplicateKnowledgeBase`）
- Service：`契约定义:1549`
- 名称生成：`buildDuplicateKnowledgeBaseName`（:1646）
- 进度读取：`契约定义:1059`
"""

from __future__ import annotations

import datetime as dt
import json
import os
import uuid
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppError, ErrorCode, bad_request, forbidden, not_found, unauthorized
from app.core.logging import get_logger
from app.core.responses import success_body
from app.db.session import get_write_session
from app.middleware.auth import AuthPrincipal, get_principal
from app.services.kb_audit import record_kb_activity
from app.services.kb_authorization import (
    KBAccessDenied,
    KBAccessNotFound,
    resolve_kb_access,
)

logger = get_logger(__name__)

router = APIRouter(prefix="/knowledge-bases", tags=["知识库"])

# 对齐 契约层的 1 MiB body 上限（`limitJSONBody`）
_BODY_MAX_BYTES = 1 << 20

# Contributor 及以上的租户角色等级（对齐契约 g.Contributor() =
# `RequireRole(TenantRoleContributor)`）。与 knowledge_bases.py 保持同值。
_ROLE_LEVEL: dict[str, int] = {
    "": 0,
    "viewer": 1,
    "contributor": 2,
    "editor": 2,
    "admin": 3,
    "owner": 4,
}

# 对齐契约 types.IndexingStrategy 的零值判定与 `DefaultIndexingStrategy()`。
_DEFAULT_INDEXING_STRATEGY: dict[str, bool] = {
    "vector_enabled": True,
    "keyword_enabled": True,
    "wiki_enabled": False,
    "graph_enabled": False,
}

# 复制时**必须**重置的运行时/内容状态。逐条对应 Go service L1574-1596：
#   GeneratedProfile=nil（副本没有文档，沿用会描述不存在的文档）
#   Name=生成名 / ID=新 UUID / TenantID=调用者 / CreatorID=调用者
#   CreatedAt/UpdatedAt=now / DeletedAt=零值 / IsTemporary=false
#   IsPinned=false / PinnedAt=nil（置顶是个人维度，不是可继承属性）
#   KnowledgeCount/ChunkCount=0 / IsProcessing=false / ProcessingCount=0
#   ShareCount=0 / CreatorName=""
# 这些字段里只有一部分是本实现的真实列，其余是「查询时计算」的（Go 标 gorm:"-"），
# 因此下方 SQL 只写真实列，响应层再补零值。
_SOURCE_SELECT_COLUMNS = (
    "id, name, type, description, tenant_id, creator_id, is_temporary, "
    "chunking_config, image_processing_config, embedding_model_id, summary_model_id, "
    "vlm_config, asr_config, cos_config, storage_provider_config, storage_backend_id, "
    "vector_store_id, extract_config, faq_config, question_generation_config, "
    "auto_tag_config, profile_config, indexing_strategy, wiki_config"
)


async def _write_session(request: Request) -> Any:
    """可写会话。

    `get_app_settings` 是 `Depends()` 用的请求级读取器（`request.app.state.settings`），
    定义在 `app/api/deps.py`；`app/core/config.py` 里只有无参的 `get_settings()`。
    写错模块会在容器里 ImportError，让所有走本依赖的端点 500 ——
    单测注入自定义 session 覆盖不到，只有端到端调用才暴露。
    """
    from app.api.deps import get_app_settings

    settings = get_app_settings(request)
    async for session in get_write_session(settings):
        yield session


async def _read_body(request: Request) -> dict[str, Any]:
    body = await request.body()
    if len(body) > _BODY_MAX_BYTES:
        raise bad_request("request body is too large")
    if not body:
        return {}
    try:
        decoded = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise bad_request("Invalid request parameters") from None
    if not isinstance(decoded, dict):
        raise bad_request("Invalid request parameters")
    return decoded


def _tenant_role(principal: AuthPrincipal) -> str:
    return str(getattr(principal, "role", "") or "").lower()


def _require_contributor(principal: AuthPrincipal) -> None:
    """对齐契约 g.Contributor()：角色不足 → 裸 403（与契约中间件形态一致）。

    契约层的 `RequireRole` 中间件直接 `c.AbortWithStatusJSON(403, ...)`，
    不走业务错误信封；Python 侧其它 KB 写端点也保持同一形态，
    以免前端对「角色不足」和「业务拒绝」产生两种解析路径。
    """
    if _ROLE_LEVEL.get(_tenant_role(principal), 0) < _ROLE_LEVEL["contributor"]:
        raise forbidden("insufficient role")


# ---------------------------------------------------------------------------
# 名称生成（对齐 buildDuplicateKnowledgeBaseName）
# ---------------------------------------------------------------------------

def _copy_suffix(locale: str) -> str:
    """对齐 duplicateKBCopySuffix。

    语言来源优先级对齐 契约层的 Language 中间件：
    `WEKNORA_LANGUAGE` 环境变量 > `Accept-Language` 首段 > 硬编码 `zh-CN`。
    """
    loc = (locale or "").lower()
    if loc.startswith("zh"):
        return " 副本"
    if loc.startswith("ko"):
        return " 사본"
    if loc.startswith("ru"):
        return " копия"
    return " Copy"


def _default_kb_name(locale: str) -> str:
    loc = (locale or "").lower()
    if loc.startswith("zh"):
        return "知识库"
    if loc.startswith("ko"):
        return "지식베이스"
    if loc.startswith("ru"):
        return "База знаний"
    return "Knowledge Base"


def _resolve_locale(request: Request) -> str:
    env_lang = (os.environ.get("WEKNORA_LANGUAGE") or "").strip()
    if env_lang:
        return env_lang
    header = request.headers.get("accept-language") or ""
    first = header.split(",", 1)[0]
    tag = first.split(";", 1)[0].strip()
    return tag or "zh-CN"


async def _build_duplicate_name(
    session: AsyncSession, tenant_id: int, source_name: str, locale: str
) -> str:
    """对齐 buildDuplicateKnowledgeBaseName。

    「源名 + 后缀」，若已存在则依次试「源名 + 后缀 + 2/3/4...」。
    注意 契约层的拼接是 `fmt.Sprintf("%s%s %d", base, suffix, i)` ——
    后缀和数字之间有一个空格，而首次候选没有数字。这里逐字符照抄。
    """
    suffix = _copy_suffix(locale)
    base_name = (source_name or "").strip() or _default_kb_name(locale)

    rows = (
        await session.execute(
            text("SELECT name FROM knowledge_bases WHERE tenant_id = :tid AND deleted_at IS NULL"),
            {"tid": tenant_id},
        )
    ).scalars().all()
    existing = {str(n) for n in rows if n is not None}

    candidate = base_name + suffix
    if candidate not in existing:
        return candidate
    i = 2
    while True:
        candidate = f"{base_name}{suffix} {i}"
        if candidate not in existing:
            return candidate
        i += 1


# ---------------------------------------------------------------------------
# 配置归一化（对齐 EnsureDefaults + Normalize + cloneKnowledgeBaseConfiguration）
# ---------------------------------------------------------------------------

def _as_dict(value: Any) -> dict[str, Any] | None:
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        try:
            decoded = json.loads(value)
        except ValueError:
            return None
        return decoded if isinstance(decoded, dict) else None
    return None


def _normalize_cloned_config(kb: dict[str, Any]) -> None:
    """就地应用 契约层的 EnsureDefaults + Normalize。

    逐条对齐 `数据类型契约:882`：

    - `Type == ""` → `document`；
    - 非 FAQ → `FAQConfig = nil`（整体删键，因为 Go 该字段无 omitempty，
      nil 会输出 `null`；jsonb 列写 NULL 比写 `{}` 更诚实 —— `{}` 会让
      `writableFAQKnowledgeBase` 误判为「有 FAQ 配置」）；
    - 非 document → `AutoTagConfig` / `ProfileConfig` 置 nil；
    - FAQ 类型且配置缺失 → 补 `index_mode=question_answer` +
      `question_index_mode=combined`；
    - `IndexingStrategy` 全零（或缺失）→ `DefaultIndexingStrategy()`；
    - `ExtractConfig.Enabled == true` 且 graph 未开 → 反推 `graph_enabled = true`
      （老字段单向同步，Go 明确注释「Sync legacy ExtractConfig.Enabled」）；
    - `VectorStoreID == ""` → nil（`Normalize`）。
    """
    kb_type = str(kb.get("type") or "")
    if not kb_type:
        kb_type = "document"
        kb["type"] = kb_type

    if kb_type != "faq":
        kb["faq_config"] = None
    if kb_type != "document":
        kb["auto_tag_config"] = None
        kb["profile_config"] = None

    if kb_type == "faq":
        faq_cfg = _as_dict(kb.get("faq_config")) or {}
        faq_cfg.setdefault("index_mode", "question_answer")
        faq_cfg.setdefault("question_index_mode", "combined")
        if not faq_cfg.get("index_mode"):
            faq_cfg["index_mode"] = "question_answer"
        if not faq_cfg.get("question_index_mode"):
            faq_cfg["question_index_mode"] = "combined"
        kb["faq_config"] = faq_cfg

    strategy = _as_dict(kb.get("indexing_strategy")) or {}
    if not any(
        strategy.get(flag) for flag in ("vector_enabled", "keyword_enabled", "wiki_enabled", "graph_enabled")
    ):
        strategy = dict(_DEFAULT_INDEXING_STRATEGY)
    extract_cfg = _as_dict(kb.get("extract_config"))
    if extract_cfg and extract_cfg.get("enabled") and not strategy.get("graph_enabled"):
        strategy["graph_enabled"] = True
    kb["indexing_strategy"] = strategy

    if kb.get("vector_store_id") == "":
        kb["vector_store_id"] = None


# ---------------------------------------------------------------------------
# POST /knowledge-bases/{id}/duplicate
# ---------------------------------------------------------------------------

@router.post("/{kb_id}/duplicate", summary="创建知识库副本（仅设置，不含内容）", response_model=None)
async def duplicate_knowledge_base(
    kb_id: str,
    request: Request,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(_write_session),
) -> Any:
    """对齐契约 DuplicateKnowledgeBase。

    ## 返回 201，不是 200

    契约层的 handler 用 `c.JSON(http.StatusCreated, ...)`（`knowledgebase.go:1726`）。
    前端把 201 当作「已创建并拿到新 id」，改 200 不会报错但会丢失语义。

    ## 步骤顺序不可调换

    1. Contributor 门禁（路由级 `g.Contributor()`）；
    2. 读源 KB 行（**不带** tenant 过滤 —— 共享 KB 的 `tenant_id` 是所有者租户，
       先按调用者 tenant 过滤会把「读得到但不能复制」误判成 404）；
    3. 归属校验：`sourceKB.TenantID != callerTenantID` → 403
       （Go 原文：「No permission to duplicate this knowledge base」——
       被共享给你 ≠ 你可以复制一份走）；
    4. KB 读授权（路由级 `g.KBAccessRead("id")`）；
    5. 生成唯一名 → 克隆配置 → 重置运行时状态 → INSERT 新行。

    ## 不写 kb_members

    契约层的 `DuplicateKnowledgeBase` 只调 `repo.CreateKnowledgeBase`，
    不授予创建者 editor 权限（与 `CreateKnowledgeBase` 路径不同）。
    照抄这个行为：新副本的可见性由租户级 RBAC + `creator_id` 决定。
    """
    _require_contributor(principal)
    caller_tenant = int(getattr(principal, "tenant_id", 0) or 0)
    if caller_tenant == 0:
        raise unauthorized("Unauthorized")

    row = (
        await session.execute(
            text(
                f"SELECT {_SOURCE_SELECT_COLUMNS} FROM knowledge_bases "
                "WHERE id = :id AND deleted_at IS NULL LIMIT 1"
            ),
            {"id": kb_id},
        )
    ).mappings().first()
    if row is None:
        raise not_found("Source knowledge base not found")

    source = dict(row)
    if int(source["tenant_id"] or 0) != caller_tenant:
        logger.warning(
            "duplicate rejected: source belongs to another tenant",
            extra={"kb_id": kb_id, "kb_tenant": int(source["tenant_id"] or 0), "caller_tenant": caller_tenant},
        )
        raise forbidden("No permission to duplicate this knowledge base")

    # KB 读授权（路由级 KBAccessRead）
    try:
        await resolve_kb_access(session, principal, kb_id, required_role="viewer")
    except KBAccessNotFound:
        raise not_found("Source knowledge base not found") from None
    except KBAccessDenied:
        raise forbidden("access denied") from None

    locale = _resolve_locale(request)
    new_name = await _build_duplicate_name(session, caller_tenant, str(source.get("name") or ""), locale)

    user = principal.user or {}
    user_id = str(user.get("id") or "")
    # 对齐契约：synthetic（API-Key）用户不写 creator，让副本成为「租户所有」
    is_synthetic = not user_id or user_id.startswith("system-")
    creator_id = "" if is_synthetic else user_id

    now = dt.datetime.now(dt.timezone.utc)
    new_id = str(uuid.uuid4())

    cloned: dict[str, Any] = {
        "id": new_id,
        "name": new_name,
        "type": source.get("type"),
        "description": source.get("description") or "",
        "tenant_id": caller_tenant,
        "creator_id": creator_id,
        "is_temporary": False,
        "chunking_config": _as_dict(source.get("chunking_config")),
        "image_processing_config": _as_dict(source.get("image_processing_config")),
        "embedding_model_id": source.get("embedding_model_id") or "",
        "summary_model_id": source.get("summary_model_id") or "",
        "vlm_config": _as_dict(source.get("vlm_config")),
        "asr_config": _as_dict(source.get("asr_config")),
        "cos_config": _as_dict(source.get("cos_config")),
        "storage_provider_config": _as_dict(source.get("storage_provider_config")),
        "storage_backend_id": source.get("storage_backend_id"),
        "vector_store_id": source.get("vector_store_id"),
        "extract_config": _as_dict(source.get("extract_config")),
        "faq_config": _as_dict(source.get("faq_config")),
        "question_generation_config": _as_dict(source.get("question_generation_config")),
        "auto_tag_config": _as_dict(source.get("auto_tag_config")),
        "profile_config": _as_dict(source.get("profile_config")),
        "indexing_strategy": _as_dict(source.get("indexing_strategy")),
        "wiki_config": _as_dict(source.get("wiki_config")),
        "created_at": now,
        "updated_at": now,
    }
    _normalize_cloned_config(cloned)

    # 事务边界：INSERT 新 KB + 审计同事务
    try:
        insert_sql = text(
            "INSERT INTO knowledge_bases ("
            " id, name, type, description, tenant_id, creator_id, is_temporary, "
            " chunking_config, image_processing_config, embedding_model_id, summary_model_id, "
            " vlm_config, asr_config, cos_config, storage_provider_config, storage_backend_id, "
            " vector_store_id, extract_config, faq_config, question_generation_config, "
            " auto_tag_config, profile_config, indexing_strategy, wiki_config, "
            " created_at, updated_at"
            ") VALUES ("
            " :id, :name, :type, :description, :tenant_id, :creator_id, :is_temporary, "
            " :chunking_config, :image_processing_config, :embedding_model_id, :summary_model_id, "
            " :vlm_config, :asr_config, :cos_config, :storage_provider_config, :storage_backend_id, "
            " :vector_store_id, :extract_config, :faq_config, :question_generation_config, "
            " :auto_tag_config, :profile_config, :indexing_strategy, :wiki_config, "
            " :created_at, :updated_at"
            ")"
        )

        def _jsonb(value: Any) -> str | None:
            # jsonb 列：None → SQL NULL（对齐 契约层的指针 nil）；
            # dict/list → JSON 文本（psycopg 需要显式字符串，否则会把 dict
            # 当 hstore 处理并报 "can't adapt type 'dict'"）。
            if value is None:
                return None
            return json.dumps(value, ensure_ascii=False)

        await session.execute(
            insert_sql,
            {
                "id": cloned["id"],
                "name": cloned["name"],
                "type": cloned["type"],
                "description": cloned["description"],
                "tenant_id": cloned["tenant_id"],
                "creator_id": cloned["creator_id"],
                "is_temporary": cloned["is_temporary"],
                "chunking_config": _jsonb(cloned["chunking_config"]),
                "image_processing_config": _jsonb(cloned["image_processing_config"]),
                "embedding_model_id": cloned["embedding_model_id"],
                "summary_model_id": cloned["summary_model_id"],
                "vlm_config": _jsonb(cloned["vlm_config"]),
                "asr_config": _jsonb(cloned["asr_config"]),
                "cos_config": _jsonb(cloned["cos_config"]),
                "storage_provider_config": _jsonb(cloned["storage_provider_config"]),
                "storage_backend_id": cloned["storage_backend_id"],
                "vector_store_id": cloned["vector_store_id"],
                "extract_config": _jsonb(cloned["extract_config"]),
                "faq_config": _jsonb(cloned["faq_config"]),
                "question_generation_config": _jsonb(cloned["question_generation_config"]),
                "auto_tag_config": _jsonb(cloned["auto_tag_config"]),
                "profile_config": _jsonb(cloned["profile_config"]),
                "indexing_strategy": _jsonb(cloned["indexing_strategy"]),
                "wiki_config": _jsonb(cloned["wiki_config"]),
                "created_at": cloned["created_at"],
                "updated_at": cloned["updated_at"],
            },
        )
        await record_kb_activity(
            session,
            tenant_id=caller_tenant,
            kb_id=new_id,
            action="kb.duplicated",
            target_type="knowledge_base",
            target_id=new_id,
            details={"source_kb_id": kb_id, "name": new_name},
            actor_user_id=creator_id,
            actor_role=str(getattr(principal, "role", "") or ""),
        )
        await session.commit()
    except Exception as exc:  # noqa: BLE001
        await session.rollback()
        logger.error("duplicate insert failed", extra={"kb_id": kb_id, "error": str(exc)})
        raise

    from app.api.v1.endpoints.knowledge_bases import _kb_full_resp, _store_view

    store_view = await _store_view(session, cloned, caller_tenant)
    data = {
        "source_id": kb_id,
        "target_id": new_id,
        "message": "Knowledge base duplicate created",
        "knowledge_base": _kb_full_resp(cloned, store_view),
    }
    return JSONResponse(status_code=201, content=success_body(data))


# ---------------------------------------------------------------------------
# GET /knowledge-bases/copy/progress/{task_id}
# ---------------------------------------------------------------------------

_KB_CLONE_PROGRESS_PREFIX = "kb_clone_progress:"


def _parse_task_tenant(task_id: str) -> int | None:
    """对齐契约 utils.ParseTaskID 的租户号提取。

    ## 不能简单取 `parts[1]`

    task id 的格式是 `<taskType>_<tenantID>_<millis>_<shortUUID>[_<businessID>]`，
    而 **taskType 自身可以带下划线**：`kb_clone`、`faq_import`、`knowledge_move`。
    因此 `kb_clone_10000_1700000000_abcd1234`.split("_")[1] 得到的是 `clone`
    而不是租户号 —— 早期实现就是这样，导致**所有真实 task_id 都被判为非法 400**，
    端点等于完全不可用（负向测试还"通过"了，因为非法输入本来就该 400）。

    契约层的做法（`契约定义:93`）：从第 2 段起扫描相邻两个数字，
    前一个解析为正整数、后一个解析为 ≥ 1e12 的毫秒时间戳，即为
    (tenantID, timestamp) 对；该位置之前的全部段拼回 taskType。

    判定阈值 1e12 是关键：它把「毫秒时间戳」（2001 年后都 > 1e12）
    与「租户号 / businessID 里的数字」区分开，避免把 businessID 误认成时间戳。

    长度上限 128 对齐 `ValidateTaskID`，防止超长串塞进 Redis key。
    """
    if not task_id or len(task_id) > 128:
        return None
    parts = task_id.split("_")
    if len(parts) < 4:
        return None
    # 只需扫描到倒数第三段：后面必须还留出 uuid 段
    for i in range(1, len(parts) - 2):
        try:
            candidate_tenant = int(parts[i])
        except ValueError:
            continue
        if candidate_tenant <= 0:
            continue
        try:
            candidate_ts = int(parts[i + 1])
        except ValueError:
            continue
        if candidate_ts < 1_000_000_000_000:
            continue
        return candidate_tenant
    return None


@router.get("/copy/progress/{task_id}", summary="知识库复制进度（Redis）", response_model=None)
async def get_kb_clone_progress(
    task_id: str,
    request: Request,
    principal: AuthPrincipal = Depends(get_principal),
) -> Any:
    """对齐契约 GetKBCloneProgress。

    ## 先校验 task_id 里的租户，再读 Redis

    契约层的 `requireTaskProgressTenant` 在 handler 里先跑：
    `task_id` 第一位是租户号，与调用者租户不符 → **404 task not found**
    （不是 403 —— 不能让调用者通过状态码探测「别的租户有这个任务」）。
    顺序反了就会先泄漏「这个 task 存在」。

    ## 只读，不写 Redis

    本实现只 `GET`，不 `SET`/`EXPIRE`：进度由 契约层的异步 worker 写入，
    Python 侧是纯消费者。这也符合 `app/db/redis.py` 顶部的约束
    「不执行任何写命令」。

    ## 注意路由注册顺序

    Starlette 按注册顺序匹配。`/copy/progress/{task_id}` 是**静态前缀**，
    必须注册在 `/{kb_id}/...` 之类动态路由之前，否则 `copy` 会被当成 kb_id。
    本模块在 `router.py` 里被 include 在任何 `/{kb_id}` 动态路由之前即可 ——
    但更稳妥的做法是 `kb_id` 路由全部带后缀段（`/{kb_id}/duplicate`），
    静态段不会与 `/{kb_id}/duplicate` 冲突，因为二者第二段不同。
    唯一真正的风险是 `GET /{kb_id}`：`/copy/progress/x` 有三段，
    不会被 `GET /knowledge-bases/{kb_id}` 吞掉。
    """
    from app.api.deps import get_app_settings
    from app.db.redis import get_redis

    caller_tenant = int(getattr(principal, "tenant_id", 0) or 0)
    if caller_tenant == 0:
        raise unauthorized("Unauthorized")

    task_tenant = _parse_task_tenant(task_id)
    if task_tenant is None:
        raise bad_request("invalid task ID")
    if task_tenant != caller_tenant:
        raise not_found("task not found")

    settings = get_app_settings(request)
    client = get_redis(settings)
    if client is None:
        raise AppError(
            ErrorCode.SERVICE_UNAVAILABLE,
            "progress store is not configured",
            http_status=503,
        )

    raw = await client.get(_KB_CLONE_PROGRESS_PREFIX + task_id)
    if not raw:
        raise not_found("KB clone task not found")

    try:
        progress = json.loads(raw)
    except ValueError:
        logger.error("kb clone progress is not valid JSON", extra={"task_id": task_id})
        raise AppError(
            ErrorCode.INTERNAL_SERVER, "failed to read clone progress", http_status=500
        ) from None

    return success_body(progress)
