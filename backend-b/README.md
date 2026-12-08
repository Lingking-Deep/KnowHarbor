# 后端 B 参考实现（KnowHarbor 知港 Demo · 合同 / 文书 / 案件）

毕业设计演示项目的后端 B：**16 条路径 / 21 个方法**（B-01 ~ B-21，合同 6 / 文书 7 / 案件 7 / 总览 1），
严格对齐 41 冻结契约 `openapi/openapi_41_frozen.yaml`（41 操作 / 34 路径，v2 信封；B 侧 21 方法 / 16 路径）。
live A 合并稿若被追加其它操作，不影响本包 41/21 口径。
合同审查可选 DashScope 单次调用（无 Key/失败时规则兜底）；聚合与 B-21 总览为真值。

交付包可在任意 Windows 机器上"拷贝即可运行"：FastAPI + SQLite（aiosqlite）+ 本地文件存储，
默认不依赖 PostgreSQL / Redis；合同审查可选 DashScope（需 Key/外网，失败自动规则兜底）。
B 侧**不签发令牌**，只验证后端 A 签发的 Bearer JWT。

---

## 1. 30 秒启动

```powershell
cd backend-b

# 1) 建虚拟环境（演示机已有共用 venv 时可直接用它，见下）
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt

# 2) 启动（默认端口 8001）
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8001

# 3) 打开文档
#    http://127.0.0.1:8001/docs
```

演示机上已存在共用 venv 时，可直接：

```powershell
D:\知港系统\backend-python\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8001
```

首次启动会自动建表（9 张表）并灌入演示数据（幂等，重启不重复）：

| 数据 | 内容 |
| --- | --- |
| 用户 | 与 A 的演示账号同 id / 同邮箱：`admin@knowharbor.local`(owner,1) `lawyer@knowharbor.local`(editor,2) `viewer@knowharbor.local`(viewer,3) |
| 合同 | 1 份「设备采购合同（演示）.txt」，含 **4 条风险条款**（违约金 / 解除 / 付款 / 保密），风险等级 high |
| 文书 | 1 份「民事起诉状（张某诉某贸易公司）」，已生成框架（status=generated） |
| 案件 | 1 个「张某诉某贸易公司买卖合同纠纷（（2026）粤0106民初128号）」，含 **2 条时间线 + 1 条材料** |

登录由 **A** 负责（B 无登录接口）：

```powershell
$login = Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8010/api/v1/auth/login `
  -ContentType 'application/json' -Body '{"email":"<演示账号>","password":"<演示口令>"}'
$token = $login.data.access_token

Invoke-RestMethod -Uri http://127.0.0.1:8001/api/v1/contracts -Headers @{ Authorization = "Bearer $token" }
```

> 演示账号与口令由本机 `local.env.cmd` / `.env` 提供（`KH_DEMO_EMAIL` / `KH_DEMO_PASSWORD`），仓库内不含任何凭据。

---

## 2. 环境变量

全部沿用 `KH_` 前缀（`.env` 可选，`KH_*` 环境变量优先）。

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `KH_B_HOST` | `127.0.0.1` | 监听地址 |
| `KH_B_PORT` | `8001` | 端口（uvicorn 的 `--port` 为准，此值仅用于 `/health` 展示与脚本 |
| `KH_B_DB_PATH` | `data/knowharbor_b.db` | SQLite 路径（相对路径按包根解析） |
| `KH_B_STORAGE_DIR` | `data/storage` | 本地文件存储（上传的合同原文） |
| `KH_A_BASE` | `http://127.0.0.1:8010` | **归档到空间时必须可达**：B 调用 A 的 `POST /spaces/{id}/documents` |
| `KH_JWT_SECRET` | **无默认值（必填）** | 与 A 共享的 HS256 验签密钥（**必须与 A 一致**），至少 32 字符 |
| `KH_JWT_SECRET_EXTRA` | 空 | 可选：额外可接受的密钥（逗号分隔），用于兼容 A 使用另一把密钥的场景 |
| `KH_AUTH_ENABLED` | `true` | 关掉仅用于排障（不要用于演示） |
| `KH_SEED_DEMO_DATA` | `true` | 是否灌演示数据 |
| `KH_DOCS_ENABLED` | `true` | `/docs`、`/redoc` |
| `KH_CORS_ORIGINS` | `["http://localhost:5173","http://127.0.0.1:5173"]` | 前端 dev server 直连 |
| `KH_MAX_UPLOAD_BYTES` | `20971520` | 单文件上限（超出 → 422） |
| `KH_A_TIMEOUT_SECONDS` | `10` | 调 A 的超时（超时 → 504 / 1009） |
| `KH_MODEL_PROVIDER` | `auto` | 合同审查：auto / dashscope / rules；无 Key 或失败时规则兜底 |
| `KH_DASHSCOPE_API_KEY` | 空 | 可选：真实 Key 仅由系统环境或本机 `.env` 提供，不入仓库 |
| `KH_DASHSCOPE_BASE_URL` | DashScope compatible-mode | 远程审查端点 |
| `KH_REVIEW_MODEL` | `deepseek-v4.1-flash-1017` | 合同审查与文书生成模型 |
| `KH_REQUEST_TIMEOUT_SECONDS` | `30` | 远程审查超时；超时回退规则 |

