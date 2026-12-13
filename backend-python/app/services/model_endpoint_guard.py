# -*- coding: utf-8 -*-
"""模型接口地址白名单（2026-12-12 审查修复 S1）。

平台密钥（DASHSCOPE_API_KEY 等）只能发往受信任的模型服务主机。
此前 models 接口只校验 base_url 以 http/https 开头，任意登录用户都能新建一个
指向自建服务器的模型，再点「连通性测试」把平台密钥带出去。

两道关共用这里的判定：
1. 写入时（models 新增 / 修改）拒绝白名单外的主机；
2. 发送前（对话 / 重排 / 连通性测试）再判一次，拦住修复前已写进库里的地址。

白名单 = 内置默认主机 + 环境变量 KH_MODEL_HOST_ALLOWLIST（逗号分隔的主机名）。
只比对主机名，不比对端口与路径。
"""

from __future__ import annotations

import os
from urllib.parse import urlsplit

_DEFAULT_HOSTS = (
    "dashscope.aliyuncs.com",
    "api.siliconflow.cn",
    "api.openai.com",
    # 本机模型服务（如 Ollama 11434）
    "127.0.0.1",
    "localhost",
)


def allowed_hosts() -> set[str]:
    """当前允许的主机集合（每次调用实时读取环境变量）。"""
    extra = os.environ.get("KH_MODEL_HOST_ALLOWLIST") or ""
    hosts = {h.strip().lower() for h in extra.split(",") if h.strip()}
    hosts.update(_DEFAULT_HOSTS)
    return hosts


def host_of(url: str) -> str:
    """取 URL 的主机名（小写）；解析失败返回空串。"""
    try:
        return (urlsplit(str(url or "").strip()).hostname or "").lower()
    except ValueError:
        return ""


def is_allowed_url(url: str) -> bool:
    """URL 必须是 http/https 且主机在白名单内，否则一律拒绝（fail-closed）。

    额外拒绝：带 userinfo（user@host）、含反斜杠 / 空白 / 控制字符的地址——
    这类地址在不同 URL 解析器之间可能被解读成不同主机，没有正当用途。
    """
    value = str(url or "").strip()
    if not value.lower().startswith(("http://", "https://")):
        return False
    if "\\" in value or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value):
        return False
    try:
        parts = urlsplit(value)
    except ValueError:
        return False
    if "@" in parts.netloc or parts.username is not None or parts.password is not None:
        return False
    host = host_of(value)
    return bool(host) and host in allowed_hosts()


__all__ = ["allowed_hosts", "host_of", "is_allowed_url"]
