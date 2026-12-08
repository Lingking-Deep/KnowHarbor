"""知识文档解析 Span 树读端点（阶段 B3）。

## 迁移范围

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | /api/v1/knowledge/{id}/spans | 解析流水线 trace 树（含历史尝试） |
| GET | /api/v1/knowledge/{id}/stages | 同上 —— Go 把两条路由指向同一个 handler |

契约侧 `routes_knowledge.go` 里 `/:id/stages` 与 `/:id/spans` 都注册到
`handler.GetKnowledgeSpans`，本模块据此复用同一个实现注册两次。

## 契约对齐依据

对照 契约定义（GetKnowledgeSpans / buildSpanTree /
missingStageStatusFunc / stageOfRunningSpan / spansLastActivity /
knowledgeSpansLastError / isParseInFlight / isStallFailure）、
数据类型契约（AllStages / StageDependencies /
SpanTreeNode / KnowledgeProcessingSpan 的各 omitempty）、
契约定义（LatestAttempt /
ListByAttempt）。

## 必须照抄的几条语义（都是"看起来能简化、简化就错"的地方）

1. **永远返回 5 段**：DB 里缺哪个 stage，就按 `AllStages` 顺序补占位行。
   占位状态不一定是 pending —— 若该 attempt 有真实 failed 的 stage，
   则它之前未被记录的段是 `skipped`、之后（含依赖传播）是 `cancelled`。
   若一行 span 都没有（历史文档早于 span 追踪），占位状态从 `parse_status`
   推断：completed→done / failed→failed / cancelled→cancelled / 其它→pending。
   少了这层推断，所有历史文档会永远显示"5 段全 pending"。
2. **子节点顺序**：真实子节点按 `id ASC`（repo 的 ORDER BY）追加，
   **不能**遍历 dict —— Python dict 有序但语义来自查询顺序，这里显式用行序；
   占位段再按 `AllStages` 顺序追加在末尾。
3. **`current_stage` 的两级回退**：优先取第一个 running 的 stage span；
   没有则取"最新一个 running 的非 root span"沿 parent 链上溯到的 stage
   （postprocess 会在把 summary/question/graph 分发出去后先关掉自己的 stage，
   此时仍有 running 的子 span）。上溯深度上限 64。
4. **`last_error` 的来源**：优先取 span 级失败（有 stage/code/message）；
   若 span 无失败但 `parse_status='failed'` 且当前恰是最新 attempt，
   则用 knowledge.error_message 兜底，并把
   `"Task interrupted due to application restart"` 映射为 `SERVER_RESTART`。

## 与 契约层的一处刻意差异：`stall_state`

Go 在"解析在飞且静默超过 20 分钟"时，会用 backlog 探针判定
`queued`（还有排队工作）还是 `stalled`（彻底卡住）。该探针依赖 契约侧
任务队列运行期状态，Python 进程无法访问。

Go 自己的注释写明："an unknown row gets no verdict rather than being called stuck"。
本实现遵循同一原则：**不输出 `stall_state` 键**（omitempty），而不是猜一个
`stalled` 或 `queued`。猜错会让前端误报"卡住"或误判"排队中"，
比缺字段危害更大。该缺口记入 `remaining-endpoints.md`。

`last_activity_at` 则可以真实计算（knowledge.updated_at 与所有 span 的
updated_at 取最大），因此照常输出。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.gotime import go_time
from app.core.exceptions import not_found
from app.core.responses import success_body
from app.db.session import get_session
from app.middleware.auth import AuthPrincipal, get_principal
from app.api.v1.endpoints.kb_knowledge import _require_kb_read

router = APIRouter(prefix="/knowledge", tags=["知识库"])

# 对齐 types.AllStages（顺序即 UI 时间线的段序）
_ALL_STAGES = ("docreader", "chunking", "embedding", "multimodal", "postprocess")

# 对齐 types.StageDependencies
_STAGE_DEPENDENCIES: dict[str, tuple[str, ...]] = {
    "docreader": (),
    "chunking": ("docreader",),
    "embedding": ("chunking",),
    "multimodal": ("chunking",),
    "postprocess": ("embedding", "multimodal"),
}

_SPAN_KIND_ROOT = "root"
_SPAN_KIND_STAGE = "stage"

_SPAN_STATUS_PENDING = "pending"
_SPAN_STATUS_RUNNING = "running"
_SPAN_STATUS_DONE = "done"
_SPAN_STATUS_FAILED = "failed"
_SPAN_STATUS_SKIPPED = "skipped"
_SPAN_STATUS_CANCELLED = "cancelled"

_PARSE_IN_FLIGHT = {"pending", "processing", "finalizing"}

# 对齐 errors.ErrCodeTaskStalled
_ERR_CODE_TASK_STALLED = "TASK_STALLED"

# 对齐 stallHintAfter
_STALL_HINT_SECONDS = 20 * 60

_SPAN_COLUMNS = """
    knowledge_id, attempt, span_id, parent_span_id, name, kind, status,
    input, output, metadata, error_code, error_message,
    started_at, finished_at, duration_ms, created_at, updated_at
