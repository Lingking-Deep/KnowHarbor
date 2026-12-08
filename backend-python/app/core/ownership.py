"""Python / Go 职责划分的**唯一来源**。

`/api/v1/system/info` 直接返回这里的数据；`docs/OWNERSHIP.md` 从同一份清单维护。

状态含义：
- implemented_python : 已由 Python 实现并有测试覆盖
- planned_python     : 计划由 Python 实现（尚未实现）
- depends_on_go      : 当前仍由 Go 服务提供，Python 不重复实现
- not_implemented    : 两边都还没有（例如用户反馈）

阶段 3.2 重要说明：
认证能力已由 Python 实现并完成影子验证，但**生产流量仍走 Go**（nginx 未改动、未切流）。
因此状态标为 implemented_python，并在 note 中明确「未切流」。
"""

from __future__ import annotations

from typing import Literal, TypedDict

CapabilityStatus = Literal["implemented_python", "planned_python", "depends_on_go", "not_implemented"]


class Capability(TypedDict):
    key: str
    status: CapabilityStatus
    owner: Literal["python", "go", "none"]
    note: str


# 顺序即汇报顺序：先已实现，再计划，再依赖 Go。
CAPABILITIES: list[Capability] = [
    {
        "key": "system.health",
        "status": "implemented_python",
        "owner": "python",
        "note": "阶段 1：/api/v1/health（存活）与 /api/v1/health/ready（就绪，含 DB 只读探测）",
    },
    {
        "key": "system.info",
        "status": "implemented_python",
        "owner": "python",
        "note": "阶段 1：/api/v1/system/info，返回服务信息与职责清单",
    },
    {
        "key": "platform.config_logging_errors",
        "status": "implemented_python",
        "owner": "python",
        "note": "阶段 1：pydantic-settings 配置、结构化日志、统一响应信封/异常、request-id 链路",
    },
    {
        "key": "platform.database_readiness",
        "status": "implemented_python",
        "owner": "python",
        "note": "阶段 2：容器内已实测连接现网 PostgreSQL，只读 SELECT 1 + 版本/Schema/表结构读取；无任何写入/迁移",
    },
    {
        "key": "platform.redis_readiness",
        "status": "implemented_python",
        "owner": "python",
        "note": "阶段 2：容器内已实测 PING（只读），未执行任何写命令/队列操作",
    },
    {
        "key": "platform.upstream_readiness",
        "status": "implemented_python",
        "owner": "python",
        "note": "阶段 2：容器内经 Docker 网络只读探测 Go 服务 GET /health；业务调用仍走 Go",
    },
    {
        "key": "auth.login",
        "status": "implemented_python",
        "owner": "python",
        "note": "阶段 3.2：Python 已实现并完成 Go/Python 影子验证与集成测试；**未切流**，生产登录仍由 Go 处理",
    },
    {
        "key": "auth.token_validation",
        "status": "implemented_python",
        "owner": "python",
        "note": "阶段 3.2：JWT HS256 验签 + auth_tokens 吊销校验 + 类型隔离 + 用户状态；影子比对 50/50 决策一致；**未切流**",
    },
    {
        "key": "auth.refresh_logout",
        "status": "implemented_python",
        "owner": "python",
        "note": "阶段 3.2：refresh 一次性原子轮换（并发仅一次成功）与 logout 全量吊销；集成测试覆盖；**未切流**",
    },
    {
        "key": "auth.rate_limit",
        "status": "planned_python",
        "owner": "python",
        "note": "阶段 3.2 仅完成设计（按 IP+邮箱 Redis 令牌桶），**未实现、未启用**，Go 登录限流行为未改动",
    },
    {
        "key": "auth.users",
        "status": "depends_on_go",
        "owner": "go",
        "note": "注册/改密/JWT 签发等其余用户体系能力仍在 Go；Python 仅覆盖 3.2 的 6 个认证端点（未切流）",
    },
    {
        "key": "tenant.rbac",
        "status": "depends_on_go",
        "owner": "go",
        "note": "owner/admin/contributor/viewer 四角色与资源级守卫仍在 Go；Python 仅在认证端点内做兼容性角色解析（未切流）",
    },
    {
        "key": "knowledge.base",
        "status": "depends_on_go",
        "owner": "go",
        "note": "知识库 CRUD 与文档摄入仍在 Go；Python 计划阶段 3 接管 CRUD 子集",
    },
    {
        "key": "rag.retrieval",
        "status": "depends_on_go",
        "owner": "go",
        "note": "pgvector + pg_search 混合检索在 Go；Python 通过 HTTP 复用，不重写",
    },
    {
        "key": "rag.qa_sse",
        "status": "depends_on_go",
        "owner": "go",
        "note": "问答 SSE（event=message + response_type）由 Go 提供；Python 计划阶段 3 迁移",
    },
    {
        "key": "models.config",
        "status": "depends_on_go",
        "owner": "go",
        "note": "模型凭据由 Go 管理，AES-256-GCM(enc:v1:) 加密；Python 阶段 3 复刻解密",
    },
    {
        "key": "agent.hitl",
        "status": "depends_on_go",
        "owner": "go",
        "note": "ReAct Agent 与 HITL 挂起恢复在 Go；Python 阶段 9 新建独立 LangGraph 模块",
    },
    {
        "key": "embed.channel",
        "status": "depends_on_go",
        "owner": "go",
        "note": "Embed 页面/API/postMessage 已在 Go+前端实现；Overlay 阶段 7 只加宿主适配层",
    },
    {
        "key": "feedback",
        "status": "not_implemented",
        "owner": "none",
        "note": "上游无赞/踩反馈；阶段 8 新增 overlay_feedback 表与 API",
    },
    {
        "key": "overlay.retrieval_gate",
        "status": "planned_python",
        "owner": "python",
        "note": "阶段 4：Python 侧门控（命中数/rerank 复合分），复用 Go 检索结果",
    },
]