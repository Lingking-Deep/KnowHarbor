"""案件管理端点（B-14 ~ B-20，4 条路径 / 7 个方法）。"""

from __future__ import annotations

from fastapi import APIRouter, Query, Request

from app.api.common import CREATE_CONFLICT_ERRORS, READ_ERRORS, kh_op, ok
from app.deps import Principal, get_principal, require_write
from app.schemas import (
    CaseCreateRequest,
    CaseDetail,
    CaseListData,
    CaseUpdateRequest,
    Envelope,
    MaterialCreateRequest,
    MaterialItem,
    MaterialListData,
    TimelineData,
)

router = APIRouter(prefix="/cases", tags=["案件管理"])


def _service(request: Request):
    return request.app.state.cases


@router.get(
    "",
    response_model=Envelope[CaseListData],
    responses=READ_ERRORS,
    summary="案件列表",
    description="按状态/类型/关键词筛选；返回负责人、当前阶段与状态。",
    **kh_op("B-14"),
)
async def list_cases(
    request: Request,
    status: str | None = Query(None, description="办理中/已结案"),
    case_type: str | None = Query(None, description="案件类型"),
    keyword: str | None = Query(None, description="案件名称/案号/当事人"),
) -> dict:
    principal: Principal = get_principal(request)
    data = await _service(request).list(
        principal, status=status, case_type=case_type, keyword=keyword
    )
    return ok(request, data)


@router.post(
    "",
    status_code=201,
    response_model=Envelope[CaseDetail],
    responses=CREATE_CONFLICT_ERRORS,
    summary="新建案件",
    description="创建案件主档（名称、案号、类型、负责人）；案号重复 -> 409。",
    **kh_op("B-15"),
)
async def create_case(request: Request, payload: CaseCreateRequest) -> dict:
    principal: Principal = get_principal(request)
    require_write(principal)
    data = await _service(request).create(principal, payload.model_dump())
    return ok(request, data)


@router.get(
    "/{case_id}",
    response_model=Envelope[CaseDetail],
    responses=READ_ERRORS,
    summary="案件详情",
    description="案件主档 + 材料数 + 时间线数。",
    **kh_op("B-16"),
)
async def case_detail(request: Request, case_id: str) -> dict:
    principal: Principal = get_principal(request)
    data = await _service(request).detail(principal, case_id)
    return ok(request, data)


@router.put(
    "/{case_id}",
    response_model=Envelope[CaseDetail],
    responses=READ_ERRORS,
    summary="更新案件阶段",
    description="更新当前阶段/状态/负责人（案件页阶段流转），同时写入一条时间线节点。",
    **kh_op("B-17"),
)
async def update_case(request: Request, case_id: str, payload: CaseUpdateRequest) -> dict:
    principal: Principal = get_principal(request)
    require_write(principal)
    data = await _service(request).update(principal, case_id, payload.model_dump(exclude_none=True))
    return ok(request, data)


@router.get(
    "/{case_id}/materials",
    response_model=Envelope[MaterialListData],
    responses=READ_ERRORS,
    summary="案件关联材料",
    description="检索引用、文书归档、合同报告归档后的材料清单。",
    **kh_op("B-18"),
)
async def case_materials(request: Request, case_id: str) -> dict:
    principal: Principal = get_principal(request)
    data = await _service(request).materials(principal, case_id)
    return ok(request, data)


@router.post(
    "/{case_id}/materials",
    status_code=201,
    response_model=Envelope[MaterialItem],
    responses=READ_ERRORS,
    summary="关联材料到案件",
    description="把检索片段/文书/审查报告关联进案件（source_type + source_id）。",
    **kh_op("B-19"),
)
async def add_case_material(
    request: Request, case_id: str, payload: MaterialCreateRequest
) -> dict:
    principal: Principal = get_principal(request)
    require_write(principal)
    data = await _service(request).add_material(principal, case_id, payload.model_dump())
    return ok(request, data)


@router.get(
    "/{case_id}/timeline",
    response_model=Envelope[TimelineData],
    responses=READ_ERRORS,
    summary="案件时间线",
    description="按时间倒序返回阶段流转、材料归档、开庭等节点。",
    **kh_op("B-20"),
)
async def case_timeline(request: Request, case_id: str) -> dict:
    principal: Principal = get_principal(request)
    data = await _service(request).timeline(principal, case_id)
    return ok(request, data)
