"""Go KB 删除上游客户端（M2-08 第七阶段 / P7-2C）。

A3 职责边界：Python **只发一个 DELETE**。软删除、审计、关联数据清理
（shares / data_sources）、队列清扫与 asynq 入队全部由 Go 端点
`DELETE /api/v1/knowledge-bases/:id` 一气呵成。Python 绝不：
- 先 soft-delete 再调 Go（Go 对已软删 KB 必 404，清理/入队不会触发）；
- 自行清理 shares / data_sources / 队列 / 向量数据；
- 重试 DELETE，或把第二次 404 解释为第一次成功。

硬约束（安全 + 正确性）：
1. **不重试**：删除非幂等；响应丢失时结果不可确认，必须如实上报
   `outcome_unknown`，禁止任何自动重试（含 httpx 层与上层重试策略）。
2. **不跟随重定向**：`follow_redirects=False`，凭证不会被转发到非预期主机。
3. **不读环境代理**：`trust_env=False`，绕开 HTTP(S)_PROXY，凭证不出本机网络路径。
4. **TLS 校验保持开启**：不传 `verify=False`，使用 httpx 默认 CA 校验。
5. **目标地址只来自受控配置** `settings.upstream_base_url`，绝不接受用户输入的 URL；
   请求路径中的 KB ID 做百分号编码，避免路径注入。
6. **凭证只在请求头注入**，永不写入日志、异常消息或返回值。

结果分类与已批准的错误契约严格对应：

| 分类 | 触发条件 | 端点映射 |
|---|---|---|
| `success` | Go 2xx | 200（按原响应处理） |
| `upstream_forbidden` | Go 403 | 403 |
| `upstream_not_found` | Go 404 | 404（不伪装为成功） |
| `upstream_error` | 明确的 Go 5xx（及其他非预期状态） | 502 |
| `outcome_unknown` | 超时 / 连接中断 / 响应丢失 | 503 + 可识别错误码 |
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import httpx

from app.core.config import Settings
from app.core.logging import get_logger

logger = get_logger(__name__)

# ---- 结果分类（与任务书 §六 一一对应，不得新增别名）----
OUTCOME_SUCCESS = "success"
OUTCOME_UPSTREAM_FORBIDDEN = "upstream_forbidden"
OUTCOME_UPSTREAM_NOT_FOUND = "upstream_not_found"
OUTCOME_UPSTREAM_ERROR = "upstream_error"
OUTCOME_UNKNOWN = "outcome_unknown"

# 客户端可识别的错误码（写入错误响应 details，供调用方区分语义）
ERROR_CODE_OUTCOME_UNKNOWN = "KB_DELETE_OUTCOME_UNKNOWN"
ERROR_CODE_UPSTREAM_ERROR = "KB_DELETE_UPSTREAM_ERROR"
ERROR_CODE_CREDENTIAL_MISSING = "KB_DELETE_CREDENTIAL_MISSING"

# Go 端点路径（受控常量；KB ID 只作为编码后的路径段）
_GO_KB_PATH = "/api/v1/knowledge-bases/{kb_id}"
# 凭证头名称（对齐契约 中间件 c.GetHeader("X-API-Key")）
_HEADER_API_KEY = "X-API-Key"
_HEADER_TENANT = "X-Tenant-ID"


class KbDeleteConfigError(Exception):
    """本地配置错误（凭证/目标地址缺失）——绝不发起无凭证调用。

    携带机器可识别 code，供端点映射为 fail-closed 响应。
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class KbDeleteResult:
    """一次上游 DELETE 的分类结果（不可变；供端点映射与审计使用）。"""

    outcome: str
    http_status: int | None = None
    duration_ms: float = 0.0
    # 仅在 success 时保留 Go 原响应体（"按原响应处理"）
    upstream_body: dict[str, Any] | None = None
    # 异常类型名（不含任何请求/响应的秘密内容）
    error_type: str | None = None

    @property
    def is_outcome_unknown(self) -> bool:
        return self.outcome == OUTCOME_UNKNOWN


def _elapsed_ms(started: float) -> float:
    return round((time.perf_counter() - started) * 1000, 2)