> 密钥联动：A 与 B 必须使用同一个 `KH_JWT_SECRET`，由本机 `local.env.cmd` / `.env` 注入。
> 仓库不提供任何可用密钥；未配置时 B 的鉴权 **fail-closed**（受保护请求一律 401），
> 不会用公开的默认值放行。

---

## 3. 目录

```
backend-b/
├─ app/
│  ├─ main.py            # 应用工厂 create_app（挂中间件、异常处理、路由）
│  ├─ settings.py        # KH_* 配置
│  ├─ errors.py          # 1000-1010 错误码 + v2 信封 + 全局异常处理
│  ├─ middleware.py      # X-Request-ID + 认证门禁（A 的 JWT → 查 users 表）
│  ├─ security.py        # 只验签不签发（HS256，claims 与 D1 一致）
│  ├─ deps.py            # Principal / require_write（viewer 有读无写）
│  ├─ db.py              # SQLite 9 张表 + 通用查询封装
│  ├─ schemas.py         # 请求/响应模型（字段名对齐 openapi.yaml）
│  ├─ seed.py            # 幂等演示数据
│  ├─ a_client.py        # 归档交接客户端（调 A 的接收接口）
│  ├─ api/               # contracts / drafts / cases / overview 四组端点（B-01..B-21）
│  ├─ services/          # 合同审查、文书起草、案件管理、归档交接、模板、动态
│  └─ api.py             # ⚠ 未被引用的历史文件（见 §7），main 只 import app.api.router
├─ sql/pg_ddl.sql        # 9 张表的 PostgreSQL DDL（列名与 SQLite 完全一致）
├─ scripts/
│  ├─ validate_pg_ddl.py # DDL 静态校验（离线必过）+ KH_PG_DSN 真库校验（可选）
│  ├─ pg_live_check.sh   # WSL/Linux 真库执行 DDL（临时 schema，DROP SCHEMA 清理）
│  ├─ build_b_fragment.py# 从合并稿机械生成 openapi_b_fragment.yaml（含 $ref 悬空断言）
│  ├─ check_contract.py  # 合并稿 B 侧 vs 片段机械核对（20/15、schema、refs）
│  ├─ e2e_with_a.py      # A+B 真实 HTTP 端到端联调脚本
│  ├─ check_integration.py # 经 Nginx 的 5 组联调检查（A/B 分流 + 登录 + 归档）
│  ├─ self_check_chains.py # 两条业务链全链自检（no_5xx，输出 JSON 证据）
│  └─ check_demo_data.py # 演示数据核对（合同 4 条款 / 文书 / 案件时间线）
├─ tests/                # 145 条 pytest（契约 / 鉴权 / 真实 JWT / CRUD / 归档交接 / 错误体形状 / 两条业务链 / B-21 / 文书模型 / DDL）
├─ snapshots/lead-ref/   # 本次交付快照（app/tests/sql/scripts，防并发覆盖）
└─ var/                  # 运行日志与自检输出（可删）
```

