"""结构化日志与敏感信息脱敏。

不引入第三方日志库：标准库 `logging` + 自定义 formatter 足够，
且能保证「日志里永远不出现密钥」这一硬约束。
"""

from __future__ import annotations

import json
import logging
import re
import sys
import time
from contextvars import ContextVar
from typing import Any

from app.core.config import Settings

# 请求上下文中的 request id；由 RequestContextMiddleware 写入。
request_id_var: ContextVar[str] = ContextVar("request_id", default="-")

# 命中这些片段（小写）的字段名/内容一律脱敏。
_SENSITIVE_KEYS = (
    "password",
    "passwd",
    "secret",
    "token",
    "api_key",
    "apikey",
    "authorization",
    "cookie",
    "private_key",
    "credential",
)
_REDACTED = "***"

# R0.3：日志输出兜底脱敏（覆盖 SQL 异常文本/SQL 参数/traceback 中可能出现的凭证形态）。
# 说明：SQLAlchemy 已配置 hide_parameters=True；这里再对最终渲染文本做二次防线，
# 防止异常消息、第三方库日志或缩进栈把 token/hash 带进日志。
_REDACTION_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # JWT（三段 base64url）
    (re.compile(r"eyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}"), "<redacted-jwt>"),
    # bcrypt hashes（$2a$/$2b$/$2y$）
    (re.compile(r"\$2[abxy]\$\d{2}\$[./A-Za-z0-9]{53}"), "<redacted-bcrypt>"),
    # Authorization header 值
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/-]+=*"), "Bearer <redacted>"),
    # JSON / Python dict 形态的敏感字段值
    (
        re.compile(
            r'(?i)("(?:password|passwd|token|access_token|refresh_token|refreshtoken|secret|api_key|authorization)"\s*:\s*")[^"]*(")'
        ),
        r"\1<redacted>\2",
    ),
    (
        re.compile(
            r"(?i)('(?:password|passwd|token|access_token|refresh_token|refreshtoken|secret|api_key|authorization)'\s*:\s*')[^']*(')"
        ),
        r"\1<redacted>\2",
    ),
)


def scrub_sensitive_text(text: str) -> str:
    """对任意日志文本做凭证形态脱敏（幂等、不记录原文）。"""
    if not text:
        return text
    cleaned = text
    for pattern, replacement in _REDACTION_PATTERNS:
        cleaned = pattern.sub(replacement, cleaned)
    return cleaned

_STANDARD_LOG_ATTRS = {
    "name", "msg", "args", "levelname", "levelno", "pathname", "filename",
    "module", "exc_info", "exc_text", "stack_info", "lineno", "funcName",
    "created", "msecs", "relativeCreated", "thread", "threadName",
    "processName", "process", "request_id", "taskName",
    # Formatter 自己会写入这两个属性，不能再当成额外字段重复输出
    "message", "asctime",
    # uvicorn 的内部字段：内容与 message 重复且带 ANSI 颜色码
    "color_message",
}


def is_sensitive_key(key: str) -> bool:
    lowered = key.lower()
    return any(marker in lowered for marker in _SENSITIVE_KEYS)


def sanitize_mapping(payload: dict[str, Any]) -> dict[str, Any]:
    """递归脱敏 dict：命中敏感 key 直接替换，嵌套 dict/list 继续处理。"""
    cleaned: dict[str, Any] = {}
    for key, value in payload.items():
        if is_sensitive_key(str(key)):
            cleaned[key] = _REDACTED
        elif isinstance(value, dict):
            cleaned[key] = sanitize_mapping(value)
        elif isinstance(value, (list, tuple)):
            cleaned[key] = [
                sanitize_mapping(item) if isinstance(item, dict) else item for item in value
            ]
        else:
            cleaned[key] = value
    return cleaned


class _RequestIdFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = request_id_var.get()
        return True


def _extras(record: logging.LogRecord) -> dict[str, Any]:
    raw = {
        key: value
        for key, value in record.__dict__.items()
        if key not in _STANDARD_LOG_ATTRS and not key.startswith("_")
    }
    return sanitize_mapping(raw) if raw else {}


class JsonFormatter(logging.Formatter):
    """单行 JSON 日志，便于后续接 Loki/ELK；字段固定，禁止输出密钥。"""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created))
            + f".{int(record.msecs):03d}Z",
            "level": record.levelname,
            "logger": record.name,
            "message": scrub_sensitive_text(record.getMessage()),
            "request_id": getattr(record, "request_id", "-"),
        }
        extras = _extras(record)
        if extras:
            payload["extra"] = extras
        if record.exc_info:
            payload["exception"] = scrub_sensitive_text(self.formatException(record.exc_info))
        return scrub_sensitive_text(json.dumps(payload, ensure_ascii=False, default=str))


class TextFormatter(logging.Formatter):
    """开发期可读格式：在行尾追加结构化字段，便于直接排障。"""

    def format(self, record: logging.LogRecord) -> str:
        record.request_id = getattr(record, "request_id", "-")
        base = super().format(record)
        extras = _extras(record)
        if extras:
            rendered = " ".join(f"{key}={value}" for key, value in extras.items())
            base = f"{base} {rendered}"
        # R0.3：最终渲染文本统一脱敏（含 traceback/SQL 参数）
        return scrub_sensitive_text(base)


def configure_logging(settings: Settings) -> None:
    """幂等配置根 logger；重复调用会替换 handler 而不是叠加。"""
    level = getattr(logging, settings.log_level.upper(), logging.INFO)
    root = logging.getLogger()
    root.setLevel(level)

    for handler in list(root.handlers):
        root.removeHandler(handler)

    handler = logging.StreamHandler(stream=sys.stdout)
    handler.setLevel(level)
    handler.addFilter(_RequestIdFilter())
    if settings.log_json:
        handler.setFormatter(JsonFormatter())
    else:
        handler.setFormatter(
            TextFormatter("%(asctime)s %(levelname)-8s [%(request_id)s] %(name)s: %(message)s")
        )
    root.addHandler(handler)

    # uvicorn 自身日志并入统一格式（不重复添加 handler）。
    # uvicorn.access 关闭：访问日志已由 RequestContextMiddleware 统一记录（含 request-id/耗时），
    # 否则每条请求会打印两遍。
    for name in ("uvicorn", "uvicorn.error"):
        logger = logging.getLogger(name)
        logger.handlers = []
        logger.propagate = True
        logger.setLevel(level)
    access_logger = logging.getLogger("uvicorn.access")
    access_logger.handlers = []
    access_logger.propagate = False


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(name)