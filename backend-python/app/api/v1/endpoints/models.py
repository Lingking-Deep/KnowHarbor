"""模型只读端点（阶段 B4）。

## 迁移范围

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | /api/v1/models | 当前工作空间的模型列表 |
| GET | /api/v1/models/{id} | 模型详情 |

写操作（POST/PUT/PATCH/DELETE）仍由 Go 处理，本模块不注册写路由。

## 契约对齐依据

对照 契约定义（ListModels/GetModel）、
契约定义（NewModelResponse）、
路由契约（`g.Viewer()` 门禁）逐项复刻：

- 响应信封：`{"success": true, "data": ...}`，与 Python 统一信封一致（含 request_id）；
- 门禁：Viewer 及以上（owner/admin/contributor/viewer）；
- 字段集合：id / tenant_id / name / display_name / type / source / description /
  parameters / is_default / default_for / is_builtin / status / created_at / updated_at；
- **密钥脱敏（关键安全项）**：契约层的 ModelResponse 结构体里根本没有 APIKey /
  AppSecret 字段，它们只存在于 `parameters` 里。本模块读取 `parameters` jsonb 后
  必须显式剔除这两个键，否则会把加密后的密钥密文暴露给前端；
- **集成配置可见性**：base_url / extra_config / custom_headers / spec 仅对
  TenantRoleAdmin(30) 及以上可见（对齐 dto.CanViewIntegrationSecrets），
  其它角色与 builtin 模型一律置空/置 None。

## 租户隔离

所有查询强制 `tenant_id = 当前可信租户`（来自 AuthPrincipal，不接受任何客户端输入），
并过滤 GORM 软删除（`deleted_at IS NULL`）。跨租户访问返回 404 而非 403，
避免通过状态码探测其它租户的资源是否存在。
"""

from __future__ import annotations

import json
import os
import re
import uuid
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.gotime import go_time
from app.core.exceptions import bad_request, conflict, forbidden, not_found
from app.core.responses import success_body
from app.db.session import get_session
from app.middleware.auth import AuthPrincipal, get_principal
from app.services.auth_service import ROLE_ADMIN, ROLE_LEVEL
from app.services.model_endpoint_guard import allowed_hosts, is_allowed_url

router = APIRouter(prefix="/models", tags=["模型"])

# 必须从 parameters 中剔除的密钥键（契约侧 ModelResponse 结构体不含它们）
_SECRET_PARAMETER_KEYS = ("api_key", "app_secret")

# 仅集成管理角色可见的参数键（对齐 dto.CanViewIntegrationSecrets）
_INTEGRATION_PARAMETER_KEYS = ("base_url", "extra_config", "custom_headers", "spec")

_MODEL_COLUMNS = """
    id, tenant_id, name, display_name, type, source, description, parameters,
    is_default, is_builtin, status, created_at, updated_at
"""


def _go_time(value: Any) -> str | None:
    """Go RFC3339Nano 对齐（时区偏移 + 裁尾零），见 app/core/gotime.py。"""
    return go_time(value)


def _can_view_integration(role: str | None) -> bool:
    """对齐契约：TenantRoleAdmin(30) 及以上可看集成配置详情。"""
    level = ROLE_LEVEL.get(role or "", 0)
    return level >= ROLE_LEVEL[ROLE_ADMIN]


