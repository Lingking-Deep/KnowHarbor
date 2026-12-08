"""应用配置。

设计要点：
1. 环境变量统一使用 `PYBACKEND_` 前缀，避免与 WeKnora 根 `.env` 的
   `APP_HOST` / `DB_*` 等变量冲突（原 Go 服务继续使用它们）。
2. **密码不拼进 URL**：本机实测 `DB_PASSWORD` / `REDIS_PASSWORD` 含 `@`、`#`，
   直接拼 URL 会解析失败。因此支持「离散字段」方式，由 SQLAlchemy `URL.create()`
   做转义；密码用 `SecretStr` 承载，repr/日志自动脱敏。
3. 所有敏感值只以布尔（是否配置）或 `***` 形式出现在日志中。
4. 数据库/Redis/Go 默认都未配置：`/health/ready` 如实返回 `not_configured`，
   不阻塞服务启动（宿主机开发模式）。
"""

from __future__ import annotations

from functools import lru_cache
from typing import Any, Literal
from urllib.parse import urlsplit, urlunsplit

from pydantic import AliasChoices, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


_JWT_SECRET_PLACEHOLDERS = frozenset({"weknora-jwt-secret", "CHANGE-ME-jwt-secret"})

# ---------------------------------------------------------------------------
# 13-C（OD-13 P0-3）：开关快照字段冻结清单（键名 == Settings 字段名，不改名/缩写）
# ---------------------------------------------------------------------------
# 清单由 13-C-01 审计确定后冻结，13-C-02 按此清单补齐可观测性；不得中途扩大。
SWITCH_SNAPSHOT_FIELDS: tuple[str, ...] = (
    # 服务/网关/缓存开关
    "debug",
    "docs_enabled",
    "redis_enabled",
    # 认证开关
    "auth_enabled",
    "auth_complex_password_enabled",
    "auth_rbac_enforced",
    # KB 写路径开关（create/update/delete/delete_native/member）
    "kb_create_enabled",
    "kb_update_enabled",
    "kb_delete_enabled",
    "kb_delete_native_enabled",
    "kb_member_enabled",
    # 监控端点开关
    "metrics_auth_enabled",
    "metrics_public_exposed",
)

# 13-D 契约字段（非开关，但必须可观测以便与 nginx geo 对齐核对）
METRICS_CONTRACT_FIELDS: tuple[str, ...] = (
    "metrics_bind_address",
    "metrics_allowed_networks",
)

# 派生布尔（13-C-02 明确要求：metrics_token 是否已设置，只显示布尔，绝不显示值）
DERIVED_SET_FLAGS: tuple[str, ...] = ("metrics_token_set",)


