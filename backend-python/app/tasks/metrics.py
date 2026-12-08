"""B2b 任务指标（Prometheus 文本格式，零外部依赖）。

不引入 prometheus-client 依赖（避免新增监控组件），直接输出
Prometheus 兼容的 text/plain 0.0.4 格式，由现有 Prometheus 抓取端点采集。

指标（对齐任务书 §5.6）：
- 计数器：入队 / 成功 / 失败 / 重试 / 死信 / 过期回收；
- 仪表盘：队列长度、RUNNING、过期 RUNNING、积压（由台账动态计算）；
- 直方图：任务执行耗时（固定分桶）。
"""

from __future__ import annotations

import time
from collections import defaultdict
from typing import Any


class TaskMetrics:
    """进程级任务指标注册表（计数器 + 直方图；性能护栏使用）。"""

    def __init__(self) -> None:
        self._counters: dict[str, float] = defaultdict(float)
        # 固定分桶耗时直方图（秒）
        self._buckets = [0.05, 0.1, 0.5, 1, 5, 10, 30, 60, 300, 1800]
        self._histogram: dict[str, list[int]] = {}
        self._histogram_sum: dict[str, float] = defaultdict(float)
        self._histogram_count: dict[str, int] = defaultdict(int)

    def inc(self, name: str, value: float = 1.0) -> None:
        self._counters[name] += value

    def observe_duration(self, name: str, seconds: float) -> None:
        h = self._histogram.setdefault(name, [0] * (len(self._buckets) + 1))
        for i, bound in enumerate(self._buckets):
            if seconds <= bound:
                h[i] += 1
                break
        else:
            h[-1] += 1
        self._histogram_sum[name] += seconds
        self._histogram_count[name] += 1

    def render(self, *, gauges: dict[str, float] | None = None) -> str:
        """输出 Prometheus text/plain 0.0.4。

        `gauges` 为运行时动态值（队列长度/RUNNING/积压等，由调用方从台账+Redis 计算）。
        """
        lines: list[str] = []
        for name, value in sorted(self._counters.items()):
            lines.append(f"# TYPE {name} counter")
            lines.append(f"{name} {_fmt(value)}")
        for name, value in sorted((gauges or {}).items()):
            lines.append(f"# TYPE {name} gauge")
            lines.append(f"{name} {_fmt(value)}")
        for name, h in sorted(self._histogram.items()):
            lines.append(f"# TYPE {name} histogram")
            suffix_box = f"{name}_bucket"
            cum = 0
            for i, bound in enumerate(self._buckets):
                cum += h[i]
                lines.append(f'{suffix_box}{{le="{bound}"}} {cum}')
            cum += h[-1]
            lines.append(f'{suffix_box}{{le="+Inf"}} {cum}')
            lines.append(f"{name}_sum {_fmt(self._histogram_sum[name])}")
            lines.append(f"{name}_count {self._histogram_count[name]}")
        return "\n".join(lines) + "\n"


def _fmt(v: float) -> str:
    if float(v).is_integer():
        return str(int(v))
    return f"{v:.6f}"


# 进程级单例
METRICS = TaskMetrics()