def _sanitize_parameters(raw: Any, *, allow_integration: bool) -> dict[str, Any]:
    """把 parameters 转成 `dto.ModelParametersDTO` 的响应形态。

    ## 为什么这里必须做"字段白名单投影"而不是只 pop 几个键

    `ModelParametersDTO` 是**固定结构体**，JSON 反序列化时未知键即被丢弃。
    而 Python 侧从 `models.parameters` jsonb 读到的是完整 dict，含 Go 结构体
    里根本不存在的键（`provider` / `extra_config` / `custom_headers` /
    `parameter_size` / `supports_vision` / `spec` 等是存在的，但历史数据
    可能还带别的）。直接透传会多输出字段，破坏前端严格比较。

    更关键的是 **omitempty 语义**：`extra_config` / `custom_headers` /
    `context_window` / `max_output_tokens` / `max_concurrency` / `app_id` /
    `spec` 都带 omitempty，空值/零值必须**整键消失**。早期实现把不可见时
    置成 `None` 并保留键，实际输出了 `"extra_config": null` —— 与契约不一致
    （Go 实测该键不存在）。

    ## 可见性规则（对齐 NewModelResponse）

    1. 先剥 `api_key` / `app_secret`：结构体里没有这两个字段，永不输出。
    2. 若调用者无权看集成配置：`base_url` 置空的**字符串**（无 omitempty，
       保留为 ""）、`extra_config` / `custom_headers` / `spec` 整键删除、
       `app_id` 整键删除。
    3. builtin 模型再做一遍同样的剥离（对齐 `if m.IsBuiltin && !canManageBuiltin`）。
    """
    source = dict(raw) if isinstance(raw, dict) else {}

    # --- 1. 密钥永不输出（DTO 没有这两个字段）---
    for key in _SECRET_PARAMETER_KEYS:
        source.pop(key, None)

    params: dict[str, Any] = {
        # 无 omitempty，始终出现。但值受可见性约束：
        # Go NewModelResponse 在 `!canViewIntegrationSecrets && !canManageBuiltin`
        # 时显式 `params.BaseURL = ""` —— base_url 可能泄露租户私有端点
        # （内网地址、自建网关），因此不可见时必须是空串而不是原值。
        # 早期实现无条件透传 base_url，属信息泄露 + 契约不符。
        "base_url": (source.get("base_url") or "") if allow_integration else "",
        "interface_type": source.get("interface_type") or "",
        "embedding_parameters": source.get("embedding_parameters") or {},
        "parameter_size": source.get("parameter_size") or "",
        "provider": source.get("provider") or "",
        "supports_vision": bool(source.get("supports_vision")),
    }

    def _put_if_nonempty(key: str, value: Any) -> None:
        """omitempty：None / "" / 0 / 空容器 一律整键消失。"""
        if value is None:
            return
        if isinstance(value, (str, list, dict)) and len(value) == 0:
            return
        if isinstance(value, bool):
            if not value:
                return
        elif isinstance(value, (int, float)) and value == 0:
            return
        params[key] = value

    _put_if_nonempty("context_window", source.get("context_window"))
    _put_if_nonempty("max_output_tokens", source.get("max_output_tokens"))
    _put_if_nonempty("max_concurrency", source.get("max_concurrency"))

    if allow_integration:
        _put_if_nonempty("extra_config", source.get("extra_config"))
        _put_if_nonempty("custom_headers", source.get("custom_headers"))
        _put_if_nonempty("app_id", source.get("app_id"))
        _put_if_nonempty("spec", source.get("spec"))

    return params


def _build_credentials(row: Any, *, allow: bool) -> dict[str, dict[str, bool]] | None:
    """对齐 dto.NewModelResponse 的 `credentials` 映射。

    契约层的条件是 `if !m.IsBuiltin || canManageBuiltin`，其中
    `canManageBuiltin = m.IsBuiltin && types.IsSystemAdminFromContext(ctx)`。
    合并后即：**非 builtin 一律输出；builtin 仅系统管理员可见**。

    `allow` 由调用方按该条件算出（见 `_to_response`）。
    实测该部署的登录账号 `is_system_admin = true`，因此 Go 对 builtin 模型
    也输出了 `{"api_key":{"configured":false},"app_secret":{"configured":false}}`
    —— 早期实现用 `not is_builtin` 直接判定，导致 builtin 缺了这个键。

    每个键的值是 `{"configured": bool}` —— 只报告"是否已配置"，
    绝不回显密钥本身。这是该方法存在的**全部理由**：让前端能显示
    "已配置/未配置"而拿不到密文。
    """
    if not allow:
        return None
    raw_params = row["parameters"] if isinstance(row["parameters"], dict) else {}
    return {
        "api_key": {"configured": bool(raw_params.get("api_key"))},
        "app_secret": {"configured": bool(raw_params.get("app_secret"))},
    }


