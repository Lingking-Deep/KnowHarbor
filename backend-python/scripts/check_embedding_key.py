# -*- coding: utf-8 -*-
"""密钥预检（WORKBUDDY_NEXT_R2 T1.5）。

用途：在回填之前先确认「密钥可用 + 真的返回 1024 维」，避免回填完才发现全是 None。
通过标准：`available= True`、`got= list`、`dim= 1024`。

用法：
    cd D:\\知港系统\\backend-python
    set DASHSCOPE_API_KEY=...        （或由调用方注入机器级变量）
    .venv\\Scripts\\python.exe scripts\\check_embedding_key.py
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services import embedding_service  # noqa: E402


def main() -> int:
    probe = "合同一方违约时应当承担什么责任"
    vectors = asyncio.run(embedding_service.embed_texts([probe], dim=1024))
    first = vectors[0] if vectors else None
    print("available=", embedding_service.available())
    print("model=", embedding_service.DEFAULT_MODEL, "base_url=", embedding_service.base_url())
    print("got=", type(first).__name__, "dim=", len(first) if first else 0)
    if first is None:
        print("[FAIL] 向量为 None：密钥或接口不可用，回填不执行")
        return 1
    if len(first) != 1024:
        print(f"[FAIL] 维度不是 1024（实际 {len(first)}），检查 model/dimensions 参数")
        return 1
    print("[PASS] 密钥可用且维度为 1024")
    return 0


if __name__ == "__main__":
    sys.exit(main())
