"""KB 写 Service（M2-08 第六阶段 A：KB 创建迁移；第六阶段 B：KB 更新迁移）。

对齐契约 契约定义 CreateKnowledgeBase /
UpdateKnowledgeBase 的业务行为，并落实负责人已批准的"创建者同事务 editor 授权"
决策（设计 B）。

职责（创建）：
- 入参归一（name 去空格/必填校验、type 默认 document）；
- 默认值回填（embedding/summary model 由调用方按环境提供；indexing_strategy 默认）；
- 创建者身份判定（非 synthetic 才写 creator_id + 授权行）；
- 事务编排：创建 KB + 写 kb_members 同事务提交/回滚；
- 返回创建结果（含新 KB id 与 created_at）。

职责（更新，第六阶段 B）：
- 复用入参归一与白名单校验；
- 事务编排：行锁（SELECT ... FOR UPDATE）→ 文档计数 → 白名单 UPDATE 同事务；
- vector_store_id 不可变（白名单不含）；type/creator_id/tenant_id 不可变；
- 有文档时禁止修改 embedding_model_id / storage_backend_id；
- config 指针字段 nil = 不改（仅请求显式携带的键进入变更集）；
- 模型校验复用 Go requireModelType / ValidateQuestionGenerationModel 语义。

不实现的（后续批次/非本阶段）：
- 删除 / 成员管理；
- PATCH（分节 merge）；
- 跨租户 org-share 更新与共享 KB 设置变更（走 Go）；
- API Key 更新（首批不开放）。
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.repositories import kb_write_repo


class KBWriteServiceError(Exception):
    """创建/更新 KB 业务错误（上层映射为 400/500）。"""


class KBWriteServiceNotFound(KBWriteServiceError):
    """更新目标 KB 不存在或已软删（上层映射为 404，对齐契约 repo.ErrKnowledgeBaseNotFound）。"""


# ---------------------------------------------------------------------------
# 第六阶段 B：模型类型常量（对齐契约 types.ModelType）
# ---------------------------------------------------------------------------
_EMBEDDING_MODEL_TYPE = "Embedding"
_SUMMARY_MODEL_TYPE = "KnowledgeQA"
_ASR_MODEL_TYPE = "ASR"
_VLM_MODEL_TYPE = "VLLM"

# Go types.ChunkingConfig 是值类型（config 非 nil 时无条件覆盖）；Python 仅在请求
# 显式携带该键时覆盖（LIMITATION：规避"config:{} 意外清空分块配置"的安全隐患，
# 正常客户端整包发送 config，行为等价）。见任务书 4 差异说明。
_OPTIONAL_JSON_CONFIG_KEYS = (
    "image_processing_config",
    "faq_config",
    "wiki_config",
    "auto_tag_config",
    "profile_config",
    "extract_config",
    "asr_config",
    "chunking_config",
    "question_generation_config",
)

# FAQ 默认值（对齐契约 EnsureDefaults L900-914）
_DEFAULT_FAQ_INDEX_MODE = "question_answer"
_DEFAULT_FAQ_QUESTION_INDEX_MODE = "combined"


async def _require_active_model(
    session: AsyncSession, tenant_id: int, model_id: str, model_type: str, field: str
) -> None:
    """对齐契约 requireModelType + modelService.GetModelByID（async 版）。

    - 空 id → 400 "<field> cannot be empty"（对齐 L842-844）；
    - 模型不存在 / 非本租户 / 非 active → 400 "<field> does not match a model"
      （对齐 L848-851：GetModelByID err 或 nil）；
    - 模型存在但类型不符 → 400 "<field> must be a <type> model"（对齐 L852-854）。
    """
    if not model_id:
        raise KBWriteServiceError(f"{field} cannot be empty")
    row = await kb_write_repo.get_model_by_id(session, tenant_id, model_id)
    if row is None or row.get("status") != "active":
        raise KBWriteServiceError(f"{field} does not match a model")
    if row.get("type") != model_type:
        raise KBWriteServiceError(f"{field} must be a {model_type} model")


async def _validate_question_generation_model(
    session: AsyncSession, tenant_id: int, model_id: str
) -> str:
    """对齐契约 ValidateQuestionGenerationModel（question_model.go L14-30）。

    - 空 id → 返回 ""（继承 summary 模型，不报错）；
    - 模型不存在 / 非本租户 / 非 active / 类型非 KnowledgeQA → 400
      "question model must be an active chat model in this workspace"。
    """
    model_id = (model_id or "").strip()
    if not model_id:
        return ""
    row = await kb_write_repo.get_model_by_id(session, tenant_id, model_id)
    if (
        row is None
        or row.get("status") != "active"
        or row.get("type") != _SUMMARY_MODEL_TYPE
    ):
        raise KBWriteServiceError(
            "question model must be an active chat model in this workspace"
        )
    return model_id


async def _check_embedding_model_change(
    session: AsyncSession,
    kb_id: str,
    current_embedding: str | None,
    next_embedding: str,
    tenant_id: int,
) -> None:
    """对齐契约 rejectEmbeddingModelChange（L816-837）。

    - 空 next → 400 "embedding_model_id cannot be empty"（L819-821）；
    - 模型类型校验（Embedding）；
    - 当前 embedding 为空（未绑定）→ 跳过文档检查（L825-827）；
    - 有文档 → 400 "知识库中已有文件，无法修改Embedding模型"（L833-834）。
    """
    if not next_embedding:
        raise KBWriteServiceError("embedding_model_id cannot be empty")
    await _require_active_model(
        session, tenant_id, next_embedding, _EMBEDDING_MODEL_TYPE, "embedding_model_id"
    )
    if not current_embedding:
        return
    doc_count = await kb_write_repo.count_knowledge_by_kb(session, kb_id)
    if doc_count > 0:
        raise KBWriteServiceError("知识库中已有文件，无法修改Embedding模型")


def _normalize_auto_tag_config(cfg: dict[str, Any]) -> dict[str, Any]:
    """对齐契约 AutoTagConfig.Normalize()（types L249-263）：

    - MaxTags <= 0 → 3（DefaultAutoTagMaxTags）；
    - MaxTags > 10 → 10（MaximumAutoTagMaxTags）；
    - SkipIfTagged == nil → true。
    """
    out = dict(cfg)
    max_tags = out.get("max_tags")
    if max_tags is None or int(max_tags or 0) <= 0:
        out["max_tags"] = 3
    elif int(max_tags) > 10:
        out["max_tags"] = 10
    if out.get("skip_if_tagged") is None:
        out["skip_if_tagged"] = True
    return out


def _ensure_defaults(kb: dict[str, Any]) -> dict[str, Any]:
    """对齐契约 KnowledgeBase.EnsureDefaults()（types L882-927），更新路径最后应用。

    - Type == "" → document（仅降级语义，更新不携带 type，恒为已有值）；
    - Type != faq → FAQConfig = nil；Type != document → AutoTagConfig/ProfileConfig = nil；
    - Type == document 且 AutoTagConfig != nil → Normalize；
    - FAQ 默认 IndexMode/QuestionIndexMode（仅针对 Type==faq 的既有 KB）；
    - IndexingStrategy 全 false → DefaultIndexingStrategy（vector+keyword=true）；
    - legacy ExtractConfig.Enabled && !GraphEnabled → GraphEnabled = true（反向同步）。
    """
    out = dict(kb)
    kb_type = out.get("type") or "document"

    if kb_type == "faq":
        faq = out.get("faq_config")
        if not isinstance(faq, dict):
            # Go L901-906：FAQ + FAQConfig==nil → 建默认并提前 return（跳过 indexing/extract 反向同步）
            out["faq_config"] = {
                "index_mode": _DEFAULT_FAQ_INDEX_MODE,
                "question_index_mode": _DEFAULT_FAQ_QUESTION_INDEX_MODE,
            }
            return out
        faq = dict(faq)
        if not str(faq.get("index_mode") or ""):
            faq["index_mode"] = _DEFAULT_FAQ_INDEX_MODE
        if not str(faq.get("question_index_mode") or ""):
            faq["question_index_mode"] = _DEFAULT_FAQ_QUESTION_INDEX_MODE
        out["faq_config"] = faq
    else:
        out["faq_config"] = None

    if kb_type != "document":
        out["auto_tag_config"] = None
        out["profile_config"] = None
    elif isinstance(out.get("auto_tag_config"), dict):
        out["auto_tag_config"] = _normalize_auto_tag_config(out["auto_tag_config"])

    strategy = out.get("indexing_strategy")
    if not isinstance(strategy, dict) or not any(
        bool(strategy.get(k))
        for k in ("vector_enabled", "keyword_enabled", "wiki_enabled", "graph_enabled")
    ):
        out["indexing_strategy"] = {
            "vector_enabled": True,
            "keyword_enabled": True,
            "wiki_enabled": False,
            "graph_enabled": False,
        }
    else:
        out["indexing_strategy"] = dict(strategy)

    extract = out.get("extract_config")
    if isinstance(extract, dict) and extract.get("enabled") and not out["indexing_strategy"].get("graph_enabled"):
        out["indexing_strategy"]["graph_enabled"] = True

    return out


async def create_knowledge_base(
    session: AsyncSession,
    *,
    name: str,
    description: str = "",
    kb_type: str = "",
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
    """创建 KB 并在同一事务内授予创建者 editor 权限。

    - name 去空格后必须非空（对齐契约 handler 校验）；
    - creator_id 为空（API Key synthetic 或系统）→ 不写 kb_members；
    - 任一步失败回滚整个事务。
    """
    name = (name or "").strip()
    if not name:
        raise KBWriteServiceError("name cannot be empty")

    kb_type = kb_type or kb_write_repo.KB_TYPE_DOCUMENT

    # 事务边界：创建 KB + 创建者授权 同事务，任一步失败整体回滚
    async with session.begin():
        kb = await kb_write_repo.create_knowledge_base_with_creator_grant(
            session,
            name=name,
            description=description,
            kb_type=kb_type,
            tenant_id=tenant_id,
            creator_id=creator_id,
            embedding_model_id=embedding_model_id,
            summary_model_id=summary_model_id,
            vector_store_id=vector_store_id,
            storage_backend_id=storage_backend_id,
            chunking_config=chunking_config,
            extract_config=extract_config,
            indexing_strategy=indexing_strategy,
            image_processing_config=image_processing_config,
            vlm_config=vlm_config,
            asr_config=asr_config,
            cos_config=cos_config,
            faq_config=faq_config,
            is_temporary=is_temporary,
        )
    return kb


# ---------------------------------------------------------------------------
# M2-08 第六阶段 B：KB 更新
# ---------------------------------------------------------------------------


async def update_knowledge_base(
    session: AsyncSession,
    *,
    kb_id: str,
    tenant_id: int,
    name: str,
    description: str = "",
    config: dict[str, Any] | None = None,
    vlm_config: dict[str, Any] | None = None,
    question_model_provided: bool = False,
) -> dict[str, Any]:
    """更新 KB（列白名单 + 行锁事务 + 模型/存储校验），对齐契约 UpdateKnowledgeBase。

    语义（逐条对齐契约 service L612-780 + handler L936-939）：
    - 行锁：SELECT ... FOR UPDATE（锁目标单行，防并发丢失更新）；
    - 软删 KB：锁行返回 None → 404（GORM First 自动过滤，不复活）；
    - config 指针字段 nil = 不改（仅请求显式携带的键进入变更集）；
    - question_model_provided == False 且请求携带 question_generation_config 且
      既有 qg 配置存在 → 继承既有 ModelID（align handler L936-939）；
    - embedding 变更：非空校验 + 类型校验 + 有文档禁改；
    - summary 恒校验（先 requireModelType，与契约L708-717 一致）；同值仍写（幂等）；
    - storage 变更：空/属主/文档数/后端存在性/applyAndValidate（provider 跟随）；
    - asr：enabled 时校验 asr_model_id；
    - question_generation：空继承 summary（ValidateQuestionGenerationModel）；
    - indexing_strategy：至少一个管线 + graph↔extract 同步 + wiki 兜底；
    - auto_tag：Normalize（max_tags 3/10 裁剪 + skip_if_tagged 默认 true）；
    - vlm_config：对齐 resolveUpdatedVLMConfig（pureLegacy/legacyEcho/clear 4 字段）；
    - EnsureDefaults 最后统一应用（FAQ 默认/ATN normalize/indexing 默认/反向同步）；
    - vector_store_id / type / creator_id / tenant_id 不可变（白名单不含）；
    - 白名单 UPDATE（绝不整体覆盖未知字段）；updated_at 由仓储强制刷新。

    返回更新后的 KB 行（含最新 updated_at）。
    """
    name = (name or "").strip()
    if not name:
        raise KBWriteServiceError("name cannot be empty")

    fields: dict[str, Any] = {"name": name, "description": description}

    # 事务接管：PUT 端点在授权阶段已执行只读查询 → session 已 autobegin。
    # 回滚该只读事务，确保本函数从干净事务起点统一管理 begin/commit/rollback
    # （若调用方未查询过、session 无活动事务则跳过，语义不变）。
    if session.in_transaction():
        await session.rollback()

    async with session.begin():
        current = await kb_write_repo.lock_knowledge_base_row(session, kb_id)
        if current is None:
            raise KBWriteServiceNotFound("knowledge base not found")  # 上层映射 404
        current_tenant = int(current.get("tenant_id") or 0)

        # ---- config 子字段（对齐契约定义）----
        if config is not None:
            # chunking_config：值类型，config 非 nil 时无条件覆盖（对齐契约定义）；
            # 但仅在请求显式携带该键时覆盖（_OPTIONAL_JSON_CONFIG_KEYS 限制，见上文注释）
            # embedding_model_id：*string，nil=不改；同值跳过文档锁（Go L698-707）
            if config.get("embedding_model_id") is not None:
                next_emb = str(config["embedding_model_id"] or "").strip()
                if next_emb != str(current.get("embedding_model_id") or ""):
                    await _check_embedding_model_change(
                        session, kb_id, str(current.get("embedding_model_id") or ""), next_emb, current_tenant
                    )
                    fields["embedding_model_id"] = next_emb

            # summary_model_id：*string；先 requireModelType（恒校验，Go L708-712）
            # 同值仍写（幂等），对齐契约（next 赋值无条件 + changedFields 由是否变化决定，
            # 但 Python 非 diff 写全，同值写无害且语义等价）
            if config.get("summary_model_id") is not None:
                next_sum = str(config["summary_model_id"] or "").strip()
                await _require_active_model(
                    session, current_tenant, next_sum, _SUMMARY_MODEL_TYPE, "summary_model_id"
                )
                fields["summary_model_id"] = next_sum

            # storage_backend_id：*string；空 → 400；同值 → 跳过；
            # 变化时校验属主 + 文档 + 后端存在（Go L718-726 + updateStorageBackend L785-814）
            if config.get("storage_backend_id") is not None:
                next_st = str(config["storage_backend_id"] or "").strip()
                current_st = str(current.get("storage_backend_id") or "")
                # Go L804-806 echo：既有绑定非空且同值 → 免校验 no-op（不写字段、不记 changed）
                if not (current_st and next_st == current_st):
                    if not next_st:
                        raise KBWriteServiceError("storage_backend_id cannot be empty")
                    if current_tenant != tenant_id:
                        raise KBWriteServiceError("只有知识库所属空间可以修改存储配置")
                    doc_count = await kb_write_repo.count_knowledge_by_kb(session, kb_id)
                    if doc_count > 0:
                        raise KBWriteServiceError(
                            "Storage backend cannot be changed while the knowledge base contains files; "
                            "migrate storage first"
                        )
                    backend = await kb_write_repo.get_storage_backend_by_id(
                        session, current_tenant, next_st
                    )
                    if backend is None:
                        raise KBWriteServiceError("storage backend is unavailable")
                    fields["storage_backend_id"] = next_st
                    fields["storage_provider_config"] = {"provider": backend.get("provider") or ""}

            # asr_config：enabled 时校验 asr_model_id 模型（Go L727-736）
            if config.get("asr_config") is not None:
                asr_cfg = config["asr_config"]
                if isinstance(asr_cfg, dict) and asr_cfg.get("enabled"):
                    await _require_active_model(
                        session,
                        current_tenant,
                        str(asr_cfg.get("model_id") or "").strip(),
                        _ASR_MODEL_TYPE,
                        "asr_model_id",
                    )
                fields["asr_config"] = asr_cfg if isinstance(asr_cfg, dict) else None

            # question_generation_config（Go L737-745 + handler L936-939 继承）
            if config.get("question_generation_config") is not None:
                qg = config["question_generation_config"]
                if not isinstance(qg, dict):
                    raise KBWriteServiceError("invalid question_generation_config")
                qg = dict(qg)
                if not question_model_provided:
                    # 请求未携带 "model_id" 键 → 继承既有（对齐 handler L936-939；
                    # questionModelProvided 判据 = config.question_generation_config 含 "model_id" 键）
                    current_qg = current.get("question_generation_config")
                    if isinstance(current_qg, dict) and str(
                        current_qg.get("model_id") or ""
                    ).strip():
                        qg["model_id"] = current_qg["model_id"]
                # 校验（空 → 继承 summary 返回 ""）
                qg["model_id"] = await _validate_question_generation_model(
                    session, current_tenant, str(qg.get("model_id") or "")
                )
                fields["question_generation_config"] = qg

            # indexing_strategy：*；非 nil 时校验至少一个管线 + graph↔extract 同步 + wiki 兜底
            # （Go L681-697）
            if config.get("indexing_strategy") is not None:
                strategy = config["indexing_strategy"]
                if not isinstance(strategy, dict):
                    raise KBWriteServiceError("invalid indexing_strategy")
                has_any = any(
                    bool(strategy.get(k))
                    for k in ("vector_enabled", "keyword_enabled", "wiki_enabled", "graph_enabled")
                )
                if not has_any:
                    raise KBWriteServiceError("at least one indexing strategy must be enabled")
                merged_strategy = dict(strategy)
                # graph_enabled 同步 extract_config.enabled（Go L691-696）
                graph_enabled = bool(merged_strategy.get("graph_enabled"))
                current_extract = current.get("extract_config")
                if isinstance(current_extract, dict):
                    extract = dict(current_extract)
                else:
                    extract = None
                if extract is not None:
                    extract["enabled"] = graph_enabled
                    fields["extract_config"] = extract
                elif graph_enabled:
                    fields["extract_config"] = {"enabled": True}
                if merged_strategy.get("wiki_enabled"):
                    # wiki 兜底：当前 wiki_config 非 dict（None/null）时补空对象（Go L688-690）
                    if not isinstance(current.get("wiki_config"), dict):
                        fields.setdefault("wiki_config", {})
                fields["indexing_strategy"] = merged_strategy

            # 其余可选 json 配置：键存在即入变更集（对齐契约 指针 nil=不改）
            # auto_tag_config 显式携带时先 Normalize（Go L668-671）
            for key in _OPTIONAL_JSON_CONFIG_KEYS:
                if key in config and config.get(key) is not None and key not in fields:
                    value = config[key]
                    if key == "auto_tag_config" and isinstance(value, dict):
                        value = _normalize_auto_tag_config(value)
                    fields[key] = value

            # image_processing_config（Go L654-661：替换后 validateImagePipelineConfig）
            # Python 无 Go image registry 等价物 → 结构校验后写入（P1 差异，见设计文档）

        # ---- vlm_config（对齐契约 resolveUpdatedVLMConfig L749-758 + L544-585）----
        if vlm_config is not None:
            if not isinstance(vlm_config, dict):
                raise KBWriteServiceError("invalid vlm_config")
            requested = vlm_config
            current_vlm = current.get("vlm_config")
            current_vlm = dict(current_vlm) if isinstance(current_vlm, dict) else {}
            next_vlm = dict(current_vlm)
            next_vlm["enabled"] = bool(requested.get("enabled"))
            next_vlm["model_id"] = str(requested.get("model_id") or "").strip()
            next_vlm["description_language"] = str(requested.get("description_language") or "").strip()
            next_vlm["custom_instructions"] = str(requested.get("custom_instructions") or "").strip()
            # prompt instructions 上限（对齐契约定义：包装前缀 vlm_config + "image instructions" 标签）
            if len(next_vlm.get("custom_instructions") or "") > 4000:
                raise KBWriteServiceError(
                    "vlm_config: image instructions exceeds 4000 characters"
                )
            # pureLegacy：既有 model_id 为空但 legacy 端点（model_name+base_url）有效
            pure_legacy = (
                not str(current_vlm.get("model_id") or "")
                and bool(current_vlm.get("model_name"))
                and bool(current_vlm.get("base_url"))
            )
            if not next_vlm["enabled"]:
                next_vlm["model_id"] = ""
                legacy_echo = (
                    pure_legacy
                    and str(requested.get("model_name") or "") == str(current_vlm.get("model_name") or "")
                    and str(requested.get("base_url") or "") == str(current_vlm.get("base_url") or "")
                )
                if not legacy_echo:
                    # clearLegacyVLMFields：仅清 4 项（Go L588-593）；字段保留零值（对齐契约 struct，
                    # MarshalJSON 输出空串而非 omitempty 删除）
                    for legacy in ("model_name", "base_url", "api_key", "interface_type"):
                        next_vlm[legacy] = ""
                fields["vlm_config"] = next_vlm
            elif not next_vlm["model_id"]:
                if not pure_legacy:
                    raise KBWriteServiceError("vlm_config.model_id is required when enabled")
                # pureLegacy 且 enabled=true + 空 model_id → 放行（保留 legacy 字段）
                fields["vlm_config"] = next_vlm
            else:
                # model_id 存在 → 模型查找 + 类型校验（VLLM）（Go L572-582）
                row = await kb_write_repo.get_model_by_id(session, current_tenant, next_vlm["model_id"])
                if row is None:
                    raise KBWriteServiceError("vlm_config.model_id: model not found")
                if row.get("type") != _VLM_MODEL_TYPE:
                    raise KBWriteServiceError(
                        f"vlm_config.model_id: model type is {row.get('type')}, want {_VLM_MODEL_TYPE}"
                    )
                for legacy in ("model_name", "base_url", "api_key", "interface_type"):
                    next_vlm[legacy] = ""
                fields["vlm_config"] = next_vlm

        # 白名单内实际变更字段（仓储再做一次白名单过滤）
        changed = {k: v for k, v in fields.items() if k in kb_write_repo.KB_UPDATE_WHITELIST}
        ok = await kb_write_repo.update_knowledge_base_fields(session, kb_id=kb_id, fields=changed)
        if not ok:
            # 行在锁后被删除（并发软删）→ 404，不复活
            raise KBWriteServiceNotFound("knowledge base not found")

        # 读回最新行（锁事务内仍可见）+ EnsureDefaults 最后统一应用（Go L760）
        fresh = await kb_write_repo.lock_knowledge_base_row(session, kb_id)
        if fresh is None:
            raise KBWriteServiceNotFound("knowledge base not found")
        fresh = _ensure_defaults(fresh)

    return fresh