"""认证 API 的 Pydantic 模型（用于 OpenAPI 文档与单元测试断言）。

实际响应以 dict 构造，以精确复刻契约 的字段出现/缺失行为
（例如登录失败时 `memberships` 显式为 null、成功时始终为数组）。
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


class LoginRequest(BaseModel):
    email: str
    password: str


class RefreshRequest(BaseModel):
    refreshToken: str


class UserInfo(BaseModel):
    id: str
    username: str
    email: str
    avatar: str = ""
    tenant_id: int = 0
    is_active: bool = True
    can_access_all_tenants: bool = False
    is_system_admin: bool = False
    preferences: dict[str, Any] = Field(default_factory=dict)
    created_at: str | None = None
    updated_at: str | None = None


class Membership(BaseModel):
    tenant_id: int
    tenant_name: str
    role: str


class TenantResponse(BaseModel):
    id: int
    name: str
    description: str = ""
    status: str = "active"
    retriever_engines: dict[str, Any] = Field(default_factory=lambda: {"engines": []})
    business: str = ""
    storage_quota: int = 0
    storage_used: int = 0
    context_config: dict[str, Any] | None = None
    chat_history_config: dict[str, Any] | None = None
    retrieval_config: dict[str, Any] | None = None
    memory_config: dict[str, Any] | None = None
    assistant_config: dict[str, Any] | None = None
    created_at: str | None = None
    updated_at: str | None = None
    deleted_at: str | None = None


class LoginResponse(BaseModel):
    success: bool = True
    message: str = "Login successful"
    user: UserInfo | None = None
    active_tenant: TenantResponse | None = None
    memberships: list[Membership] | None = None
    token: str | None = None
    refresh_token: str | None = None


class RefreshResponse(BaseModel):
    success: bool = True
    message: str = "Token refreshed successfully"
    access_token: str
    refresh_token: str


class LogoutResponse(BaseModel):
    success: bool = True
    message: str = "Logout successful"


class ValidateResponse(BaseModel):
    success: bool = True
    message: str = "Token is valid"
    user: UserInfo


class AuthConfigResponse(BaseModel):
    success: bool = True
    registration_mode: Literal["self_serve", "invite_only", "invite_register"] | str
    complex_password_enabled: bool


class MeData(BaseModel):
    user: UserInfo
    preference_defaults: dict[str, Any]
    tenant: TenantResponse | None = None
    memberships: list[Membership]
    tenant_required: bool
    capabilities: dict[str, bool]


class MeResponse(BaseModel):
    success: bool = True
    data: MeData