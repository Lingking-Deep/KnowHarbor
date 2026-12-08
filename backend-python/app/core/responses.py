"""统一响应信封与 request id 工具。

信封与契约后端一致：
    成功 {"success": true,  "data": ..., "request_id": "..."}
    失败 {"success": false, "error": {"code", "message", "details?"}, "request_id": "..."}
`request_id` 是 Python 侧的扩展字段（Go 只在响应头 X-Request-ID 返回），
便于排查；对前端解析无影响。
"""

from __future__ import annotations

from typing import Any

from fastapi import Request

from app.core.logging import request_id_var

REQUEST_ID_HEADER = "X-Request-ID"


def request_id_of(request: Request) -> str:
    """优先取中间件写入的 state，其次取 contextvar，最后兜底。"""
    return getattr(request.state, "request_id", None) or request_id_var.get()


def success_body(data: Any = None, *, request_id: str | None = None) -> dict[str, Any]:
    return {"success": True, "data": data, "request_id": request_id or request_id_var.get()}


def error_body(
    *,
    code: int,
    message: str,
    request_id: str | None = None,
    details: Any = None,
) -> dict[str, Any]:
    error: dict[str, Any] = {"code": code, "message": message}
    if details is not None:
        error["details"] = details
    return {"success": False, "error": error, "request_id": request_id or request_id_var.get()}