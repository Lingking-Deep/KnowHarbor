"""FastAPI 应用入口。

职责（阶段 1）：
- 组装配置、日志、中间件、路由、异常处理器、OpenAPI 文档；
- 提供可独立启动/停止的进程入口：`uvicorn app.main:app`；
- 不连接数据库、不调用 Go 服务、不注册任何业务写接口。
"""

from __future__ import annotations

import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import AsyncIterator

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from sqlalchemy.exc import ProgrammingError

from app.core.config import Settings, get_settings
from app.core.exceptions import (
    AppError,
    app_error_handler,
    http_exception_handler,
    programming_error_handler,
    unhandled_exception_handler,
    validation_exception_handler,
)
from app.core.logging import configure_logging, get_logger
from app.core.middleware import RequestContextMiddleware
from app.core.responses import success_body
from app.db.redis import dispose_redis
from app.db.session import dispose_engine
from app.middleware.auth import PlainHTTPError

logger = get_logger(__name__)

OPENAPI_TAGS = [
    {
        "name": "健康检查",
        "description": "存活与就绪探测。就绪检查在阶段 1 只探测 PostgreSQL 只读连通性。",
    },
    {
        "name": "系统",
        "description": "服务元数据与 Python/Go 职责清单；不返回任何密钥。",
    },
]


