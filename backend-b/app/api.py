"""后端 B 路由层（B-01..B-20，15 条路径）。

严格对齐 `openapi/openapi_b_fragment.yaml`（由合并稿机械抽取）：

    合同审查  B-01 GET  /contracts                       列表
              B-02 POST /contracts/upload                上传（raw octet-stream，name 走 query）
              B-03 GET  /contracts/{id}                  详情
              B-04 GET  /contracts/{id}/clauses          条款清单
              B-05 GET  /contracts/{id}/report           审查报告
              B-06 POST /contracts/{id}/archive          归档到案件
    文书起草  B-07 GET  /drafts                          列表
              B-08 POST /drafts                          新建
              B-09 GET  /drafts/{id}                     详情
              B-10 PUT  /drafts/{id}                     保存
              B-11 POST /drafts/{id}/generate            生成框架
              B-12 GET  /drafts/{id}/export              导出
              B-13 POST /drafts/{id}/archive             归档（target=space|case）
    案件管理  B-14 GET  /cases                           列表
              B-15 POST /cases                           新建
              B-16 GET  /cases/{id}                      详情
              B-17 PUT  /cases/{id}                      更新
              B-18 GET  /cases/{id}/materials            材料
              B-19 POST /cases/{id}/materials            归档材料
              B-20 GET  /cases/{id}/timeline             时间线

设计要点：

1. **身份只来自 `request.state.principal`**（AuthGateMiddleware 验签 + 查库写入），
   路由层绝不从 body / query 取 user_id 作为授权依据；
2. **写操作显式 `require_write`**（viewer 有读无写 → 403）；
3. **响应统一包 `success_body(data)`** → `{code, message, data, request_id}`；
   异常由 `ApiError` + 全局 handler 统一成 `{code, message, detail, request_id}`；
4. **状态码对齐契约**：上传 / 归档 / 新建 返 **201**，其余 200。
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request, Response

from app.deps import (
    Principal,
    get_access_token,
    get_db,
    get_principal,
    get_settings_dep,
    require_write,
)
from app.errors import request_id_of, success_body, validation_error
from app.services.cases import CaseService
from app.services.contracts import ContractService
from app.services.drafts import DraftService

router = APIRouter()

# ---------------------------------------------------------------------------
# 通用依赖
# ---------------------------------------------------------------------------

PrincipalDep = Annotated[Principal, Depends(get_principal)]
DbDep = Annotated[Any, Depends(get_db)]
SettingsDep = Annotated[Any, Depends(get_settings_dep)]
TokenDep = Annotated[str, Depends(get_access_token)]


def _ok(request: Request, data: Any) -> dict[str, Any]:
    """包装 200 成功体。"""
    return success_body(data, request_id=request_id_of(request))


def _created(response: Response, request: Request, data: Any) -> dict[str, Any]:
    """包装 201 成功体（上传 / 归档 / 新建）。"""
    response.status_code = 201
    return success_body(data, request_id=request_id_of(request))


# ---------------------------------------------------------------------------
# 一、合同审查  B-01 .. B-06
# ---------------------------------------------------------------------------


@router.get(
    "/contracts",
    summary="合同审查任务列表",
    operationId="B-01",
    openapi_extra={"x-kh-id": "B-01", "x-kh-owned-by": "B"},
)
async def list_contracts(
    request: Request,
    db: DbDep,
    settings: SettingsDep,
    principal: PrincipalDep,
    status: str | None = Query(None, description="pending/reviewing/completed/failed"),
    keyword: str | None = Query(None, description="合同名称关键词"),
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=100),
) -> dict[str, Any]:
    svc = ContractService(db, settings)
    return _ok(
        request,
        await svc.list(principal, status=status, keyword=keyword, page=page, size=size),
    )


@router.post(
    "/contracts/upload",
    summary="上传待审查合同",
    operationId="B-02",
    openapi_extra={"x-kh-id": "B-02", "x-kh-owned-by": "B"},
)
async def upload_contract(
    request: Request,
    response: Response,
    db: DbDep,
    settings: SettingsDep,
    principal: PrincipalDep,
    name: str = Query(..., description="文件名"),
    case_id: str | None = Query(None, description="可选：直接关联案件"),
) -> dict[str, Any]:
    require_write(principal)
    data = await request.body()
    if not data:
        raise validation_error("上传内容为空")
    svc = ContractService(db, settings)
    result = await svc.upload(principal, name=name, data=data, case_id=case_id)
    return _created(response, request, result)


@router.get(
    "/contracts/{contract_id}",
    summary="合同详情",
    operationId="B-03",
    openapi_extra={"x-kh-id": "B-03", "x-kh-owned-by": "B"},
)
async def get_contract(
    request: Request,
    db: DbDep,
    settings: SettingsDep,
    principal: PrincipalDep,
    contract_id: str,
) -> dict[str, Any]:
    svc = ContractService(db, settings)
    return _ok(request, await svc.detail(principal, contract_id))


@router.get(
    "/contracts/{contract_id}/clauses",
    summary="合同条款清单",
    operationId="B-04",
    openapi_extra={"x-kh-id": "B-04", "x-kh-owned-by": "B"},
)
async def get_contract_clauses(
    request: Request,
    db: DbDep,
    settings: SettingsDep,
    principal: PrincipalDep,
    contract_id: str,
) -> dict[str, Any]:
    svc = ContractService(db, settings)
    return _ok(request, await svc.clauses(principal, contract_id))


@router.get(
    "/contracts/{contract_id}/report",
    summary="合同审查报告",
    operationId="B-05",
    openapi_extra={"x-kh-id": "B-05", "x-kh-owned-by": "B"},
)
async def get_contract_report(
    request: Request,
    db: DbDep,
    settings: SettingsDep,
    principal: PrincipalDep,
    contract_id: str,
) -> dict[str, Any]:
    svc = ContractService(db, settings)
    return _ok(request, await svc.report(principal, contract_id))


@router.post(
    "/contracts/{contract_id}/archive",
    summary="归档合同到案件",
    operationId="B-06",
    openapi_extra={"x-kh-id": "B-06", "x-kh-owned-by": "B"},
)
async def archive_contract(
    request: Request,
    response: Response,
    principal: PrincipalDep,
    contract_id: str,
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    require_write(principal)
    body = payload or {}
    case_id = body.get("case_id")
    if not case_id:
        raise validation_error("缺少 case_id")
    archive = request.app.state.archive
    result = await archive.archive_contract(
        principal, contract_id, case_id=str(case_id), note=body.get("note")
    )
    return _created(response, request, result)


# ---------------------------------------------------------------------------
# 二、文书起草  B-07 .. B-13
# ---------------------------------------------------------------------------


@router.get(
    "/drafts",
    summary="文书列表",
    operationId="B-07",
    openapi_extra={"x-kh-id": "B-07", "x-kh-owned-by": "B"},
)
async def list_drafts(
    request: Request,
    db: DbDep,
    settings: SettingsDep,
    principal: PrincipalDep,
    case_id: str | None = Query(None),
    doc_type: str | None = Query(None),
) -> dict[str, Any]:
    svc = DraftService(db, settings)
    return _ok(request, await svc.list(principal, case_id=case_id, doc_type=doc_type))


@router.post(
    "/drafts",
    summary="新建文书",
    operationId="B-08",
    openapi_extra={"x-kh-id": "B-08", "x-kh-owned-by": "B"},
)
async def create_draft(
    request: Request,
    response: Response,
    db: DbDep,
    settings: SettingsDep,
    principal: PrincipalDep,
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    require_write(principal)
    svc = DraftService(db, settings)
    result = await svc.create(principal, payload or {})
    return _created(response, request, result)


@router.get(
    "/drafts/{draft_id}",
    summary="文书详情",
    operationId="B-09",
    openapi_extra={"x-kh-id": "B-09", "x-kh-owned-by": "B"},
)
async def get_draft(
    request: Request,
    db: DbDep,
    settings: SettingsDep,
    principal: PrincipalDep,
    draft_id: str,
) -> dict[str, Any]:
    svc = DraftService(db, settings)
    return _ok(request, await svc.get(principal, draft_id))


@router.put(
    "/drafts/{draft_id}",
    summary="保存文书",
    operationId="B-10",
    openapi_extra={"x-kh-id": "B-10", "x-kh-owned-by": "B"},
)
async def save_draft(
    request: Request,
    db: DbDep,
    settings: SettingsDep,
    principal: PrincipalDep,
    draft_id: str,
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    require_write(principal)
    svc = DraftService(db, settings)
    return _ok(request, await svc.save(principal, draft_id, payload or {}))


@router.post(
    "/drafts/{draft_id}/generate",
    summary="生成文书框架",
    operationId="B-11",
    openapi_extra={"x-kh-id": "B-11", "x-kh-owned-by": "B"},
)
async def generate_draft(
    request: Request,
    db: DbDep,
    settings: SettingsDep,
    principal: PrincipalDep,
    draft_id: str,
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    require_write(principal)
    svc = DraftService(db, settings)
    return _ok(request, await svc.generate(principal, draft_id, payload or {}))


@router.get(
    "/drafts/{draft_id}/export",
    summary="导出文书",
    operationId="B-12",
    openapi_extra={"x-kh-id": "B-12", "x-kh-owned-by": "B"},
)
async def export_draft(
    request: Request,
    db: DbDep,
    settings: SettingsDep,
    principal: PrincipalDep,
    draft_id: str,
) -> dict[str, Any]:
    svc = DraftService(db, settings)
    return _ok(request, await svc.export(principal, draft_id))


@router.post(
    "/drafts/{draft_id}/archive",
    summary="归档文书",
    operationId="B-13",
    openapi_extra={"x-kh-id": "B-13", "x-kh-owned-by": "B"},
)
async def archive_draft(
    request: Request,
    response: Response,
    principal: PrincipalDep,
    token: TokenDep,
    draft_id: str,
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """`target=space` 归档到知识空间（201 交接），`target=case` 存为案件成果。"""
    require_write(principal)
    body = payload or {}
    target = body.get("target")
    target_id = body.get("target_id")
    if target not in ("space", "case"):
        raise validation_error("target 必须是 space 或 case")
    if not target_id:
        raise validation_error("缺少 target_id")

    archive = request.app.state.archive
    result = await archive.archive_draft(
        principal, token=token, draft_id=draft_id, target=str(target), target_id=str(target_id)
    )
    return _created(response, request, result)


# ---------------------------------------------------------------------------
# 三、案件管理  B-14 .. B-20
# ---------------------------------------------------------------------------


@router.get(
    "/cases",
    summary="案件列表",
    operationId="B-14",
    openapi_extra={"x-kh-id": "B-14", "x-kh-owned-by": "B"},
)
async def list_cases(
    request: Request,
    db: DbDep,
    settings: SettingsDep,
    principal: PrincipalDep,
    status: str | None = Query(None),
    case_type: str | None = Query(None),
    keyword: str | None = Query(None),
) -> dict[str, Any]:
    svc = CaseService(db, settings)
    return _ok(
        request,
        await svc.list(principal, status=status, case_type=case_type, keyword=keyword),
    )


@router.post(
    "/cases",
    summary="新建案件",
    operationId="B-15",
    openapi_extra={"x-kh-id": "B-15", "x-kh-owned-by": "B"},
)
async def create_case(
    request: Request,
    response: Response,
    db: DbDep,
    settings: SettingsDep,
    principal: PrincipalDep,
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    require_write(principal)
    svc = CaseService(db, settings)
    result = await svc.create(principal, payload or {})
    return _created(response, request, result)


@router.get(
    "/cases/{case_id}",
    summary="案件详情",
    operationId="B-16",
    openapi_extra={"x-kh-id": "B-16", "x-kh-owned-by": "B"},
)
async def get_case(
    request: Request,
    db: DbDep,
    settings: SettingsDep,
    principal: PrincipalDep,
    case_id: str,
) -> dict[str, Any]:
    svc = CaseService(db, settings)
    return _ok(request, await svc.detail(principal, case_id))


@router.put(
    "/cases/{case_id}",
    summary="更新案件",
    operationId="B-17",
    openapi_extra={"x-kh-id": "B-17", "x-kh-owned-by": "B"},
)
async def update_case(
    request: Request,
    db: DbDep,
    settings: SettingsDep,
    principal: PrincipalDep,
    case_id: str,
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    require_write(principal)
    svc = CaseService(db, settings)
    return _ok(request, await svc.update(principal, case_id, payload or {}))


@router.get(
    "/cases/{case_id}/materials",
    summary="案件材料",
    operationId="B-18",
    openapi_extra={"x-kh-id": "B-18", "x-kh-owned-by": "B"},
)
async def list_case_materials(
    request: Request,
    db: DbDep,
    settings: SettingsDep,
    principal: PrincipalDep,
    case_id: str,
) -> dict[str, Any]:
    svc = CaseService(db, settings)
    return _ok(request, await svc.materials(principal, case_id))


@router.post(
    "/cases/{case_id}/materials",
    summary="归档材料到案件",
    operationId="B-19",
    openapi_extra={"x-kh-id": "B-19", "x-kh-owned-by": "B"},
)
async def add_case_material(
    request: Request,
    response: Response,
    db: DbDep,
    settings: SettingsDep,
    principal: PrincipalDep,
    case_id: str,
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    require_write(principal)
    svc = CaseService(db, settings)
    result = await svc.add_material(principal, case_id, payload or {})
    return _created(response, request, result)


@router.get(
    "/cases/{case_id}/timeline",
    summary="案件时间线",
    operationId="B-20",
    openapi_extra={"x-kh-id": "B-20", "x-kh-owned-by": "B"},
)
async def get_case_timeline(
    request: Request,
    db: DbDep,
    settings: SettingsDep,
    principal: PrincipalDep,
    case_id: str,
) -> dict[str, Any]:
    svc = CaseService(db, settings)
    return _ok(request, await svc.timeline(principal, case_id))