"""


def _json_col(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return None


def _iso(value: Any) -> str | None:
    """Go RFC3339Nano 对齐（时区偏移 + 裁尾零），见 app/core/gotime.py。"""
    return go_time(value)


def _to_span_dict(row: dict[str, Any]) -> dict[str, Any]:
    """对齐 types.KnowledgeProcessingSpan 的 JSON 形态。

    `id` 与 `error_detail` 是 `json:"-"`，永不输出；
    其余带 omitempty 的字段空值必须整个键消失（不能留空串 / 0 / 空对象）。
    """
    payload: dict[str, Any] = {
        "knowledge_id": row["knowledge_id"],
        "attempt": int(row["attempt"]),
        "span_id": row["span_id"],
        "name": row["name"],
        "kind": row["kind"],
        "status": row["status"],
        "created_at": _iso(row["created_at"]),
        "updated_at": _iso(row["updated_at"]),
    }
    if row.get("parent_span_id"):
        payload["parent_span_id"] = row["parent_span_id"]

    for key in ("input", "output", "metadata"):
        value = _json_col(row.get(key))
        if value:
            payload[key] = value

    if row.get("error_code"):
        payload["error_code"] = row["error_code"]
    if row.get("error_message"):
        payload["error_message"] = row["error_message"]
    if row.get("started_at") is not None:
        payload["started_at"] = _iso(row["started_at"])
    if row.get("finished_at") is not None:
        payload["finished_at"] = _iso(row["finished_at"])
    if row.get("duration_ms"):
        payload["duration_ms"] = int(row["duration_ms"])
    return payload


def _synthetic_status(parse_status: str) -> str:
    """对齐 buildSpanTree 的 syntheticStatus 映射。"""
    if parse_status == "completed":
        return _SPAN_STATUS_DONE
    if parse_status == "failed":
        return _SPAN_STATUS_FAILED
    if parse_status == "cancelled":
        return _SPAN_STATUS_CANCELLED
    return _SPAN_STATUS_PENDING


def _missing_stage_status_fn(
    stage_status_by_name: dict[str, str], fallback: str
) -> Any:
    """对齐 missingStageStatusFunc：按真实失败位置推出 skipped / cancelled。"""
    failed_idx = -1
    for idx, name in enumerate(_ALL_STAGES):
        if stage_status_by_name.get(name) == _SPAN_STATUS_FAILED:
            failed_idx = idx
            break

    if failed_idx < 0:
        return lambda _name: fallback

    cancelled: set[str] = set()

    def mark_dependents(stage: str) -> None:
        for candidate, upstreams in _STAGE_DEPENDENCIES.items():
            if candidate in cancelled:
                continue
            if stage in upstreams:
                cancelled.add(candidate)
                mark_dependents(candidate)

    mark_dependents(_ALL_STAGES[failed_idx])
    stage_index = {name: i for i, name in enumerate(_ALL_STAGES)}

    def resolve(name: str) -> str:
        if name in cancelled or stage_index.get(name, -1) > failed_idx:
            return _SPAN_STATUS_CANCELLED
        return _SPAN_STATUS_SKIPPED

    return resolve


def _stage_of_running_span(rows: list[dict[str, Any]]) -> str:
    """对齐 stageOfRunningSpan：从最新 running 的非 root span 上溯到 stage。"""
    by_span_id = {r["span_id"]: r for r in rows}
    for row in reversed(rows):
        if row["status"] != _SPAN_STATUS_RUNNING or row["kind"] == _SPAN_KIND_ROOT:
            continue
        span: dict[str, Any] | None = row
        for _depth in range(64):
            if span is None:
                break
            if span["kind"] == _SPAN_KIND_STAGE:
                return span["name"]
            span = by_span_id.get(span.get("parent_span_id") or "")
    return ""


def _build_span_tree(
    knowledge_id: str,
    attempt: int,
    rows: list[dict[str, Any]],
    parse_status: str,
    now: datetime,
) -> tuple[dict[str, Any], str, dict[str, Any] | None]:
    """对齐 buildSpanTree：返回 (root, current_stage, last_failure_row)。"""
    nodes: dict[str, dict[str, Any]] = {}
    root_row: dict[str, Any] | None = None
    stage_rows: dict[str, dict[str, Any]] = {}
    current_stage = ""
    last_failure: dict[str, Any] | None = None

    for row in rows:
        nodes[row["span_id"]] = _to_span_dict(row)
        if row["kind"] == _SPAN_KIND_ROOT and root_row is None:
            root_row = row
        if row["kind"] == _SPAN_KIND_STAGE:
            stage_rows[row["name"]] = row
        if row["status"] == _SPAN_STATUS_RUNNING and row["kind"] == _SPAN_KIND_STAGE and not current_stage:
            current_stage = row["name"]
        if row["status"] == _SPAN_STATUS_FAILED:
            current_failure = row.get("error_code") == _ERR_CODE_TASK_STALLED
            previous_stalled = bool(
                last_failure and last_failure.get("error_code") == _ERR_CODE_TASK_STALLED
            )
            # 对齐：lastFailure 为空、或它不是 stall 失败、或新失败本身就是 stall 失败时覆盖
            if last_failure is None or not previous_stalled or current_failure:
                last_failure = row

    if not current_stage:
        current_stage = _stage_of_running_span(rows)

    synthetic = _synthetic_status(parse_status)
    now_iso = _iso(now)

    if root_row is None:
        root: dict[str, Any] = {
            "knowledge_id": knowledge_id,
            "attempt": attempt,
            "span_id": "",
            "name": "knowledge_processing",
            "kind": _SPAN_KIND_ROOT,
            "status": synthetic,
            "created_at": now_iso,
            "updated_at": now_iso,
        }
    else:
        root = nodes[root_row["span_id"]]

    # 真实子节点按行序挂载（行序就是 repo 的 ORDER BY id ASC）
    for row in rows:
        node = nodes.get(row["span_id"])
        if node is None or node is root:
            continue
        parent_key = row.get("parent_span_id") or ""
        if parent_key == "":
            root.setdefault("children", []).append(node)
            continue
        parent = nodes.get(parent_key)
        if parent is None:
            root.setdefault("children", []).append(node)
            continue
        parent.setdefault("children", []).append(node)

    # 补齐缺失的 stage 段，按 AllStages 顺序追加
    resolve_missing = _missing_stage_status_fn(
        {name: r["status"] for name, r in stage_rows.items()}, synthetic
    )
    for name in _ALL_STAGES:
        if name in stage_rows:
            continue
        placeholder = {
            "knowledge_id": knowledge_id,
            "attempt": attempt,
            "span_id": "",
            "name": name,
            "kind": _SPAN_KIND_STAGE,
            "status": resolve_missing(name),
            "created_at": now_iso,
            "updated_at": now_iso,
        }
        root.setdefault("children", []).append(placeholder)

    return root, current_stage, last_failure


def _spans_last_activity(knowledge_updated_at: Any, rows: list[dict[str, Any]]) -> Any:
    """对齐 spansLastActivity：knowledge.updated_at 与各 span updated_at 取最大。"""
    last = knowledge_updated_at
    for row in rows:
        candidate = row.get("updated_at")
        if candidate is None:
            continue
        if last is None or candidate > last:
            last = candidate
    return last


def _spans_last_error(
    current_attempt: int,
    latest_attempt: int,
    parse_status: str,
    knowledge_error_message: str,
    knowledge_updated_at: Any,
    span_failure: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """对齐 knowledgeSpansLastError。"""
    if span_failure is not None:
        return {
            "stage": span_failure["name"],
            "code": span_failure.get("error_code") or "",
            "message": span_failure.get("error_message") or "",
            "name": span_failure["name"],
            "error_code": span_failure.get("error_code") or "",
            "error_message": span_failure.get("error_message") or "",
            "finished_at": _iso(span_failure.get("finished_at")),
        }

    if (
        current_attempt != latest_attempt
        or parse_status != "failed"
        or not knowledge_error_message
    ):
        return None

    error_code = "UNKNOWN"
    if knowledge_error_message.strip().lower() == "task interrupted due to application restart":
        error_code = "SERVER_RESTART"

    finished_at = _iso(knowledge_updated_at)
    return {
        "stage": "knowledge_processing",
        "code": error_code,
        "message": knowledge_error_message,
        "name": "knowledge_processing",
        "error_code": error_code,
        "error_message": knowledge_error_message,
        "finished_at": finished_at,
    }


async def _get_knowledge_row(
    session: AsyncSession, knowledge_id: str
) -> dict[str, Any]:
    """按 id 取文档（不过滤租户 —— 与 契约层的 GetKnowledgeByIDOnly 一致）。"""
    row = (
        await session.execute(
            text(
                "SELECT id, tenant_id, knowledge_base_id, parse_status, error_message, "
                "updated_at FROM knowledges WHERE id = :id AND deleted_at IS NULL"
            ),
            {"id": knowledge_id},
        )
    ).mappings().first()
    if row is None:
        raise not_found("Knowledge not found")
    return dict(row)


async def _knowledge_spans_impl(
    knowledge_id: str,
    attempt: int | None,
    principal: AuthPrincipal,
    session: AsyncSession,
) -> dict[str, Any]:
    knowledge = await _get_knowledge_row(session, knowledge_id)
    # KB 读授权（403/404 语义由 _require_kb_read 统一映射）
    await _require_kb_read(session, principal, knowledge["knowledge_base_id"])

    requested_attempt = attempt if (attempt or 0) > 0 else 0

    latest_attempt = int(
        (
            await session.execute(
                text(
                    "SELECT COALESCE(MAX(attempt), 0) AS max_attempt "
                    "FROM knowledge_processing_spans WHERE knowledge_id = :kid"
                ),
                {"kid": knowledge_id},
            )
        ).scalar_one()
        or 0
    )

    current_attempt = requested_attempt if requested_attempt > 0 else latest_attempt

    rows: list[dict[str, Any]] = []
    if current_attempt > 0:
        rows = [
            dict(r)
            for r in (
                await session.execute(
                    text(
                        f"SELECT {_SPAN_COLUMNS} FROM knowledge_processing_spans "
                        "WHERE knowledge_id = :kid AND attempt = :attempt ORDER BY id ASC"
                    ),
                    {"kid": knowledge_id, "attempt": current_attempt},
                )
            ).mappings().all()
        ]

    now = datetime.now(timezone.utc)
    tree, current_stage, last_failure = _build_span_tree(
        knowledge_id, current_attempt, rows, knowledge["parse_status"] or "", now
    )

    data: dict[str, Any] = {
        "knowledge_id": knowledge_id,
        "attempt": current_attempt,
        "latest_attempt": latest_attempt,
        "parse_status": knowledge["parse_status"],
        "current_attempt": current_attempt,
        "current_stage": current_stage,
        "trace": tree,
    }

    if (knowledge["parse_status"] or "") in _PARSE_IN_FLIGHT:
        last_activity = _spans_last_activity(knowledge["updated_at"], rows)
        if last_activity is not None:
            data["last_activity_at"] = _iso(last_activity)
        # stall_state 见模块 docstring：Python 无 backlog 探针，宁缺勿猜。
        # Go 在此处还会判定静默超 20 分钟，本实现不输出该键。

    last_error = _spans_last_error(
        current_attempt,
        latest_attempt,
        knowledge["parse_status"] or "",
        knowledge["error_message"] or "",
        knowledge["updated_at"],
        last_failure,
    )
    if last_error is not None:
        data["last_error"] = last_error

    return success_body(data)


@router.get("/{knowledge_id}/spans", summary="知识文档解析 Span 树")
async def get_knowledge_spans(
    knowledge_id: str,
    attempt: int | None = Query(default=None, description="指定尝试号；省略或非正数=最新"),
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    return await _knowledge_spans_impl(knowledge_id, attempt, principal, session)


@router.get("/{knowledge_id}/stages", summary="知识文档解析阶段（同 spans）")
async def get_knowledge_stages(
    knowledge_id: str,
    attempt: int | None = Query(default=None, description="指定尝试号；省略或非正数=最新"),
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Go 把 /stages 与 /spans 注册到同一 handler，此处同样复用。"""
    return await _knowledge_spans_impl(knowledge_id, attempt, principal, session)


__all__ = ["router"]