def _to_response(
    row: Any, *, allow_integration: bool, is_system_admin: bool = False
) -> dict[str, Any]:
    """对齐 dto.NewModelResponse 的字段集合与 omitempty 规则。"""
    is_builtin = bool(row["is_builtin"])
    # canManageBuiltin = is_builtin && IsSystemAdminFromContext
    can_manage_builtin = is_builtin and is_system_admin

    # Go 有**两段互相独立的剥离**，不能合并成一个布尔：
    #
    #   ① `if !CanViewIntegrationSecrets(ctx) && !canManageBuiltin { ... }`
    #      剥 base_url / extra_config / custom_headers / spec
    #      → 触发条件：调用者无集成可见权 **且** 不是「管理员看 builtin」
    #      → 等价于可见 = allow_integration OR can_manage_builtin
    #
    #   ② `if m.IsBuiltin && !canManageBuiltin { ... }`
    #      再剥 base_url / extra_config / custom_headers / **app_id** / spec
    #      → builtin 模型不给普通租户看任何端点配置，但保留能力面
    #        （embedding_parameters / provider / interface_type / supports_vision
    #         / context_window / max_output_tokens —— 这些描述能力而非配置）
    #
    # 因此分两次调用 `_sanitize_parameters` 是刻意的：第二段会额外剥掉 app_id，
    # 用单个布尔无法表达"可见集成但不给 app_id"这个组合。
    parameters = _sanitize_parameters(
        row["parameters"],
        allow_integration=allow_integration or can_manage_builtin,
    )
    if is_builtin and not can_manage_builtin:
        parameters = _sanitize_parameters(row["parameters"], allow_integration=False)
        parameters.pop("app_id", None)

    payload: dict[str, Any] = {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "name": row["name"],
        "display_name": row["display_name"],
        "type": row["type"],
        "source": row["source"],
        "description": row["description"] or "",
        "parameters": parameters,
        "is_default": row["is_default"],
        "is_builtin": is_builtin,
        "status": row["status"],
        "created_at": _go_time(row["created_at"]),
        "updated_at": _go_time(row["updated_at"]),
    }

    # DefaultFor 带 omitempty：空时整键消失（不是输出 []）。
    # 注意 `models` 表**没有** default_for 列 —— 契约层的 DefaultFor 是运行期
    # 由 modelruntime 依 is_default + 类型推导出来的，不落库。
    # Python 侧没有该推导逻辑，因此一律不输出该键（对齐"空即省略"）；
    # 实测 Go 在该部署下也不输出 default_for，两侧一致。

    # Credentials 带 omitempty：nil 时整键消失。
    # Go 条件 `!IsBuiltin || canManageBuiltin` 展开为"非 builtin 或（builtin 且系统管理员）"。
    credentials = _build_credentials(row, allow=(not is_builtin) or can_manage_builtin)
    if credentials is not None:
        payload["credentials"] = credentials

    return payload


