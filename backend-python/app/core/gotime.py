"""与契约`time.Time` JSON 编码逐字符对齐的时间序列化。

## 为什么需要这个模块

契约层的 `encoding/json` 对 `time.Time` 用的是 RFC3339Nano：

    t.Format("2006-01-02T15:04:05.999999999Z07:00")

两个细节都容易漏掉，且都会造成前端 DTO 校验失败或时间显示错乱：

### 1. 时区偏移量取进程本地时区，不是 UTC

本部署的 Go 容器 `TZ=Asia/Shanghai`（实测 `date` → `CST`），
因此 `+08:00` 而非 `Z`。PostgreSQL 侧 `TimeZone` 是 `Etc/UTC`，
但驱动返回的是带偏移的 `time.Time`，JSON 编码保留该偏移 —— 所以最终
输出的是数据库会话时区对应的偏移量 `+08:00`（驱动按 `time.Local` 装载）。

Python 侧 psycopg 对 `timestamptz` 返回的是 UTC 感知 datetime，
`.isoformat()` 得到 `...+00:00`。若直接换成 `Z`，与契约就差了 8 小时
的**表示**（同一时刻，但字符串不同），前端按字符串比较/展示会出错。

### 2. 小数秒的尾随零必须裁掉

契约层的 `.999999999` 是"裁掉尾部零"的格式助记符：

    12:00:00.123400  →  "12:00:00.1234"
    12:00:00.120000  →  "12:00:00.12"
    12:00:00.000000  →  "12:00:00"      （小数点一起消失）

Python 的 `isoformat()` 则固定输出 6 位（微秒）：

    12:00:00.123400  →  "12:00:00.123400"     ← 多了两个 0

实测差异示例（同一行数据）：
    Go: 2026-11-29T17:53:38.85716+08:00
    Py: 2026-11-29T09:53:38.857160Z

### 3. `timestamp without time zone` 列要补偏移量

`storage_backends.created_at` 等列是 `timestamp without time zone`，
psycopg 返回 naive datetime。这类值在 契约侧由驱动按 `time.Local` 装载，
同样带 `+08:00`。naive 值必须显式标记为本地时区后再格式化，
不能当成 UTC（否则同样差 8 小时）。

## 用法

    from app.core.gotime import go_time

    go_time(row["created_at"])     # -> "2026-11-29T17:53:38.85716+08:00"
    go_time(None)                  # -> None

该函数是**纯函数**、无状态、可单测，不依赖 FastAPI 或数据库。
"""

from __future__ import annotations

import datetime as dt
from typing import Any

__all__ = ["go_time", "GO_TIME_LAYOUT"]

# 契约层的 RFC3339Nano 布局（仅用于文档说明；Python 侧手工实现）
GO_TIME_LAYOUT = "2006-01-02T15:04:05.999999999Z07:00"

# 本地时区：Go 进程的 time.Local 由 TZ 环境变量决定。
# 这里用 datetime 的本地时区语义（astimezone 无参 → 系统本地时区），
# 与容器内的 TZ=Asia/Shanghai 一致。
_LOCAL_TZ = dt.datetime.now().astimezone().tzinfo


def _format_offset(offset: dt.timedelta) -> str:
    """把 timedelta 偏移格式化为 `+08:00` / `-05:30` / `Z`。

    Go 对零偏移输出 `Z`（RFC3339Nano 的 `Z07:00` 中 `Z` 表示 UTC）。
    """
    total = int(offset.total_seconds())
    if total == 0:
        return "Z"
    sign = "+" if total > 0 else "-"
    total = abs(total)
    hours, remainder = divmod(total, 3600)
    minutes = remainder // 60
    return f"{sign}{hours:02d}:{minutes:02d}"


def _trim_fraction(microsecond: int) -> str:
    """复刻契约 .999999999：裁掉尾随零；全为零则连小数点一起省略。

    Python 只有微秒精度（6 位），因此只需处理 6 位尾随零。
    """
    if microsecond == 0:
        return ""
    frac = f"{microsecond:06d}".rstrip("0")
    return f".{frac}" if frac else ""


def go_time(value: Any) -> str | None:
    """把 datetime 序列化为 Go 风格 RFC3339Nano 字符串。

    - naive datetime → 视为本地时区（对应 `timestamp without time zone` 列）
    - aware datetime → 转换到本地时区后输出带偏移的字符串
    - 非 datetime（如字符串）→ 原样 `str()`，不猜测格式
    """
    if value is None:
        return None
    if not isinstance(value, dt.datetime):
        return str(value)

    moment = value
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=_LOCAL_TZ)
    moment = moment.astimezone(_LOCAL_TZ)

    return (
        f"{moment.year:04d}-{moment.month:02d}-{moment.day:02d}"
        f"T{moment.hour:02d}:{moment.minute:02d}:{moment.second:02d}"
        f"{_trim_fraction(moment.microsecond)}"
        f"{_format_offset(moment.utcoffset() or dt.timedelta(0))}"
    )
