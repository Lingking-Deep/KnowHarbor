"""路由级认证中间件（与契约全局 Auth 中间件同构）。

为什么需要中间件而不是端点的 Depends：
FastAPI 会在进入端点函数前先解析所有依赖；若 `session` 依赖先执行，未认证请求会先撞上
数据库连接（503）而不是返回 401。中间件在依赖解析之前完成认证，与 契约层的全局 Auth 行为一致。

M2-01：除原 3 条 auth 路径外，还拦截 `/permissions/*`，并在认证成功后构建统一的
`workspace_principal`（见 principal_resolver）。Permissions 路径失败走统一错误信封，
auth 路径保留 Go 裸 `{"error": ...}` 兼容形态。

M2-08 / OD-13 D1（A-ignore）：
`/tasks*` 路由**忽略** `X-Tenant-ID`（把该头当作不存在，而不是拒绝）。
实现方式：仅在该分支给认证解析一个"看不见该头"的请求视图，因此
`AuthPrincipal.tenant_id` 恒为 JWT tenant claim / `users.tenant_id`（**home 租户**），
`TaskScope` 恒为 home 工作空间；非法格式头也不会让 tasks 路由返回 400。
其它路由（`/knowledge-bases*`、`/permissions*`、`/auth/me` 等）的头处理保持不变。
"""

from __future__ import annotations

from typing import Any

from fastapi.responses import JSONResponse
from starlette.requests import Request
from starlette.types import ASGIApp, Receive, Scope, Send

from app.core.config import Settings
from app.core.exceptions import ErrorCode
from app.core.logging import get_logger
from app.core.responses import error_body
from app.db.session import get_session_factory
from app.middleware.auth import (
    BEARER_PREFIX,
    TENANT_REQUIRED_BODY,
    AuthPrincipal,
    PlainHTTPError,
    resolve_principal,
)
from app.services.auth_service import AuthError, decode_access_claims

logger = get_logger(__name__)

STATE_KEY = "auth_principal"
WORKSPACE_STATE_KEY = "workspace_principal"

# D1（A-ignore）目标路径族的头名（ASGI 小写字节形态）
TENANT_HEADER_NAME = b"x-tenant-id"


def request_ignoring_tenant_header(scope: Scope) -> Request:
    """返回一个"看不见 `X-Tenant-ID`"的请求视图（仅用于 `/tasks*` 的认证解析）。

    D1（A-ignore）：忽略 = 当作请求从未携带该头。删掉该头后，
    `app/middleware/auth.py::_resolve_tenant_and_role` 的 `tenant_header` 分支不会进入，
    因此租户只由 JWT claim / `users.tenant_id` 决定（home 租户）。

    这不是拒绝语义：不带该头、带合法头、带非法头（非数字 / <=0）走的是同一条路径，
    因此 `/tasks*` 不会因该头返回 400/403。

    只复制 scope 的浅层字典并替换 headers 列表；其余字段（含 `state`）与原请求共享，
    所以中间件后续写入的 state 仍落在原 scope 上。
    """
    headers = [
        (name, value)
        for name, value in (scope.get("headers") or [])
        if name.lower() != TENANT_HEADER_NAME
    ]
    derived = dict(scope)
    derived["headers"] = headers
    return Request(derived)


def is_permissions_path(settings: Settings, path: str | None) -> bool:
    if not path:
        return False
    base = settings.api_v1_prefix
    return path == f"{base}/permissions" or path.startswith(f"{base}/permissions/")


def protected_auth_paths(settings: Settings) -> set[str]:
    prefix = settings.api_v1_prefix
    return {
        f"{prefix}/auth/me",
        f"{prefix}/auth/validate",
        f"{prefix}/auth/logout",
    }


def is_knowledge_base_path(settings: Settings, path: str | None) -> bool:
    """M2-08：/api/v1/knowledge-bases* 走认证 + KB 授权（新增 Python 业务路径）。"""
    if not path:
        return False
    base = settings.api_v1_prefix
    return path == f"{base}/knowledge-bases" or path.startswith(f"{base}/knowledge-bases/")


def is_tasks_path(settings: Settings, path: str | None) -> bool:
    """M2-08 批次 1 分项 C / 13-A：/api/v1/tasks* 走认证（OD-13 P0-1）。

    独立于 permissions / knowledge-bases 判定：任务台账是资源型端点，
    认证在此层完成（中间件先于依赖解析，未认证请求不会先撞数据库 -> 503），
    资源归属与角色授权在端点依赖层完成（app/api/deps.py）。
    覆盖集合 = `/tasks`、`/tasks/<id>`、`/tasks/<id>/cancel`、`/tasks/<id>/replay`、
    `/tasks/_metrics`。
    """
    if not path:
        return False
    base = settings.api_v1_prefix
    return path == f"{base}/tasks" or path.startswith(f"{base}/tasks/")


