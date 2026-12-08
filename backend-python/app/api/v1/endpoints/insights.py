"""工作台概览统计（insights）—— 阶段 B3。

## 迁移范围

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | /api/v1/insights/summary | 空间级汇总统计（总量 / 近 7 日 / 解析状态分布 / KB 排行） |

## 契约对齐依据

对照 契约定义（Summary）、
路由契约（`RegisterCoreAuthoringRoutes`：`ins.GET("/summary", g.Viewer())`）。

- 门禁：Viewer 及以上；
- 响应形态：`{"success": true, "data": {totals, recent_7d, parse_status, top_knowledge_bases}}`
  —— data 是对象不是数组，四个键全部必出（Go 用 gin.H 显式构造，无 omitempty）；
- 所有统计强制 `tenant_id = 当前可信租户`，与契约从 context 取 tenant_id 一致；
- 近 7 日：`created_at >= now() - 7d`，与 契约层的 `time.Now().Add(-7*24*time.Hour)` 等价；
- `messages` 统计必须 JOIN sessions 并排除两侧软删 —— 这既是 契约层的原 SQL，
  也是防止把"已删会话的消息"算进去的唯一正确口径；
- `top_knowledge_bases`：LEFT JOIN 两跳（KB → knowledges → chunks）后
  按 knowledge_count DESC, kb.name ASC 取前 10；
- `parse_status` 分组里空状态映射为 `unknown`（与契约一致）。

## 一处刻意的口径修正

契约层的 `totals` 里 knowledge_bases / knowledges / chunks / sessions 四个计数
用 GORM `Model(...).Count()`，**会**自动带上 `deleted_at IS NULL`；
而 `messages` 那条 raw SQL 显式写了软删条件。两边口径一致，都是"未删除"。

这里对四个 GORM 计数也显式写出 `deleted_at IS NULL`（而不是依赖 ORM 默认），
原因：本模块用原生 SQL，没有 GORM 的隐式软删；若不显式写，就会把已删除
的知识库/文档算进总数，与 契约层的数值对不上。这是"复刻契约"必须注意的细节。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_session
from app.middleware.auth import AuthPrincipal, get_principal

router = APIRouter(prefix="/insights", tags=["工作台概览"])


@router.get("/summary", summary="空间级汇总统计")
async def summary(
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    tenant_id = int(principal.tenant_id)

    async def count(sql: str, **params: Any) -> int:
        return int(
            (await session.execute(text(sql), {"tenant_id": tenant_id, **params})).scalar_one()
        )

    # 四个总量计数：显式写软删条件（见模块 docstring 的口径修正说明）
    kb_count = await count(
        "SELECT count(*) FROM knowledge_bases WHERE tenant_id = :tenant_id AND deleted_at IS NULL"
    )
    knowledge_count = await count(
        "SELECT count(*) FROM knowledges WHERE tenant_id = :tenant_id AND deleted_at IS NULL"
    )
    chunk_count = await count(
        "SELECT count(*) FROM chunks WHERE tenant_id = :tenant_id AND deleted_at IS NULL"
    )
    session_count = await count(
        "SELECT count(*) FROM sessions WHERE tenant_id = :tenant_id AND deleted_at IS NULL"
    )
    message_count = await count(
        "SELECT count(*) FROM messages m JOIN sessions s ON m.session_id = s.id "
        "WHERE s.tenant_id = :tenant_id AND s.deleted_at IS NULL AND m.deleted_at IS NULL"
    )

    # 近 7 日活跃
    cutoff = "now() - interval '7 days'"
    recent_knowledge = await count(
        f"SELECT count(*) FROM knowledges WHERE tenant_id = :tenant_id "
        f"AND deleted_at IS NULL AND created_at >= {cutoff}"
    )
    recent_sessions = await count(
        f"SELECT count(*) FROM sessions WHERE tenant_id = :tenant_id "
        f"AND deleted_at IS NULL AND created_at >= {cutoff}"
    )
    recent_messages = await count(
        "SELECT count(*) FROM messages m JOIN sessions s ON m.session_id = s.id "
        f"WHERE s.tenant_id = :tenant_id AND s.deleted_at IS NULL AND m.deleted_at IS NULL "
        f"AND m.created_at >= {cutoff}"
    )

    # 解析状态分布
    parse_rows = (
        await session.execute(
            text(
                "SELECT parse_status, count(*) AS cnt FROM knowledges "
                "WHERE tenant_id = :tenant_id AND deleted_at IS NULL GROUP BY parse_status"
            ),
            {"tenant_id": tenant_id},
        )
    ).mappings().all()
    parse_data = [
        {"status": (r["parse_status"] or "unknown"), "count": int(r["cnt"])} for r in parse_rows
    ]

    # KB 排行（文档数降序，同数按名称升序）
    kb_rows = (
        await session.execute(
            text(
                "SELECT kb.id, kb.name, "
                "       count(DISTINCT k.id) AS knowledge_count, "
                "       count(c.id) AS chunk_count "
                "  FROM knowledge_bases kb "
                "  LEFT JOIN knowledges k ON k.knowledge_base_id = kb.id "
                "       AND k.tenant_id = kb.tenant_id AND k.deleted_at IS NULL "
                "  LEFT JOIN chunks c ON c.knowledge_id = k.id "
                "       AND c.tenant_id = kb.tenant_id AND c.deleted_at IS NULL "
                " WHERE kb.tenant_id = :tenant_id AND kb.deleted_at IS NULL "
                " GROUP BY kb.id, kb.name "
                " ORDER BY knowledge_count DESC, kb.name ASC "
                " LIMIT 10"
            ),
            {"tenant_id": tenant_id},
        )
    ).mappings().all()

    return {
        "success": True,
        "data": {
            "totals": {
                "knowledge_bases": kb_count,
                "knowledges": knowledge_count,
                "chunks": chunk_count,
                "sessions": session_count,
                "messages": message_count,
            },
            "recent_7d": {
                "knowledges": recent_knowledge,
                "sessions": recent_sessions,
                "messages": recent_messages,
            },
            "parse_status": parse_data,
            "top_knowledge_bases": [
                {
                    "id": r["id"],
                    "name": r["name"],
                    "knowledge_count": int(r["knowledge_count"]),
                    "chunk_count": int(r["chunk_count"]),
                }
                for r in kb_rows
            ],
        },
    }


__all__ = ["router"]
