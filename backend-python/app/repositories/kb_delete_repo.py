"""KB 删除仓储（M2-08 工作包 E：KB 删除原生 Python 化）。

对齐契约 internal/application/repository 的删除链语义（软删优先，GORM 等价）：
- knowledge_bases / knowledges / chunks / kb_shares / data_sources / sync_logs /
  wiki_pages / wiki_folders / wiki_page_issues 均软删（deleted_at 置位），
  读侧一律 `deleted_at IS NULL` 过滤；
- wiki_page_revisions 无 deleted_at 列 —— 物理删除（不可变快照）；
- audit_logs 为结构化审计写入（对外只暴露幂等/存在性，异常 best-effort）。

设计边界（不得偏离）：
- 本模块只做单条/批量 SQL，不在 SQL 内做业务编排；
- 所有写操作先执行再提交，由上层 service 同事务编排；
- 绝不在日志中输出任何 token/密钥/API Key 明文。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

# ---- 审计动作/范围常量（对齐契约 数据类型契约）----
AUDIT_ACTION_KB_DELETED = "kb.deleted"
AUDIT_SCOPE_KNOWLEDGE_BASE = "knowledge_base"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _audit_details(**kwargs: Any) -> dict[str, Any]:
    """结构化审计 details：显式键优先，绝不带 secret 值。"""
    d: dict[str, Any] = {}
    for k, v in kwargs.items():
        if v is None:
            continue
        d[k] = v
    return d


async def snapshot_kb(
    session: AsyncSession, kb_id: str, *, for_update: bool = False
) -> dict[str, Any] | None:
    """读取 KB 快照（软删过滤）。返回 None 表示不存在/已软删。

    对应 Go `GetKnowledgeBaseByID`（含 vector_store_id），供删除前快照。

    M2-08 批次 1 分项 A（§4.5.1）：删除路径传 `for_update=True` 时以
    `SELECT ... FOR UPDATE` 取 KB 行锁，把「读快照 + 条件软删」纳入同一行锁，
    与 move 路径（同样按 kb_id 升序取 KB 行锁）互斥，避免删除期间被 move 插入。
    """
    sql = (
        "SELECT id, tenant_id, vector_store_id, embedding_model_id, "
        "summary_model_id, creator_id, created_at, updated_at "
        "FROM knowledge_bases WHERE id = :id AND deleted_at IS NULL"
    )
    if for_update:
        sql += " FOR UPDATE"
    row = (
        await session.execute(text(sql), {"id": kb_id})
    ).mappings().first()
    if row is None:
        return None
    return dict(row)


async def list_knowledge(session: AsyncSession, tenant_id: int, kb_id: str) -> list[dict[str, Any]]:
    """列出 KB 下全部 knowledge（软删过滤）—— 对应 Go ListKnowledgeByKnowledgeBaseID。"""
    rows = (
        await session.execute(
            text(
                "SELECT id, embedding_model_id, type, file_path, storage_size "
                "FROM knowledges WHERE tenant_id = :t AND knowledge_base_id = :kb "
                "AND deleted_at IS NULL ORDER BY id"
            ),
            {"t": tenant_id, "kb": kb_id},
        )
    ).mappings().all()
    return [dict(r) for r in rows]


async def soft_delete_kb(session: AsyncSession, kb_id: str, *, by_user_id: str | None = None) -> int:
    """软删 knowledge_bases 行（deleted_at 置位），返回受影响行数。

    对齐契约 DeleteKnowledgeBase 的软删（GORM SoftDelete）。删除前快照由
    service 层完成；此函数只做置位。
    """
    result = await session.execute(
        text(
            "UPDATE knowledge_bases SET deleted_at = :now, updated_at = :now "
            "WHERE id = :id AND deleted_at IS NULL"
        ),
        {"now": _now(), "id": kb_id},
    )
    return result.rowcount or 0


async def soft_delete_shares_by_kb(session: AsyncSession, kb_id: str) -> int:
    """软删 kb_shares（对应 Go SqlRepository DeleteByKnowledgeBaseID）。"""
    result = await session.execute(
        text(
            "UPDATE kb_shares SET deleted_at = :now WHERE knowledge_base_id = :kb "
            "AND deleted_at IS NULL"
        ),
        {"now": _now(), "kb": kb_id},
    )
    return result.rowcount or 0


async def list_data_sources(session: AsyncSession, kb_id: str) -> list[dict[str, Any]]:
    """列出 KB 下全部 data_sources（对应 Go FindByKnowledgeBase）。"""
    rows = (
        await session.execute(
            text(
                "SELECT id, tenant_id, knowledge_base_id FROM data_sources "
                "WHERE knowledge_base_id = :kb AND deleted_at IS NULL ORDER BY id"
            ),
            {"kb": kb_id},
        )
    ).mappings().all()
    return [dict(r) for r in rows]


async def soft_delete_data_source(session: AsyncSession, ds_id: str) -> int:
    """软删单个 data_source。"""
    result = await session.execute(
        text(
            "UPDATE data_sources SET deleted_at = :now WHERE id = :id AND deleted_at IS NULL"
        ),
        {"now": _now(), "id": ds_id},
    )
    return result.rowcount or 0


async def cancel_pending_sync_logs(session: AsyncSession, ds_id: str) -> int:
    """标记 data source 非终止 sync_logs 为 canceled（对应 Go CancelPendingByDataSource）。"""
    result = await session.execute(
        text(
            "UPDATE sync_logs SET status = 'canceled', finished_at = :now, "
            "error_message = 'data source deleted' "
            "WHERE data_source_id = :ds AND status IN ('running', 'pending')"
        ),
        {"now": _now(), "ds": ds_id},
    )
    return result.rowcount or 0


async def list_chunk_image_urls(session: AsyncSession, tenant_id: int, knowledge_ids: list[str]) -> list[str]:
    """收集 knowledge 关联图片 URL（对应 Go ListImageInfoByKnowledgeIDs）。

    真实 schema：图片信息存于 **chunks.image_info**（JSON 数组字符串），
    非 chunk_images 表（那是触发器投影表，无 image_info 列）。软删过滤
    chunks.deleted_at IS NULL 与契约查询一致。
    """
    if not knowledge_ids:
        return []
    rows = (
        await session.execute(
            text(
                "SELECT image_info FROM chunks "
                "WHERE tenant_id = :t AND knowledge_id = ANY(:ids) "
                "AND image_info IS NOT NULL AND image_info <> '' "
                "AND deleted_at IS NULL"
            ),
            {"t": tenant_id, "ids": knowledge_ids},
        )
    ).mappings().all()
    return [str(r["image_info"]) for r in rows if r["image_info"]]


async def soft_delete_chunks_by_knowledge(session: AsyncSession, tenant_id: int, knowledge_id: str) -> int:
    """软删单个 knowledge 的全部 chunks（对应 Go DeleteChunksByKnowledgeID）。"""
    result = await session.execute(
        text(
            "UPDATE chunks SET deleted_at = :now WHERE tenant_id = :t "
            "AND knowledge_id = :kid AND deleted_at IS NULL"
        ),
        {"now": _now(), "t": tenant_id, "kid": knowledge_id},
    )
    return result.rowcount or 0


async def soft_delete_knowledge_list(
    session: AsyncSession,
    tenant_id: int,
    knowledge_ids: list[str],
    *,
    kb_id: str | None = None,
) -> int:
    """批量软删 knowledges（对应 Go DeleteKnowledgeList）。

    M2-08 批次 1 分项 A（纵深防御）：传入 `kb_id` 时 WHERE 追加
    `knowledge_base_id = :kb`，使「持锁快照 ids -> 软删」即使失去行锁保护，
    也不会把并发 move 到其它 KB 的 knowledge 一并软删（跨 KB 误删）。
    """
    if not knowledge_ids:
        return 0
    if kb_id is not None:
        result = await session.execute(
            text(
                "UPDATE knowledges SET deleted_at = :now WHERE tenant_id = :t "
                "AND knowledge_base_id = :kb AND id = ANY(:ids) AND deleted_at IS NULL"
            ),
            {"now": _now(), "t": tenant_id, "kb": kb_id, "ids": knowledge_ids},
        )
    else:
        result = await session.execute(
            text(
                "UPDATE knowledges SET deleted_at = :now WHERE tenant_id = :t "
                "AND id = ANY(:ids) AND deleted_at IS NULL"
            ),
            {"now": _now(), "t": tenant_id, "ids": knowledge_ids},
        )
    return result.rowcount or 0


# ---- 审计写入（对齐契约 recordKBActivity；best-effort）----

def audit_insert_sql() -> Any:
    """audit_logs INSERT（全列 NOT NULL，含 scope_type/scope_id）。

    列集对齐 000044 migration + schema dump：tenant_id, actor_user_id, actor_role,
    action, target_type, target_id, target_user_id, request_path, request_method,
    outcome, details, created_at, scope_type, scope_id。
    """
    return text(
        "INSERT INTO audit_logs ("
        "tenant_id, actor_user_id, actor_role, action, target_type, target_id, "
        "target_user_id, request_path, request_method, outcome, details, created_at, "
        "scope_type, scope_id"
        ") VALUES ("
        ":tenant_id, :actor_user_id, :actor_role, :action, :target_type, :target_id, "
        ":target_user_id, :request_path, :request_method, :outcome, "
        "CAST(:details AS jsonb), now(), :scope_type, :scope_id"
        ")"
    )


# ---- wiki 清理（对应 Go cleanupWikiForKnowledgeBase）----

async def soft_delete_wiki_pages(session: AsyncSession, tenant_id: int, kb_id: str) -> int:
    result = await session.execute(
        text(
            "UPDATE wiki_pages SET deleted_at = :now WHERE tenant_id = :t "
            "AND knowledge_base_id = :kb AND deleted_at IS NULL"
        ),
        {"now": _now(), "t": tenant_id, "kb": kb_id},
    )
    return result.rowcount or 0


async def soft_delete_wiki_folders(session: AsyncSession, tenant_id: int, kb_id: str) -> int:
    result = await session.execute(
        text(
            "UPDATE wiki_folders SET deleted_at = :now WHERE tenant_id = :t "
            "AND knowledge_base_id = :kb AND deleted_at IS NULL"
        ),
        {"now": _now(), "t": tenant_id, "kb": kb_id},
    )
    return result.rowcount or 0


async def hard_delete_wiki_revisions(session: AsyncSession, tenant_id: int, kb_id: str) -> int:
    """wiki_page_revisions 无 deleted_at 列 —— 物理删除。"""
    result = await session.execute(
        text(
            "DELETE FROM wiki_page_revisions WHERE tenant_id = :t "
            "AND knowledge_base_id = :kb"
        ),
        {"t": tenant_id, "kb": kb_id},
    )
    return result.rowcount or 0


async def soft_delete_wiki_issues(session: AsyncSession, tenant_id: int, kb_id: str) -> int:
    result = await session.execute(
        text(
            "UPDATE wiki_page_issues SET deleted_at = :now WHERE tenant_id = :t "
            "AND knowledge_base_id = :kb AND deleted_at IS NULL"
        ),
        {"now": _now(), "t": tenant_id, "kb": kb_id},
    )
    return result.rowcount or 0


# ---- 资源引用释放（对应 Go resourceReleaser / ListReferencesByOwner）----
#
# 契约层的 `deleteExtractedImages` 分两半：①释放本 owner 对 resource:// 句柄的引用
# （resource_bindings），②当引用计数归零时删除存储字节。Python 本轮只实现①：
# 字节删除属存储后端职责（工作包 A ②），而引用释放是纯 SQL，且不做会留下
# "已删 knowledge 仍占用句柄"的悬空引用，导致其它 owner 的图片被误判为无主。

RESOURCE_OWNER_KNOWLEDGE = "knowledge"
RESOURCE_URL_PREFIX = "resource://"


def _handle_of(url: str | None) -> str | None:
    """从 `resource://<handle>` 提取 handle（对齐契约 strings.TrimPrefix(ref, "resource://")）。

    非 `resource://` 开头的引用不是 catalog 句柄（普通 http(s) 图片 / 外部 URL），
    返回 None —— Go 对这类 ref 的 Release 返回 -1（视为可直接删除）。
    """
    if not url:
        return None
    u = url.strip()
    if not u.startswith(RESOURCE_URL_PREFIX):
        return None
    handle = u[len(RESOURCE_URL_PREFIX) :].strip("/")
    return handle or None


async def list_knowledge_resource_refs(
    session: AsyncSession, knowledge_ids: list[str]
) -> list[str]:
    """列出这些 knowledge 作为 owner 的全部 resource 引用（`resource://<handle>`）。

    对应 Go `ListReferencesByOwner`：绑定表存 `resources.id`（FK），
    对外暴露的是 `resources.handle`（22 位句柄）。
    """
    if not knowledge_ids:
        return []
    rows = (
        await session.execute(
            text(
                "SELECT DISTINCT r.handle FROM resource_bindings b "
                "JOIN resources r ON r.id = b.resource_id "
                "WHERE b.owner_type = :ot AND b.owner_id = ANY(:ids)"
            ),
            {"ot": RESOURCE_OWNER_KNOWLEDGE, "ids": knowledge_ids},
        )
    ).all()
    return [RESOURCE_URL_PREFIX + str(r[0]) for r in rows if r and r[0]]


async def release_knowledge_resource_bindings(
    session: AsyncSession, *, knowledge_ids: list[str], urls: list[str]
) -> dict[str, int]:
    """释放本批 knowledge 对给定 resource 的引用，返回每个引用的剩余引用数。

    语义对齐契约 resourceReleaser.deletable / `catalog.Release`：
    - 只把 `resource://<handle>` 解析为 `resources.id`（绑定表 FK 指向 resources）；
    - 只删 `owner_type='knowledge' AND owner_id IN (本批)` 的行，别的 owner 不动；
    - remaining=0 -> 无人再引用（字节可由存储后端回收）；
    - **-1 -> 不是 catalog 句柄**（普通 URL / 外部图片），Go 同样按"可删"处理，
      Python 不删字节，仅标记 not_catalog_handle。
    """
    if not urls:
        return {}
    handle_to_url = {h: u for u in urls if (h := _handle_of(u))}
    out: dict[str, int] = {}

    if handle_to_url:
        id_rows = (
            await session.execute(
                text("SELECT id, handle FROM resources WHERE handle = ANY(:h)"),
                {"h": list(handle_to_url)},
            )
        ).all()
        handle_to_id = {str(r[1]): str(r[0]) for r in id_rows}

        if handle_to_id and knowledge_ids:
            await session.execute(
                text(
                    "DELETE FROM resource_bindings WHERE owner_type = :ot "
                    "AND owner_id = ANY(:ids) AND resource_id = ANY(:rids)"
                ),
                {
                    "ot": RESOURCE_OWNER_KNOWLEDGE,
                    "ids": knowledge_ids,
                    "rids": list(handle_to_id.values()),
                },
            )

        remaining: dict[str, int] = {}
        if handle_to_id:
            rows = (
                await session.execute(
                    text(
                        "SELECT r.handle, count(*) AS n FROM resource_bindings b "
                        "JOIN resources r ON r.id = b.resource_id "
                        "WHERE r.handle = ANY(:h) GROUP BY r.handle"
                    ),
                    {"h": list(handle_to_id)},
                )
            ).all()
            remaining = {str(r[0]): int(r[1]) for r in rows}

        for handle, url in handle_to_url.items():
            # 句柄存在但无绑定行 -> 0（对齐契约 count=0 = 可删）
            out[url] = remaining.get(handle, 0)

    for url in urls:
        if url not in out:
            out[url] = -1  # 非 catalog 句柄
    return out


async def sync_logs_status_stats(session: AsyncSession, ds_id: str) -> dict[str, int]:
    """校验用：该 data source 各 status 计数（测试断言 canceled）。"""
    rows = (
        await session.execute(
            text(
                "SELECT status, count(*) AS n FROM sync_logs "
                "WHERE data_source_id = :ds GROUP BY status"
            ),
            {"ds": ds_id},
        )
    ).mappings().all()
    return {str(r["status"]): int(r["n"]) for r in rows}


async def knowledge_count(session: AsyncSession, tenant_id: int, kb_id: str) -> int:
    row = (
        await session.execute(
            text(
                "SELECT count(*) AS n FROM knowledges WHERE tenant_id = :t "
                "AND knowledge_base_id = :kb AND deleted_at IS NULL"
            ),
            {"t": tenant_id, "kb": kb_id},
        )
    ).scalar_one()
    return int(row or 0)


async def chunks_count(session: AsyncSession, tenant_id: int, knowledge_id: str) -> int:
    row = (
        await session.execute(
            text(
                "SELECT count(*) AS n FROM chunks WHERE tenant_id = :t "
                "AND knowledge_id = :kid AND deleted_at IS NULL"
            ),
            {"t": tenant_id, "kid": knowledge_id},
        )
    ).scalar_one()
    return int(row or 0)


# ---------------------------------------------------------------------------
# M2-08 批次 1 分项 A（OD-1 向量清理）：行锁 + 向量删除 + 字节口径
#
# 锁协议（任务书 §4.5）：全系统「KB 行锁 → knowledge 行锁」单向顺序；
# 两 KB 锁按 kb_id 升序（防 ABBA）。向量 DELETE WHERE 恒含
# knowledge_base_id = :kb_id AND knowledge_id = ANY(:ids)（归属断言 I-2）。
# ---------------------------------------------------------------------------

# 行锁等待上限（I-3）：锁超时 -> 事务回滚 + 任务 retrying
LOCK_TIMEOUT_MS = 5000


def set_lock_timeout_sql() -> Any:
    """设置本会话（事务）本地 lock_timeout，随后同一事务取锁超时即报错。"""
    return text(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT_MS}ms'")


async def lock_kb_row(session: AsyncSession, kb_id: str) -> dict[str, Any] | None:
    """锁 KB 行并读回状态（SELECT ... FOR UPDATE）。

    返回 {id, tenant_id, deleted_at}；None 表示行不存在。锁内读回 deleted_at
    供调用方做「业务状态复核」（不变量 I-7：行锁 ≠ 业务状态安全）。
    """
    row = (
        await session.execute(
            text(
                "SELECT id, tenant_id, deleted_at FROM knowledge_bases "
                "WHERE id = :id FOR UPDATE"
            ),
            {"id": kb_id},
        )
    ).mappings().first()
    if row is None:
        return None
    return dict(row)


async def lock_kb_rows_ordered(
    session: AsyncSession, kb_ids: list[str]
) -> dict[str, dict[str, Any] | None]:
    """按 kb_id 升序锁定多个 KB 行（防 ABBA），返回 {kb_id: row|None}。

    任务书 §4.5.1：move 取源/目标两 KB 行锁须按 kb_id 升序固定序。
    """
    ordered = sorted({k for k in kb_ids if k})
    out: dict[str, dict[str, Any] | None] = {}
    for kb_id in ordered:
        out[kb_id] = await lock_kb_row(session, kb_id)
    return out


async def lock_knowledge_rows(
    session: AsyncSession, tenant_id: int, knowledge_ids: list[str]
) -> list[dict[str, Any]]:
    """锁 knowledge 行并读回 deleted_at（SELECT ... FOR UPDATE）。

    保持「KB 行锁 → knowledge 行锁」单向顺序；调用方须已先锁 KB 行。
    """
    if not knowledge_ids:
        return []
    rows = (
        await session.execute(
            text(
                "SELECT id, knowledge_base_id, deleted_at FROM knowledges "
                "WHERE tenant_id = :t AND id = ANY(:ids) ORDER BY id FOR UPDATE"
            ),
            {"t": tenant_id, "ids": knowledge_ids},
        )
    ).mappings().all()
    return [dict(r) for r in rows]


async def delete_embeddings_by_kb(
    session: AsyncSession, *, kb_id: str, knowledge_ids: list[str]
) -> int:
    """按 KB + knowledge 双重条件物理删除向量（归属断言 I-2）。

    绝不只按 knowledge_id 删；WHERE 恒含 knowledge_base_id = :kb_id。
    返回受影响行数；空 knowledge_ids 返回 0（不执行无范围删除）。
    """
    if not knowledge_ids:
        return 0
    result = await session.execute(
        text(
            "DELETE FROM embeddings "
            "WHERE knowledge_base_id = :kb AND knowledge_id = ANY(:ids)"
        ),
        {"kb": kb_id, "ids": knowledge_ids},
    )
    return result.rowcount or 0


async def count_embeddings(
    session: AsyncSession, *, kb_id: str, knowledge_ids: list[str] | None = None
) -> int:
    """计数向量行（可选限定 knowledge_ids）。"""
    if knowledge_ids is not None and not knowledge_ids:
        return 0
    if knowledge_ids:
        row = (
            await session.execute(
                text(
                    "SELECT count(*) AS n FROM embeddings "
                    "WHERE knowledge_base_id = :kb AND knowledge_id = ANY(:ids)"
                ),
                {"kb": kb_id, "ids": knowledge_ids},
            )
        ).scalar_one()
    else:
        row = (
            await session.execute(
                text(
                    "SELECT count(*) AS n FROM embeddings WHERE knowledge_base_id = :kb"
                ),
                {"kb": kb_id},
            )
        ).scalar_one()
    return int(row or 0)


async def sum_embeddings_bytes(
    session: AsyncSession, *, kb_id: str, knowledge_ids: list[str] | None = None
) -> int:
    """向量字节口径：SUM(pg_column_size(embedding))。

    embeddings 表无专用 payload_size/bytes 列（\d embeddings 现场实测），
    选用 halfvec 二进制占用字节 pg_column_size(embedding) 作为「向量字节」，
    供台账 bytes_deleted 与 A-T1② 同向性核对（不与其他单位互比）。
    """
    if knowledge_ids is not None and not knowledge_ids:
        return 0
    if knowledge_ids:
        row = (
            await session.execute(
                text(
                    "SELECT COALESCE(SUM(pg_column_size(embedding)), 0) AS b "
                    "FROM embeddings WHERE knowledge_base_id = :kb "
                    "AND knowledge_id = ANY(:ids)"
                ),
                {"kb": kb_id, "ids": knowledge_ids},
            )
        ).scalar_one()
    else:
        row = (
            await session.execute(
                text(
                    "SELECT COALESCE(SUM(pg_column_size(embedding)), 0) AS b "
                    "FROM embeddings WHERE knowledge_base_id = :kb"
                ),
                {"kb": kb_id},
            )
        ).scalar_one()
    return int(row or 0)