def _transport(transport: httpx.AsyncBaseTransport | None) -> Any:
    """测试可注入 MockTransport；生产为 None（使用 httpx 默认传输）。"""
    return {"transport": transport} if transport is not None else {}


async def delete_kb_upstream(
    settings: Settings,
    kb_id: str,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> KbDeleteResult:
    """调用 Go `DELETE /api/v1/knowledge-bases/:id`，按契约分类返回。

    - 凭证或目标地址缺失 -> 抛 `KbDeleteConfigError`（fail-closed，**不发请求**）；
    - 网络类异常（超时/连接中断/响应丢失）-> 返回 `outcome_unknown`，**不重试**；
    - Go 2xx/403/404/5xx -> 对应分类。

    绝不在日志中输出凭证、请求头或完整 URL 之外的敏感内容。
    """
    api_key = settings.go_kb_delete_api_key_value
    if not api_key:
        # fail-closed：绝不退化为无凭证调用（否则 Go 会 401，掩盖配置问题）
        raise KbDeleteConfigError(
            ERROR_CODE_CREDENTIAL_MISSING,
            "Go KB delete credential is not configured",
        )
    base_url = (settings.upstream_base_url or "").rstrip("/")
    if not base_url:
        raise KbDeleteConfigError(
            ERROR_CODE_CREDENTIAL_MISSING,
            "Go upstream base URL is not configured",
        )

    # 路径段编码：KB ID 不允许影响路径结构
    path = _GO_KB_PATH.format(kb_id=quote(str(kb_id), safe=""))
    headers = {_HEADER_API_KEY: api_key}
    tenant_id = settings.go_kb_delete_tenant_id
    if tenant_id:
        headers[_HEADER_TENANT] = str(int(tenant_id))

    started = time.perf_counter()
    try:
        async with httpx.AsyncClient(
            base_url=base_url,
            timeout=settings.upstream_timeout_seconds,
            # 不读环境代理；不跟随重定向（凭证绝不转发到非预期主机）
            trust_env=False,
            follow_redirects=False,
            **_transport(transport),
        ) as client:
            response = await client.request("DELETE", path, headers=headers)
    except Exception as exc:  # noqa: BLE001 - 网络类异常统一归入 outcome_unknown
        duration = _elapsed_ms(started)
        # 注意：httpx 异常消息可能含请求 URL，不含凭证；这里只记录异常类型名。
        logger.warning(
            "go kb delete outcome unknown",
            extra={
                "outcome": OUTCOME_UNKNOWN,
                "outcome_unknown": True,
                "kb_id": kb_id,
                "duration_ms": duration,
                "exception_type": type(exc).__name__,
            },
        )
        return KbDeleteResult(
            outcome=OUTCOME_UNKNOWN,
            http_status=None,
            duration_ms=duration,
            error_type=type(exc).__name__,
        )

    duration = _elapsed_ms(started)
    status = response.status_code

    # 仅 success 保留原响应体（"Go 200：按原响应处理"）
    body: dict[str, Any] | None = None
    if 200 <= status < 300:
        try:
            parsed = response.json()
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            body = parsed

    if 200 <= status < 300:
        outcome = OUTCOME_SUCCESS
    elif status == 403:
        outcome = OUTCOME_UPSTREAM_FORBIDDEN
    elif status == 404:
        outcome = OUTCOME_UPSTREAM_NOT_FOUND
    else:
        # 明确的 Go 5xx 及其他非预期状态（含 3xx 因未跟随重定向而暴露）
        outcome = OUTCOME_UPSTREAM_ERROR

    log_extra: dict[str, Any] = {
        "outcome": outcome,
        "outcome_unknown": False,
        "kb_id": kb_id,
        "upstream_http_status": status,
        "duration_ms": duration,
    }
    if outcome == OUTCOME_SUCCESS:
        logger.info("go kb delete succeeded", extra=log_extra)
    else:
        logger.warning("go kb delete returned non-success", extra=log_extra)

    return KbDeleteResult(
        outcome=outcome,
        http_status=status,
        duration_ms=duration,
        upstream_body=body,
    )
