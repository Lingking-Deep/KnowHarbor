# -*- coding: utf-8 -*-
"""后端 A（backend-python）Windows 启动入口。

为什么需要这个文件：
    psycopg 3 的异步模式在 Windows 上**不支持 ProactorEventLoop**，
    而 Python 3.8+ 在 Windows 默认就是 Proactor。
    直接 `uvicorn app.main:app` 会让所有数据库操作抛
    InterfaceError: Psycopg cannot use the 'ProactorEventLoop' to run in async mode.

本入口在创建事件循环前把策略切换为 Selector，其余完全走 uvicorn 标准流程。

用法：
    .venv\\Scripts\\python.exe run_a.py
"""

from __future__ import annotations

import asyncio
import sys

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

import uvicorn  # noqa: E402  （必须在设置 policy 之后导入）


def main() -> None:
    config = uvicorn.Config(
        "app.main:app",
        host="127.0.0.1",
        port=8010,
        loop="asyncio",
        reload=False,
    )
    server = uvicorn.Server(config)
    asyncio.run(server.serve())


if __name__ == "__main__":
    main()