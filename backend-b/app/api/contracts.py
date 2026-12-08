"""合同审查端点（B-01 ~ B-06，5 条路径 / 6 个方法）。"""

from __future__ import annotations

from fastapi import APIRouter, Query, Request

from app.api.common import CREATE_CONFLICT_ERRORS, READ_ERRORS, kh_op, ok
from app.deps import Principal, get_principal, require_write
from app.schemas import (
    ArchiveResult,
    ClauseItemListData,
    ContractArchiveRequest,
    ContractDetail,
    ContractListData,
    Envelope,
)

router = APIRouter(prefix="/contracts", tags=["合同审查"])

ARCHIVE_ERRORS = CREATE_CONFLICT_ERRORS | {404: READ_ERRORS[404]}


def _service(request: Request):
    return request.app.state.contracts


@router.get(
    "",
    response_model=Envelope[ContractListData],
    responses=READ_ERRORS,
    summary="合同审查任务列表",
    description="按状态/关键词筛选待审查与已审查合同；风险等级来自最近一次审查结果。",
    **kh_op("B-01"),
)
async def list_contracts(
    request: Request,
    status: str | None = Query(None, description="pending/reviewing/completed/failed"),
    keyword: str | None = Query(None, description="合同名称关键词"),
    page: int = Query(1, ge=1, description="页码，从 1 开始"),
    size: int = Query(20, ge=1, le=100, description="每页条数"),
) -> dict:
    principal: Principal = get_principal(request)
    data = await _service(request).list(
        principal, status=status, keyword=keyword, page=page, size=size
    )
    return ok(request, data)


@router.post(
    "/upload",
    **kh_op(
        "B-02",
        extra={
            "requestBody": {
                "required": True,
                "content": {
                    "application/octet-stream": {"schema": {"type": "string", "format": "binary"}}
                },
            }
        },
    ),
    status_code=201,
    response_model=Envelope[ContractDetail],
    responses=ARCHIVE_ERRORS,
    summary="上传待审查合同",
    description=(
        "原始字节上传（`application/octet-stream`），文件名走 query `name`；"
        "返回审查任务与风险分布。同内容重复上传 -> 409，格式非法/超限 -> 422。"
    ),
)
async def upload_contract(
    request: Request,
    name: str = Query(..., description="文件名（含扩展名）"),
    case_id: str | None = Query(None, description="可选：直接关联案件"),
) -> dict:
    principal: Principal = get_principal(request)
    require_write(principal)
    body = await request.body()
    data = await _service(request).upload(principal, name=name, data=body, case_id=case_id)
    return ok(request, data)


@router.get(
    "/{contract_id}",
    response_model=Envelope[ContractDetail],
    responses=READ_ERRORS,
    summary="合同审查详情",
    description="合同正文摘要 + 风险分布 + 审查任务状态；无授权与不存在同码 404。",
    **kh_op("B-03"),
)
async def contract_detail(request: Request, contract_id: str) -> dict:
    principal: Principal = get_principal(request)
    data = await _service(request).detail(principal, contract_id)
    return ok(request, data)


@router.get(
    "/{contract_id}/clauses",
    response_model=Envelope[ClauseItemListData],
    responses=READ_ERRORS,
    summary="风险条款清单",
    description="条款位置 / 风险等级 / 问题摘要 / 建议动作四列，对应合同页表格。",
    **kh_op("B-04"),
)
async def contract_clauses(request: Request, contract_id: str) -> dict:
    principal: Principal = get_principal(request)
    data = await _service(request).clauses(principal, contract_id)
    return ok(request, data)


@router.get(
    "/{contract_id}/report",
    response_model=Envelope[ContractDetail],
    responses=READ_ERRORS,
    summary="审查报告",
    description="审查成果闭环前的报告视图：风险分布、重点条款、审查结论。",
    **kh_op("B-05"),
)
async def contract_report(request: Request, contract_id: str) -> dict:
    principal: Principal = get_principal(request)
    data = await _service(request).report(principal, contract_id)
    return ok(request, data)


@router.post(
    "/{contract_id}/archive",
    status_code=201,
    response_model=Envelope[ArchiveResult],
    responses=ARCHIVE_ERRORS,
    summary="归档审查报告到案件",
    description="把审查报告作为案件成果归档（案件页关联材料可见）。重复归档 -> 409。",
    **kh_op("B-06"),
)
async def archive_contract(request: Request, contract_id: str, payload: ContractArchiveRequest) -> dict:
    principal: Principal = get_principal(request)
    require_write(principal)
    data = await request.app.state.archive.archive_contract(
        principal, contract_id, case_id=payload.case_id, note=payload.note
    )
    return ok(request, data)
