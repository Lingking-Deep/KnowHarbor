"""跨模块总览端点（B-21，1 条路径 / 1 个方法）。

首页 4 个跨模块数字（待审合同 / 文书草稿 / 在办案件 / 高风险条款）由后端 B 汇总，
与后端 A 的 A-12 `GET /api/v1/overview` **并列**：A 负责空间/文档/片段/会话/回答/引用，
B 负责合同/文书/案件，前端并行取两份、互不阻塞。

口径（与 `docs/PROPOSAL_B_OVERVIEW.md` 一致）：
    pending_contracts    contracts.status in ('pending','reviewing')
    draft_drafts         drafts.status != 'archived'
    active_cases         cases.status != '已结案'
    high_risk_clauses    contract_clauses.risk_level = 'high'
"""

from __future__ import annotations

from fastapi import APIRouter, Request

from app.api.common import READ_ERRORS, kh_op, ok
from app.db import now_iso
from app.deps import get_principal
from app.schemas import BOverviewData, Envelope

router = APIRouter(prefix="/overview", tags=["总览"])


@router.get(
    "/b",
    response_model=Envelope[BOverviewData],
    responses=READ_ERRORS,
    summary="跨模块总览（合同 / 文书 / 案件）",
    description=(
        "首页 4 个跨模块数字的真实来源，全部由 SQL 聚合：待审合同、文书草稿、在办案件、高风险条款。"
        "与 A-12 并列、不替代；取不到时前端只把这 4 个数字降级为「—」。"
    ),
    **kh_op("B-21"),
)
async def overview_b(request: Request) -> dict:
    principal = get_principal(request)
    db = request.app.state.db
    tenant = {"t": principal.tenant_id}

    pending_contracts = await db.scalar(
        "SELECT COUNT(*) FROM contracts WHERE tenant_id = :t AND status IN ('pending','reviewing')",
        tenant,
    )
    draft_drafts = await db.scalar(
        "SELECT COUNT(*) FROM drafts WHERE tenant_id = :t AND status != 'archived'",
        tenant,
    )
    active_cases = await db.scalar(
        "SELECT COUNT(*) FROM cases WHERE tenant_id = :t AND status != '已结案'",
        tenant,
    )
    high_risk_clauses = await db.scalar(
        """
        SELECT COUNT(*) FROM contract_clauses c
          JOIN contracts ct ON ct.id = c.contract_id
         WHERE ct.tenant_id = :t AND c.risk_level = 'high'
        """,
        tenant,
    )
    total_contracts = await db.scalar("SELECT COUNT(*) FROM contracts WHERE tenant_id = :t", tenant)
    total_cases = await db.scalar("SELECT COUNT(*) FROM cases WHERE tenant_id = :t", tenant)

    return ok(
        request,
        {
            "pending_contracts": int(pending_contracts or 0),
            "draft_drafts": int(draft_drafts or 0),
            "active_cases": int(active_cases or 0),
            "high_risk_clauses": int(high_risk_clauses or 0),
            "total_contracts": int(total_contracts or 0),
            "total_cases": int(total_cases or 0),
            "generated_at": now_iso(),
        },
    )