@router.get("", summary="模型列表（当前工作空间）")
async def list_models(
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict:
    role = principal.role
    allow_integration = _can_view_integration(role)

    rows = (
        await session.execute(
            text(
                f"SELECT {_MODEL_COLUMNS} FROM models "
                "WHERE tenant_id = :tenant_id AND deleted_at IS NULL "
                "ORDER BY name"
            ),
            {"tenant_id": int(principal.tenant_id)},
        )
    ).mappings().all()

    is_admin = bool((principal.user or {}).get("is_system_admin"))
    data = [
        _to_response(r, allow_integration=allow_integration, is_system_admin=is_admin)
        for r in rows
    ]
    return success_body(data)


@router.get("/providers/{provider}", summary="模型厂商详情（未接管，转到上游）", include_in_schema=False)
async def get_model_provider_not_owned(provider: str, request: Request) -> JSONResponse:
    """`/models/providers/{provider}` 为 Go 独有端点，Python 未接管。

    显式返回 501 而不是让它落到 `/models/{model_id}` 上被当成「模型不存在」，
    否则会误导运维判断（实际是能力缺失，不是数据缺失）。
    """
    return JSONResponse(
        status_code=501,
        content={
            "success": False,
            "error": {
                "code": 1008,
                "message": f"/models/providers/{provider} 尚未由 Python 接管",
            },
        },
    )


@router.get("/{model_id}", summary="模型详情")
async def get_model(
    model_id: str,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict:
    if not model_id or not model_id.strip():
        raise not_found("Model ID cannot be empty")

    row = (
        await session.execute(
            text(
                f"SELECT {_MODEL_COLUMNS} FROM models "
                "WHERE id = :id AND tenant_id = :tenant_id AND deleted_at IS NULL "
                "LIMIT 1"
            ),
            {"id": model_id, "tenant_id": int(principal.tenant_id)},
        )
    ).mappings().first()

    if row is None:
        # 跨租户与不存在一律 404，不区分（避免探测其它租户资源）
        raise not_found("Model not found")

    return success_body(
        _to_response(
            row,
            allow_integration=_can_view_integration(principal.role),
            is_system_admin=bool((principal.user or {}).get("is_system_admin")),
        )
    )


# ====================================================================== 写操作
# 2026-12-07 设置中心全功能化（SETTINGS_FULL_TASK §3.5）：原模块只有 GET，
# 模型面板因此是"硬编码只读"。以下补 POST / PATCH / DELETE / POST {id}/test。
# 约束：**表单不含 API Key**，密钥只走环境变量（铁律 8）；连通性测试只回 ok/reason。

_MODEL_TYPES = ("chat", "embedding", "rerank", "vision")
_PROVIDER_DEFAULT_BASE = {
    "dashscope": "https://dashscope.aliyuncs.com/compatible-mode/v1",
    "siliconflow": "https://api.siliconflow.cn/v1",
    "openai": "https://api.openai.com/v1",
}
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")


def _model_id() -> str:
    return str(uuid.uuid4())


def _api_key() -> str:
    """模型密钥只从环境变量读；任何情况下都不写库、不回显。"""
    return (os.environ.get("DASHSCOPE_API_KEY") or os.environ.get("KH_DASHSCOPE_API_KEY") or "").strip()


def _normalize_base_url(raw: str, provider: str) -> str:
    value = (raw or "").strip().rstrip("/")
    if not value:
        return _PROVIDER_DEFAULT_BASE.get(provider, "")
    if not value.startswith(("http://", "https://")):
        raise bad_request("Base URL 必须以 http:// 或 https:// 开头")
    # 2026-12-12 审查修复 S1：平台密钥会随请求发往该地址，主机必须在白名单内
    if not is_allowed_url(value):
        raise bad_request(
            "Base URL 的主机不在允许列表内（允许："
            + "、".join(sorted(allowed_hosts()))
            + "）；如需新增请由运维配置环境变量 KH_MODEL_HOST_ALLOWLIST"
        )
    return value


def _validate_type(value: str) -> str:
    if value not in _MODEL_TYPES:
        raise bad_request("模型类型只能是 chat / embedding / rerank / vision")
    return value


def _require_model_admin(principal: AuthPrincipal) -> None:
    """模型写操作与连通性测试仅限 Admin(30) 及以上（2026-12-12 审查修复 S1）。

    这些接口会改动「密钥发往哪里」或直接带密钥发请求，不能对 Viewer / Contributor 开放。
    """
    if not _can_view_integration(principal.role):
        raise forbidden("仅工作空间 Owner / 管理员可管理模型")


def _require_builtin_manageable(principal: AuthPrincipal, row: Any) -> None:
    """内置模型被全平台共用，只允许系统管理员改动（对齐 canManageBuiltin）。"""
    if row["is_builtin"] and not bool((principal.user or {}).get("is_system_admin")):
        raise forbidden("内置模型仅系统管理员可修改或删除")


async def _load_model(session: AsyncSession, model_id: str, tenant_id: int) -> Any:
    row = (
        await session.execute(
            text(
                f"SELECT {_MODEL_COLUMNS} FROM models "
                "WHERE id = :id AND tenant_id = :tenant_id AND deleted_at IS NULL LIMIT 1"
            ),
            {"id": model_id, "tenant_id": tenant_id},
        )
    ).mappings().first()
    if row is None:
        raise not_found("Model not found")
    return row


@router.post("", summary="新增模型（§3.5）", status_code=201)
async def create_model(
    payload: dict[str, Any],
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict:
    _require_model_admin(principal)
    body = payload or {}
    model_type = _validate_type(str(body.get("type") or "chat").strip())
    name = str(body.get("name") or "").strip()
    if not name or not _NAME_RE.match(name):
        raise bad_request("模型 ID 必填，且只能包含字母数字与 . _ : / -")
    display_name = str(body.get("display_name") or name).strip()[:128]
    provider = str(body.get("provider") or "").strip()[:64]
    base_url = _normalize_base_url(str(body.get("base_url") or ""), provider)

    parameters: dict[str, Any] = {"provider": provider, "base_url": base_url}
    if model_type == "embedding":
        dim = body.get("dim")
        if dim not in (None, ""):
            try:
                dim_int = int(dim)
            except (TypeError, ValueError) as exc:
                raise bad_request("向量维度必须是整数") from exc
            if dim_int < 1 or dim_int > 8192:
                raise bad_request("向量维度需在 1 - 8192 之间")
            parameters["dim"] = dim_int
            parameters["embedding_parameters"] = {"dimensions": dim_int}

    duplicate = (
        await session.execute(
            text(
                "SELECT 1 FROM models WHERE tenant_id = :tid AND name = :name AND type = :t "
                "AND deleted_at IS NULL LIMIT 1"
            ),
            {"tid": int(principal.tenant_id), "name": name, "t": model_type},
        )
    ).first()
    if duplicate:
        raise conflict("同类型下已存在同名模型")

    new_id = _model_id()
    await session.execute(
        text(
            "INSERT INTO models (id, tenant_id, name, display_name, type, source, description, "
            "  parameters, is_default, status, is_builtin) "
            "VALUES (:id, :tid, :name, :display_name, :type, 'remote', '', cast(:params as jsonb), "
            "  false, 'active', false)"
        ),
        {
            "id": new_id,
            "tid": int(principal.tenant_id),
            "name": name,
            "display_name": display_name,
            "type": model_type,
            "params": json.dumps(parameters, ensure_ascii=False),
        },
    )
    await session.commit()
    return success_body(
        _to_response(
            await _load_model(session, new_id, int(principal.tenant_id)),
            allow_integration=_can_view_integration(principal.role),
            is_system_admin=bool((principal.user or {}).get("is_system_admin")),
        )
    )


@router.patch("/{model_id}", summary="修改模型（§3.5）")
async def update_model(
    model_id: str,
    payload: dict[str, Any],
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict:
    _require_model_admin(principal)
    tid = int(principal.tenant_id)
    row = await _load_model(session, model_id, tid)
    _require_builtin_manageable(principal, row)
    body = payload or {}
    params = dict(row["parameters"]) if isinstance(row["parameters"], dict) else {}

    sets: list[str] = []
    values: dict[str, Any] = {"id": model_id, "tid": tid}

    if "display_name" in body:
        name_value = str(body.get("display_name") or "").strip()[:128]
        if not name_value:
            raise bad_request("名称不能为空")
        sets.append("display_name = :display_name")
        values["display_name"] = name_value
    if "name" in body:
        new_name = str(body.get("name") or "").strip()
        if not new_name or not _NAME_RE.match(new_name):
            raise bad_request("模型 ID 格式非法")
        sets.append("name = :name")
        values["name"] = new_name
    if "provider" in body:
        params["provider"] = str(body.get("provider") or "").strip()[:64]
        sets.append("parameters = cast(:params as jsonb)")
        values["params"] = json.dumps(params, ensure_ascii=False)
    if "base_url" in body:
        params["base_url"] = _normalize_base_url(
            str(body.get("base_url") or ""), str(params.get("provider") or "")
        )
        sets.append("parameters = cast(:params as jsonb)")
        values["params"] = json.dumps(params, ensure_ascii=False)
    if "dim" in body and row["type"] == "embedding":
        try:
            dim_int = int(body.get("dim") or 0)
        except (TypeError, ValueError) as exc:
            raise bad_request("向量维度必须是整数") from exc
        if dim_int < 1 or dim_int > 8192:
            raise bad_request("向量维度需在 1 - 8192 之间")
        params["dim"] = dim_int
        params["embedding_parameters"] = {"dimensions": dim_int}
        sets.append("parameters = cast(:params as jsonb)")
        values["params"] = json.dumps(params, ensure_ascii=False)
    if "status" in body:
        status = str(body.get("status") or "").strip()
        if status not in ("active", "disabled", "error"):
            raise bad_request("状态只能是 active / disabled / error")
        sets.append("status = :status")
        values["status"] = status

    if not sets:
        raise bad_request("没有需要修改的字段")

    # 去重：同一集合里 parameters 可能被拼了多次
    deduped = list(dict.fromkeys(sets))
    deduped.append("updated_at = now()")
    await session.execute(
        text(f"UPDATE models SET {', '.join(deduped)} WHERE id = :id AND tenant_id = :tid"), values
    )
    await session.commit()
    return success_body(
        _to_response(
            await _load_model(session, model_id, tid),
            allow_integration=_can_view_integration(principal.role),
            is_system_admin=bool((principal.user or {}).get("is_system_admin")),
        )
    )


@router.delete("/{model_id}", summary="删除模型（§3.5）")
async def delete_model(
    model_id: str,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict:
    _require_model_admin(principal)
    tid = int(principal.tenant_id)
    row = await _load_model(session, model_id, tid)
    _require_builtin_manageable(principal, row)
    # 软删除：不物理删行，避免破坏历史引用（铁律 7 的精神）
    await session.execute(
        text("UPDATE models SET deleted_at = now(), updated_at = now() WHERE id = :id AND tenant_id = :tid"),
        {"id": model_id, "tid": tid},
    )
    await session.commit()
    return success_body({"id": model_id, "deleted": True})


@router.post("/{model_id}/test", summary="连通性测试（§3.5）")
async def test_model(
    model_id: str,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """用 `{base_url}/models` 探活，8 秒超时。

    失败**一律 200 + ok:false**，把原因写在 `reason` 里 —— 任务卡要求"不许 500"，
    因为 500 会被前端当成服务故障，而这里只是"这个模型连不上"。
    """
    _require_model_admin(principal)
    row = await _load_model(session, model_id, int(principal.tenant_id))
    params = row["parameters"] if isinstance(row["parameters"], dict) else {}
    base_url = str(params.get("base_url") or "").rstrip("/")
    key = _api_key()

    if not base_url:
        return success_body({"ok": False, "model_id": model_id, "reason": "未配置 Base URL", "elapsed_ms": 0})
    # 2026-12-12 审查修复 S1：库里可能有修复前写入的任意地址，发密钥前再判一次
    if not is_allowed_url(base_url):
        return success_body(
            {
                "ok": False,
                "model_id": model_id,
                "reason": "Base URL 的主机不在允许列表内，已拒绝发送密钥",
                "elapsed_ms": 0,
            }
        )
    if not key:
        return success_body(
            {"ok": False, "model_id": model_id, "reason": "环境变量 DASHSCOPE_API_KEY 未配置", "elapsed_ms": 0}
        )

    import time

    import httpx

    started = time.monotonic()
    try:
        # trust_env=False：本机系统代理是坏的（铁律 9）
        async with httpx.AsyncClient(timeout=8, trust_env=False) as client:
            resp = await client.get(f"{base_url}/models", headers={"Authorization": "Bearer " + key})
        elapsed = int((time.monotonic() - started) * 1000)
        if resp.status_code == 200:
            return success_body(
                {"ok": True, "model_id": model_id, "reason": "连通正常", "elapsed_ms": elapsed}
            )
        return success_body(
            {
                "ok": False,
                "model_id": model_id,
                "reason": f"HTTP {resp.status_code}：{resp.text[:120]}",
                "elapsed_ms": elapsed,
            }
        )
    except Exception as exc:  # noqa: BLE001 - 任何网络异常都转成可读原因
        elapsed = int((time.monotonic() - started) * 1000)
        return success_body(
            {"ok": False, "model_id": model_id, "reason": f"连接失败：{str(exc)[:120]}", "elapsed_ms": elapsed}
        )


__all__ = ["router"]
