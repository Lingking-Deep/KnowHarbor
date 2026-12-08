"""KB 删除清理项台账仓储（M2-08 批次 1：分项 A 向量清理 + 分项 B 图清理）。

对齐设计文档 `M2_08_KB_DELETE_CLEANUP_IMPLEMENTATION_DESIGN.md` §3.2：
- 清理项状态机：pending -> in_flight -> done | skipped | blocked；可重试失败
  in_flight -> pending（attempts+1 退避），连续失败达上限 pending/in_flight -> blocked。
- 任务级终态聚合（§4.6）：全部 done=SUCCEEDED；含 skipped（无 blocked）=
  SUCCEEDED_WITH_WARNINGS；含 blocked=FAILED；存在 pending/in_flight=未达终态。

本模块只做单条/批量 SQL + 纯状态聚合，不做业务编排。所有写操作先执行再提交，
由上层 service 同事务编排（与 kb_delete_repo.py 一致）。

item 粒度 = KB：
- 分项 A：item_type='vector'，item_id=kb_id，idem_key='kb:vector:<kb_id>'
- 分项 B：item_type='graph' ，item_id=kb_id，idem_key='kb:graph:<kb_id>'

指标列（V-3.2 I-2：各用各的单位，互不换算）：
- bytes_deleted：向量清理，单位=字节
- nodes_deleted：图清理，单位=节点
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.tasks.states import TaskStatus

# 清理项状态集合（对齐设计 §3.2.1）
ITEM_STATE_PENDING = "pending"
ITEM_STATE_IN_FLIGHT = "in_flight"
ITEM_STATE_DONE = "done"
ITEM_STATE_SKIPPED = "skipped"
ITEM_STATE_BLOCKED = "blocked"

# item_type 枚举（分项 A 写 vector；分项 B 写 graph；其余为设计占位）
ITEM_TYPE_VECTOR = "vector"
ITEM_TYPE_GRAPH = "graph"

# 向量清理重试上限（对齐 A-T7：达上限 -> blocked -> 任务 FAILED）
VECTOR_CLEANUP_MAX_ATTEMPTS = 3

# 图清理重试上限（§5.2 步骤 5：连续 3 次失败 -> blocked + 告警）
GRAPH_CLEANUP_MAX_ATTEMPTS = 3

# 向量清理跳过码（A-T5：非 PostgreSQL 驱动无 KB 归属保护参数）
VECTOR_SKIP_REASON_KB_SCOPE = "vector_store_requires_kb_scope"

# 图清理跳过码（B-T2：未配置图数据库）
GRAPH_SKIP_REASON_NOT_CONFIGURED = "graph_not_configured"

_COLUMNS = (
    "id, kb_id, tenant_id, item_type, item_id, state, attempts, "
    "last_error, idem_key, bytes_deleted, nodes_deleted"
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def vector_idem_key(kb_id: str) -> str:
    """向量清理项幂等键：kb:vector:<kb_id>（一 KB 一项）。"""
    return f"kb:vector:{kb_id}"


def vector_item_id(kb_id: str) -> str:
    """向量清理项 item_id = kb_id。"""
    return kb_id


def graph_idem_key(kb_id: str) -> str:
    """图清理项幂等键：kb:graph:<kb_id>（一 KB 一项，B-T3 幂等依据）。"""
    return f"kb:graph:{kb_id}"


def graph_item_id(kb_id: str) -> str:
    """图清理项 item_id = kb_id。"""
    return kb_id


async def ensure_cleanup_item(
    session: AsyncSession,
    *,
    kb_id: str,
    tenant_id: int,
    item_type: str,
    item_id: str,
    idem_key: str,
) -> tuple[dict[str, Any], bool]:
    """幂等创建清理项（pending），返回 (item, created)；created=False 表示已存在。

    依赖 uq_kb_delete_cleanup_items_idem 唯一索引做 CAS；重复创建返回既有行。
    """
    import uuid

    existing = (
        await session.execute(
            text(
                f"SELECT {_COLUMNS} FROM kb_delete_cleanup_items WHERE idem_key = :ik"
            ),
            {"ik": idem_key},
        )
    ).mappings().first()
    if existing is not None:
        return dict(existing), False

    item = {
        "id": str(uuid.uuid4()),
        "kb_id": kb_id,
        "tenant_id": tenant_id,
        "item_type": item_type,
        "item_id": item_id,
        "state": ITEM_STATE_PENDING,
        "attempts": 0,
        "idem_key": idem_key,
        "bytes_deleted": 0,
        "nodes_deleted": 0,
    }
    await session.execute(
        text(
            "INSERT INTO kb_delete_cleanup_items "
            "(id, kb_id, tenant_id, item_type, item_id, state, attempts, idem_key, "
            "bytes_deleted, nodes_deleted, created_at, updated_at) "
            "VALUES (:id, :kb, :t, :it, :ii, :st, :att, :ik, 0, 0, now(), now()) "
            "ON CONFLICT (idem_key) DO NOTHING"
        ),
        {
            "id": item["id"],
            "kb": kb_id,
            "t": tenant_id,
            "it": item_type,
            "ii": item_id,
            "st": ITEM_STATE_PENDING,
            "att": 0,
            "ik": idem_key,
        },
    )
    refreshed = (
        await session.execute(
            text(
                f"SELECT {_COLUMNS} FROM kb_delete_cleanup_items WHERE idem_key = :ik"
            ),
            {"ik": idem_key},
        )
    ).mappings().first()
    return dict(refreshed or item), True


async def claim_cleanup_item(
    session: AsyncSession, item_id: str, *, lease_owner: str
) -> dict[str, Any] | None:
    """CAS 取约：claimable -> in_flight（attempts+1）。返回翻转后的行；None=不可取。

    claimable 三种情形（任务书 §4.6「任一项 in_flight（运行中）-> RUNNING（含过期回收）；
    租约过期 -> RETRYING」）：
      1. state='pending'：首次执行或失败后退避重排；
      2. state='in_flight' 且 lease_expires_at 已过期：worker 崩溃后的租约回收；
      3. state='in_flight' 且 lease_owner 相同：同一任务/worker 的可重试失败重跑
         （例如 wiki 清理失败升级 RetryableFailure 后任务重投，不能让清理项
         永久卡在 in_flight —— 否则后续清理链被 `not claimable` 饿死）。

    done / skipped / blocked 不可取（终态幂等）。
    """
    import uuid

    token = str(uuid.uuid4())
    row = (
        await session.execute(
            text(
                "UPDATE kb_delete_cleanup_items SET state = :inflight, attempts = attempts + 1, "
                "lease_owner = :owner, lease_token = :tok, "
                "lease_expires_at = now() + interval '300 seconds', updated_at = now() "
                "WHERE id = :id AND state IN (:pending, :ifl) "
                "AND (state = :pending OR lease_expires_at IS NULL "
                "     OR lease_expires_at < now() OR lease_owner = :owner) "
                f"RETURNING {_COLUMNS}"
            ),
            {
                "inflight": ITEM_STATE_IN_FLIGHT,
                "owner": lease_owner,
                "tok": token,
                "id": item_id,
                "pending": ITEM_STATE_PENDING,
                "ifl": ITEM_STATE_IN_FLIGHT,
            },
        )
    ).mappings().first()
    return dict(row) if row is not None else None


async def settle_cleanup_item(
    session: AsyncSession,
    item_id: str,
    *,
    state: str,
    bytes_deleted: int | None = None,
    nodes_deleted: int | None = None,
    last_error: str | None = None,
) -> dict[str, Any] | None:
    """终态/状态写回（done/skipped/blocked/pending），可回填 bytes_deleted/nodes_deleted/error。"""
    sets = [
        "state = :st",
        "lease_owner = NULL",
        "lease_token = NULL",
        "lease_expires_at = NULL",
        "updated_at = now()",
    ]
    params: dict[str, Any] = {"st": state, "id": item_id}
    if bytes_deleted is not None:
        sets.append("bytes_deleted = :bd")
        params["bd"] = bytes_deleted
    if nodes_deleted is not None:
        sets.append("nodes_deleted = :nd")
        params["nd"] = nodes_deleted
    if last_error is not None:
        sets.append("last_error = :le")
        params["le"] = last_error[:4000]
    row = (
        await session.execute(
            text(
                "UPDATE kb_delete_cleanup_items SET " + ", ".join(sets) +
                " WHERE id = :id AND state = :ifl "
                f"RETURNING {_COLUMNS}"
            ),
            {**params, "ifl": ITEM_STATE_IN_FLIGHT},
        )
    ).mappings().first()
    return dict(row) if row is not None else None


async def requeue_cleanup_item(
    session: AsyncSession, item_id: str, *, last_error: str | None = None
) -> dict[str, Any] | None:
    """可重试失败：in_flight -> pending（退避；attempts 已在 claim 时 +1）。"""
    return await settle_cleanup_item(
        session, item_id, state=ITEM_STATE_PENDING, last_error=last_error
    )


async def block_cleanup_item(
    session: AsyncSession, item_id: str, *, last_error: str | None = None
) -> dict[str, Any] | None:
    """不可重试/重试耗尽：in_flight(或 pending) -> blocked。"""
    row = (
        await session.execute(
            text(
                "UPDATE kb_delete_cleanup_items SET state = :st, last_error = :le, "
                "lease_owner = NULL, lease_token = NULL, lease_expires_at = NULL, updated_at = now() "
                "WHERE id = :id AND state IN (:ifl, :pd) "
                f"RETURNING {_COLUMNS}"
            ),
            {
                "st": ITEM_STATE_BLOCKED,
                "le": (last_error or "")[:4000],
                "id": item_id,
                "ifl": ITEM_STATE_IN_FLIGHT,
                "pd": ITEM_STATE_PENDING,
            },
        )
    ).mappings().first()
    return dict(row) if row is not None else None


async def list_cleanup_items(
    session: AsyncSession, *, kb_id: str, item_type: str | None = None
) -> list[dict[str, Any]]:
    """列出 KB 的清理项（可选按 item_type 过滤；不过滤=全部项，用于终态聚合）。"""
    if item_type:
        rows = (
            await session.execute(
                text(
                    f"SELECT {_COLUMNS} FROM kb_delete_cleanup_items "
                    "WHERE kb_id = :kb AND item_type = :it ORDER BY id"
                ),
                {"kb": kb_id, "it": item_type},
            )
        ).mappings().all()
    else:
        rows = (
            await session.execute(
                text(
                    f"SELECT {_COLUMNS} FROM kb_delete_cleanup_items "
                    "WHERE kb_id = :kb ORDER BY id"
                ),
                {"kb": kb_id},
            )
        ).mappings().all()
    return [dict(r) for r in rows]


_ACTIVE_ITEM_STATES = frozenset({ITEM_STATE_PENDING, ITEM_STATE_IN_FLIGHT})


def compute_task_terminal(states: set[str]) -> TaskStatus | None:
    """任务级终态聚合（任务书 §4.6 / A-T7 / 分项 B 复用）。

    - 含 blocked -> FAILED（失败优先于 warnings）
    - 含 in_flight/pending（未达终态）-> None（仍 RUNNING/RETRYING，不结束）
    - 全部 done -> SUCCEEDED
    - 含 skipped（无 blocked）-> SUCCEEDED_WITH_WARNINGS
    - 空集合 -> SUCCEEDED（无清理项视为成功）
    """
    if not states:
        return TaskStatus.SUCCEEDED
    if ITEM_STATE_BLOCKED in states:
        return TaskStatus.FAILED
    if states & _ACTIVE_ITEM_STATES:
        return None
    if ITEM_STATE_SKIPPED in states:
        return TaskStatus.SUCCEEDED_WITH_WARNINGS
    if states == {ITEM_STATE_DONE}:
        return TaskStatus.SUCCEEDED
    # done + skipped 已在 skipped 分支覆盖；此处兜底 done 集合
    return TaskStatus.SUCCEEDED


async def cleanup_state_counts(
    session: AsyncSession, *, kb_id: str, item_type: str | None = None
) -> dict[str, int]:
    """KB 清理项各状态计数（测试断言 + 聚合输入）。"""
    if item_type:
        rows = (
            await session.execute(
                text(
                    "SELECT state, count(*) AS n FROM kb_delete_cleanup_items "
                    "WHERE kb_id = :kb AND item_type = :it GROUP BY state"
                ),
                {"kb": kb_id, "it": item_type},
            )
        ).mappings().all()
    else:
        rows = (
            await session.execute(
                text(
                    "SELECT state, count(*) AS n FROM kb_delete_cleanup_items "
                    "WHERE kb_id = :kb GROUP BY state"
                ),
                {"kb": kb_id},
            )
        ).mappings().all()
    return {str(r["state"]): int(r["n"]) for r in rows}