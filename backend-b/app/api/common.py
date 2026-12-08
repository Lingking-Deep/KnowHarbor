"""统一成功信封、错误响应声明与常用依赖。"""

from __future__ import annotations

from typing import Any

from fastapi import Request

from app.errors import DEFAULT_MESSAGES, ErrorCode, request_id_of
from app.schemas import ErrorEnvelope


def ok(request: Request, data: Any) -> dict[str, Any]:
    """合并契约 v2 成功信封：`{code: 0, message: "ok", data, request_id}`。"""
    return {"code": 0, "message": "ok", "data": data, "request_id": request_id_of(request)}


def kh_op(op_id: str, **extra: Any) -> dict[str, Any]:
    """契约标记：把 `B-xx` 写进 OpenAPI 的 operationId 与 x-kh-* 扩展字段。

    任务书要求后端 B 的 21 个端点必须能按合并稿编号（B-01..B-21）逐条定位，
    因此同时写三处：

    - `operationId="B-xx"`（OpenAPI 标准字段，生成客户端/脚本文档化都用它）
    - `x-kh-id="B-xx"`（合并稿侧使用的编号别名，便于两侧对照）
    - `x-kh-owned-by="B"`（归属标记，明确该端点由后端 B 实现）

    用法：`@router.get("", **kh_op("B-01"))`；若端点本就要写 `openapi_extra`
    （例如二进制上传的 requestBody），用 `extra` 关键字追加，会与标记合并。
    """
    merged: dict[str, Any] = {"x-kh-id": op_id, "x-kh-owned-by": "B"}
    merged.update(extra.pop("extra", {}) or {})
    return {"operation_id": op_id, "openapi_extra": merged}


# 与后端 A `app/errors.py::_HTTP_STATUS_TO_CODE` **逐条一致**（13 项，13 个 HTTP 状态）。
# 任何一项在这里缺失都会让 `error_responses()` 静态报 KeyError，因此这张表也是
# 「B 的码表 = A 的码表」的运行时证据之一。
_HTTP_TO_ERROR: dict[int, ErrorCode] = {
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


def error_responses(*codes: int) -> dict[int, dict[str, Any]]:
    """把契约里声明的错误码写进 OpenAPI（全部 $ref 统一错误体 `ErrorEnvelope`）。"""
    return {
        int(code): {
            "model": ErrorEnvelope,
            "description": DEFAULT_MESSAGES[_HTTP_TO_ERROR[int(code)]],
        }
        for code in codes
    }


# 统一错误矩阵（任务书口径）：20 个操作逐条声明 401/403/404/409/422/500，
# 每个状态都 $ref 到同一个 `ErrorEnvelope`，不出现任何内联错误 schema。
#
# 为什么四个场景桶取值相同：OpenAPI 的 `responses` 声明的是「客户端必须处理的状态集」，
# 演示前端按信封统一分支即可，无需为每条路径分别写一套错误分支。真实可达性
# （哪条路径真的会 404/409）由 `docs/CONTRACT_CHECK_REPORT.md` 的逐条核对表给出，
# 运行时有 `tests/test_error_shape.py` 逐个状态实测，声明与实测两不相混。
ERROR_MATRIX: tuple[int, ...] = (401, 403, 404, 409, 422, 500)

READ_ERRORS = error_responses(*ERROR_MATRIX)
CREATE_ERRORS = error_responses(*ERROR_MATRIX)
CREATE_CONFLICT_ERRORS = error_responses(*ERROR_MATRIX)
WRITE_ERRORS = error_responses(*ERROR_MATRIX)
ARCHIVE_ERRORS = error_responses(*ERROR_MATRIX)


__all__ = [
    "ARCHIVE_ERRORS",
    "CREATE_CONFLICT_ERRORS",
    "CREATE_ERRORS",
    "ERROR_MATRIX",
    "READ_ERRORS",
    "WRITE_ERRORS",
    "error_responses",
    "kh_op",
    "ok",
]
