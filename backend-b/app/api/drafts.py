"""文书起草端点（B-07 ~ B-13，4 条路径 / 7 个方法）。"""

from __future__ import annotations

from fastapi import APIRouter, Query, Request

from app.api.common import CREATE_ERRORS, READ_ERRORS, error_responses, kh_op, ok
from app.deps import Principal, get_access_token, get_principal, require_write
from app.schemas import (
    ArchiveResult,
    DraftArchiveRequest,
    DraftCreateRequest,
    DraftDetail,
    DraftGenerateRequest,
    DraftListData,
    DraftUpdateRequest,
    Envelope,
    ExportResult,
)

router = APIRouter(prefix="/drafts", tags=["文书起草"])

ARCHIVE_ERRORS = error_responses(401, 403, 404, 422, 409, 500)


def _service(request: Request):
    return request.app.state.drafts


@router.get(
    "",
    response_model=Envelope[DraftListData],
    responses=READ_ERRORS,
    summary="文书列表",
    description="按案件/文书类型筛选起草任务。",
    **kh_op("B-07"),
)
async def list_drafts(
    request: Request,
    case_id: str | None = Query(None, description="按案件过滤"),
    doc_type: str | None = Query(None, description="民事起诉状/民事答辩状/律师函"),
) -> dict:
    principal: Principal = get_principal(request)
    data = await _service(request).list(principal, case_id=case_id, doc_type=doc_type)
    return ok(request, data)


@router.post(
    "",
    status_code=201,
    response_model=Envelope[DraftDetail],
    responses=CREATE_ERRORS,
    summary="新建文书",
    description="选择文书类型并填写已核实的案件事实，生成空白文书草稿。",
    **kh_op("B-08"),
)
async def create_draft(request: Request, payload: DraftCreateRequest) -> dict:
    principal: Principal = get_principal(request)
    require_write(principal)
    data = await _service(request).create(principal, payload.model_dump())
    return ok(request, data)


@router.get(
    "/{draft_id}",
    response_model=Envelope[DraftDetail],
    responses=READ_ERRORS,
    summary="文书详情",
    description="文书正文 + 已核实依据 + 关联案件。",
    **kh_op("B-09"),
)
async def draft_detail(request: Request, draft_id: str) -> dict:
    principal: Principal = get_principal(request)
    data = await _service(request).get(principal, draft_id)
    return ok(request, data)


@router.put(
    "/{draft_id}",
    response_model=Envelope[DraftDetail],
    responses=READ_ERRORS,
    summary="保存草稿",
    description="保存编辑区内容（整体覆盖），同时更新字数与更新时间。",
    **kh_op("B-10"),
)
async def save_draft(request: Request, draft_id: str, payload: DraftUpdateRequest) -> dict:
    principal: Principal = get_principal(request)
    require_write(principal)
    data = await _service(request).save(principal, draft_id, payload.model_dump(exclude_none=True))
    return ok(request, data)


@router.post(
    "/{draft_id}/generate",
    response_model=Envelope[DraftDetail],
    responses=READ_ERRORS,
    summary="生成起草框架",
    description="依据案件事实与已核验法律依据生成框架（演示：模板化 + 依据拼接，不做法律推理）。",
    **kh_op("B-11"),
)
async def generate_draft(request: Request, draft_id: str, payload: DraftGenerateRequest) -> dict:
    principal: Principal = get_principal(request)
    require_write(principal)
    data = await _service(request).generate(
        principal, draft_id, payload.model_dump(exclude_none=True)
    )
    return ok(request, data)


@router.get(
    "/{draft_id}/export",
    response_model=Envelope[ExportResult],
    responses=READ_ERRORS,
    summary="导出 TXT",
    description="返回纯文本内容（前端另存为 .txt）。",
    **kh_op("B-12"),
)
async def export_draft(request: Request, draft_id: str) -> dict:
    principal: Principal = get_principal(request)
    data = await _service(request).export(principal, draft_id)
    return ok(request, data)


@router.post(
    "/{draft_id}/archive",
    status_code=201,
    response_model=Envelope[ArchiveResult],
    responses=ARCHIVE_ERRORS,
    summary="归档文书",
    description=(
        "`target=space` 归档到知识空间（调用 A 的接收接口后写归档链接），"
        "`target=case` 存为案件成果。重复归档 -> 409。"
    ),
    **kh_op("B-13"),
)
async def archive_draft(request: Request, draft_id: str, payload: DraftArchiveRequest) -> dict:
    principal: Principal = get_principal(request)
    require_write(principal)
    token = get_access_token(request)
    data = await request.app.state.archive.archive_draft(
        principal,
        token=token,
        draft_id=draft_id,
        target=payload.target,
        target_id=payload.target_id,
    )
    return ok(request, data)


@router.delete(
    "/{draft_id}",
    response_model=Envelope[dict],
    responses=READ_ERRORS,
    summary="删除文书",
    description="删除草稿文书本体；已归档记录（archive_links）保留，不影响知识空间里的归档产物。",
    **kh_op("B-14"),
)
async def delete_draft(request: Request, draft_id: str) -> dict:
    principal: Principal = get_principal(request)
    require_write(principal)
    data = await _service(request).delete(principal, draft_id)
    return ok(request, data)