def create_app(settings: Settings | None = None) -> FastAPI:
    """应用工厂：测试可注入自定义 Settings，生产走默认单例配置。"""
    settings = settings or get_settings()
    configure_logging(settings)
    # 认证启用时 fail-fast：缺失/占位 JWT_SECRET 直接拒绝启动（不随机兜底）
    settings.require_auth_ready()
    # 13-D：/metrics 绝不允许公网暴露；该开关被误设为 True 时拒绝启动（fail-closed）
    if getattr(settings, "metrics_public_exposed", False):
        raise RuntimeError(
            "metrics_public_exposed 必须为 False：顶层 /metrics 仅供内网/监控网段访问，"
            "严禁公网暴露（见 M2_08_BATCH1 分项 C / 13-D 安全契约）"
        )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.started_at = datetime.now(timezone.utc)
        logger.info("service starting", extra={"settings": settings.masked_summary()})
        # 13-C（OD-13 P0-3）：开关状态单行快照。
        # 结构化 extra 里含「敏感词根」的开关键（*_token_set / *_password_enabled …）
        # 会被日志脱敏器整键替换为 ***，运维因此读不出真假；这里额外输出一行
        # 只含布尔/网段（非秘密值）的 key=value 快照，键名 == Settings 字段名。
        logger.info("feature switches %s", settings.switch_snapshot_line())

        # 冷启动预热：把演示常用问题先算好查询向量（后台任务，不阻塞启动）。
        # 目的：语义检索首次请求约 1.3s 花在 DashScope embedding 往返上，
        # 预热后同一句话只要几十毫秒。没有密钥时静默跳过。
        async def _warm() -> None:
            try:
                from app.api.v1.endpoints import retrieval as _retrieval
                from app.services import embedding_service as _emb

                if not _emb.available():
                    return
                for q in ("合同一方违约时应当承担什么责任", "违约金如何计算", "合同解除的条件"):
                    vecs = await _emb.embed_texts([q])
                    if vecs and vecs[0]:
                        _retrieval._QUERY_CACHE[q] = vecs[0]
                logger.info("embedding warmup done", extra={"questions": 3})
            except Exception:  # noqa: BLE001 - 预热失败不影响服务
                logger.warning("embedding warmup skipped")

        try:
            import asyncio as _asyncio

            app.state.warmup_task = _asyncio.create_task(_warm())
        except Exception:  # noqa: BLE001
            pass

        # 2026-12-10 兜底：上传解析已改为后台任务（进程内，无 Redis 队列），
        # 进程重启会中断正在跑的解析，文档会永久停在 pending。
        # 启动时把「长时间停在 pending/parsing」的文档标记为失败并写明原因，
        # 用户可以点「重试」重新解析，避免出现永远转圈的死档。
        # 只在启动时执行一次：此刻本进程还没派发任何解析任务，不会误杀。
        async def _recover_stuck_pending() -> None:
            try:
                from sqlalchemy import text as _sql_text

                from app.db.session import get_session_factory

                factory = get_session_factory(settings)
                async with factory() as _session:
                    res = await _session.execute(
                        _sql_text(
                            "UPDATE knowledges SET parse_status = 'failed', "
                            "  error_message = '解析任务在服务重启时被中断，请点「重试」重新解析', "
                            "  updated_at = now() "
                            "WHERE parse_status IN ('pending', 'parsing') "
                            "  AND deleted_at IS NULL "
                            "  AND updated_at < now() - interval '3 minutes'"
                        )
                    )
                    affected = int(res.rowcount or 0)
                    await _session.commit()
                    if affected:
                        logger.warning(
                            "startup: stuck pending documents marked failed",
                            extra={"count": affected},
                        )
            except Exception:  # noqa: BLE001 - 兜底失败不影响服务启动
                logger.exception("startup pending recovery failed")

        try:
            app.state.recover_task = _asyncio.create_task(_recover_stuck_pending())
        except Exception:  # noqa: BLE001
            pass

        # 2026-12-13 H7：分片编辑后向量写回若失败（DB 瞬断 / 进程中断），分片会停在
        # index_status='processing'。启动时先补偿一次，之后每 RECONCILE_INTERVAL_SECONDS 扫一次
        # 超过 RECONCILE_STALE_SECONDS 的悬挂分片；单轮失败只记日志，下一轮重试。
        async def _reconcile_chunks_loop() -> None:
            from app.api.v1.endpoints import chunk_write as _cw
            from app.db.session import get_session_factory

            factory = get_session_factory(settings)
            logger.info(
                "chunk reconcile loop started",
                extra={
                    "interval_seconds": _cw.RECONCILE_INTERVAL_SECONDS,
                    "stale_seconds": _cw.RECONCILE_STALE_SECONDS,
                },
            )
            while True:
                try:
                    async with factory() as _session:
                        stats = await _cw.reconcile_stuck_chunks(_session)
                    if stats["scanned"]:
                        logger.warning("chunk reconcile: stuck processing chunks handled", extra=stats)
                except Exception:  # noqa: BLE001 - 单轮失败不终止循环
                    logger.exception("chunk reconcile round failed")
                await _asyncio.sleep(_cw.RECONCILE_INTERVAL_SECONDS)

        app.state.chunk_reconcile_task = _asyncio.create_task(_reconcile_chunks_loop())

        try:
            yield
        finally:
            _reconcile = getattr(app.state, "chunk_reconcile_task", None)
            if _reconcile is not None:
                _reconcile.cancel()
            # 工作包 E：API 侧 arq 投递池释放（Redis 未启用时为 no-op）
            try:
                from app.tasks.arq_pool import dispose_arq_pool

                await dispose_arq_pool()
            except Exception:  # noqa: BLE001 - 关闭失败不阻断退出
                pass
            await dispose_engine()
            await dispose_redis()
            uptime = (datetime.now(timezone.utc) - app.state.started_at).total_seconds()
            logger.info("service stopped", extra={"uptime_seconds": round(uptime, 3)})

    app = FastAPI(
        title="WeKnora Python Backend",
        description=(
            "WeKnora 企业级二次开发的 Python 业务后端（阶段 1 骨架）。\n\n"
            "当前只实现平台级能力（健康检查/系统信息/配置/日志/统一异常）；"
            "认证、知识库、RAG、Agent 等仍由原 Go 服务提供，后续阶段按模块渐进接管。\n\n"
            "统一响应：成功 `{success, data, request_id}`；失败 `{success:false, error:{code,message,details?}}`。"
        ),
        version=settings.app_version,
        docs_url="/docs" if settings.docs_enabled else None,
        redoc_url="/redoc" if settings.docs_enabled else None,
        openapi_url="/openapi.json",
        openapi_tags=OPENAPI_TAGS,
        swagger_ui_parameters={"persistAuthorization": True, "displayRequestDuration": True},
        lifespan=lifespan,
    )

    app.state.settings = settings
    app.state.started_at = datetime.now(timezone.utc)

    # 中间件：认证拦截（内层）→ CORS → RequestContext（最外层，保证所有响应带 X-Request-ID）。
    if settings.auth_enabled:
        from app.middleware.auth_gate import AuthGateMiddleware

        app.add_middleware(AuthGateMiddleware, settings=settings)
    if settings.cors_allow_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.cors_allow_origins,
            allow_methods=["*"],
            allow_headers=["*"],
            allow_credentials=False,
        )
    app.add_middleware(RequestContextMiddleware)

    # 统一异常处理
    app.add_exception_handler(AppError, app_error_handler)
    app.add_exception_handler(RequestValidationError, validation_exception_handler)
    app.add_exception_handler(StarletteHTTPException, http_exception_handler)
    # 缺表（UndefinedTable）降级 503/1008；其余 ProgrammingError 重抛回原 500 路径
    app.add_exception_handler(ProgrammingError, programming_error_handler)
    app.add_exception_handler(Exception, unhandled_exception_handler)

    # 业务路由
    from app.api.v1.router import api_router

    app.include_router(api_router, prefix=settings.api_v1_prefix)

    # 认证路由仅在 auth_enabled 时挂载（阶段 3.2 默认关闭，避免未实现完成前曝光）
    if settings.auth_enabled:
        from app.api.v1.endpoints import auth as auth_endpoints

        app.include_router(auth_endpoints.router, prefix=settings.api_v1_prefix)
        logger.info("auth endpoints mounted", extra={"path": f"{settings.api_v1_prefix}/auth"})

        @app.exception_handler(PlainHTTPError)
        async def plain_auth_error_handler(_request, exc: PlainHTTPError):
            # Go 中间件错误响应是裸 {"error": "..."}，不能套统一信封
            return JSONResponse(status_code=exc.status_code, content=exc.body)

    @app.get("/", include_in_schema=False, response_model=None)
    async def root() -> dict:
        """根路径给一个最小指引，避免运维访问 `/` 看到 404。"""
        return success_body(
            {
                "service": settings.app_name,
                "version": settings.app_version,
                "docs": "/docs" if settings.docs_enabled else None,
                "health": f"{settings.api_v1_prefix}/health",
                "system_info": f"{settings.api_v1_prefix}/system/info",
            }
        )

    # ---------------------------------------------------------------------
    # 13-D（OD-13 P0-4）：顶层 Prometheus /metrics 挂载 + 安全契约
    # ---------------------------------------------------------------------
    # 契约：GET /metrics（顶层，无前缀）-> 200 text/plain; version=0.0.4
    # 安全（双防线）：
    #   ① 网络层：仅允许 metrics_allowed_networks 内的客户端（公网 -> 404，不返回内容）；
    #      外部唯一入口是隔离 Nginx（其 allow/deny 为第一道）；
    #   ② 应用层（可选）：metrics_auth_enabled 为 True 时校验 Bearer <metrics_token>，
    #      缺失/不符 -> 401（统一信封）。
    #   ③ 端口层：隔离 compose 不映射应用端口到公网；metrics_bind_address 恒为内网/回环，
    #      因此"绕过 Nginx 直连应用端口"在网络上不可达（第二重阻断）。
    @app.get("/metrics", include_in_schema=False, response_model=None)
    async def top_level_metrics(request: Request):  # noqa: ANN202
        active: Settings = request.app.state.settings

        # ① 网络层白名单（fail-closed：无法判定的来源一律拒绝）
        client_host = request.client.host if request.client else None
        if not _metrics_client_allowed(active, client_host):
            logger.warning(
                "metrics access denied by network policy",
                extra={"client_host": client_host or "unknown"},
            )
            return JSONResponse(
                status_code=404,
                content={"success": False, "error": {"code": 1003, "message": "Not Found"}},
            )

        # ② 可选 Token 门禁
        if getattr(active, "metrics_auth_enabled", False):
            import hmac

            expected = getattr(active, "metrics_token", None) or ""
            header = request.headers.get("Authorization") or ""
            provided = header[len("Bearer ") :] if header.startswith("Bearer ") else ""
            if not expected or not hmac.compare_digest(provided, expected):
                return JSONResponse(
                    status_code=401,
                    content={"success": False, "error": {"code": 1001, "message": "Unauthorized: invalid metrics token"}},
                )

        from app.api.v1.endpoints.tasks import render_metrics
        from app.db.session import get_session

        body = ""
        async for session in get_session(active):
            body = await render_metrics(session)
        return PlainTextResponse(body, media_type="text/plain; version=0.0.4")

    logger.info("application configured", extra={"api_prefix": settings.api_v1_prefix})
    return app


def _metrics_client_allowed(settings: Settings, client_host: str | None) -> bool:
    """客户端是否落在允许的监控网段（13-D 第二道防线；与 `/tasks/_metrics` 共用）。

    具体规则见 `app/api/metrics_guard.py`（无 client 信息时按环境 fail-closed）。
    """
    from app.api.metrics_guard import client_allowed

    return client_allowed(settings, client_host)


# uvicorn 入口：`uvicorn app.main:app --host 127.0.0.1 --port 8000`
app = create_app()


def _log_boot_marker() -> None:  # pragma: no cover - 仅手工排障使用
    started = time.perf_counter()
    logger.debug("boot marker", extra={"elapsed_ms": round((time.perf_counter() - started) * 1000, 3)})


__all__ = ["app", "create_app"]
