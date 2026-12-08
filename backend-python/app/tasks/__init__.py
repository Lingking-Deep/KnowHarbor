"""B2b 异步任务基础设施包。

导出对外接口；业务任务 handler 在 functions 模块注册。

导入策略（M2-08 第 8 批修正）：
- 包级 `__init__` **只**导入无外部运行时依赖的模块（models / repository /
  service / states / metrics），供 Alembic 迁移、脚本与单元测试安全导入；
- `worker` / `functions` 依赖 `arq`，改为按需显式导入
  （`from app.tasks.worker import WorkerSettings`），不在包初始化时加载。
  否则 `import app.tasks.models` 会连带加载 arq，导致「只想读模型」的
  迁移环境在没有 arq 的镜像里直接 ImportError。
"""

from __future__ import annotations

from app.tasks.metrics import METRICS, TaskMetrics
from app.tasks.models import PyTaskRun
from app.tasks.repository import TaskRepository
from app.tasks.service import (
    PermanentFailure,
    RetryableFailure,
    TaskService,
    build_idempotency_key,
    register_task,
)
from app.tasks.states import TaskStatus

__all__ = [
    "PyTaskRun",
    "TaskRepository",
    "TaskService",
    "TaskStatus",
    "TaskMetrics",
    "METRICS",
    "PermanentFailure",
    "RetryableFailure",
    "build_idempotency_key",
    "register_task",
]
