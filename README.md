# KnowHarbor（知港）· 法律行业版

面向律所 / 企业法务的 AI 知识工作台。8 个业务模块 + 1 套设置中心，
覆盖「资料入库 → 语义检索 → 问答引用 → 合同审查 → 文书起草 → 案件管理」完整闭环。

> 本仓库为毕业设计演示版本，定位为本机单环境运行，不含生产部署配置。

---

## 一、功能模块

| 模块 | 作用 |
|---|---|
| 工作总览 | 一屏掌握 8 个模块的关键进展 |
| 智能合同 | 上传 → 解析 → 条款切分 → 逐条审查 → 风险分级 → 审查报告 |
| 法律检索 | 法规 / 案例 / 观点 / 法讯 / 行政 / 检察文书 统一检索 |
| 文书起草 | 案件事实 + 已核验依据 → 生成可编辑初稿 → 导出 / 归档 |
| 案件管理 | 案件信息、时间线、关联材料 |
| 知识收集 | 资料上传、解析入库、处理状态 |
| 知识空间 | 按业务类型组织资料、控制访问范围 |
| 智能问答 | 基于知识空间提问，流式回答 + 可回溯引用 |

设置中心：账户 / 空间 / 模型 / 模型目录 / 向量数据库引擎 / 解析引擎 / 存储引擎 / 系统设置 / 平台 API Key。

---

## 二、技术栈

| 层 | 选型 |
|---|---|
| 后端 A（知识底座 + 问答 + 检索） | Python 3.11 + FastAPI + SQLAlchemy (async) |
| 后端 B（合同 / 文书 / 案件 / 总览） | Python 3.11 + FastAPI |
| 前端 | Vue 3 + TypeScript + Vite + Pinia |
| 数据库 | PostgreSQL（A）· SQLite（B） |
| 向量 | `chunks.embedding` 存 jsonb + 应用层 numpy 余弦（未使用 pgvector） |
| 反向代理 | nginx（Windows 便携版） |
| Embedding | 本机 Ollama `bge-m3`（1024 维） |
| 文档解析 | Python 解析服务（docx / pdf / txt / md） |

---

## 三、目录结构

```
backend-python/     后端 A：认证 / 空间 / 知识库 / 文档 / 检索 / 问答 / 设置
backend-b/          后端 B：合同审查 / 文书起草 / 案件 / 总览
frontend-vue/       前端（Vue 3 + Vite）
nginx-isolated/     nginx 路由配置（可执行文件不入库）
docs/               接口契约与字段口径
CONTRACT_40_OPS.md  40 操作接口契约速查表
FIELD_TABLE.md      三方统一字段表
```

---

## 四、运行架构

```
浏览器
  │
  ▼
nginx :8080
  ├── /api/v1/qa/ask                              → A :8010（SSE 关缓冲）
  ├── /api/v1/(contracts|drafts|cases|overview/b) → B :8001
  └── /api/                                       → A :8010
前端 dev :5173（Vite，代理到 nginx :8080）
```

---

## 五、快速开始

### 1. 准备依赖

- Python 3.11、Node.js 18+、PostgreSQL 15+、nginx（便携版即可）
- 可选：Ollama 并拉取 `bge-m3`（用于本地 embedding）
- 可选：DashScope API Key（合同审查 / 文书生成的远程模型；无 Key 时回落到本地规则引擎）

```bash
# 后端 A
cd backend-python
python -m venv .venv
.venv/Scripts/pip install -r requirements.txt

# 后端 B
cd ../backend-b
pip install -r requirements.txt

# 前端
cd ../frontend-vue
npm install
```

### 2. 配置本机凭据

仓库**不包含任何密码、密钥或 API Key**。首次运行需准备本地文件（均已被 `.gitignore` 排除）：

```bash
# 仓库根：供启动脚本与自检脚本读取
cp .env.example .env
cp local.env.cmd.example local.env.cmd

# 前端：登录页演示提示
cp frontend-vue/.env.example frontend-vue/.env.development
```

按注释填入本机真实值。关键项：

| 变量 | 说明 |
|---|---|
| `KH_PG_PASSWORD` | PostgreSQL 口令 |
| `PYBACKEND_JWT_SECRET` | JWT 签名密钥，**至少 32 字符**，A 与 B 必须一致 |
| `KH_DEMO_PASSWORD` | 演示账号口令 |
| `KH_NGINX_DIR` / `KH_NPM_CMD` | 本机 nginx 与 npm 路径 |
| `KH_OLLAMA_MODELS` | 本机有多个模型库时，固定含 `bge-m3` 的那个 |
| `DASHSCOPE_API_KEY` | 可选，建议用系统环境变量注入 |

> 未配置 `PYBACKEND_JWT_SECRET` 时，后端 B 的鉴权 **fail-closed**（受保护请求一律 401），
> 不会使用任何内置默认密钥放行。

### 3. 启动

```bash
# Windows：一条命令拉起 A / B / nginx / 前端
start_all.cmd
```

或分别启动：

```bash
cd backend-python && .venv/Scripts/python.exe run_a.py                    # :8010
cd backend-b      && python -m uvicorn app.main:app --port 8001           # :8001
nginx -p <nginx目录>/bin/ -c <nginx目录>/nginx-demo.conf                  # :8080
cd frontend-vue   && npm run dev                                         # :5173
```

访问 <http://127.0.0.1:5173>（8080 只代理 `/api`，不直接作为入口）。

### 4. 自检

```bash
cd backend-python
.venv/Scripts/python.exe scripts/preflight.py                 # 演示前自检（8 项）
.venv/Scripts/python.exe scripts/acceptance.py --full         # 全量门禁（12 项）
.venv/Scripts/python.exe scripts/business_assertions.py       # 业务断言（29 项）
```

这些脚本的数据库与账号信息均从 `.env` 读取；缺少必需项时会明确报错，
而不是带着假口令去连库、给出误导性的「通过」。

---

## 六、演示数据

演示语料（案件卷宗、法规原文）与运行时数据（SQLite 库、上传附件）**不入库**，
需自行准备后通过「知识收集」上传，或用后端 B 的 `KH_SEED_DEMO_DATA=true` 灌入内置演示数据。

---

## 七、已知限制

| 项 | 现状 |
|---|---|
| 文件下载 | 未实现：`GET /api/v1/permissions/files/{id}/download` 依赖的遗留表为空，实测恒 404。现状以「查看原文」（文档元信息 + 命中片段）替代 |
| 向量存储 | 未使用 pgvector（安装需管理员权限）。当前规模下应用层余弦延迟可接受，数据激增时可平滑迁移 |
| 异步队列 | 未部署 Redis：核心链路全部为请求内同步 `await`；删除类操作走同步降级 |
| 远程模型 | 无 DashScope Key 时，合同审查与文书生成回落到本地确定性规则，不伪造模型输出 |

---

## 八、接口契约

- `CONTRACT_40_OPS.md` —— 40 个操作的速查表（A 侧知识底座 + B 侧业务）
- `FIELD_TABLE.md` —— 前端、后端、契约三方的唯一字段口径
- `backend-b/openapi/` —— 冻结的 OpenAPI 片段

---

## 九、安全说明

- 仓库内不含数据库口令、登录口令、JWT 密钥、任何第三方 API Key。
- 真实凭据只存在于本机 `.env` / `local.env.cmd` / `.env.development`，均被 `.gitignore` 排除。
- 若曾误提交过真实密钥，请先在服务端吊销并轮换，再重写 Git 历史。
