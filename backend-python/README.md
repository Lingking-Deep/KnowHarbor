# 后端 A · 知识底座（FastAPI）

KnowHarbor 的知识底座服务：认证、空间、成员、知识库、文档解析与分片、向量检索、
流式问答与引用回溯、设置中心。

- 端口：`8010`（入口 `run_a.py`）
- 规模：115 个源文件 / 约 30,000 行 / 40 个端点模块 / 175 个路由
- 运行时**不含 Go**：历史上由 Go 承担的职责已全部由 Python 原生实现

---

## 1. 职责范围

| 域 | 能力 |
|---|---|
| 认证 | 登录、令牌签发与刷新、RBAC（owner / editor / viewer） |
| 空间 | 空间 CRUD、成员管理、访问范围控制 |
| 知识库 | 知识库 CRUD、文档归属、软删除与原生删除链路 |
| 文档 | 上传（docx / pdf / txt / md）→ 解析 → 500 字/重叠 100 分片 → 向量化 |
| 检索 | `POST /api/v1/retrieval/search`：全量候选 + 应用层 numpy 余弦 |
| 问答 | `POST /api/v1/qa/ask`：检索 → 上下文 → SSE 流式 → 引用 → 完成 |
| 引用 | `GET /api/v1/qa/{id}/citations`：可回溯到具体文档与分片 |
| 设置 | 常规 / 账户 / 成员 / 模型 / 解析引擎 / 存储引擎 / 系统设置 |

---

## 2. 目录结构

```
backend-python/
├── app/
│   ├── main.py                  # create_app() + uvicorn 入口
│   ├── core/                    # 配置、日志与脱敏、异常、响应信封、中间件
│   ├── api/v1/endpoints/        # 40 个端点模块
│   ├── db/                      # SQLAlchemy 2.x 基类与 AsyncSession
│   ├── models/                  # ORM 模型
│   ├── repositories/            # 数据访问层
│   ├── schemas/                 # 请求 / 响应模型
│   ├── services/                # 业务逻辑（解析、分片、向量化、设置存储等）
│   ├── rag/                     # 检索与召回
│   ├── clients/                 # 外部服务客户端（模型、解析）
│   ├── middleware/              # request-id、访问日志
│   └── utils/
├── migrations/                  # Alembic
├── scripts/                     # 自检、验收、数据维护脚本
├── run_a.py                     # 启动入口（:8010）
└── requirements.txt
```

---

## 3. 关键实现取舍

| 项 | 现状 | 原因 |
|---|---|---|
| 向量存储 | `chunks.embedding` 存 **jsonb** + 应用层 numpy 余弦 | pgvector 扩展安装需管理员权限；当前规模下延迟可接受，数据激增时可平滑迁移 |
| 异步队列 | **未启用 Redis**（`PYBACKEND_REDIS_ENABLED=false`） | 核心链路全部为请求内同步 `await`；删除类操作走同步降级（响应标 `mode:"sync"`） |
| Embedding | 本机 Ollama `bge-m3`（1024 维） | 免外网、低延迟；云端模型作为可切换项登记在同一张 `models` 表 |
| 事件循环 | 显式使用 `WindowsSelectorEventLoopPolicy` | psycopg3 异步在 Windows 默认的 Proactor 循环下不可用 |
| 密钥 | `SecretStr` + 占位符黑名单 | 未配置或仍为占位值时拒绝启动，不使用内置默认密钥 |

---

## 4. 快速开始

```bash
cd backend-python

# 1) 创建虚拟环境
python -m venv .venv

# 2) 安装依赖
.venv/Scripts/python.exe -m pip install -r requirements.txt

# 3) 配置本机凭据（仓库根 .env，参考 .env.example）
#    必需：PYBACKEND_DATABASE_URL、PYBACKEND_JWT_SECRET

# 4) 启动（:8010）
.venv/Scripts/python.exe run_a.py
```

常用地址：

| 用途 | 地址 |
|---|---|
| Swagger UI | <http://127.0.0.1:8010/docs> |
| 存活检查 | <http://127.0.0.1:8010/health> |

---

## 5. 自检与验收脚本

```bash
.venv/Scripts/python.exe scripts/preflight.py            # 演示前自检（8 项）
.venv/Scripts/python.exe scripts/acceptance.py --full    # 全量门禁（12 项）
.venv/Scripts/python.exe scripts/business_assertions.py  # 业务断言（29 项）
.venv/Scripts/python.exe scripts/backfill_embeddings.py  # 补算缺失向量
```

所有脚本的数据库与账号信息从仓库根 `.env` 读取（见 `scripts/_local_config.py`）。
缺少必需配置时会明确报错退出，而不是带着假口令连库、给出误导性的「通过」。

---

## 6. 接口契约

- `../CONTRACT_40_OPS.md` —— 全项目 40 个操作速查表
- `../FIELD_TABLE.md` —— 前端、后端、契约三方的唯一字段口径