---

## 4. 测试与自检（不需要联网）

```powershell
cd backend-b
$py = "D:\知港系统\backend-python\.venv\Scripts\python.exe"

# 全量测试（当前 145 passed）
& $py -m pytest tests

# 单个文件
& $py -m pytest tests\test_openapi_contract.py -v

# 契约机械核对（PASS：21 方法 / 16 路径 / 19 命名 schema / 30 内联 schema）
& $py scripts\check_contract.py

# 联调自检（需要 A/B 已启动；Nginx 可选）
& $py scripts\e2e_with_a.py --a http://127.0.0.1:8010 --b http://127.0.0.1:8001
& $py scripts\self_check_chains.py --a http://127.0.0.1:8010 --b http://127.0.0.1:8001
& $py scripts\check_integration.py --nginx http://127.0.0.1:18080
& $py scripts\check_demo_data.py --base http://127.0.0.1:18080

# PostgreSQL DDL 静态校验（离线；KH_PG_DSN 未设时真库项标 SKIP）
& $py scripts\validate_pg_ddl.py
& $py scripts\validate_pg_ddl.py --no-live

# WSL/Linux 备选：真库执行 DDL（临时 schema，结束 DROP SCHEMA CASCADE）
# KH_PG_PASSWORD=... bash scripts/pg_live_check.sh

# 有可用的 PostgreSQL（可选）
$env:KH_PG_DSN = "postgresql://user:pass@127.0.0.1:5432/dbname"
& $py scripts\validate_pg_ddl.py     # 临时 schema 建表 → 查询 → DROP SCHEMA 清理
```

测试覆盖（145 条）：

| 文件 | 条数 | 覆盖 |
| --- | --- | --- |
| `test_openapi_contract.py` | 10 | 21 方法逐一核对路径/方法/成功码/请求体/错误响应声明；operationId 标记；响应 schema 字段；**运行时矩阵**（21 个方法各打一次） |
| `test_auth.py` | 15 | 无 token/坏 token/过期/错签/错 type/未知用户/停用用户 → 401；stub 头 → 401；A 令牌通过；X-Tenant-ID 忽略 |
| `test_contracts.py` | 22 | B-01 ~ B-06（列表/分页/详情/summary/条款/报告/上传 201/重复 409/归档 201/重复 409/404/上传上限边界/缺 name） |
| `test_drafts.py` | 12 | B-07 ~ B-12（列表/筛选/新建 201/详情/保存/生成/模型未配置显式记录/导出/404/403） |
| `test_cases.py` | 14 | B-14 ~ B-20（列表/新建 201/重复案号 409/详情计数/阶段流转时间线/材料/时间线倒序/404/403） |
| `test_archive.py` | 15 | B-13 归档：真调假 A（参数/body/头）、document_id 落库、A 409 已归档、A 连不上 503、超时 504、403 透传、重复归档 409、target=case 不调 A |
| `test_errors.py` | 6 | 404/405/422/401 的 v2 错误体、request_id 回显、坏 JSON |
| `test_pg_ddl.py` | 4 | DDL 必需表、静态校验 PASS、坏 DDL 必须判 FAIL |
| `test_error_shape.py` | 17 | **数字码形状**：401/403/404/409/422/500 各 ≥1 例（HTTP 状态 + int 码 1000-1010 + message 非空 + detail 键 + request_id）；成功信封 `code==0/message=='ok'`；源码无字符串码扫描；`ast` 比对 A 码表 |
| `test_auth_real_jwt.py` | 18 | **真实 JWT**：子进程调 A 的 `create_access_token` 签发 → B 验签通过（200/201）；负向 7 类 401/1001；B 无登录接口（404/1003） |
| `test_business_chains.py` | 9 | **两条业务链**：合同上传→详情→条款→归档→案件材料；文书新建→生成→保存→导出→归档（case/space）→材料；新案件材料 0→1 回归；全程无 5xx |
| `test_overview.py` | 3 | **B-21 跨模块总览**：形状/真值、无令牌 401、viewer 可读 |

