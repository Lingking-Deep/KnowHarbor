"""API v1 聚合路由。

2026-12-07 修复记录
------------------
原文件只注册了 6 个模块（阶段 1 版本），而 `endpoints/` 下实际存在 33 个模块，
导致 auth / auth-oidc / kb_upload / models / sessions / wiki / vector-stores 等
约 94 条路由全部未挂载（`/openapi.json` 只暴露 27 个操作）。

本版按业务层全量注册。注册顺序原则：
    静态路径模块在前 → 动态路径（含 {id}）模块在后，
避免 `/{id}` 或 `/{knowledge_id}` 把 `/_metrics`、`/export`、`/search` 之类吞掉。
（历史缺陷已修：tasks/_metrics、kb_faq/entries/export、knowledge/tags）
"""

from __future__ import annotations

from fastapi import APIRouter

from app.api.v1.endpoints import (
    health,
    system,
    auth,
    auth_invitations,
    auth_oidc,
    permissions,
    tenant_members,
    me_invitations,
    user_favorites,
    models,
    sessions,
    insights,
    overview_a,
    settings_a,
    spaces_alias,
    qa_ask,
    qa_attach,
    retrieval,
    knowledge_bases,
    kb_upload,
    kb_knowledge,
    kb_tags,
    kb_members,
    kb_faq,
    kb_extras,
    kb_images,
    kb_activity,
    kb_duplicate,
    knowledge,
    knowledge_write,
    knowledge_spans,
    chunks,
    chunk_write,
    wiki_read,
    tasks,
    vector_stores,
    storage_backends,
    storage_engines,
)

# 顺序即匹配优先级，不要随意调整
_MODULES = (
    health,
    system,
    auth,
    auth_invitations,
    auth_oidc,
    permissions,
    tenant_members,
    me_invitations,
    user_favorites,
    models,
    sessions,
    insights,
    overview_a,
    settings_a,
    spaces_alias,
    qa_ask,
    qa_attach,
    retrieval,
    knowledge_bases,
    kb_upload,
    kb_knowledge,
    kb_tags,
    kb_members,
    kb_faq,
    kb_extras,
    kb_images,
    kb_activity,
    kb_duplicate,
    knowledge,
    knowledge_write,
    knowledge_spans,
    chunks,
    chunk_write,
    wiki_read,
    tasks,
    vector_stores,
    storage_backends,
    storage_engines,
)

api_router = APIRouter()
for _mod in _MODULES:
    api_router.include_router(_mod.router)
