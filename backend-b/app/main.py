"""应用入口：`uvicorn app.main:app --port 8001`。

B 侧只实现合并契约里的 16 条路径 / 21 个方法（合同 6 / 文书 7 / 案件 7 / 总览 1），
A 侧的路径不在本包实现范围内（禁止跨改 A 的目录）。
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import AsyncIterator

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.a_client import AArchiveClient
from app.api.router import api_router
from app.db import Database
from app.errors import (
    ApiError,
    api_error_handler,
    http_exception_handler,
    success_body,
    unhandled_exception_handler,
    validation_exception_handler,
)
from app.middleware import AuthGateMiddleware, RequestContextMiddleware
from app.seed import seed_if_empty
from app.services.archive import ArchiveService
from app.services.cases import CaseService
from app.services.contracts import ContractService
from app.services.drafts import DraftService
from app.settings import Settings, get_settings

OPENAPI_TAGS = [
    {"name": "合同审查", "description": "上传合同 → 风险条款 → 审查报告 → 归档到案件（B-01 ~ B-06）"},
    {"name": "文书起草", "description": "新建文书 → 生成框架 → 保存 → 导出 → 归档（B-07 ~ B-13）"},
    {"name": "案件管理", "description": "案件主档 / 阶段流转 / 关联材料 / 时间线（B-14 ~ B-20）"},
    {"name": "总览", "description": "首页跨模块总览（B-21：合同/文书/案件真实数字）"},
]


def create_app(
    settings: Settings | None = None, a_client: AArchiveClient | None = None
) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        db = Database(settings)
        await db.init_schema()
        client = a_client or AArchiveClient(
            settings.a_base, timeout=settings.a_timeout_seconds
        )
        app.state.db = db
        app.state.a_client = client
        app.state.contracts = ContractService(db, settings)
        app.state.drafts = DraftService(db, settings)
        app.state.cases = CaseService(db, settings)
        app.state.archive = ArchiveService(db, settings, client)
        app.state.started_at = datetime.now(timezone.utc)
        app.state.seed_result = await seed_if_empty(db, settings)
        try:
            yield
        finally:
            await db.dispose()

    app = FastAPI(
        title="KnowHarbor 知港 Demo · 后端 B 参考实现",
        description=(
            "毕业设计演示后端 B 的参考实现（16 条路径 / 21 个方法）。\n\n"
            "统一信封：成功 `{code:0,message:'ok',data,request_id}`，"
            "失败 `{code,message,detail,request_id}`（1000-1010）。\n"
            "认证：复用后端 A 签发的 Bearer JWT（HS256），验签后查本包 `users` 表；"
            "旧 `X-User-Id` / `X-Role` stub 头不再构成身份。\n"
            "归档：`target=space` 时调用 A 的 `POST /spaces/{id}/documents` 完成真实交接。"
        ),
        version=settings.app_version,
        docs_url="/docs" if settings.docs_enabled else None,
        redoc_url="/redoc" if settings.docs_enabled else None,
        openapi_url="/openapi.json",
        openapi_tags=OPENAPI_TAGS,
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.started_at = datetime.now(timezone.utc)
    if a_client is not None:
        app.state.a_client = a_client

    # 顺序：先加内层（认证），再加外层（请求上下文），保证所有响应都带 X-Request-ID
    if settings.auth_enabled:
        app.add_middleware(AuthGateMiddleware, prefix=settings.api_prefix)
    if settings.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.cors_origins,
            allow_methods=["*"],
            allow_headers=["*"],
            allow_credentials=False,
        )
    app.add_middleware(RequestContextMiddleware)

    app.add_exception_handler(ApiError, api_error_handler)
    app.add_exception_handler(RequestValidationError, validation_exception_handler)
    app.add_exception_handler(StarletteHTTPException, http_exception_handler)
    app.add_exception_handler(Exception, unhandled_exception_handler)

    app.include_router(api_router, prefix=settings.api_prefix)

    @app.get("/health", include_in_schema=False)
    async def health() -> dict:
        return {
            "status": "ok",
            "service": settings.app_name,
            "version": settings.app_version,
            "port": settings.b_port,
            "a_base": settings.a_base,
            "review_provider": settings.active_review_provider,
            "review_model": settings.review_model,
        }

    @app.get("/", include_in_schema=False)
    async def root() -> dict:
        return success_body(
            {
                "service": settings.app_name,
                "version": settings.app_version,
                "docs": "/docs" if settings.docs_enabled else None,
                "health": "/health",
                "api_prefix": settings.api_prefix,
                "owner": "backend-b",
                "operations": 20,
            }
        )

    @app.get("/api/v1/health", include_in_schema=False)
    async def api_health() -> JSONResponse:  # pragma: no cover - 兼容探针路径
        return JSONResponse(
            status_code=200, content={"code": 0, "message": "ok", "data": {"status": "ok"}}
        )

    return app


app = create_app()


__all__ = ["app", "create_app"]
