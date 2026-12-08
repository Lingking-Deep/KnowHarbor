"""统一异常定义与异常处理器。

错误码与 WeKnora Go 后端保持一致（契约定义），
响应信封也保持一致：

    成功: {"success": true,  "data": ..., "request_id": "..."}
    失败: {"success": false, "error": {"code": 1003, "message": "...", "details": ...}, "request_id": "..."}

这样后续阶段用 Python 接管某个接口时，前端不需要改解析逻辑。
"""

from __future__ import annotations

from enum import IntEnum
from typing import Any

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.logging import get_logger
from app.core.responses import error_body, request_id_of

logger = get_logger(__name__)


class ErrorCode(IntEnum):
    """与契约契约定义 的 1000-1010 一一对应。"""

    BAD_REQUEST = 1000
    UNAUTHORIZED = 1001
    FORBIDDEN = 1002
    NOT_FOUND = 1003
    METHOD_NOT_ALLOWED = 1004
    CONFLICT = 1005
    TOO_MANY_REQUESTS = 1006
    INTERNAL_SERVER = 1007
    SERVICE_UNAVAILABLE = 1008
    TIMEOUT = 1009
    VALIDATION = 1010


# 默认中文文案；调用方可覆盖。
_DEFAULT_MESSAGES: dict[ErrorCode, str] = {
    ErrorCode.BAD_REQUEST: "请求参数错误",
    ErrorCode.UNAUTHORIZED: "未认证或凭证已失效",
    ErrorCode.FORBIDDEN: "无权访问该资源",
    ErrorCode.NOT_FOUND: "资源不存在",
    ErrorCode.METHOD_NOT_ALLOWED: "请求方法不允许",
    ErrorCode.CONFLICT: "资源状态冲突",
    ErrorCode.TOO_MANY_REQUESTS: "请求过于频繁",
    ErrorCode.INTERNAL_SERVER: "服务器内部错误",
    ErrorCode.SERVICE_UNAVAILABLE: "服务暂时不可用",
    ErrorCode.TIMEOUT: "请求超时",
    ErrorCode.VALIDATION: "请求参数校验失败",
}


class AppError(Exception):
    """业务异常基类：携带错误码、HTTP 状态与可选的脱敏细节。"""

    def __init__(
        self,
        code: ErrorCode,
        message: str | None = None,
        *,
        http_status: int = 400,
        details: Any = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.code = code
        self.message = message or _DEFAULT_MESSAGES[code]
        self.http_status = http_status
        self.details = details
        self.headers = headers
        super().__init__(self.message)


# ---- 便捷构造器 ----------------------------------------------------------

def bad_request(message: str | None = None, *, details: Any = None) -> AppError:
    return AppError(ErrorCode.BAD_REQUEST, message, http_status=400, details=details)


def unauthorized(message: str | None = None) -> AppError:
    return AppError(ErrorCode.UNAUTHORIZED, message, http_status=401)


def forbidden(message: str | None = None) -> AppError:
    return AppError(ErrorCode.FORBIDDEN, message, http_status=403)


def not_found(message: str | None = None) -> AppError:
    return AppError(ErrorCode.NOT_FOUND, message, http_status=404)


def conflict(message: str | None = None, *, details: Any = None) -> AppError:
    return AppError(ErrorCode.CONFLICT, message, http_status=409, details=details)


def validation_error(message: str | None = None, *, details: Any = None) -> AppError:
    return AppError(ErrorCode.VALIDATION, message, http_status=422, details=details)


def internal_error(message: str | None = None) -> AppError:
    return AppError(ErrorCode.INTERNAL_SERVER, message, http_status=500)


def service_unavailable(message: str | None = None) -> AppError:
    return AppError(ErrorCode.SERVICE_UNAVAILABLE, message, http_status=503)


# ---- 异常处理器 ----------------------------------------------------------

_HTTP_STATUS_TO_CODE: dict[int, ErrorCode] = {
    400: ErrorCode.BAD_REQUEST,
    401: ErrorCode.UNAUTHORIZED,
    403: ErrorCode.FORBIDDEN,
    404: ErrorCode.NOT_FOUND,
    405: ErrorCode.METHOD_NOT_ALLOWED,
    409: ErrorCode.CONFLICT,
    429: ErrorCode.TOO_MANY_REQUESTS,
    500: ErrorCode.INTERNAL_SERVER,
    503: ErrorCode.SERVICE_UNAVAILABLE,
    504: ErrorCode.TIMEOUT,
}


def _json_error(
    request: Request,
    *,
    code: ErrorCode,
    message: str,
    http_status: int,
    details: Any = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    return JSONResponse(
        status_code=http_status,
        content=error_body(code=int(code), message=message, request_id=request_id_of(request), details=details),
        headers=headers,
    )


async def app_error_handler(request: Request, exc: AppError) -> JSONResponse:
    logger.warning(
        "application error",
        extra={
            "error_code": int(exc.code),
            "http_status": exc.http_status,
            "path": request.url.path,
            "method": request.method,
        },
    )
    return _json_error(
        request,
        code=exc.code,
        message=exc.message,
        http_status=exc.http_status,
        details=exc.details,
        headers=exc.headers,
    )


async def http_exception_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    code = _HTTP_STATUS_TO_CODE.get(exc.status_code, ErrorCode.INTERNAL_SERVER)
    # 只透出安全的字符串 detail；不把框架内部对象返回给客户端。
    message = exc.detail if isinstance(exc.detail, str) and exc.detail else _DEFAULT_MESSAGES[code]
    if exc.status_code == 404:
        message = "接口不存在"
    elif exc.status_code == 405:
        message = "请求方法不允许"
    return _json_error(
        request,
        code=code,
        message=message,
        http_status=exc.status_code,
        headers=getattr(exc, "headers", None),
    )


async def validation_exception_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    # 仅保留 loc/msg/type：绝不回显 input（可能包含密码/token）。
    details = [
        {
            "loc": list(error.get("loc", ())),
            "msg": error.get("msg", ""),
            "type": error.get("type", ""),
        }
        for error in exc.errors()
    ]
    logger.info(
        "request validation failed",
        extra={"path": request.url.path, "error_count": len(details)},
    )
    return _json_error(
        request,
        code=ErrorCode.VALIDATION,
        message=_DEFAULT_MESSAGES[ErrorCode.VALIDATION],
        http_status=422,
        details=details,
    )


async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    # 完整堆栈只进日志；响应体不泄露内部细节。
    logger.exception(
        "unhandled exception",
        extra={"path": request.url.path, "method": request.method, "exception_type": type(exc).__name__},
    )
    return _json_error(
        request,
        code=ErrorCode.INTERNAL_SERVER,
        message=_DEFAULT_MESSAGES[ErrorCode.INTERNAL_SERVER],
        http_status=500,
    )