def is_ops_surface_path(settings: Settings, path: str | None) -> bool:
    """运维 / 展示面路径：/models、/vector-stores、/storage-backends、/insights、/system。

    这些端点内部依赖 `auth_principal`（见 app/api/deps.py::get_task_principal），
    但原 AuthGate 只覆盖 auth/permissions/knowledge-bases/tasks，
    于是"带了合法 Bearer 却仍返回 401 Unauthorized: missing authentication"。
    2026-12-07 冒烟修复：把它们并入认证范围，与 permissions 一致走统一错误信封。
    """
    if not path:
        return False
    base = settings.api_v1_prefix
    for seg in ("models", "vector-stores", "storage-backends", "insights", "system", "sessions",
                "overview", "settings", "spaces", "documents", "qa",
                # 2026-12-07：文档写接口（DELETE/PUT/POST /knowledge/{id}、/chunks、/wiki）此前不在认证范围，
                # 结果带了合法 Bearer 仍返回 401 missing authentication —— 界面"删除/重解析"全部报错。
                "knowledge", "chunks", "wiki", "retrieval", "qa"):
        pre = f"{base}/{seg}"
        if path == pre or path.startswith(pre + "/"):
            return True
    return False


class AuthGateMiddleware:
    def __init__(self, app: ASGIApp, settings: Settings) -> None:
        self.app = app
        self.settings = settings
        self._protected = protected_auth_paths(settings)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not self.settings.auth_enabled:
            await self.app(scope, receive, send)
            return
        path = scope.get("path")
        is_perm = is_permissions_path(self.settings, path)
        is_kb = is_knowledge_base_path(self.settings, path)
        is_tasks = is_tasks_path(self.settings, path)
        is_ops = is_ops_surface_path(self.settings, path)
        # 13-A：tasks 路径与 permissions/knowledge-bases 一样走统一错误信封
        # 2026-12-07：模型 / 向量库 / 存储 / 总览等展示面同样必须先完成认证
        envelope = is_perm or is_kb or is_tasks or is_ops
        if not envelope and path not in self._protected:
            await self.app(scope, receive, send)
            return

        request = Request(scope)
        token = _bearer_token(request)
        if token is None:
            if envelope:
                await _send_envelope(scope, receive, send, 401, int(ErrorCode.UNAUTHORIZED), "Unauthorized: missing authentication")
            else:
                await _send_json(scope, receive, send, 401, {"error": "Unauthorized: missing authentication"})
            return

        try:
            claims = decode_access_claims(self.settings, token)
        except AuthError:
            if envelope:
                await _send_envelope(scope, receive, send, 401, int(ErrorCode.UNAUTHORIZED), "Unauthorized: invalid or expired token")
            else:
                await _send_json(scope, receive, send, 401, {"error": "Unauthorized: invalid or expired token"})
            return

        factory = get_session_factory(self.settings)
        if factory is None:
            if envelope:
                await _send_envelope(scope, receive, send, 503, int(ErrorCode.SERVICE_UNAVAILABLE), "服务暂时不可用")
            else:
                await _send_json(
                    scope,
                    receive,
                    send,
                    503,
                    {"error": {"code": 1008, "message": "服务暂时不可用"}, "success": False},
                )
            return

        try:
            async with factory() as session:
                # D1（A-ignore）：`/tasks*` 忽略 `X-Tenant-ID` —— 给认证解析一个
                # "看不见该头"的请求视图，等价于该头不存在（不是拒绝）。
                # 因此 principal.tenant_id 恒为 home 租户（JWT claim / users.tenant_id），
                # 任务 scope 恒为 home 工作空间；其它路由仍使用原始 request（头照旧生效）。
                auth_request = request_ignoring_tenant_header(scope) if is_tasks else request
                principal = await resolve_principal(
                    auth_request, session, self.settings, token=token, claims=claims
                )
                # M2-08 阶段2：对齐契约 authenticateJWTUser —— 无可用工作空间的认证
                # 用户（tenantless：JWT 无 tenant 且无 active membership 回退）访问
                # tenant-scoped 业务路由（KB）时返回 409 TENANT_REQUIRED，而不是把
                # tenantless 上下文放行进业务层（Go: auth.go 259-272）。
                # 仅影响 tenant-scoped 业务路由；身份级路由（/auth/me 等）仍放行。
                if is_kb and int(getattr(principal, "tenant_id", 0) or 0) <= 0:
                    logger.warning(
                        "tenantless session on tenant-scoped route",
                        extra={
                            "path": path,
                            "user_id": (principal.user or {}).get("id"),
                            "is_kb": is_kb,
                        },
                    )
                    await _send_json(
                        scope, receive, send, 409, TENANT_REQUIRED_BODY
                    )
                    return
                workspace_principal = None
                if is_tasks:
                    # 13-A：任务台账端点要求调用人是**本工作空间 active 成员**。
                    # 不能只靠端点依赖兜底 —— 中间件先于依赖解析，鉴权失败必须在
                    # 触达数据库会话依赖之前返回 403/401，避免出现 503 掩盖授权结果。
                    if int(getattr(principal, "tenant_id", 0) or 0) <= 0:
                        logger.warning(
                            "tenantless session on tasks route",
                            extra={"path": path, "user_id": (principal.user or {}).get("id")},
                        )
                        await _send_envelope(
                            scope, receive, send, 403, int(ErrorCode.FORBIDDEN), "Forbidden: insufficient workspace membership"
                        )
                        return
                    from app.services.principal_resolver import PrincipalBridgeError, build_workspace_principal

                    try:
                        workspace_principal = await build_workspace_principal(principal, session)
                    except PrincipalBridgeError as be:
                        code = int(ErrorCode.UNAUTHORIZED) if be.http_status == 401 else int(ErrorCode.FORBIDDEN)
                        await _send_envelope(scope, receive, send, be.http_status, code, be.message)
                        return
                    except Exception:
                        logger.exception("workspace principal bridge failed (tasks)")
                        await _send_envelope(scope, receive, send, 500, int(ErrorCode.INTERNAL_SERVER), "Internal server error")
                        return
                if is_perm:
                    from app.services.principal_resolver import PrincipalBridgeError, build_workspace_principal

                    try:
                        workspace_principal = await build_workspace_principal(principal, session)
                    except PrincipalBridgeError as be:
                        if is_perm:
                            code = int(ErrorCode.UNAUTHORIZED) if be.http_status == 401 else int(ErrorCode.FORBIDDEN)
                            await _send_envelope(scope, receive, send, be.http_status, code, be.message)
                        else:
                            await _send_json(scope, receive, send, be.http_status, {"error": be.message})
                        return
                    except Exception:
                        logger.exception("workspace principal bridge failed")
                        if is_perm:
                            await _send_envelope(scope, receive, send, 500, int(ErrorCode.INTERNAL_SERVER), "Internal server error")
                        else:
                            await _send_json(scope, receive, send, 500, {"error": "Internal server error"})
                        return
        except PlainHTTPError as exc:
            if is_perm or is_kb or is_tasks:
                code = int(ErrorCode.UNAUTHORIZED) if exc.status_code == 401 else (int(ErrorCode.FORBIDDEN) if exc.status_code == 403 else int(ErrorCode.BAD_REQUEST))
                msg = str(exc.body.get("error")) if isinstance(exc.body, dict) else "Unauthorized"
                await _send_envelope(scope, receive, send, exc.status_code, code, msg)
            else:
                await _send_json(scope, receive, send, exc.status_code, exc.body)
            return
        except Exception:  # noqa: BLE001 - 中间件兜底，避免泄露内部细节
            logger.exception("auth gate unexpected error")
            if is_perm or is_kb or is_tasks:
                await _send_envelope(scope, receive, send, 401, int(ErrorCode.UNAUTHORIZED), "Unauthorized: invalid or expired token")
            else:
                await _send_json(
                    scope,
                    receive,
                    send,
                    401,
                    {"error": "Unauthorized: invalid or expired token"},
                )
            return

        state: dict[str, Any] = scope.setdefault("state", {})
        state[STATE_KEY] = principal
        if workspace_principal is not None:
            state[WORKSPACE_STATE_KEY] = workspace_principal
        await self.app(scope, receive, send)


def _bearer_token(request: Request) -> str | None:
    header = request.headers.get("Authorization") or ""
    if not header.startswith(BEARER_PREFIX):
        return None
    return header[len(BEARER_PREFIX) :]


async def _send_json(
    scope: Scope,
    receive: Receive,
    send: Send,
    status_code: int,
    body: dict[str, Any],
) -> None:
    response = JSONResponse(status_code=status_code, content=body)
    await response(scope, receive, send)


async def _send_envelope(scope: Scope, receive: Receive, send: Send, status_code: int, code: int, message: str) -> None:
    request_id = None
    try:
        st = scope.get("state") or {}
        request_id = st.get("request_id")
        if request_id is None:
            state = scope.get("state")
            request_id = getattr(state, "request_id", None)
    except Exception:
        request_id = None
    body = error_body(code=code, message=message, request_id=request_id)
    response = JSONResponse(status_code=status_code, content=body)
    await response(scope, receive, send)