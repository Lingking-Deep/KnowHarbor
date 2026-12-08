# -*- coding: utf-8 -*-
"""本地运行配置读取（供 backend-b/scripts/ 下的自检脚本共用）。

与 backend-python/scripts/_local_config.py 同源同语义：
仓库中不出现任何真实凭据；本机演示靠仓库根 `.env`（已被 .gitignore 排除）
继续零改动运行。

优先级：根目录 `.env` > 进程环境变量 > 无凭据默认值。

说明：`.env` 优先于环境变量，是为了避免本机遗留的机器级变量（例如指向
另一套数据库的 KH_PG_DSN）让脚本静默连错库、给出看似正常的“通过”。
"""
from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import quote

# scripts/ -> backend-b/ -> 仓库根
ROOT = Path(__file__).resolve().parents[2]
ENV_FILE = ROOT / ".env"


def _load_env_file() -> dict[str, str]:
    """极简 .env 解析：KEY=VALUE，忽略注释与空行，不做变量展开。"""
    values: dict[str, str] = {}
    if not ENV_FILE.is_file():
        return values
    try:
        for raw in ENV_FILE.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key:
                values[key] = val
    except OSError:
        pass
    return values


_FILE_ENV = _load_env_file()


def get(key: str, default: str = "") -> str:
    """.env 文件优先，其次进程环境变量，最后 default。"""
    val = _FILE_ENV.get(key)
    if val is not None and val.strip():
        return val.strip()
    val = os.environ.get(key)
    if val is not None and val.strip():
        return val.strip()
    return default


# ---------------------------------------------------------------- 账号
EMAIL = get("KH_DEMO_EMAIL", "admin@knowharbor.local")
PASSWORD = get("KH_DEMO_PASSWORD", "")  # 刻意无默认值

# ---------------------------------------------------------------- 密钥
# B 侧读取 KH_JWT_SECRET；根 .env 中以 PYBACKEND_JWT_SECRET 存档，两者等价。
JWT_SECRET = get("KH_JWT_SECRET") or get("PYBACKEND_JWT_SECRET", "")

# ---------------------------------------------------------------- 数据库
PG_HOST = get("KH_PG_HOST", "127.0.0.1")
PG_PORT = get("KH_PG_PORT", "5432")
PG_USER = get("KH_PG_USER", "postgres")
PG_PASSWORD = get("KH_PG_PASSWORD", "")
PG_DB = get("KH_PG_DB", "knowharbor_e2e")


def _build_dsn(scheme: str) -> str:
    auth = PG_USER
    if PG_PASSWORD:
        auth = f"{PG_USER}:{quote(PG_PASSWORD, safe='')}"
    return f"{scheme}://{auth}@{PG_HOST}:{PG_PORT}/{PG_DB}"


DSN = get("KH_PG_DSN", _build_dsn("postgresql"))
SA_DSN = get("PYBACKEND_DATABASE_URL", _build_dsn("postgresql+psycopg"))

# ---------------------------------------------------------------- 服务地址
BASE_A = get("KH_A_BASE", "http://127.0.0.1:8010")
BASE_B = get("KH_B_BASE", "http://127.0.0.1:8001")
BASE_NGINX = get("KH_NGINX_BASE", "http://127.0.0.1:8080")
BASE_FE = get("KH_FE_BASE", "http://127.0.0.1:5173")

#: 后端 B 的 SQLite 库
B_DB = ROOT / "backend-b" / "data" / "knowharbor_b.db"


def require(*values: tuple[str, str]) -> None:
    """缺关键配置时明确失败，避免“连不上但看起来像通过”的假绿。"""
    missing = [name for name, val in values if not val]
    if missing:
        raise SystemExit(
            "缺少必需配置："
            + ", ".join(missing)
            + f"\n请在 {ENV_FILE} 中补齐（可参考 .env.example），"
            + "或通过同名环境变量传入。"
        )