class Settings(BaseSettings):
    """进程级配置，全部可由 `PYBACKEND_*` 环境变量覆盖，也可读 `.env`。"""

    model_config = SettingsConfigDict(
        env_prefix="PYBACKEND_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # ---- 服务身份 ----
    app_name: str = "weknora-backend-python"
    app_version: str = "0.1.0"
    environment: Literal["dev", "test", "docker", "prod"] = "dev"
    debug: bool = False
    api_v1_prefix: str = "/api/v1"
    docs_enabled: bool = True

    # ---- 监听 ----
    host: str = "127.0.0.1"
    port: int = Field(default=8000, ge=1, le=65535)

    # ---- 日志 ----
    log_level: str = "INFO"
    log_json: bool = False

    # ---- PostgreSQL ----
    # 方式 A（推荐，容器内）：离散字段 —— 密码不进入 URL 字符串
    database_host: str = "postgres"
    database_port: int = Field(default=5432, ge=1, le=65535)
    database_user: str = "postgres"
    database_password: SecretStr | None = None
    database_name: str = "WeKnora"
    # 方式 B（可选覆盖）：完整连接串；与离散字段同时存在时以它为准
    database_url: str | None = None
    database_pool_size: int = Field(default=5, ge=1, le=100)
    database_max_overflow: int = Field(default=5, ge=0, le=100)
    database_connect_timeout: float = Field(default=5.0, gt=0, le=60)

    # ---- Redis ----
    redis_enabled: bool = False
    redis_host: str = "redis"
    redis_port: int = Field(default=6379, ge=1, le=65535)
    redis_db: int = Field(default=0, ge=0, le=15)
    redis_password: SecretStr | None = None
    redis_url: str | None = None
    redis_socket_timeout: float = Field(default=3.0, gt=0, le=30)

    # ---- 原 Go 服务（阶段 2 起使用；只读健康探测）----
    upstream_base_url: str | None = None
    upstream_timeout_seconds: float = Field(default=10.0, gt=0, le=300)

    # ---- 认证（阶段 3.2）----
    # auth_enabled=True 时才挂载 /api/v1/auth/*，并强制校验 JWT_SECRET。
    # 注意：JWT_SECRET 不使用 PYBACKEND_ 前缀（必须与契约共享同一环境变量），
    # 通过 validation_alias 读取，避免与其余配置混淆。
    auth_enabled: bool = False
    jwt_secret: SecretStr | None = Field(
        default=None,
        validation_alias=AliasChoices("JWT_SECRET", "PYBACKEND_JWT_SECRET"),
    )
    access_token_ttl_seconds: int = Field(default=24 * 3600, gt=0)
    refresh_token_ttl_seconds: int = Field(default=7 * 24 * 3600, gt=0)
    bcrypt_rounds: int = Field(default=10, ge=4, le=31)
    auth_registration_mode: str = "self_serve"
    auth_complex_password_enabled: bool = False
    auth_rbac_enforced: bool = True

    # ---- M2-08 第六阶段：KB 创建迁移开关（默认关闭）----
    # 开启时 Python 端点接管 POST /api/v1/knowledge-bases（含创建者 editor 授权）；
    # 关闭时 Python 对写方法 fail-closed 拒绝，由路由器/网关走 Go 创建路径（原行为）。
    # 每个操作独立开关，便于分批灰度与回滚；读取异常时安全失败（见 endpoint 判定）。
    kb_create_enabled: bool = False

    # ---- M2-08 第六阶段 B：KB 更新迁移开关（默认关闭，与创建开关完全独立）----
    # 开启时 Python 端点接管 PUT /api/v1/knowledge-bases/{id}（仅 PUT，不做 PATCH）；
    # 关闭时 Python 对更新写方法 fail-closed 拒绝（端点 404 "接口不存在"），
    # 更新流量由网关/nginx 继续走 Go 更新路径（原行为，无双写）。
    # 必须显式开启才生效；绝不随 kb_create_enabled 自动开启。
    kb_update_enabled: bool = False

    # ---- M2-08 第七阶段：KB 删除迁移开关（默认关闭，与创建/更新开关完全独立）----
    # A3 职责边界：Python 只做「入口 + JWT 身份 + 删除门禁 + 调用 Go + 错误映射 +
    # 审计」，软删/审计/关联数据清理/队列清扫/asynq 入队全部由 Go 端点完成。
    # 关闭时 DELETE 端点 fail-closed 404，不调用 Go、不写任何数据库记录，
    # 删除流量由网关继续走 Go（原行为，无双写）。
    # 必须显式开启才生效；绝不随 kb_create_enabled / kb_update_enabled 自动开启。
    kb_delete_enabled: bool = False

    # ---- M2-08 工作包 E：KB 删除原生 Python 化开关（默认关闭，与 A3 开关完全独立）----
    # 开启时 DELETE /knowledge-bases/{id} 由 Python 原生执行删除链：
    #   快照 -> 软删 -> 审计 -> shares/data_sources 清理 -> kb:delete 入队（py 队列）
    #   -> 异步任务软删 chunks/knowledges/wiki（对齐契约 ProcessKBDelete）。
    # 因此本开关与 kb_delete_enabled（A3：Python 门禁 + Go 执行）**互斥**：
    #   两者同为 true 时端点报 500（配置冲突，fail-closed 拒绝服务），
    #   禁止同时开启造成双重删除。
    # 默认 false：删除流量由网关继续走 Go（原行为，无双写）。
    kb_delete_native_enabled: bool = False

    # ---- M2-08 第七阶段：Go 删除端点专用服务凭证（服务端专用，禁止外泄）----
    # 方案 A（负责人已批准）：独立 tenant-scope API Key，
    # FullAccess=false、Capabilities=["manage_kbs"]、KnowledgeBaseIDs 为受限白名单
    # （禁止空数组 —— 空 allow-list 在 Go 语义中等价全租户）。
    # 安全约束：
    #   - 只从服务端环境变量 PYBACKEND_GO_KB_DELETE_API_KEY 读取；
    #   - 绝不出现在 API 响应、普通日志、异常堆栈、健康检查或配置诊断输出中；
    #   - 未配置时删除端点 fail-closed，绝不退化为无凭证调用。
    go_kb_delete_api_key: SecretStr | None = None
    # 审计用标识：契约侧 API Key 的 ID/名称（非秘密值）。缺省时审计不记录该字段。
    go_kb_delete_key_id: str | None = None
    # 可选双保险：显式发送 X-Tenant-ID。tenant key 本身已锁定租户，配置错误会得到
    # Go 403（fail-closed）。缺省不发送该 header。
    go_kb_delete_tenant_id: int | None = None

    # ---- M2-08 第八阶段：KB 成员管理迁移开关（默认关闭，与创建/更新/删除完全独立）----
    # 开启时 Python 端点接管 /api/v1/knowledge-bases/{id}/members 三个方法：
    #   GET    列表（可见性由 authorize_kb_for_members 决定，不额外要求 manager）
    #   POST   授予/更新角色（Owner 或 KB manager；response 201）
    #   DELETE 撤销（软删，幂等；response 200 {"success":true,"message":...}）
    # 关闭时三个方法 fail-closed 404，不读写任何 kb_members 行，
    # 成员流量由网关继续走 Go（原行为，无双写）。
    # 必须显式开启才生效；绝不随 kb_create_enabled / kb_update_enabled /
    # kb_delete_enabled 自动开启。
    kb_member_enabled: bool = False

    # ---- CORS（默认关闭；生产经 nginx 同源访问，无需放宽）----
    cors_allow_origins: list[str] = Field(default_factory=list)

    # ---- M2-08 批次 1 分项 C / 13-D：顶层 /metrics 安全契约 ----
    # ① 监听地址：/metrics 只允许在**内网/回环**地址上对外提供（绝不 0.0.0.0 公网）；
    #    应用侧另有 uvicorn 绑定约束（隔离 compose 不映射公网端口）。
    # ② 允许访问 /metrics 的客户端网段（Nginx allow/deny 之外的**第二道防线**）：
    #    默认仅回环 + 私有网段；公网来源 -> 404（不返回指标内容）。
    # ③ 可选 Token 门禁（默认关闭）：开启后须携带 Bearer <metrics_token>，否则 401。
    metrics_auth_enabled: bool = False
    metrics_token: str | None = None
    metrics_bind_address: str = "127.0.0.1"
    # 显式声明"公网暴露"开关：恒为 False；若被误设为 True，启动 fail-fast 拒绝
    # （防止有人为了排障临时放开公网取数）。
    metrics_public_exposed: bool = False
    metrics_allowed_networks: list[str] = Field(
        default_factory=lambda: ["127.0.0.1/32", "::1/128", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"]
    )

    @field_validator("metrics_token", mode="before")
    @classmethod
    def _empty_metrics_token_to_none(cls, value: Any) -> Any:
        if value is None or value == "":
            return None
        return value

    @field_validator("cors_allow_origins", "metrics_allowed_networks", mode="before")
    @classmethod
    def _split_csv(cls, value: Any) -> Any:
        """允许 `a,b,c` 形式的环境变量（pydantic-settings 对 list[str] 需 JSON）。"""
        if isinstance(value, str) and value.strip() and not value.strip().startswith("["):
            return [part.strip() for part in value.split(",") if part.strip()]
        return value

    @field_validator("log_level")
    @classmethod
    def _normalize_log_level(cls, value: str) -> str:
        normalized = value.strip().upper()
        allowed = {"CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG"}
        if normalized not in allowed:
            raise ValueError(f"log_level must be one of {sorted(allowed)}")
        return normalized

    @field_validator("api_v1_prefix")
    @classmethod
    def _normalize_prefix(cls, value: str) -> str:
        prefix = "/" + value.strip().strip("/")
        if prefix == "/":
            raise ValueError("api_v1_prefix must not be empty")
        return prefix

    @field_validator("database_password", "redis_password", "go_kb_delete_api_key", mode="before")
    @classmethod
    def _empty_password_to_none(cls, value: Any) -> Any:
        if value is None or value == "":
            return None
        return value

    # ---- 配置判定 ----
    @property
    def database_configured(self) -> bool:
        return bool(self.database_url) or self.database_password is not None

    @property
    def redis_configured(self) -> bool:
        return bool(self.redis_url) or self.redis_enabled or self.redis_password is not None

    @property
    def queue_enabled(self) -> bool:
        """异步队列（arq/Redis）是否真的可用。

        用于决定"删除要排队"还是"就地同步删除"：队列关闭时入队的任务永远不会被消费，
        文档会停在 `parse_status='deleting'` 且文件残留（用户实测报障）。
        """
        return self.redis_configured

    @property
    def upstream_configured(self) -> bool:
        return bool(self.upstream_base_url)

    # ---- 第七阶段：Go 删除凭证判定（绝不返回明文给非调用方）----
    @property
    def go_kb_delete_api_key_value(self) -> str | None:
        """仅供删除客户端取用；调用方必须保证不写入日志/响应。"""
        if self.go_kb_delete_api_key is None:
            return None
        return self.go_kb_delete_api_key.get_secret_value()

    @property
    def go_kb_delete_configured(self) -> bool:
        """凭证 + 目标地址都已配置才视为可用（缺失 -> fail-closed）。"""
        return bool(self.go_kb_delete_api_key_value) and bool(self.upstream_base_url)

    # ---- 认证配置校验 ----
    # 与契约`getJwtSecret()` 一致：空值/占位值不可用。区别是 Go 会随机兜底，
    # Python 必须 fail-fast —— 否则两个服务签发的 token 互不兼容。
    @property
    def jwt_secret_value(self) -> str | None:
        return self.jwt_secret.get_secret_value() if self.jwt_secret is not None else None

    @property
    def auth_ready(self) -> bool:
        secret = self.jwt_secret_value
        return bool(secret) and secret.strip() not in _JWT_SECRET_PLACEHOLDERS

    def require_auth_ready(self) -> None:
        """auth_enabled 时调用；缺失/占位 JWT_SECRET 直接拒绝启动。"""
        if not self.auth_enabled:
            return
        if not self.jwt_secret_value:
            raise RuntimeError(
                "PYBACKEND_AUTH_ENABLED=true 但 JWT_SECRET 未配置；"
                "认证模块拒绝启动（不能使用随机兜底密钥，否则与契约服务 token 不兼容）"
            )
        if self.jwt_secret_value.strip() in _JWT_SECRET_PLACEHOLDERS:
            raise RuntimeError(
                "JWT_SECRET 仍是占位值，认证模块拒绝启动；请配置与契约服务相同的真实密钥"
            )

    # ---- 13-C：开关快照（启动日志 / 排障接口共用的单一数据源）----
    def switch_snapshot(self) -> dict[str, Any]:
        """冻结清单上的全部开关与 13-D 契约字段（键名 == Settings 字段名）。

        - 只含开关取值、绑定地址与网段白名单；
        - 敏感项只以派生布尔出现（`metrics_token_set`），绝不含 token/密码/密钥值。
        """
        snapshot: dict[str, Any] = {}
        for name in SWITCH_SNAPSHOT_FIELDS:
            snapshot[name] = getattr(self, name)
        for name in METRICS_CONTRACT_FIELDS:
            value = getattr(self, name)
            snapshot[name] = list(value) if isinstance(value, list) else value
        snapshot["metrics_token_set"] = self.metrics_token is not None
        return snapshot

    def switch_snapshot_line(self) -> str:
        """把开关快照渲染成单行 `key=value`（供启动日志直接输出）。

        为什么需要这一行：结构化 extra 里的 dict 会被
        `app.core.logging.sanitize_mapping` 按「敏感词根」（password / secret /
        token / api_key …）**整键替换为 *** **，导致
        `auth_complex_password_enabled`、`metrics_token_set` 这类开关在日志里
        读不出真假（开关名本身含敏感词根，而非值敏感）。

        本行只输出布尔 / 绑定地址 / 网段，均为**非秘密值**，不含任何凭证，
        因此不需要也不应被脱敏；同时键名与 `Settings` 字段名逐字一致。
        """
        parts = []
        for name, value in self.switch_snapshot().items():
            if isinstance(value, bool):
                rendered = "true" if value else "false"
            elif isinstance(value, (list, tuple)):
                rendered = "[" + ",".join(str(item) for item in value) + "]"
            else:
                rendered = str(value)
            parts.append(f"{name}={rendered}")
        return " ".join(parts)

    # ---- 脱敏 ----
    @staticmethod
    def mask_url(url: str | None) -> str | None:
        """把 URL 中的密码替换为 ***，用于日志与展示。"""
        if not url:
            return url
        parts = urlsplit(url)
        if not parts.password:
            return url
        userinfo = parts.username or ""
        host = parts.hostname or ""
        netloc = f"{userinfo}:***@{host}"
        if parts.port:
            netloc += f":{parts.port}"
        return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))

    def masked_summary(self) -> dict[str, Any]:
        """启动日志/排障用的安全摘要：只含“是否配置”与“开关取值”，绝不含明文密码。

        13-C（OD-13 P0-3）：本方法是**开关状态可观测性的唯一数据源**。启动日志
        （`app.main` 的 `service starting` 记录）以及任何复用本摘要的接口，都能看到
        `Settings` 的**全部**开关字段，且键名与 `Settings` 字段名逐字一致
        （不改名、不缩写）：`debug`、`docs_enabled`、`redis_enabled`、`auth_enabled`、
        `auth_complex_password_enabled`、`auth_rbac_enforced`、`kb_*_enabled`（5 个）、
        `metrics_auth_enabled`、`metrics_public_exposed`，以及 13-D 契约字段
        `metrics_bind_address` / `metrics_allowed_networks`。

        敏感值（数据库/Redis 密码、JWT 密钥、Go API Key、metrics token）只以
        「是否设置」布尔出现（`*_set`），绝不输出明文。
        """
        return {
            "app_name": self.app_name,
            "app_version": self.app_version,
            "environment": self.environment,
            "debug": self.debug,
            "host": self.host,
            "port": self.port,
            "log_level": self.log_level,
            "log_json": self.log_json,
            "docs_enabled": self.docs_enabled,
            "database": {
                "configured": self.database_configured,
                "via": "url" if self.database_url else ("components" if self.database_password else "none"),
                "host": self.database_host,
                "port": self.database_port,
                "user": self.database_user,
                "name": self.database_name,
                "password_set": self.database_password is not None,
                "url": self.mask_url(self.database_url),
            },
            "redis": {
                "configured": self.redis_configured,
                # 13-C：开关使用 Settings 规范字段名（原缩写 "enabled" 已改为 redis_enabled）
                "redis_enabled": self.redis_enabled,
                "host": self.redis_host,
                "port": self.redis_port,
                "db": self.redis_db,
                "password_set": self.redis_password is not None,
                "url": self.mask_url(self.redis_url),
            },
            "upstream": {
                "configured": self.upstream_configured,
                "base_url": self.upstream_base_url,
                # 第七阶段：只报告「是否配置」与 Key ID（非秘密值），绝不输出 Key 值
                # 13-C：开关与敏感项均使用 Settings 规范字段名（*=已设置布尔）
                "kb_delete": {
                    "kb_delete_enabled": self.kb_delete_enabled,
                    "go_kb_delete_configured": self.go_kb_delete_configured,
                    "go_kb_delete_api_key_set": self.go_kb_delete_api_key is not None,
                    "go_kb_delete_key_id": self.go_kb_delete_key_id,
                    "go_kb_delete_tenant_id": self.go_kb_delete_tenant_id,
                },
            },
            # M2-08 第八阶段：KB 写路径开关快照（只报开关，不报任何凭证）
            # 13-C（OD-13 P0-3）：字段名 == Settings 字段名（kb_*_enabled），
            # 字段全集 == 配置定义全集（create/update/delete/delete_native/member），
            # 差集为空，否则开关状态不可判读。
            "kb_switches": {
                "kb_create_enabled": self.kb_create_enabled,
                "kb_update_enabled": self.kb_update_enabled,
                "kb_delete_enabled": self.kb_delete_enabled,
                "kb_delete_native_enabled": self.kb_delete_native_enabled,
                "kb_member_enabled": self.kb_member_enabled,
            },
            # 13-D（OD-13 P0-4）：监控端点安全契约的可观测字段
            # 只报开关/绑定/网段，**绝不报 token 值**（只有 metrics_token_set 布尔）。
            "metrics": {
                "metrics_auth_enabled": self.metrics_auth_enabled,
                "metrics_token_set": self.metrics_token is not None,
                "metrics_bind_address": self.metrics_bind_address,
                "metrics_public_exposed": self.metrics_public_exposed,
                # 13-C-02：网段白名单必须可见（13-D 契约的第二道防线，需可与 nginx geo 核对）
                "metrics_allowed_networks": list(self.metrics_allowed_networks),
            },
            "auth": {
                # 13-C：认证侧开关补齐（原仅 "enabled" 一项且为缩写）
                "auth_enabled": self.auth_enabled,
                "auth_complex_password_enabled": self.auth_complex_password_enabled,
                "auth_rbac_enforced": self.auth_rbac_enforced,
                "jwt_secret_set": self.jwt_secret is not None,
                "access_ttl_seconds": self.access_token_ttl_seconds,
                "refresh_ttl_seconds": self.refresh_token_ttl_seconds,
                "bcrypt_rounds": self.bcrypt_rounds,
            },
        }


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """进程级单例；测试可用 `Settings(_env_file=None, ...)` 自行构造。"""
    return Settings()