**离线全貌（pytest + 契约 + DDL）**：

```powershell
cd D:\知港系统\backend-b
$py = "D:\知港系统\backend-python\.venv\Scripts\python.exe"
& $py -m pytest tests
& $py scripts\check_contract.py
& $py scripts\validate_pg_ddl.py --no-live
```

**联调全貌（A/B 已启动）**：

```powershell
& $py scripts\e2e_with_a.py --a http://127.0.0.1:8010 --b http://127.0.0.1:8001
& $py scripts\self_check_chains.py --a http://127.0.0.1:8010 --b http://127.0.0.1:8001
```

报告：`openapi\CONTRACT_CHECK_REPORT.md`（契约核对）、`SELF_CHECK_REPORT.md`（自检与 bug 清单）、
`WINDOWS_COPY_RUN.md`（拷包与重跑）、`deploy\README.md`（部署落点）。

---

## 5. 与 A / Nginx 的联调顺序

1. **启动 A**（8010）：`uvicorn app.main:app --port 8010`（A 目录）。
2. **启动 B**（8001）：`uvicorn app.main:app --port 8001`（本目录），并设 `KH_A_BASE=http://127.0.0.1:8010`。
3. **验通链路**：
   - `GET http://127.0.0.1:8010/health`、`GET http://127.0.0.1:8001/health` 都是 200；
   - A 登录拿 token → 用该 token 调 `GET /api/v1/contracts`（B）应为 200；
   - 无 token 或只带 `X-User-Id`/`X-Role` 调 B 应为 **401**（stub 已失效）。
4. **跑联调脚本**（A、B 都在跑时）：
   ```powershell
   & $py scripts\e2e_with_a.py --a http://127.0.0.1:8010 --b http://127.0.0.1:8001
   ```
   它会验证：A 登录 → B 验签 → 新建文书 → 归档到空间（B 内部调 A）→ 用返回的
   `document_id` 回查 A 的 `GET /documents/{id}` → 案件材料/时间线。
5. **接 Nginx 分流**（前端只认一个入口）：

```nginx
upstream kh_a { server 127.0.0.1:8010; }
upstream kh_b { server 127.0.0.1:8001; }

server {
    listen 8080;
    server_name localhost;

    # 合同 / 文书 / 案件 → 后端 B
    location ~ ^/api/v1/(contracts|drafts|cases) {
        proxy_pass http://kh_b;
        proxy_set_header Host $host;
        proxy_set_header X-Request-ID $request_id;
    }

    # 其余 /api/v1（auth/spaces/documents/retrieval/qa/overview/settings）→ 后端 A
    location /api/v1/ {
        proxy_pass http://kh_a;
        proxy_set_header Host $host;
        proxy_set_header X-Request-ID $request_id;
    }
}
```

> 注意：`/api/v1/contracts` 属于 B，`/api/v1/spaces/{id}/documents` 属于 A，两者前缀不冲突；
> 分流按"第一段路径"匹配即可，无需按方法区分。

6. **前端**（5173）把 baseURL 指向 Nginx（8080）：`Authorization: Bearer <A 登录返回的 token>`。

---

## 6. 已定死的实现口径

