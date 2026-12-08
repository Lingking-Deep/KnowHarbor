# -*- coding: utf-8 -*-
"""灌入 5 个真实可用的模型（SETTINGS_FULL_TASK §9 T1）。

为什么需要
----------
`models` 表原来是空的，设置页「模型配置 / 默认配置」因此全是空壳。
本脚本按 DashScope（OpenAI 兼容模式）灌 4 类共 5 条记录，并把默认值写进
`settings.defaults`，让页面一进去就有真实数据、问答也有默认模型可用。

幂等
----
每条模型用固定 id（`m_xxx`）+ `ON CONFLICT (id) DO NOTHING`，重复执行不会重复插入、
也不会覆盖你在界面上的修改。

用法
----
    cd D:\\知港系统\\backend-python
    .venv\\Scripts\\python.exe scripts\\seed_models.py
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

if sys.platform == "win32":
    # psycopg 3 异步模式不支持 Windows 默认的 ProactorEventLoop
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from sqlalchemy import text  # noqa: E402
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine  # noqa: E402
from _local_config import SA_DSN  # noqa: E402

from app.services import settings_store as store  # noqa: E402

DASHSCOPE_BASE = "https://dashscope.aliyuncs.com/compatible-mode/v1"

# (id, 上游模型 ID, 显示名, 类型, 厂商, 额外参数)
MODELS: list[tuple[str, str, str, str, str, dict]] = [
    ("m_qwen_plus", "qwen-plus", "通义千问 Plus", "chat", "dashscope", {}),
    ("m_qwen_max", "qwen-max", "通义千问 Max", "chat", "dashscope", {}),
    (
        "m_text_embedding_v3",
        "text-embedding-v3",
        "文本向量 v3（1024 维）",
        "embedding",
        "dashscope",
        {"dim": 1024, "embedding_parameters": {"dimensions": 1024}},
    ),
    ("m_gte_rerank", "gte-rerank-v2", "GTE 重排 v2", "rerank", "dashscope", {}),
    ("m_qwen_vl_plus", "qwen-vl-plus", "通义千问 VL Plus（视觉）", "vision", "dashscope", {}),
]

DEFAULT_IDS = {
    "chat": "m_qwen_plus",
    "embedding": "m_text_embedding_v3",
    "rerank": "m_gte_rerank",
    "vision": "m_qwen_vl_plus",
}


async def main() -> None:
    url = os.environ.get("PYBACKEND_DATABASE_URL") or SA_DSN
    engine = create_async_engine(url, future=True)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    async with maker() as session:
        await store.ensure_schema(session)

        tenant_id = int(
            (await session.execute(text("SELECT id FROM tenants ORDER BY id LIMIT 1"))).scalar_one()
        )

        for model_id, name, display_name, model_type, provider, extra in MODELS:
            params = {"provider": provider, "base_url": DASHSCOPE_BASE, **extra}
            await session.execute(
                text(
                    "INSERT INTO models (id, tenant_id, name, display_name, type, source, description, "
                    "  parameters, is_default, status, is_builtin) "
                    "VALUES (:id, :tid, :name, :display, :type, 'remote', :desc, "
                    "  cast(:params as jsonb), :is_default, 'active', false) "
                    "ON CONFLICT (id) DO NOTHING"
                ),
                {
                    "id": model_id,
                    "tid": tenant_id,
                    "name": name,
                    "display": display_name,
                    "type": model_type,
                    "desc": f"{display_name}（{provider}）",
                    "params": json.dumps(params, ensure_ascii=False),
                    "is_default": DEFAULT_IDS.get(model_type) == model_id,
                },
            )

        # 默认值：只在还没有配置过时写入，避免覆盖界面上的选择
        current = await store.read_json(session, store.KEY_DEFAULTS, {})
        if not isinstance(current, dict) or not current.get("chat"):
            parser = await store.default_parser(session)
            await store.write_json(
                session,
                store.KEY_DEFAULTS,
                {
                    "chat": DEFAULT_IDS["chat"],
                    "embedding": DEFAULT_IDS["embedding"],
                    "rerank": DEFAULT_IDS["rerank"],
                    "vision": DEFAULT_IDS["vision"],
                    "parser": parser["id"] if parser else None,
                },
            )
        await session.commit()

        rows = (
            await session.execute(
                text("SELECT type, name FROM models WHERE tenant_id = :t AND deleted_at IS NULL ORDER BY type, name"),
                {"t": tenant_id},
            )
        ).all()
        print(f"[OK] tenant={tenant_id} models={len(rows)}")
        for row in rows:
            print(f"     {row[0]:<10} {row[1]}")

    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
