"""后端 B 参考实现配置（对齐合并契约 v2：40 操作 / 33 路径里的 B 侧 15 路径 20 方法）。

全部环境变量沿用 `KH_` 前缀，与后端 A 保持一致：

- `KH_B_PORT`（默认 8001）、`KH_B_HOST`
- `KH_B_DB_PATH`（默认 `data/knowharbor_b.db`，SQLite / aiosqlite）
- `KH_B_STORAGE_DIR`（默认 `data/storage`，本机文件存储）
- `KH_A_BASE`（默认 `http://127.0.0.1:8010`）——归档到空间时调用 A 的接收接口
- `KH_JWT_SECRET`（默认与 A 的 `.env.example` 演示密钥一致）——B **不签发**令牌，
  只验证 A 签发的 Bearer JWT（HS256）

演示口径：整个包拷贝即可运行，不依赖 PostgreSQL / Redis / 外网。
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

PACKAGE_ROOT = Path(__file__).resolve().parent.parent

# JWT 密钥不再内置默认值：仓库中不出现任何可用的签名密钥。
# 通过 KH_JWT_SECRET（主）/ KH_JWT_SECRET_EXTRA（逗号分隔的额外可接受密钥，
# 例如后端 A 使用的另一把）由 local.env.cmd / .env 注入。
# 未配置时本服务无法验签，鉴权中间件会 fail-closed 拒绝全部受保护请求，
# 而不是拿一把公开的“默认密钥”放行。
DEFAULT_JWT_SECRET = ""
A_DEFAULT_JWT_SECRET = ""


class Settings(BaseSettings):
    """运行配置（`KH_*` 环境变量覆盖，`.env` 可选）。"""

    model_config = SettingsConfigDict(
        env_prefix="KH_", env_file=".env", extra="ignore", case_sensitive=False
    )

    # ---- 服务 ----
    app_name: str = "knowharbor-backend-b"
    app_version: str = "1.0.0-demo"
    environment: str = "demo"
    api_prefix: str = "/api/v1"
    docs_enabled: bool = True
    b_host: str = "127.0.0.1"
    b_port: int = 8001

    # ---- 存储 ----
    b_db_path: str = "data/knowharbor_b.db"
    b_storage_dir: str = "data/storage"
    max_upload_bytes: int = 20 * 1024 * 1024

    # 留空 = 用 SQLite；设置 postgresql+asyncpg://... 则切到 PostgreSQL（建表读 sql/pg_ddl.sql）
    database_url: str = ""

    # ---- 认证（只验签，不签发；身份以本包 users 表为准）----
    auth_enabled: bool = True
    jwt_secret: str = DEFAULT_JWT_SECRET
    jwt_secret_extra: str = A_DEFAULT_JWT_SECRET
    jwt_algorithm: str = "HS256"

    # ---- 与 A 的归档交接 ----
    a_base: str = "http://127.0.0.1:8010"
    a_timeout_seconds: float = 10.0

    # ---- 合同审查（可选远程模型；无 Key/失败时规则兜底）----
    # auto：有 Key 走 DashScope，无 Key 走规则；dashscope：强制远程；rules：强制规则
    model_provider: str = "auto"
    dashscope_api_key: str = ""
    dashscope_base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    review_model: str = "deepseek-v4.1-flash-1017"
    request_timeout_seconds: float = 30.0

    # ---- 跨域（前端 dev server 直连）----
    cors_origins: list[str] = ["http://localhost:5173", "http://127.0.0.1:5173"]

    # ---- 演示数据 ----
    seed_demo_data: bool = True
    demo_tenant_id: int = 1

    @property
    def resolved_db_path(self) -> Path:
        p = Path(self.b_db_path)
        return p if p.is_absolute() else PACKAGE_ROOT / p

    @property
    def resolved_storage_dir(self) -> Path:
        p = Path(self.b_storage_dir)
        return p if p.is_absolute() else PACKAGE_ROOT / p

    @property
    def accepted_secrets(self) -> list[str]:
        """可接受的验签密钥（首个为正式密钥，其余为演示兼容项）。"""
        secrets = [self.jwt_secret.strip()] if self.jwt_secret.strip() else []
        for raw in (self.jwt_secret_extra or "").split(","):
            value = raw.strip()
            if value and value not in secrets:
                secrets.append(value)
        return secrets

    @property
    def active_review_provider(self) -> str:
        """合同审查实际提供方：dashscope / rules（无 Key 或显式 rules）。"""
        if self.model_provider == "rules":
            return "rules"
        if self.model_provider == "dashscope":
            return "dashscope" if self.dashscope_api_key.strip() else "rules"
        return "dashscope" if self.dashscope_api_key.strip() else "rules"

    def masked_summary(self) -> dict[str, object]:
        """可直接写日志的配置摘要（绝不输出密钥）。"""
        return {
            "app": self.app_name,
            "version": self.app_version,
            "env": self.environment,
            "port": self.b_port,
            "db": str(self.resolved_db_path),
            "storage": str(self.resolved_storage_dir),
            "a_base": self.a_base,
            "auth_enabled": self.auth_enabled,
            "secret_count": len(self.accepted_secrets),
        }


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


__all__ = [
    "A_DEFAULT_JWT_SECRET",
    "DEFAULT_JWT_SECRET",
    "PACKAGE_ROOT",
    "Settings",
    "get_settings",
]