| 项目 | 口径 |
| --- | --- |
| 信封 | 成功 `{code:0,message:"ok",data,request_id}`；失败 `{code,message,detail,request_id}`；错误码 1000-1010 |
| 鉴权 | 只认 A 的 Bearer JWT（HS256）；验签后查本包 `users` 表；旧 stub 头不构成身份 |
| 写权限 | viewer 有读无写（403 / 1002）；owner/admin/editor 可写 |
| 租户 | 一切查询按 `users.tenant_id` 过滤；令牌 claim 只作载体 |
| 合同审查 | 可选 DashScope 单次调用（`KH_REVIEW_MODEL`，无 Key/失败时关键词规则 3~4 条）；同内容重复上传 → 409 |
| 文书起草 | 模板化框架 + 依据拼接；字数 = 去空白字符数 |
| 归档 | `target=space` **必须**调 A 的 `POST /spaces/{id}/documents`，拿到 `document_id` 落 `archive_links`；`target=case` 只写案件材料 |
| 时间线 | 建案 / 阶段流转 / 关联材料 / 归档都会自动补节点，按 `at` 倒序 |

---

## 7. 文件状态提示（并发写冲突）

本包在 2026-12-05 的并行开发中曾出现**两个写手同时修改**同一目录（详见 `docs/INTEGRATION_B.md` §5）。

- `app/api.py`：另一位写手新增的**未被引用历史文件**（`app.main` 只 import `app.api.router`；
  Python 优先解析 `app/api/` 包，因此该文件不生效）。按 Lead 要求暂不删除，后续可清理。
- `app/api/contracts.py` / `drafts.py` / `cases.py` / `api/common.py`：另一位写手注入了
  `**kh_op("B-xx")` 标记（把 `operationId` 对齐成 B-01..B-21）。该改动**有益且已核验 21 条齐全**，保留。
- `app/a_client.py`：另一位写手加了 `trust_env=False`（修本机系统代理 `NO_PROXY=[::1]` 导致
  httpx `InvalidURL` 的坑），行为与实现结构不变，保留。
- 交付快照：`snapshots/lead-ref/`（app/tests/sql/scripts 的完整副本，防再次被覆盖）。

---

## 8. 文档索引

**当前权威（接管后）**

- `SELF_CHECK_REPORT.md` — 最终自检：145 tests、41/34 冻结契约、Nginx 8080、两条真 Key 链、真 PG、浏览器 8 页、已修 bug、未跑项
- `openapi/CONTRACT_CHECK_REPORT.md` — 当前契约核对：21/16、19 命名 schema、6 responses、30 内联 schema、162 refs/0 悬空
- `WINDOWS_COPY_RUN.md` — Windows 拷包与重跑说明（含压缩包 SHA256）
- `deploy/README.md` — 部署落点、Nginx 8080→8010/8001、前端接线
- `openapi/openapi_b_fragment.yaml` — B 侧契约片段（机械生成，勿手改）
- `docs/ERROR_CODE_TABLE.md` — 码表全文：HTTP 状态 × 数字码 × 枚举名 × 默认文案 × B 场景
- `sql/pg_ddl.sql` — 9 张表 PostgreSQL DDL（含列类型映射注释）

**历史说明（20 方法时代；当前以本 README / SELF_CHECK_REPORT 为准）**

- `docs/INTEGRATION_B.md` — 20 方法 × 40 契约核对表、auth_stub 替换、归档 201 时序、并发冲突与跟踪项

**脚本**

- `scripts/check_contract.py` — 合并稿 B 侧 vs 片段机械核对
- `scripts/check_integration.py` — 经 Nginx 的 5 组联调检查
- `scripts/self_check_chains.py` — 两条业务链全链自检（no_5xx）
- `scripts/check_demo_data.py` — 演示数据核对
- `scripts/browser_check.py` — Playwright 浏览器 8 页真环境实测
- `scripts/real_chains.py` — 真 Key 两条链（A 问答 + B 合同审查）
- `scripts/e2e_with_a.py` — A+B 端到端联调
- `scripts/build_b_fragment.py` — 从合并稿机械生成片段（含 `$ref` 悬空断言）
- `scripts/validate_pg_ddl.py` — DDL 校验（静态 + 可选真库）
- `scripts/pg_live_check.sh` — WSL/Linux 真库执行 DDL（临时 schema）
- `scripts/validate_pg_ddl_ast.py` — pglast AST 校验（可选；未装 pglast 时退出码 3）
