"""指标端点的客户端网络策略（`/metrics` 与 `/tasks/_metrics` 共用）。

13-A / 13-D 关联检查结论：两个指标入口必须使用**同一**网络白名单判定，
避免出现"顶层 /metrics 有网络门禁、任务侧指标没有"的策略漂移。

规则（fail-closed）：
- 无 client 信息（ASGI 单测直连等"不可判定"来源）：仅 test/dev/local 环境放行；
- 非法 IP：拒绝；
- 其余：必须落在 `settings.metrics_allowed_networks` 的某个网段内。

本模块只做判定，不读请求体、不读业务参数；调用方传入的 `client_host` 来自
ASGI scope（`request.client.host`），不可由客户端头伪造。
"""

from __future__ import annotations

from ipaddress import ip_address, ip_network

from app.core.config import Settings

_PERMISSIVE_ENVIRONMENTS = {"test", "dev", "local"}


def client_allowed(settings: Settings, client_host: str | None) -> bool:
    """判断客户端是否允许读取指标（不抛异常，异常一律视为拒绝）。"""
    if not client_host:
        return str(getattr(settings, "environment", "")).lower() in _PERMISSIVE_ENVIRONMENTS
    try:
        addr = ip_address(str(client_host).split("%")[0])
    except ValueError:
        return False
    for cidr in getattr(settings, "metrics_allowed_networks", None) or []:
        try:
            if addr in ip_network(str(cidr), strict=False):
                return True
        except ValueError:
            continue
    return False


__all__ = ["client_allowed"]