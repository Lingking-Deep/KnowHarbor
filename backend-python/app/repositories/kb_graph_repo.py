"""图库客户端与 namespace 清理（M2-08 批次 1 分项 B：OD-3 Graph 清理）。

对齐 契约侧契约：
- `数据类型契约:44-56` —— `NameSpace{KnowledgeBase, Knowledge}`，
  `Labels()` 返回非空 label 列表；
- `internal/application/repository/retriever/neo4j/repository.go` —— `Label(namespace)`
  以 `:` 连接 labels；`DelGraph` 先删关系再删节点，均以 `kg: $knowledge_id` 限定；
- `契约定义:1263-1271` —— 删除 KB 时为每个
  knowledge 构造 `NameSpace{KB, Knowledge}` 并调用 `DelGraph`。

与 契约层的差异（本批必须显式登记）：
1. **不依赖 APOC**：Go 用 `apoc.periodic.iterate` 批量；本实现在驱动侧循环
   `MATCH ... WITH n LIMIT $batch DETACH DELETE n`，语义等价（同样"先关系后节点"
   等价于 DETACH DELETE、同样按 `kg` 与 label 双重限定），但隔离环境无需 APOC 插件。
2. **双重边界**（任务书 §5.1「两个 namespace」）：除逐 knowledge 的
   `NameSpace{KB, Knowledge}` 外，追加一次 KB 级 label 扫描
   `NameSpace{KB, ""}`，清掉只挂 KB label 的残留节点；两步都只在**当前 KB 的
   label** 内生效，绝不触及其它 KB。

未配置图库（engine 为空 / 驱动未安装 / 客户端不可用）时：调用方必须记
`skipped(graph_not_configured)`，不得冒充 `done`（§5.2 步骤 3）。
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from app.core.logging import get_logger

logger = get_logger(__name__)

# 未配置跳过码（§5.2 步骤 3 / B-T2）
GRAPH_SKIP_REASON_NOT_CONFIGURED = "graph_not_configured"

# 批量大小（对齐契约 apoc batchSize: 1000）
GRAPH_DELETE_BATCH = 1000

# 环境变量名（config.py 不在分项 B 允许路径内，故此处独立读取；
# 若后续 13-C/其他批次把图库开关接入 Settings，则优先取 Settings 属性）
ENV_ENGINE = "PYBACKEND_GRAPH_DATABASE_ENGINE"
ENV_URI = "PYBACKEND_NEO4J_URI"
ENV_USER = "PYBACKEND_NEO4J_USER"
ENV_PASSWORD = "PYBACKEND_NEO4J_PASSWORD"
ENV_DATABASE = "PYBACKEND_NEO4J_DATABASE"


@dataclass(frozen=True)
class GraphSettings:
    """图库连接配置（engine 非空即视为"已配置"）。"""

    engine: str
    uri: str
    user: str
    password: str
    database: str = ""


def graph_settings(settings: Any | None = None) -> GraphSettings | None:
    """解析图库配置；未配置返回 None（调用方据此记 skipped）。

    优先读 Settings 属性（若将来接入），否则读环境变量。engine 为空/缺失
    → 未配置。
    """
    def pick(attr: str, env: str, default: str = "") -> str:
        if settings is not None:
            val = getattr(settings, attr, None)
            if val:
                return str(val)
        return os.environ.get(env, default) or default

    engine = pick("graph_database_engine", ENV_ENGINE).strip().lower()
    if not engine:
        return None
    return GraphSettings(
        engine=engine,
        uri=pick("neo4j_uri", ENV_URI),
        user=pick("neo4j_user", ENV_USER),
        password=pick("neo4j_password", ENV_PASSWORD),
        database=pick("neo4j_database", ENV_DATABASE),
    )


def namespace_labels(kb_id: str, knowledge_id: str | None = None) -> list[str]:
    """对齐契约 NameSpace.Labels()：非空 label 列表（KB 在前，Knowledge 在后）。"""
    labels: list[str] = []
    if kb_id:
        labels.append(kb_id)
    if knowledge_id:
        labels.append(knowledge_id)
    return labels


def namespace_label(kb_id: str, knowledge_id: str | None = None) -> str:
    """对齐契约 Label()：labels 以 `:` 连接，逐段加反引号转义。"""
    return ":".join(f"`{lab}`" for lab in namespace_labels(kb_id, knowledge_id))


@runtime_checkable
class GraphClient(Protocol):
    """图库客户端契约（del_namespaces 等价 Go DelGraph）。"""

    async def del_namespaces(
        self, *, kb_id: str, knowledge_ids: list[str]
    ) -> "DelGraphResult": ...

    async def count_nodes(
        self, *, kb_id: str, knowledge_id: str | None = None
    ) -> int: ...

    async def list_namespaces(self) -> dict[str, int]: ...

    async def close(self) -> None: ...


@dataclass
class DelGraphResult:
    """一次 DelGraph 的结果（台账 nodes_deleted 口径）。"""

    nodes_deleted: int = 0
    knowledge_namespaces: int = 0
    kb_namespace_nodes: int = 0


class Neo4jGraphClient:
    """Neo4j 实现（驱动惰性导入；未安装驱动视为不可用 -> skipped）。"""

    def __init__(self, cfg: GraphSettings) -> None:
        self._cfg = cfg
        self._driver: Any | None = None

    @classmethod
    def available(cls) -> bool:
        """驱动是否可用（不建连）。"""
        try:
            import neo4j  # noqa: F401
        except Exception:  # noqa: BLE001
            return False
        return True

    def _ensure_driver(self) -> Any:
        if self._driver is not None:
            return self._driver
        from neo4j import AsyncGraphDatabase  # 惰性导入

        auth = (self._cfg.user, self._cfg.password) if self._cfg.user else None
        self._driver = AsyncGraphDatabase.driver(self._cfg.uri, auth=auth)
        return self._driver

    async def _run(self, cypher: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        driver = self._ensure_driver()
        database = self._cfg.database or None
        async with driver.session(database=database) as session:
            result = await session.run(cypher, params)
            return [dict(record) async for record in result]

    async def count_nodes(
        self, *, kb_id: str, knowledge_id: str | None = None
    ) -> int:
        """按 namespace 计数节点（B-T1/B-T6 的 Cypher 断言口径）。"""
        label = namespace_label(kb_id, knowledge_id)
        if knowledge_id:
            cypher = f"MATCH (n:{label} {{kg: $kid}}) RETURN count(n) AS n"
            rows = await self._run(cypher, {"kid": knowledge_id})
        else:
            cypher = f"MATCH (n:{label}) RETURN count(n) AS n"
            rows = await self._run(cypher, {})
        return int(rows[0]["n"]) if rows else 0

    async def list_namespaces(self) -> dict[str, int]:
        """全库 namespace 清单（label 集合 -> 节点数），用于跨 KB 隔离前后对比。"""
        rows = await self._run(
            "MATCH (n) UNWIND labels(n) AS lab "
            "WITH lab, count(*) AS c "
            "WHERE lab STARTS WITH $prefix OR lab = $prefix "
            "RETURN lab AS label, c AS count ORDER BY lab",
            {"prefix": ""},
        )
        return {str(r["label"]): int(r["count"]) for r in rows}

    async def _delete_scoped(
        self, label: str, params: dict[str, Any], *, scope_clause: str
    ) -> int:
        """循环批量 DETACH DELETE（APOC-free，语义等价 契约层的 periodic.iterate）。

        scope_clause 必须显式限定 label 与 `kg`，杜绝全库删除。
        """
        total = 0
        while True:
            cypher = (
                f"MATCH (n:{label} {scope_clause}) "
                "WITH n LIMIT $batch DETACH DELETE n RETURN count(n) AS deleted"
            )
            rows = await self._run(cypher, {**params, "batch": GRAPH_DELETE_BATCH})
            deleted = int(rows[0]["deleted"]) if rows else 0
            total += deleted
            if deleted < GRAPH_DELETE_BATCH:
                break
        return total

    async def del_namespaces(
        self, *, kb_id: str, knowledge_ids: list[str]
    ) -> DelGraphResult:
        """等价 Go DelGraph：逐 knowledge namespace + KB 级残留扫描。

        严格边界：所有语句的 label 都源自 `kb_id`（及可选 knowledge_id），
        `kg` 必须等于对应 knowledge id；不会匹配任何其它 KB 的 label。
        """
        out = DelGraphResult()
        for kid in knowledge_ids:
            label = namespace_label(kb_id, kid)
            out.nodes_deleted += await self._delete_scoped(
                label, {"kid": kid}, scope_clause="{kg: $kid}"
            )
            out.knowledge_namespaces += 1
        # KB 级 namespace（NameSpace{KB, ""}）：清掉只挂 KB label 的残留节点
        label = namespace_label(kb_id)
        out.kb_namespace_nodes = await self._delete_scoped(
            label, {}, scope_clause=""
        )
        out.nodes_deleted += out.kb_namespace_nodes
        logger.info(
            "graph del_namespaces done",
            extra={
                "kb_id": kb_id,
                "knowledge_namespaces": out.knowledge_namespaces,
                "nodes_deleted": out.nodes_deleted,
                "kb_namespace_nodes": out.kb_namespace_nodes,
            },
        )
        return out

    async def close(self) -> None:
        if self._driver is not None:
            await self._driver.close()
            self._driver = None


def build_graph_client(settings: Any | None = None) -> GraphClient | None:
    """构造图库客户端；未配置或驱动不可用返回 None（调用方记 skipped）。"""
    cfg = graph_settings(settings)
    if cfg is None:
        return None
    if cfg.engine not in {"neo4j", "neo4j5", "graph"}:
        logger.warning(
            "graph engine unsupported (treated as not configured)",
            extra={"engine": cfg.engine},
        )
        return None
    if not cfg.uri:
        return None
    if not Neo4jGraphClient.available():
        logger.warning(
            "neo4j driver not installed (treated as not configured)",
            extra={"engine": cfg.engine},
        )
        return None
    return Neo4jGraphClient(cfg)


__all__ = [
    "GRAPH_SKIP_REASON_NOT_CONFIGURED",
    "GRAPH_DELETE_BATCH",
    "DelGraphResult",
    "GraphClient",
    "GraphSettings",
    "Neo4jGraphClient",
    "build_graph_client",
    "graph_settings",
    "namespace_label",
    "namespace_labels",
]