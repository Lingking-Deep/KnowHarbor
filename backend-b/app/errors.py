"""统一错误码与响应信封（合并契约 v2，与后端 A 完全一致）。

成功：`{"code": 0, "message": "ok", "data": ..., "request_id": "..."}`
失败：`{"code": 1001, "message": "...", "detail": null, "request_id": "..."}`

错误体字段固定为 `code / message / detail`（前端直接读顶层 code / message），
`request_id` 是附加追踪字段，与响应头 `X-Request-ID` 一致；错误码沿用 Go 后端 1000-1010。
"""

from __future__ import annotations

from enum import IntEnum
from typing import Any

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException


class ErrorCode(IntEnum):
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


DEFAULT_MESSAGES: dict[ErrorCode, str] = {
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


class ApiError(Exception):
    """业务异常：错误码 + HTTP 状态 + 可选 detail。"""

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
        self.message = message or DEFAULT_MESSAGES[code]
        self.http_status = http_status
        self.details = details
        self.headers = headers
        super().__init__(self.message)


def bad_request(message: str | None = None, *, details: Any = None) -> ApiError:
    return ApiError(ErrorCode.BAD_REQUEST, message, http_status=400, details=details)


def unauthorized(message: str | None = None) -> ApiError:
    return ApiError(ErrorCode.UNAUTHORIZED, message, http_status=401)


def forbidden(message: str | None = None) -> ApiError:
    return ApiError(ErrorCode.FORBIDDEN, message, http_status=403)


def not_found(message: str | None = None) -> ApiError:
    return ApiError(ErrorCode.NOT_FOUND, message, http_status=404)


def conflict(message: str | None = None, *, details: Any = None) -> ApiError:
    return ApiError(ErrorCode.CONFLICT, message, http_status=409, details=details)


def validation_error(
    message: str | None = None, *, details: Any = None, field: str = "body"
) -> ApiError:
    """422 / 1010：业务校验失败。

    `detail` 统一给**结构化列表**（与 FastAPI 的 loc/msg/type 同形），前端只需按一种形态渲染；
    401/403/404/500 的 `detail` 仍为 null（它们不是字段级错误）。
    """
    text = message or DEFAULT_MESSAGES[ErrorCode.VALIDATION]
    if details is None:
        details = [{"loc": [field], "msg": text, "type": "value_error"}]
    return ApiError(ErrorCode.VALIDATION, text, http_status=422, details=details)


def internal_error(message: str | None = None) -> ApiError:
    return ApiError(ErrorCode.INTERNAL_SERVER, message, http_status=500)


def service_unavailable(message: str | None = None, *, details: Any = None) -> ApiError:
    return ApiError(ErrorCode.SERVICE_UNAVAILABLE, message, http_status=503, details=details)


def timeout_error(message: str | None = None) -> ApiError:
    return ApiError(ErrorCode.TIMEOUT, message, http_status=504)


def request_id_of(request: Request) -> str:
    return getattr(request.state, "request_id", None) or "-"


def success_body(data: Any = None, *, request_id: str | None = None) -> dict[str, Any]:
    return {"code": 0, "message": "ok", "data": data, "request_id": request_id or "-"}


def error_body(
    *,
    code: int,
    message: str,
    request_id: str | None = None,
    detail: Any = None,
) -> dict[str, Any]:
    return {
        "code": int(code),
        "message": message,
        "detail": detail,
        "request_id": request_id or "-",
    }


_HTTP_STATUS_TO_CODE: dict[int, ErrorCode] = {
    400: ErrorCode.BAD_REQUEST,
    401: ErrorCode.UNAUTHORIZED,
    403: ErrorCode.FORBIDDEN,
    404: ErrorCode.NOT_FOUND,
    405: ErrorCode.METHOD_NOT_ALLOWED,
    409: ErrorCode.CONFLICT,
    413: ErrorCode.BAD_REQUEST,
    415: ErrorCode.BAD_REQUEST,
    422: ErrorCode.VALIDATION,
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
    detail: Any = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    return JSONResponse(
        status_code=http_status,
        content=error_body(
            code=int(code), message=message, request_id=request_id_of(request), detail=detail
        ),
        headers=headers,
    )


async def api_error_handler(request: Request, exc: ApiError) -> JSONResponse:
    return _json_error(
        request,
        code=exc.code,
        message=exc.message,
        http_status=exc.http_status,
        detail=exc.details,
        headers=exc.headers,
    )


async def http_exception_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    code = _HTTP_STATUS_TO_CODE.get(exc.status_code, ErrorCode.INTERNAL_SERVER)
    message = exc.detail if isinstance(exc.detail, str) and exc.detail else DEFAULT_MESSAGES[code]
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
    # 只保留 loc/msg/type：不回显 input（可能含敏感内容）
    detail = [
        {"loc": list(err.get("loc", ())), "msg": err.get("msg", ""), "type": err.get("type", "")}
        for err in exc.errors()
    ]
    return _json_error(
        request,
        code=ErrorCode.VALIDATION,
        message=DEFAULT_MESSAGES[ErrorCode.VALIDATION],
        http_status=422,
        detail=detail,
    )


async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    # 500 由最外层的 ServerErrorMiddleware 直接产出，**绕过了** RequestContextMiddleware
    # 的 send 包装，所以这里必须自己补 X-Request-ID 头，否则 500 成为唯一不带追踪头的响应。
    # 堆栈只进日志；响应体不泄露内部细节。
    request_id = request_id_of(request)
    return _json_error(
        request,
        code=ErrorCode.INTERNAL_SERVER,
        message=DEFAULT_MESSAGES[ErrorCode.INTERNAL_SERVER],
        http_status=500,
        headers={"X-Request-ID": request_id},
    )


__all__ = [
    "ApiError",
    "DEFAULT_MESSAGES",
    "ErrorCode",
    "api_error_handler",
    "bad_request",
    "conflict",
    "error_body",
    "forbidden",
    "http_exception_handler",
    "internal_error",
    "not_found",
    "request_id_of",
    "service_unavailable",
    "success_body",
    "timeout_error",
    "unauthorized",
    "unhandled_exception_handler",
    "validation_error",
    "validation_exception_handler",
]
