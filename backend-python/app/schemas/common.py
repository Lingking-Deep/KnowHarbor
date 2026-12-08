"""通用响应信封的 OpenAPI 模型（与契约后端信封一致）。"""

from __future__ import annotations

from typing import Any, Generic, TypeVar

from pydantic import BaseModel, Field

T = TypeVar("T")


class ApiEnvelope(BaseModel, Generic[T]):
    """成功响应：`{success, data, request_id}`。"""

    success: bool = True
    data: T | None = None
    request_id: str = Field(default="-", description="请求追踪 ID，同时回写响应头 X-Request-ID")


class ErrorDetail(BaseModel):
    code: int = Field(description="错误码，与 WeKnora Go 后端 1000-1010 对齐")
    message: str
    details: Any | None = None


class ErrorEnvelope(BaseModel):
    """失败响应：`{success:false, error:{code,message,details?}, request_id}`。"""

    success: bool = False
    error: ErrorDetail
    request_id: str = "-"