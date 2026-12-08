"""KB 删除服务（M2-08 工作包 E：KB 删除原生 Python 化）。

对齐契约 契约定义 DeleteKnowledgeBase 的
业务语义，把删除链从「Python 入口门禁 + Go 执行」切换到「Python 全链原生」：

入口（端点调用本服务）：
1. 快照 KB（软删前须先读，GORM 软删后不可读）—— 复用
   kb_write_repo.get_knowledge_base_by_id 读取含 vector_store_id 的 KB 视图；
2. 软删 knowledge_bases；
3. 写结构化审计（best-effort，对齐契约 recordKBActivity；异常不回滚业务）；
4. 清理 kb_shares（失败仅 WARN，对齐契约 DeleteByKnowledgeBaseID 语义）；
5. 清理 data_sources（逐条软删 + sync_logs 取消，失败仅 WARN）+ 收集 DataSourceIDs；
6. 构造 KBDeletePayload{TenantID, KnowledgeBaseID, DataSourceIDs, EffectiveEngines,
   VectorStoreID}，幂等键 `kb:delete:<kb_id>` 入队 arq（py 独立队列，
   与契约asynq 物理隔离；重复入队返回既有任务，不二次投递）。

删除主链（异步任务 kb:delete handler 内完成，对齐契约 ProcessKBDelete）：
- 恢复 tenant 上下文 -> 二次队列清扫 -> 解析 retriever engine（不可用 -> SkipRetry）-> 按
  (EmbeddingModelID, Type) 分组删向量 -> 收集图片 URL -> 逐 knowledge 软删 chunks ->
  删物理文件 + 调整 storage -> 删提取图 -> 删知识图谱 -> 软删 knowledges ->
  独立 2min 预算的 wiki 清理（4 表，失败升级 -> 重试）。

本服务不做（延续 A3 边界）：
- 不读取/打印任何 API Key 明文；只透传 service_key_id 到审计 details；
- 不调用 Go；不写任何 契约侧队列/Redis 触发。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.repositories import kb_delete_repo as repo_mod
from app.repositories import kb_cleanup_repo as cleanup_mod
from app.repositories.kb_delete_repo import (
    AUDIT_ACTION_KB_DELETED,
    AUDIT_SCOPE_KNOWLEDGE_BASE,
    cancel_pending_sync_logs,
    delete_embeddings_by_kb,
    hard_delete_wiki_revisions,
    list_chunk_image_urls,
    list_data_sources,
    list_knowledge,
    list_knowledge_resource_refs,
    lock_kb_row,
    lock_knowledge_rows,
    release_knowledge_resource_bindings,
    set_lock_timeout_sql,
    soft_delete_chunks_by_knowledge,
    soft_delete_data_source,
    soft_delete_kb,
    soft_delete_knowledge_list,
    soft_delete_shares_by_kb,
    soft_delete_wiki_folders,
    soft_delete_wiki_issues,
    soft_delete_wiki_pages,
    snapshot_kb,
    sum_embeddings_bytes,
)
from app.repositories.kb_cleanup_repo import (
    GRAPH_CLEANUP_MAX_ATTEMPTS,
    GRAPH_SKIP_REASON_NOT_CONFIGURED,
    ITEM_TYPE_GRAPH,
    ITEM_TYPE_VECTOR,
    ITEM_STATE_DONE,
    ITEM_STATE_SKIPPED,
    VECTOR_CLEANUP_MAX_ATTEMPTS,
    VECTOR_SKIP_REASON_KB_SCOPE,
    block_cleanup_item,
    claim_cleanup_item,
    compute_task_terminal,
    ensure_cleanup_item,
    graph_idem_key,
    graph_item_id,
    requeue_cleanup_item,
    settle_cleanup_item,
    vector_idem_key,
    vector_item_id,
)
from app.repositories.kb_graph_repo import build_graph_client
from app.tasks.states import TaskStatus

logger = get_logger(__name__)

# 向量清理驱动是否支持 KB 归属保护参数（方案 2a）。默认 postgres 驱动按
# SQL 双条件删除（支持）；非 postgres 无 KB 参数时置 False -> skipped。
# 测试 A-T5 通过 monkeypatch 本标记为 False 注入 fakestore 驱动形态。
VECTOR_DRIVER_SUPPORTS_KB_SCOPE = True

# 对齐契约 constants kbTaskCleanupTimeout=5s / kbWikiCleanupTimeout=2min
KB_WIKI_CLEANUP_TIMEOUT = 120.0
# 对齐契约 constants kbDeleteTaskMaxRetry=3
KB_DELETE_TASK_MAX_RETRY = 3
_KB_DELETE_TASK_TYPE = "kb:delete"
# 对外常量别名（服务内以 _ 前缀使用；端点/测试可导入此名）
KB_DELETE_TASK_TYPE = _KB_DELETE_TASK_TYPE


class KBDeleteError(Exception):
    """删除业务错误（上层映射）。"""


class KBDeleteNotFound(KBDeleteError):
    """KB 不存在/已软删（上层映射 404）。"""


class KBDeleteEnqueueError(KBDeleteError):
    """异步任务投递失败（上层映射 503 + ENQUEUE_UNAVAILABLE，fail-closed）。"""


@dataclass
class KBDeleteOutcome:
    """同步段删除结果（端点返回）。"""

    kb_id: str
    async_task_id: str | None = None
    created: bool = False
    deleted_at: datetime | None = None
    data_source_ids: list[str] = field(default_factory=list)


async def _safe_commit(session: AsyncSession) -> None:
    """会话提交（异常时显式回滚并重抛，调用方必须感知）。"""
    try:
        await session.commit()
    except Exception:
        await session.rollback()
        raise


async def record_audit(
    session: AsyncSession,
    *,
    tenant_id: int,
    actor_user_id: str | None,
    action: str,
    scope_type: str,
    scope_id: str,
    target_type: str | None = None,
    target_id: str | None = None,
    outcome: str = "success",
    details: dict[str, Any] | None = None,
    request_path: str | None = None,
    request_method: str | None = None,
    target_user_id: str | None = None,
) -> None:
    """结构化审计写入（best-effort，对齐契约 recordKBActivity）。

    与 契约层的差异：Go API Key 下 ActorUserID 为空；本函数显式接受 actor_user_id，
    由调用方（端点）传入可信身份；任何异常只记日志，绝不回滚业务。

    细节安全：调用方传入的 details 可能含 service_key_id（非密钥），但绝不允许
    含 API Key 值（约束见服务层）。
    """
    import json

    details = details or {}
    try:
        await session.execute(
            repo_mod.audit_insert_sql(),
            {
                # audit_logs 全列 NOT NULL；Go 端空 actor 写空字符串而非 NULL（L194-198）
                "tenant_id": tenant_id,
                "actor_user_id": actor_user_id or "",
                "actor_role": "",
                "action": action,
                "scope_type": scope_type,
                "scope_id": scope_id,
                "target_type": target_type or "knowledge_base",
                "target_id": target_id or scope_id,
                "target_user_id": target_user_id or "",
                "request_path": request_path or "",
                "request_method": request_method or "",
                "outcome": outcome,
                "details": json.dumps(details, ensure_ascii=False),
            },
        )
        logger.info(
            "audit record written",
            extra={
                "action": action,
                "tenant_id": tenant_id,
                "scope_id": scope_id,
                "outcome": outcome,
            },
        )
    except Exception as exc:  # noqa: BLE001 - best-effort
        logger.warning(
            "audit write failed (best-effort)",
            extra={"action": action, "error": type(exc).__name__},
        )


async def delete_knowledge_base(
    session: AsyncSession,
    *,
    kb_id: str,
    tenant_id: int,
    actor_user_id: str | None,
    service_key_id: str | None = None,
    enqueue: Callable[[str, dict[str, Any]], Awaitable[Any]] | None = None,
) -> KBDeleteOutcome:
    """同步段：快照 + 软删 + 审计 + shares/data_sources 清理 + 入队。

    对齐契约 DeleteKnowledgeBase（L982-1086）的职责，但**不再调用 Go**：
    - 快照必须在软删前完成（GORM 软删后不可读，Python 同样遵守）；
    - 软删失败（行不存在/已删）-> 抛 KBDeleteNotFound，不回滚已做的审计；
    - shares / data_sources 清理失败仅 WARN（对齐契约），不阻塞入队；
    - 入队失败（enqueue 抛异常）-> 回滚本事务段（软删/审计/清理均回滚），
      调用方按 5xx 处理（fail-closed，不出现「已删但任务未入队」的悬空状态）。
    """
    # 1. 快照（软删前；§4.5.1：取 KB 行锁后再读，锁内完成状态复核）
    #    lock_timeout 先设（I-3）：取锁超时 -> 事务回滚，不悬挂。
    await session.execute(set_lock_timeout_sql())
    kb = await snapshot_kb(session, kb_id, for_update=True)
    if kb is None:
        # 兼容读侧：A3 门禁已校验存在；此处兜底不存在/已软删 -> 404
        raise KBDeleteNotFound("knowledge base not found")

    # tenant 归属防御式复核（门禁已保证；防止服务层将来被别处误调）
    if int(kb.get("tenant_id") or 0) != tenant_id:
        raise KBDeleteNotFound("knowledge base not found")

    # 2. 软删 KB
    deleted = await soft_delete_kb(session, kb_id)
    if deleted == 0:
        # 并发下已被其它请求删掉 / 行不存在：按 404 处理（对齐契约 已软删 -> 404，
        # 不做成功伪装；既有任务负责清理，本请求不重复入队）。
        await session.rollback()
        raise KBDeleteNotFound("knowledge base not found")

    # 3. 结构化审计（best-effort）
    await record_audit(
        session,
        tenant_id=tenant_id,
        actor_user_id=actor_user_id,
        action=AUDIT_ACTION_KB_DELETED,
        scope_type=AUDIT_SCOPE_KNOWLEDGE_BASE,
        scope_id=kb_id,
        target_type="knowledge_base",
        target_id=kb_id,
        outcome="success",
        details=(
            {"service_key_id": service_key_id} if service_key_id else None
        ),
    )

    # 4. 清理 kb_shares（失败仅 WARN）
    try:
        await soft_delete_shares_by_kb(session, kb_id)
    except Exception as exc:  # noqa: BLE001 - 对齐契约 失败仅 WARN
        logger.warning("kb shares cleanup failed (WARN)", extra={"kb_id": kb_id, "error": type(exc).__name__})

    # 5. 清理 data_sources（逐条软删 + 取消 sync_logs）+ 收集 ds ids
    data_source_ids: list[str] = []
    try:
        ds_list = await list_data_sources(session, kb_id)
        for ds in ds_list:
            ds_id = ds.get("id")
            if not ds_id:
                continue
            try:
                await soft_delete_data_source(session, ds_id)
                await cancel_pending_sync_logs(session, ds_id)
                data_source_ids.append(ds_id)
                logger.info("data source cleaned with KB", extra={"kb_id": kb_id, "ds_id": ds_id})
            except Exception as exc:  # noqa: BLE001 - 单条失败仅 WARN
                logger.warning(
                    "data source cleanup failed (WARN)",
                    extra={"kb_id": kb_id, "ds_id": ds_id, "error": type(exc).__name__},
                )
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "data source listing failed (WARN)",
            extra={"kb_id": kb_id, "error": type(exc).__name__},
        )

    # 6. 构造 payload 并入队（幂等键 kb:delete:<kb_id>）
    payload = {
        "tenant_id": tenant_id,
        "knowledge_base_id": kb_id,
        "data_source_ids": data_source_ids,
        # 对齐契约 KBDeletePayload.EffectiveEngines（[]string）
        "effective_engines": [kb.get("embedding_model_id")] if kb.get("embedding_model_id") else [],
        "vector_store_id": kb.get("vector_store_id"),
    }
    from app.tasks.models import PyTaskRun, new_task_id
    from app.tasks.repository import TaskRepository
    from app.tasks.states import TaskStatus
    from app.tasks.service import build_idempotency_key

    # 幂等键 = kb:delete:<kb_id>（对齐契约 asynq TaskID 语义；同一 KB 只入队一次）
    idem = build_idempotency_key(_KB_DELETE_TASK_TYPE, kb_id)

    # 注意：TaskRepository.insert_if_absent 内部自带 commit，会破坏"软删+审计+清理+
    # 台账"的同事务原子性（入队失败时软删已被提交 -> 悬空删除）。故此处手工幂等入队：
    # 只读查幂等键 -> 无则 add 台账行 -> 投递 arq -> 成功后才由调用方统一 commit；
    # 投递失败抛异常 -> 外层未提交 -> 全部回滚（fail-closed，无悬空状态）。
    async def _missing_enqueue() -> None:
        raise RuntimeError("enqueue callback is required (arq pool not provided)")

    repo = TaskRepository(session)
    existing = await repo.get_by_idempotency_key(idem)
    if existing is not None:
        # 已经入队过（幂等语义）：不二次投递；既有任务继续负责清理
        task = existing
        created = False
    else:
        task = PyTaskRun(
            task_id=new_task_id(),  # 显式生成（add 后即取，无需 flush）
            task_type=_KB_DELETE_TASK_TYPE,
            tenant_id=tenant_id,
            resource_id=kb_id,
            payload=payload,
            idempotency_key=idem,
            max_attempts=KB_DELETE_TASK_MAX_RETRY,
            status=TaskStatus.CREATED.value,
            attempt=0,
            scheduled_at=datetime.now(timezone.utc),
        )
        session.add(task)
        created = True
        # 投递（缺省回调抛错 -> fail-closed）；异常向上传播，事务未提交即回滚。
        # 投递失败统一包成 KBDeleteEnqueueError，便于端点在 Redis 不可用等场景
        # 明确返回 503 + ENQUEUE_UNAVAILABLE（而不是笼统 500）。
        enqueue_fn = enqueue or _missing_enqueue
        try:
            await enqueue_fn(task.task_id, {})
        except Exception as exc:  # noqa: BLE001 - 任何投递异常都视为队列不可用
            await session.rollback()
            logger.error(
                "kb delete enqueue failed (fail-closed)",
                extra={"kb_id": kb_id, "error": type(exc).__name__},
            )
            raise KBDeleteEnqueueError(f"async queue unavailable: {type(exc).__name__}") from exc
        # CREATED -> QUEUED（仅 UPDATE，不 commit）
        from sqlalchemy import update as _update

        await session.execute(
            _update(PyTaskRun)
            .where(PyTaskRun.task_id == task.task_id)
            .values(status=TaskStatus.QUEUED.value, updated_at=datetime.now(timezone.utc))
        )

    # 入队成功后整体提交（软删 + 审计 + 清理 + 台账同事务）
    await _safe_commit(session)
    return KBDeleteOutcome(
        kb_id=kb_id,
        async_task_id=task.task_id,
        created=created,
        data_source_ids=data_source_ids,
    )


# ---------------------------------------------------------------------------
# 异步删除主链（kb:delete handler，对齐契约 ProcessKBDelete L1090-1288）
# ---------------------------------------------------------------------------

async def _prepare_cleanup_item(
    session: AsyncSession,
    *,
    tenant_id: int,
    kb_id: str,
    item_type: str,
    idem_key: str,
    item_id: str,
    max_attempts: int,
    lease_owner: str,
) -> dict[str, Any] | None:
    """清理项「准备阶段」（分项 A 向量 / 分项 B 图共用）：意图落库 + 取约，各自独立提交。

    台账生命周期与业务写事务边界分离（任务书 §4.6 / A-T5 / A-T7 / B-T3~B-T5）：
    - 意图落库（ensure pending）+ 取约（claimable -> in_flight，attempts+1）**独立提交**，
      使重试/回收的 attempts 计数与 last_error 跨业务事务持久化；
    - 实际清理与 settle(done/skipped) 由对应的 `_apply_*_cleanup` 在调用方统一 commit
      的业务事务内完成（成功时「清理动作 + 台账 done」原子提交）；
    - 幂等：已 done 返回 None（重复清理 0 命中 -> already_clean，不重复入账）；
    - 重试耗尽（attempts >= max_attempts）-> blocked -> PermanentFailure（任务 FAILED）。

    阶段划分理由（§4.5.1 I-1）：业务事务必须在**取到 KB 行锁之后**才做
    「knowledge 快照 -> 行锁 -> 清理」，否则快照与清理之间可能被 move 插入；
    准备阶段的提交会释放锁，故必须拆开。
    """
    from app.tasks.service import PermanentFailure, RetryableFailure

    # 1. 意图落库（独立提交）
    await ensure_cleanup_item(
        session,
        kb_id=kb_id,
        tenant_id=tenant_id,
        item_type=item_type,
        item_id=item_id,
        idem_key=idem_key,
    )
    await session.commit()

    # 2. 重读已提交状态（不变量 I-7：以读回行内容为准）
    items = await cleanup_mod.list_cleanup_items(session, kb_id=kb_id, item_type=item_type)
    item = next((i for i in items if i["idem_key"] == idem_key), None)
    if item is None:
        raise RetryableFailure(f"{item_type} cleanup item missing", defer=1)

    # done / skipped 均为终态：幂等重放直接返回 None（不重复清理、不重复入账）
    if item["state"] in (ITEM_STATE_DONE, ITEM_STATE_SKIPPED):
        return None
    if item["state"] == cleanup_mod.ITEM_STATE_BLOCKED:
        raise PermanentFailure(f"{item_type} cleanup already blocked")

    # 重试耗尽判定：claim 前 attempts 已达上限 -> blocked（独立提交）
    if int(item.get("attempts") or 0) >= max_attempts:
        await block_cleanup_item(
            session, item["id"], last_error=f"{item_type} cleanup max attempts reached"
        )
        await session.commit()
        raise PermanentFailure(f"{item_type} cleanup max attempts reached")

    # 3. 取约（claimable -> in_flight，attempts+1，独立提交）
    claimed = await claim_cleanup_item(session, item["id"], lease_owner=lease_owner)
    await session.commit()
    if claimed is None:
        # 并发下已被其它 worker 取约；重查状态决定幂等返回或重试
        items2 = await cleanup_mod.list_cleanup_items(
            session, kb_id=kb_id, item_type=item_type
        )
        item2 = next((i for i in items2 if i["idem_key"] == idem_key), None)
        if item2 is not None and item2["state"] in (ITEM_STATE_DONE, ITEM_STATE_SKIPPED):
            return None
        raise RetryableFailure(f"{item_type} cleanup item not claimable", defer=1)

    # 返回**取约后**的行：attempts 已 +1，state=in_flight。
    # 失败分支据此判定「连续失败次数是否达上限」（§5.2 步骤 5：第 3 次失败即 blocked），
    # 若返回取约前的旧行会把封锁判定推迟一轮。
    return claimed


async def _prepare_vector_cleanup(
    session: AsyncSession,
    *,
    tenant_id: int,
    kb_id: str,
    lease_owner: str,
) -> dict[str, Any] | None:
    """OD-1 向量清理准备阶段（A-T5/A-T7；见 _prepare_cleanup_item）。"""
    return await _prepare_cleanup_item(
        session,
        tenant_id=tenant_id,
        kb_id=kb_id,
        item_type=ITEM_TYPE_VECTOR,
        idem_key=vector_idem_key(kb_id),
        item_id=vector_item_id(kb_id),
        max_attempts=VECTOR_CLEANUP_MAX_ATTEMPTS,
        lease_owner=lease_owner,
    )


async def _prepare_graph_cleanup(
    session: AsyncSession,
    *,
    tenant_id: int,
    kb_id: str,
    lease_owner: str,
) -> dict[str, Any] | None:
    """OD-3 图清理准备阶段（§5.2 步骤 5；见 _prepare_cleanup_item）。"""
    return await _prepare_cleanup_item(
        session,
        tenant_id=tenant_id,
        kb_id=kb_id,
        item_type=ITEM_TYPE_GRAPH,
        idem_key=graph_idem_key(kb_id),
        item_id=graph_item_id(kb_id),
        max_attempts=GRAPH_CLEANUP_MAX_ATTEMPTS,
        lease_owner=lease_owner,
    )


async def _apply_vector_cleanup(
    session: AsyncSession,
    *,
    kb_id: str,
    knowledge_ids: list[str],
    item: dict[str, Any] | None,
) -> None:
    """OD-1 向量清理「执行阶段」：在业务事务内 DELETE + settle（调用方统一 commit）。

    前置条件（§4.5.1，由 process_kb_delete 保证）：本事务已持 KB 行锁，
    并已对 `knowledge_ids` 持有 knowledge 行锁；`knowledge_ids` 是**持锁后**的快照。

    归属断言 I-2：DELETE 的 WHERE 恒含
    `knowledge_base_id = :kb_id AND knowledge_id = ANY(:ids)`（双条件）。
    非 postgres 驱动无 KB 归属保护参数 -> skipped(vector_store_requires_kb_scope)（A-T5），
    绝不执行无保护的整 KB 向量删除。
    """
    from app.tasks.service import PermanentFailure, RetryableFailure

    if item is None:
        # 清理项已 done（幂等重放）：不重复删除、不重复入账
        return

    try:
        bytes_before = await sum_embeddings_bytes(
            session, kb_id=kb_id, knowledge_ids=knowledge_ids
        )
        if not VECTOR_DRIVER_SUPPORTS_KB_SCOPE:
            await settle_cleanup_item(
                session,
                item["id"],
                state=ITEM_STATE_SKIPPED,
                last_error=VECTOR_SKIP_REASON_KB_SCOPE,
            )
            logger.warning(
                "kb delete: vector cleanup skipped (driver lacks kb scope)",
                extra={"kb_id": kb_id},
            )
            return

        await delete_embeddings_by_kb(
            session, kb_id=kb_id, knowledge_ids=knowledge_ids
        )
        await settle_cleanup_item(
            session, item["id"], state=ITEM_STATE_DONE, bytes_deleted=bytes_before
        )
        logger.info(
            "kb delete: vector cleanup done",
            extra={"kb_id": kb_id, "bytes_deleted": bytes_before},
        )
    except RetryableFailure:
        raise
    except PermanentFailure:
        raise
    except Exception as exc:  # noqa: BLE001 - 可重试失败 -> 回滚业务写后退避
        await session.rollback()
        await requeue_cleanup_item(
            session, item["id"], last_error=f"vector_cleanup_failed: {type(exc).__name__}"
        )
        await session.commit()
        logger.error(
            "kb delete: vector cleanup failed (retryable)",
            extra={"kb_id": kb_id, "error": type(exc).__name__},
        )
        raise RetryableFailure(f"vector cleanup failed: {type(exc).__name__}", defer=10) from None


async def _apply_graph_cleanup(
    session: AsyncSession,
    *,
    kb_id: str,
    knowledge_ids: list[str],
    item: dict[str, Any] | None,
    graph_client: Any | None = None,
) -> None:
    """OD-3 图清理「执行阶段」：在业务事务内 del_namespaces + settle（调用方统一 commit）。

    边界（§5.1）：只清当前 KB 的 namespace（`NameSpace{KB, Knowledge}` 逐 knowledge
    + 一次 `NameSpace{KB, ""}` 残留扫描），绝不删除整个图库或其他 KB 数据。

    分支（§5.2 步骤 3~5）：
    - 未配置图库（客户端不可用 / engine 为空）-> `skipped(graph_not_configured)`（B-T2），
      绝不伪装 `done`；
    - 幂等：重复清理返回 0 -> `done`（B-T3）；
    - 失败：错误分类计数，连续失败达 GRAPH_CLEANUP_MAX_ATTEMPTS(3) -> `blocked` + 告警
      （任务终态 FAILED，B-T5）；未达上限 -> 退避重试（B-T4）。

    图库不支持与 PG 同事务（§5.2 步骤 2）：先记台账意图（prepare 已落库），
    再执行图操作，最后 settle；失败时图操作可能部分生效，重试幂等（删除不存在的
    namespace 返回 0）因此可安全重放。
    """
    from app.tasks.service import PermanentFailure, RetryableFailure

    if item is None:
        # 清理项已 done（幂等重放）：不重复清理、不重复入账
        return

    client = graph_client if graph_client is not None else build_graph_client()
    if client is None:
        await settle_cleanup_item(
            session,
            item["id"],
            state=ITEM_STATE_SKIPPED,
            last_error=GRAPH_SKIP_REASON_NOT_CONFIGURED,
        )
        logger.warning(
            "kb delete: graph cleanup skipped (graph not configured)",
            extra={"kb_id": kb_id},
        )
        return

    try:
        result = await client.del_namespaces(kb_id=kb_id, knowledge_ids=knowledge_ids)
        await settle_cleanup_item(
            session,
            item["id"],
            state=ITEM_STATE_DONE,
            nodes_deleted=int(getattr(result, "nodes_deleted", 0)),
        )
        logger.info(
            "kb delete: graph cleanup done",
            extra={
                "kb_id": kb_id,
                "nodes_deleted": int(getattr(result, "nodes_deleted", 0)),
                "knowledge_namespaces": int(getattr(result, "knowledge_namespaces", 0)),
            },
        )
    except Exception as exc:  # noqa: BLE001 - 失败分类：达上限 blocked，否则退避重试
        await session.rollback()
        attempts = int(item.get("attempts") or 0)
        err = f"graph_cleanup_failed: {type(exc).__name__}"
        if attempts >= GRAPH_CLEANUP_MAX_ATTEMPTS:
            await block_cleanup_item(session, item["id"], last_error=err)
            await session.commit()
            logger.error(
                "kb delete: graph cleanup blocked after consecutive failures (ALERT)",
                extra={"kb_id": kb_id, "attempts": attempts, "error": type(exc).__name__},
            )
            raise PermanentFailure(
                f"graph cleanup blocked after {attempts} consecutive failures"
            ) from None
        await requeue_cleanup_item(session, item["id"], last_error=err)
        await session.commit()
        logger.error(
            "kb delete: graph cleanup failed (retryable, backoff)",
            extra={"kb_id": kb_id, "attempts": attempts, "error": type(exc).__name__},
        )
        raise RetryableFailure(
            f"graph cleanup failed: {type(exc).__name__}", defer=10 * attempts
        ) from None
    finally:
        # 客户端生命周期由调用方（测试）决定是否复用；此处只在自建时关闭
        if graph_client is None and client is not None:
            try:
                await client.close()
            except Exception:  # noqa: BLE001 - 关闭失败不影响结果
                pass


async def _lock_kb_for_delete(session: AsyncSession, *, kb_id: str) -> str:
    """§4.5.1 删除路径「KB 行锁 + 锁后状态复核」（不变量 I-7）。

    返回锁后读回的业务状态字符串（供证据/日志核对）：
      - "missing"：KB 行不存在（已被硬删/从未存在）——条件更新保证幂等 no-op；
      - "deleted"：deleted_at 非空（本删除链的常态：同步段已软删，异步段接手清理）；
      - "active" ：deleted_at 为空（直接调用删除任务的形态，例如隔离测试）。

    注意：本函数**必须**在业务事务内、且在 knowledge 快照之前调用，并保持
    「KB 行锁 -> knowledge 行锁」单向顺序（I-1）；事务提交前锁不释放，
    move 路径因此无法在「快照 -> 删向量」窗口内改变归属。
    """
    await session.execute(set_lock_timeout_sql())
    kb = await lock_kb_row(session, kb_id)
    if kb is None:
        state = "missing"
    elif kb.get("deleted_at") is not None:
        state = "deleted"
    else:
        state = "active"
    logger.info(
        "kb delete: kb row locked, state re-checked under lock",
        extra={"kb_id": kb_id, "kb_state": state},
    )
    return state


async def process_kb_delete(
    session: AsyncSession,
    *,
    tenant_id: int,
    kb_id: str,
    payload: dict[str, Any],
    graph_client: Any | None = None,
) -> "TaskOutcome":
    """执行异步删除主链（幂等：软删态 + 条件 UPDATE，重复投递安全）。

    对应 Go ProcessKBDelete 顺序（顺序即正确性，不得重排）：
    1. 恢复 tenant ctx（Python：session 已按 tenant 过滤，无需额外 ctx 恢复）；
    2. 二次队列清扫（Python：无 asynq 队列 —— 契约侧队列清扫职责由 Python
       台账幂等键替代，重复投递天然被 CREATED 幂等键 + claim CAS 挡住；
       此处保留幂等安全网：knowledge/chunks/wiki 均为条件更新，重复执行 no-op）；
    3. **锁协议（§4.5.1，M2-08 批次 1 分项 A）**：SET LOCAL lock_timeout ->
       `knowledge_bases` 行 `SELECT ... FOR UPDATE` -> 锁内复核 KB 业务状态（I-7）
       -> 锁内取 knowledge 快照 -> 对快照中的 knowledge 行 `FOR UPDATE`（I-1 单向顺序）；
       锁一直持有到 handler 提交，move 路径无法在「快照 -> 删向量」窗口插入；
    4. 向量清理（OD-1）：DELETE embeddings WHERE knowledge_base_id=:kb AND
       knowledge_id=ANY(:ids)，与 knowledge 软删同事务（见 _apply_vector_cleanup）；
    5. 收集图片 URL -> 逐 knowledge 软删 chunks；
    6. 删物理文件（Python：文件走存储后端，由后端保留策略自管；此处
       只对 FilePath 做台账记录，不删除后端对象）；
    6b. **图清理（OD-3，分项 B）**：仅当前 KB 的 namespace；未配置 ->
        skipped(graph_not_configured)；失败按连续 3 次上限退避/blocked；
    7. 软删 knowledges（条件更新限定 tenant + 本次快照 ids + KB 归属）；
    8. wiki 清理：独立 2min 预算，4 表（pages/folders soft、revisions hard、
       issues soft），失败升级为可重试错误（复刻契约 的 fail-upgrade 语义）。
    9. 任务终态聚合：取 kb_delete_cleanup_items **全部**项（vector + graph）按 §4.6 映射。

    注意：**不能**以「KB 是否已软删」作为幂等短路 —— 入队时 KB 已软删，
    若短路返回，wiki 清理失败引发的重试将直接成功，wiki 数据永不清理
    （复刻契约 ProcessKBDelete：不检查 KB 存在性，直接清理，条件更新保证幂等）。

    参数 `graph_client`：仅测试注入用（失败注入 B-T4/B-T5、跨 KB 隔离 B-T6）；
    生产路径留空，由 `build_graph_client()` 按环境配置构造。

    返回 TaskOutcome（任务终态聚合结果）；抛 RetryableFailure = 可重试
    （由 TaskService 驱动）；抛 PermanentFailure = 不可重试。
    """
    from app.tasks.service import PermanentFailure, RetryableFailure, TaskOutcome

    # Step 0: 清理项准备阶段（意图落库 + 取约，独立提交；不持业务锁）
    #   A：向量项；B：图项（§5.2 步骤 2「先账本后操作」，图库不能与 PG 同事务）
    vector_item = await _prepare_vector_cleanup(
        session, tenant_id=tenant_id, kb_id=kb_id, lease_owner="py-worker"
    )
    graph_item = await _prepare_graph_cleanup(
        session, tenant_id=tenant_id, kb_id=kb_id, lease_owner="py-worker"
    )

    # Step 1: 锁协议（§4.5.1 I-1/I-7）——KB 行锁 -> 锁内状态复核 -> knowledge 快照 -> knowledge 行锁
    #   必须先取 KB 行锁，再取 knowledge 快照：否则「快照 -> 向量 DELETE」窗口内
    #   并发的 move 会让快照失真（跨 KB 误删或向量残留）。
    kb_state = await _lock_kb_for_delete(session, kb_id=kb_id)
    knowledge_list = await list_knowledge(session, tenant_id, kb_id)
    knowledge_ids = [k["id"] for k in knowledge_list if k.get("id")]
    if knowledge_ids:
        await lock_knowledge_rows(session, tenant_id, knowledge_ids)
    logger.info(
        "kb delete task: snapshot taken under kb row lock",
        extra={"kb_id": kb_id, "kb_state": kb_state, "count": len(knowledge_ids)},
    )

    # Step 2: 向量清理（OD-1，与 knowledge 软删同事务；见 _apply_vector_cleanup）
    #   WHERE 恒含 knowledge_base_id = :kb AND knowledge_id = ANY(:ids)（归属断言 I-2）。
    await _apply_vector_cleanup(
        session,
        kb_id=kb_id,
        knowledge_ids=knowledge_ids,
        item=vector_item,
    )

    # Step 3: 收集图片 URL + 逐 knowledge 软删 chunks
    image_urls: list[str] = []
    if knowledge_ids:
        try:
            image_urls = await list_chunk_image_urls(session, tenant_id, knowledge_ids)
        except Exception as exc:  # noqa: BLE001 - 对齐契约 仅 WARN
            logger.warning("collect image URLs failed (WARN)", extra={"kb_id": kb_id, "error": type(exc).__name__})
        for kid in knowledge_ids:
            try:
                await soft_delete_chunks_by_knowledge(session, tenant_id, kid)
            except Exception as exc:  # noqa: BLE001 - 逐条 WARN
                logger.warning("chunks delete failed (WARN)", extra={"kb_id": kb_id, "knowledge_id": kid, "error": type(exc).__name__})
        if image_urls:
            logger.info("kb delete task: image URLs recorded (backend-managed)", extra={"kb_id": kb_id, "count": len(image_urls)})

        # Step 3b: 释放本批 knowledge 对 resource:// 句柄的引用（工作包 A ③ 引用层）
        #   - URL 集合 = chunks.image_info ∪ resource_bindings 中本批 knowledge 的引用
        #     （对齐契约 mergeKnowledgeReleaseURLs：解析未完成时 image_info 可能为空，
        #      但绑定已存在，必须一并释放）；
        #   - 只删本 owner 的绑定，其它 owner 的引用保持（不得误删共享对象）；
        #   - remaining=0 表示无人再引用，字节回收交给存储后端保留策略。
        try:
            refs = await list_knowledge_resource_refs(session, knowledge_ids)
        except Exception as exc:  # noqa: BLE001 - 对齐契约 仅 WARN
            refs = []
            logger.warning(
                "list knowledge resource refs failed (WARN)",
                extra={"kb_id": kb_id, "error": type(exc).__name__},
            )
        merged_urls = list(dict.fromkeys([*image_urls, *refs]))
        if merged_urls:
            try:
                remaining = await release_knowledge_resource_bindings(
                    session, knowledge_ids=knowledge_ids, urls=merged_urls
                )
                freed = [u for u, n in remaining.items() if n == 0]
                not_catalog = [u for u, n in remaining.items() if n < 0]
                logger.info(
                    "kb delete task: released resource bindings",
                    extra={
                        "kb_id": kb_id,
                        "released": len(merged_urls) - len(not_catalog),
                        "unreferenced": len(freed),
                        "still_shared": len(merged_urls) - len(freed) - len(not_catalog),
                        "not_catalog_handle": len(not_catalog),
                    },
                )
            except Exception as exc:  # noqa: BLE001 - 对齐契约 仅 WARN（不阻断删除）
                logger.warning(
                    "release resource bindings failed (WARN)",
                    extra={"kb_id": kb_id, "error": type(exc).__name__},
                )

    # Step 4: 物理文件（首批跳过删除；FilePath 已由快照/台账记录，后端保留策略自管）
    if knowledge_list:
        for k in knowledge_list:
            if k.get("file_path"):
                logger.info("kb delete task: file retained (backend-managed)", extra={"kb_id": kb_id, "file_path": k["file_path"]})

    # Step 4b: 图清理（OD-3，§5.2）；对齐契约 顺序（graph 在 knowledges 软删之前）
    #   边界：仅当前 KB 的 namespace；未配置 -> skipped(graph_not_configured)。
    await _apply_graph_cleanup(
        session,
        kb_id=kb_id,
        knowledge_ids=knowledge_ids,
        item=graph_item,
        graph_client=graph_client,
    )

    # Step 5: 软删 knowledges（失败 -> 可重试）；kb_id 限定为纵深防御（不跨 KB 误删）
    try:
        await soft_delete_knowledge_list(session, tenant_id, knowledge_ids, kb_id=kb_id)
    except Exception as exc:  # noqa: BLE001
        logger.error("knowledge list delete failed (retryable)", extra={"kb_id": kb_id, "error": type(exc).__name__})
        raise RetryableFailure(f"knowledge delete failed: {exc}", defer=10) from None

    # Step 6: wiki 清理（独立 2min 预算 + 失败升级）
    wiki_error: Exception | None = None
    try:
        async with asyncio.timeout(KB_WIKI_CLEANUP_TIMEOUT):
            await _cleanup_wiki(session, tenant_id, kb_id)
    except TimeoutError:
        wiki_error = TimeoutError("wiki cleanup timed out")
    except Exception as exc:  # noqa: BLE001
        wiki_error = exc
    if wiki_error is not None:
        logger.error("wiki cleanup failed (upgrade to retryable)", extra={"kb_id": kb_id, "error": type(wiki_error).__name__})
        raise RetryableFailure(f"wiki cleanup failed: {wiki_error}", defer=10) from None

    # 本任务所有写操作由调用方（handler）统一 commit
    logger.info("kb delete task finished", extra={"kb_id": kb_id, "knowledge_ids": len(knowledge_ids)})

    # 任务级终态聚合（§4.6）：来自 kb_delete_cleanup_items **全部**项终态
    #   （分项 A 的 vector + 分项 B 的 graph；含 skipped 无 blocked -> SUCCEEDED_WITH_WARNINGS）
    items = await cleanup_mod.list_cleanup_items(session, kb_id=kb_id)
    states = {i["state"] for i in items}
    terminal = compute_task_terminal(states)
    return TaskOutcome(terminal_status=terminal)


async def _cleanup_wiki(session: AsyncSession, tenant_id: int, kb_id: str) -> None:
    """对齐契约 cleanupWikiForKnowledgeBase：4 表清理（revisions 硬删）。"""
    await soft_delete_wiki_pages(session, tenant_id, kb_id)
    await soft_delete_wiki_folders(session, tenant_id, kb_id)
    await hard_delete_wiki_revisions(session, tenant_id, kb_id)
    await soft_delete_wiki_issues(session, tenant_id, kb_id)


__all__ = [
    "KBDeleteError",
    "KBDeleteNotFound",
    "KBDeleteOutcome",
    "delete_knowledge_base",
    "process_kb_delete",
    "record_audit",
    "KB_DELETE_TASK_TYPE",
]