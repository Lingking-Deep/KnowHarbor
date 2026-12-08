# -*- coding: utf-8 -*-
"""本地运行配置读取（供 scripts/ 下的自检与验收脚本共用）。

设计目标
--------
1. 仓库中**不出现任何真实凭据**（数据库口令、登录口令、JWT 密钥）。
2. 本机演示**无需改动即可继续运行**：若仓库根存在 `.env`（已被 .gitignore
   排除），其中的值会被自动加载。
3. 优先级：进程环境变量 > 根目录 `.env` > 本文件内的无凭据默认值。

用法
----
    from _local_config import DSN, EMAIL, PASSWORD, JWT_SECRET

注意
----
默认值刻意**不含口令**，因此在未配置 `.env` 的新机器上，脚本会明确报错并
提示如何补齐，而不是拿着一个假的密码去连库、给出误导性的“通过”。
"""
from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import quote

# scripts/ -> backend-python/ -> 仓库根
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
    """读取配置。

    优先级：根目录 `.env` > 进程环境变量 > default。

    为什么 `.env` 优先于环境变量：本机曾遗留机器级变量（如 KH_PG_DSN 指向
    另一套 knowharbor_verify 库），若让环境变量优先，脚本会静默连错库并给出
    看似正常的“通过”。项目自己的 `.env` 才是权威配置。
    """
    val = _FILE_ENV.get(key)
    if val is not None and val.strip():
        return val.strip()
    val = os.environ.get(key)
    if val is not None and val.strip():
        return val.strip()
    return default


# ---------------------------------------------------------------- 数据库
PG_HOST = get("KH_PG_HOST", "127.0.0.1")
PG_PORT = get("KH_PG_PORT", "5432")
PG_USER = get("KH_PG_USER", "postgres")
PG_PASSWORD = get("KH_PG_PASSWORD", "")  # 刻意无默认值
PG_DB = get("KH_PG_DB", "knowharbor_e2e")


def _build_dsn(scheme: str) -> str:
    auth = PG_USER
    if PG_PASSWORD:
        auth = f"{PG_USER}:{quote(PG_PASSWORD, safe='')}"
    return f"{scheme}://{auth}@{PG_HOST}:{PG_PORT}/{PG_DB}"


#: psycopg 直连用（scripts/ 里的自检脚本）
DSN = get("KH_PG_DSN", _build_dsn("postgresql"))
#: SQLAlchemy 异步用（与 PYBACKEND_DATABASE_URL 同值）
SA_DSN = get("PYBACKEND_DATABASE_URL", _build_dsn("postgresql+psycopg"))

# ---------------------------------------------------------------- 账号
EMAIL = get("KH_DEMO_EMAIL", "admin@knowharbor.local")
PASSWORD = get("KH_DEMO_PASSWORD", "")  # 刻意无默认值

# ---------------------------------------------------------------- 密钥
JWT_SECRET = get("PYBACKEND_JWT_SECRET", "")

# ---------------------------------------------------------------- 服务地址
BASE_A = get("KH_A_BASE", "http://127.0.0.1:8010")
BASE_B = get("KH_B_BASE", "http://127.0.0.1:8001")
BASE_NGINX = get("KH_NGINX_BASE", "http://127.0.0.1:8080")
BASE_FE = get("KH_FE_BASE", "http://127.0.0.1:5173")


def require(*values: tuple[str, str]) -> None:
    """缺关键配置时明确失败，避免“连不上但看起来像通过”的假绿。

    用法：require(("KH_PG_PASSWORD", PG_PASSWORD), ("KH_DEMO_PASSWORD", PASSWORD))
    """
    missing = [name for name, val in values if not val]
    if missing:
        raise SystemExit(
            "缺少必需配置："
            + ", ".join(missing)
            + f"\n请在 {ENV_FILE} 中补齐（可参考 .env.example），"
            + "或通过同名环境变量传入。"
        )
