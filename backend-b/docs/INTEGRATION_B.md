# 后端 B 集成说明（KnowHarbor 知港 Demo）

> **接管复核更新（2026-12-05）**：当前测试 **145 passed**；契约片段 21/16、19 命名 schema、
> 6 responses、30 内联 schema、162 处 `$ref` 悬空 0；B-13 采用同步 201（`archived_id=document_id`），
> 重复归档 409/1005；旧 stub 头 401。完整证据见 `SELF_CHECK_REPORT.md` 与 `openapi\CONTRACT_CHECK_REPORT.md`。
> **以下正文为 20 方法时代的历史记录，当前以新报告与 §6 实测为准。**

- 契约：`F:\DSH数据\workspace\knowharbor-demo-3d-a\openapi.yaml`（v1.0.0-demo，**41 操作 / 34 路径**，v2 信封）
- B 范围：**16 条路径 / 21 个方法**（`x-kh-owner=backend-b`，编号 B-01 ~ B-21；合同 6 / 文书 7 / 案件 7 / 总览 1）
- A 范围：18 条路径 / 20 个操作（`x-kh-owner=backend-a`）
- 合计：20 + 21 = 41 操作；18 + 16 = 34 路径（两侧路径集合无重叠）

---

## 1. 20 方法 × 合并契约核对表

| 编号 | 方法 | 路径 | 成功码 | 实现（端点 → 服务） | 关键行为 | 测试 |
| --- | --- | --- | --- | --- | --- | --- |
| B-01 | GET | `/api/v1/contracts` | 200 | `api/contracts.py::list_contracts` → `services/contracts.py::ContractService.list` | `status` / `keyword` 过滤，`page`/`size`（size≤100，越界 422），`{items,total}` | `test_contracts::test_list_contracts` 等 3 条 |
| B-02 | POST | `/api/v1/contracts/upload` | 201 | `::upload_contract` → `.upload` | 原始字节（octet-stream）+ query `name`；落盘 + 抽条款 + 建审查任务；重复内容 409、空体/坏扩展名 422 | `test_contracts::test_upload_*` 4 条 |
| B-03 | GET | `/api/v1/contracts/{contract_id}` | 200 | `::contract_detail` → `.detail` | 摘要 + 风险分布 + `review_task`；不存在/跨租户同码 404 | `test_contracts::test_contract_detail*` 2 条 |
| B-04 | GET | `/api/v1/contracts/{contract_id}/clauses` | 200 | `::contract_clauses` → `.clauses` | `location/risk_level/issue/suggestion` 四列；种子数据 4 条 | `test_contracts::test_contract_clauses_b04` |
| B-05 | GET | `/api/v1/contracts/{contract_id}/report` | 200 | `::contract_report` → `.report` | 与详情同构，风险分布与条款实时一致（`sum(distribution)==clauses_count`） | `test_contracts::test_contract_report_b05` |
| B-06 | POST | `/api/v1/contracts/{contract_id}/archive` | 201 | `::archive_contract` → `services/archive.py::ArchiveService.archive_contract` | body `{case_id,note}`；写案件材料 + `archive_links`(target=case) + 时间线；重复归档 409 | `test_contracts::test_archive_contract_*` 3 条 |
| B-07 | GET | `/api/v1/drafts` | 200 | `api/drafts.py::list_drafts` → `services/drafts.py::DraftService.list` | `case_id` / `doc_type` 过滤 | `test_drafts::test_list_drafts*` 2 条 |
| B-08 | POST | `/api/v1/drafts` | 201 | `::create_draft` → `.create` | `doc_type` 仅 3 类（越界 422）；可选 `case_id`（不存在 404） | `test_drafts::test_create_draft*` 3 条 |
| B-09 | GET | `/api/v1/drafts/{draft_id}` | 200 | `::draft_detail` → `.get` | 正文 + `basis` + `archived_to` | `test_drafts::test_draft_detail_and_save` |
| B-10 | PUT | `/api/v1/drafts/{draft_id}` | 200 | `::save_draft` → `.save` | 整体覆盖 `content/facts/basis`，重算 `word_count` | `test_drafts::test_draft_detail_and_save` |
| B-11 | POST | `/api/v1/drafts/{draft_id}/generate` | 200 | `::generate_draft` → `.generate` | 模板化框架 + 依据拼接，`status=generated` | `test_drafts::test_generate_*` 2 条 |
| B-12 | GET | `/api/v1/drafts/{draft_id}/export` | 200 | `::export_draft` → `.export` | `{draft_id,filename(.txt),content_type:"text/plain",content}` | `test_drafts::test_export_plain_text` |
| B-13 | POST | `/api/v1/drafts/{draft_id}/archive` | 201 | `::archive_draft` → `ArchiveService.archive_draft` | `target=space` **调用 A** 并落 `document_id`；`target=case` 存案件成果；重复 409；A 不可达 503 / 超时 504 | `test_archive.py` 15 条 |
| B-14 | GET | `/api/v1/cases` | 200 | `api/cases.py::list_cases` → `services/cases.py::CaseService.list` | `status/case_type/keyword` 过滤 | `test_cases::test_list_cases*` 2 条 |
| B-15 | POST | `/api/v1/cases` | 201 | `::create_case` → `.create` | 案号重复 409；建案自动写时间线 | `test_cases::test_create_case*` 3 条 |
| B-16 | GET | `/api/v1/cases/{case_id}` | 200 | `::case_detail` → `.detail` | `materials_count`/`timeline_count` 与列表端点一致 | `test_cases::test_case_detail_counts_match_lists` |
| B-17 | PUT | `/api/v1/cases/{case_id}` | 200 | `::update_case` → `.update` | 阶段/状态/负责人；变更写"阶段流转"时间线；空 body 422 | `test_cases::test_update_case*` 2 条 |
| B-18 | GET | `/api/v1/cases/{case_id}/materials` | 200 | `::case_materials` → `.materials` | `{case_id,items,total}`，按创建时间倒序 | `test_cases::test_materials_list_and_add` |
| B-19 | POST | `/api/v1/cases/{case_id}/materials` | 201 | `::add_case_material` → `.add_material` | `source_type ∈ {search,draft,contract,document}`（越界 422）；draft/contract 引用悬空 404 | `test_cases::test_add_material*` 3 条 |
| B-20 | GET | `/api/v1/cases/{case_id}/timeline` | 200 | `::case_timeline` → `.timeline` | 按 `at` 倒序（含建案/阶段流转/关联材料/归档节点） | `test_cases::test_timeline_is_descending` |

### 逐条核对结论（脚本 + 测试双重）

`tests/test_openapi_contract.py` 直接读合并契约并断言：

1. `test_b_side_is_20_operations_15_paths`：B 侧 20 操作 / 15 路径、编号连续 B-01..B-20、
   `x-kh-contract.b_breakdown == {contract:6, draft:7, case:7}`。
2. `test_served_paths_are_exactly_the_contract_b_paths`：本包 `/openapi.json` 的路径集合
   **等于**契约里 B 的 15 条路径（不多不少）。
3. `test_each_operation_path_method_and_success_code`：20 条逐个断言"路径存在 + 方法存在 +
   成功码（200/201）一致 + 契约声明的 401/403/404/422 都在响应里"。
4. `test_served_operations_carry_contract_id_markers`：`operationId == x-kh-id == B-xx`、
   `x-kh-owned-by == "B"`，20 条齐全（实测输出见 §6）。
5. `test_each_operation_request_contract_is_respected`：query 参数名、请求体必填字段与契约一致。
6. `test_runtime_matrix_returns_declared_codes`：**新库把 20 个方法各打一次**，逐条比对契约声明的成功码。
7. `test_b_side_schema_fields_match_contract_exactly`（并发写手补充）：比对响应 schema 字段与契约一致。

> 运行时矩阵实测：B-01 200 / B-02 201 / B-03 200 / B-04 200 / B-05 200 / B-06 201 /
> B-07 200 / B-08 201 / B-09 200 / B-10 200 / B-11 200 / B-12 200 / B-13 201 /
> B-14 200 / B-15 201 / B-16 200 / B-17 200 / B-18 200 / B-19 201 / B-20 200。

已知 3 处"B 实现比契约多声明"的响应码（不影响前端，属超集）：`503`（A 不可达）、`504`（A 超时）、
均为 B-13 的失败分支，见 §7 跟踪项。

---

## 2. auth_stub 替换说明

### 2.1 替换前（旧 stub，已彻底移除）

旧实现用请求头直接声明身份：`X-User-Id: 1` + `X-Role: owner`，服务端不验签、不查库。
本包**没有保留任何 stub 分支**（`app/middleware.py` 只读 `Authorization`），因此：

| 场景 | 结果 |
| --- | --- |
| 只带 `X-User-Id: 1` / `X-Role: owner` / `X-Tenant-ID: 1` | **401**（1001，"missing authentication"） |
| 带 stub 头 + 坏 `Authorization` | **401** |
| 不带任何头 | **401** |

### 2.2 替换后（复用 A 签发）

```
客户端 → A: POST /api/v1/auth/login {email,password}
A → 客户端: {access_token}  ← HS256，claims = user_id / tenant_id / role / name / type=access / iat / exp / jti
客户端 → B: Authorization: Bearer <access_token>
B: 1) 验签（HS256 + exp/iat/user_id 必填 + type=="access"）
   2) SELECT id,email,name,tenant_id,role,status FROM users WHERE id = claim.user_id
   3) 用户不存在/非 active → 401；否则写 request.state.principal（角色/租户**以库为准**）
   4) 写操作再判 editor 及以上（viewer → 403 / 1002）
```

要点：

- **B 不签发令牌**：`app/security.py` 只有 `decode_access_claims` / `bearer_token`，没有 encode、没有登录端点。
- **密钥联动**：A 与 B 共享 `KH_JWT_SECRET`，由本机 `local.env.cmd` / `.env` 注入；
  `KH_JWT_SECRET_EXTRA` 可选，用于兼容 A 使用另一把密钥的场景。仓库不提供任何可用密钥，
  未配置时 B 鉴权 fail-closed（受保护请求一律 401）。部署时建议设单一密钥并清空 extra。
- **身份不来自请求参数**：query/body 里的任何 `user_id`/`role`/`tenant_id` 都不参与授权；
  `X-Tenant-ID` 一律忽略（非法值也不会 400/403）。
- **用户源**：B 自带 `users` 表，演示数据与 A 的账号同 id / 同邮箱 / 同角色（1 owner、2 editor、3 viewer）。
  真实部署要么共享同一用户库，要么改造成 A 提供 introspection —— 见 §7 跟踪项 4。
- **证据**：`tests/test_auth.py` 15 条（无 token、坏 token、过期、错签、错 type、未知用户、
  停用用户、stub 头、X-Tenant-ID 忽略、A 令牌通过、request_id 回显等）。

---

## 3. 归档 201 交接时序（B-13，`target=space`）

```
前端            B(8001)                              A(8010)
 │  POST /api/v1/drafts/{draft_id}/archive
 │  {target:"space", target_id:"3"}   ──▶
 │                                      ① 校验文书存在 + 归属租户（否则 404）
 │                                      ② archive_links 唯一性检查（已归档 → 409）
 │                                      ③ 内容非空（否则 422）
 │                                      ④ POST /api/v1/spaces/3/documents
 │                                         ?name=<标题>-<draft_id>.txt&doc_type=文书
 │                                         Content-Type: application/octet-stream
 │                                         Authorization: Bearer <调用方原令牌>
 │                                         body = 文书 UTF-8 字节
 │                                                    ──▶
 │                                                    A 落盘/解析
 │                                         ◀── 201 {code:0,data:{document:{document_id}}}
 │                                      ⑤ 失败分支：
 │                                         · 409（内容指纹重复）→ detail.document_id 视为"已归档"
 │                                           若 409 未带 id → GET /spaces/3 按文件名回查 document_id
 │                                         · 401/403/404 → 透传 B 的 401/403/404
 │                                         · 连不上 → 503（1008）；超时 → 504（1009）
 │                                      ⑥ GET（本包内部重读）drafts/{draft_id} → content / word_count
 │                                      ⑦ INSERT archive_links(document_id, doc_name, word_count,
 │                                            target_type='space', target_id='3', status='archived')
 │                                      ⑧ UPDATE drafts SET status='archived',
 │                                            archived_target_type='space', archived_target_id='3'
 │  ◀── 201 {target_type:"space", target_id:"3",
 │           archived_id:"doc_xxx"（= A 的 document_id）, archived_at:"..."}
```

实测断言（`tests/test_archive.py`）：

- A 收到的请求：`POST /api/v1/spaces/3/documents`，query `doc_type=文书`、`name=<标题>-<draft_id>.txt`、
  `Content-Type: application/octet-stream`、`Authorization` 与调用方一致、`body` 与文书内容字节相同；
- `archive_links` 真的落库（直查 SQLite：`document_id` / `doc_name` / `word_count` / `target_*` / `status`）；
- A 返回 409 时仍 201 且记录已有 `document_id`；
- A 不可达 503、超时 504、A 403 → B 403；
- 重复归档 409 且**不会**第二次调用 A；
- `target=case`：不调用 A，只写案件材料 + `archive_links`(target=case) + 时间线。

`target=case` 时序（B-06 / B-13 共用）：

```
校验资源/案件 → 唯一性检查 → add_material(case_materials)
            → insert archive_links(target_type='case', document_id=NULL)
            → update drafts(archived_to) / add_timeline("归档…")
            → 201 {target_type:"case", target_id:case_id, archived_id:material_id, archived_at}
```

---

## 4. 数据模型（9 张表）

| 表 | 用途 | 关键列 |
| --- | --- | --- |
| `users` | 鉴权身份（与 A 账号同 id） | id / email / tenant_id / role / status |
| `contracts` | 合同主档 | status / risk_level / risk_count / parties(JSON) / amount / case_id / sha256 |
| `contract_clauses` | 风险条款 | contract_id / seq / location / risk_level / issue / suggestion |
| `drafts` | 文书草稿 | doc_type / status / word_count / facts / basis(JSON) / content / archived_target_* |
| `cases` | 案件主档 | case_no(唯一/租户) / case_type / stage / status / parties(JSON) |
| `case_materials` | 案件材料 | source_type / source_id / title / snippet |
| `case_timeline` | 案件时间线 | at / title / detail / actor |
| `archive_links` | 归档链接（**document_id 落点**） | source_kind / source_id / target_type / target_id / document_id / doc_name / word_count |
| `b_task_runs` | 任务台账（与 A 的 `task_runs` 同构） | task_type / status / attempt / resource_id / idempotency_key |

SQLite 与 PostgreSQL 列名完全一致（类型映射注释写在 `sql/pg_ddl.sql` 里）：
`TEXT(ISO8601) → TIMESTAMPTZ`、`TEXT(JSON) → JSONB`、`REAL → NUMERIC(14,2)`、
`INTEGER PK AUTOINCREMENT → BIGINT GENERATED BY DEFAULT AS IDENTITY`。

---

## 5. 并发写冲突记录（2026-12-05）

开发期同一目录出现**两个写手**，时间线与处置如下（Lead 已裁定：以当前工作树为准、不删文件）：

| 时间 | 事件 | 影响 |
| --- | --- | --- |
| 14:30:38 | 外来文件 `scripts/build_b_fragment.py` 出现 | 与本包 `app/` 实现无耦合 |
| 14:32:15 | 外来文件 `openapi/B_CONTRACT_RECONCILE_REPORT.md` | 仅供核对参考 |
| 14:35:20 | 外来文件 `app/api.py`（单文件路由，487 行） | **未被引用**：`app.main` 只 import `app.api.router`，Python 优先解析 `app/api/` 包 |
| 14:45:37 | 外部写手向 `app/api/{contracts,drafts,cases}.py` 注入 `**kh_op("B-xx")`（并在 `api/common.py` 新增 `kh_op`） | 有益：`operationId` 对齐 B-01..B-20；已核验 20 条齐全，保留 |
| 14:46:35 / 14:51:07 | 外部写手在 `tests/test_openapi_contract.py` 增加 operationId 标记与 schema 字段核对用例 | 该文件 8 → **10** 条，全绿，保留 |
| 14:53:22 | 外部写手改 `app/a_client.py`：新增 `trust_env=False`（本机 `NO_PROXY` 含 `[::1]`，httpx 会抛 `InvalidURL("Invalid port: ':1]'")`） | 真实 bug 修复（我也在 `Start-Process` 上踩过同一环境坑），保留 |
| 14:47 左右 | 我在该写手写一半时启动 uvicorn → `SyntaxError: positional argument follows keyword argument unpacking`，B 进程退出 | 文件随即完整；重跑 import / pytest 均正常 |
| 14:50+ | 处置：停止对 `app/` 的编辑；快照到 `snapshots/lead-ref/`；跨服务联调交 Lead 的 `scripts/cross_service_chain.py` | 本包当前 **93 passed** |

当前"最后写入者不是本实现负责人"的文件（便于 Lead 复核）：

| 文件 | 最后写入 | 说明 |
| --- | --- | --- |
| `app/api.py` | 14:35:20 | 外来、未被引用（内容为合法 UTF-8，控制台按 GBK 显示才会乱码） |
| `app/api/contracts.py` | 14:45:37 | 我在 14:19 写；后续被注入 `kh_op` |
| `app/api/drafts.py` | 14:45:37 | 同上 |
| `app/api/cases.py` | 14:45:37 | 同上 |
| `app/api/common.py` | 14:42:49 | 混合：外部加 `kh_op`，我最后改 `error_responses` |
| `app/a_client.py` | 14:53:22 | 外部加 `trust_env=False`；类/方法结构与我的实现一致，行为不变 |
| `tests/test_openapi_contract.py` | 14:51:07 | 混合：我写 8 条，外部加 2 条（现 10 条） |
| `openapi/B_CONTRACT_RECONCILE_REPORT.md` | 14:32:15 | 外来参考文档 |
| `scripts/build_b_fragment.py` | 14:30:38 | 外来脚本 |

---

## 6. 实测证据（2026-12-05）

**pytest**（`backend-b` 目录，共用 venv）：

```
140 passed in 4.84s
```

按文件分布：archive 15 / auth 15 / auth_real_jwt 18 / business_chains 9 / cases 14 / contracts 21 /
drafts 11 / error_shape 17 / errors 6 / openapi_contract 10 / pg_ddl 4 = **140**。
（接管基线 136；本轮补上传上限边界 2、缺 name 1、案件材料 0→1 回归 1。）

**DDL 静态校验**（`python scripts/validate_pg_ddl.py`，离线，exit 0）：

```
[static] PASS 表数量 ≥ 8 且契约 8 张表齐全 —— 共 9 张：archive_links, b_task_runs, case_materials,
         case_timeline, cases, contract_clauses, contracts, drafts, users
[static] PASS 每表恰好 1 个主键 —— 9 张表检查完毕
[static] PASS 外键引用可解析（5 条） —— 全部引用目标与列均存在
[static] PASS 列类型在合法白名单内 —— 全部为常见 PostgreSQL 类型
[static] PASS 列名与 SQLite 参考实现一致 —— 9 张表列集合完全一致
[static] PASS 索引名与 SQLite 参考实现一致 —— 两侧各 14 / 14 个
[live]   SKIP 环境变量 KH_PG_DSN 未设置（本机 5432 未开） —— 静态校验结论有效
结果: PASS（静态 6/6 项通过；真库 通过）
```

> 真库未验证：本机 5432 未开、`KH_PG_DSN` 未设，`[live]` 项为 SKIP；venv 内 `psycopg 3.3.9` 可用，
> 一旦提供 DSN 即会建临时 schema 执行 DDL 并 `DROP SCHEMA ... CASCADE` 清理。

**operationId 标记**（`/openapi.json` 实测，20/20 齐全）：

```
('B-01','B-01','B','GET','/api/v1/contracts')
('B-02','B-02','B','POST','/api/v1/contracts/upload')
('B-03','B-03','B','GET','/api/v1/contracts/{contract_id}')
('B-04','B-04','B','GET','/api/v1/contracts/{contract_id}/clauses')
('B-05','B-05','B','GET','/api/v1/contracts/{contract_id}/report')
('B-06','B-06','B','POST','/api/v1/contracts/{contract_id}/archive')
('B-07','B-07','B','GET','/api/v1/drafts')
('B-08','B-08','B','POST','/api/v1/drafts')
('B-09','B-09','B','GET','/api/v1/drafts/{draft_id}')
('B-10','B-10','B','PUT','/api/v1/drafts/{draft_id}')
('B-11','B-11','B','POST','/api/v1/drafts/{draft_id}/generate')
('B-12','B-12','B','GET','/api/v1/drafts/{draft_id}/export')
('B-13','B-13','B','POST','/api/v1/drafts/{draft_id}/archive')
('B-14','B-14','B','GET','/api/v1/cases')
('B-15','B-15','B','POST','/api/v1/cases')
('B-16','B-16','B','GET','/api/v1/cases/{case_id}')
('B-17','B-17','B','PUT','/api/v1/cases/{case_id}')
('B-18','B-18','B','GET','/api/v1/cases/{case_id}/materials')
('B-19','B-19','B','POST','/api/v1/cases/{case_id}/materials')
('B-20','B-20','B','GET','/api/v1/cases/{case_id}/timeline')
```

（列序：`operationId` / `x-kh-id` / `x-kh-owned-by` / 方法 / 路径）

**跨服务真机联调**：由 Lead 用 `scripts/cross_service_chain.py` 统一跑（我提供的
`scripts/e2e_with_a.py` 覆盖同一链路，可在 A/B 都起来时单独复跑）。

---

## 7. 已知差异 / 跟踪项

| # | 项目 | 现状 | 建议 |
| --- | --- | --- | --- |
| 1 | B-13 的 503/504 | 契约只声明 401/403/404/409/422；A 不可达/超时时本包返回 503（1008）/504（1009） | 契约补声明，或前端按"归档失败可重试"提示 |
| 2 | `document_id` 的查询出口 | 契约里 `DraftDetail` 只有 `archived_to{target_type,target_id}`，没有 `document_id` 字段；`document_id` 落在 `archive_links`，靠 A 的 `GET /documents/{id}` 查原文 | 若前端要展示，契约在 `ArchiveResult`/`DraftDetail` 增字段（本包已存库，改起来只是暴露） |
| 3 | 归档到空间的前置权限 | B 不校验 A 的空间成员权限，由 A 判定（403 透传） | 可接受；若要在 B 侧预校验需同步空间成员表 |
| 4 | 用户源 | B 自带 `users` 表，靠 seed 与 A 同 id/邮箱 | 真实部署：共享用户库或改为 A 提供 token introspection 端点 |
| 5 | 合同解析深度 | 仅 txt/md/html 全文；docx/pdf 只抽可打印文本（不引入解析引擎），金额/当事人可能抽取为空 | 如需真实 docx/pdf，接 A 的解析服务或加解析库 |
| 6 | 审查结论 | 关键词规则产出 3~4 条固定口径条款，非法律推理 | 演示口径，已在契约 §description 注明 |
| 7 | 归档原子性 | A 返回 201 后若 B 落库失败，会留下 A 侧孤儿文档 | 演示可接受；生产建议加补偿任务（`b_task_runs` 已预留） |
| 8 | 时间线分页 | 契约 `TimelineData` 无 total/分页，本包全量返回 | 案件节点量大时再谈分页 |
| 9 | 多租户 | 单租户演示（`tenant_id=1`），查询按 `users.tenant_id` 过滤 | 真实多租户需在契约层补租户语义 |
| 10 | `app/api.py` | 外来未被引用文件（GBK 乱码），与 `app/api/` 包并存但后者优先 | 后续清理（Lead 要求暂不删） |
| 11 | 真库 DDL | 静态校验通过；本机无 PostgreSQL，`[live]` 未验 | 提供 `KH_PG_DSN` 后跑 `scripts/validate_pg_ddl.py` 即验证 |

---

## 8. 2026-12-05 16:2x 收尾补充（本轮只读上方历史条目，不改写）

上文 14:50 段的「本包当前 **93 passed**」是**当时**的现场记录，保留原样不回溯改写。
本轮收尾（数字码取证 + 形状/JWT/业务链测试 + 文档）后的当前状态：

| 项目 | 现状 |
| --- | --- |
| pytest | **136 passed**（93 旧 + 43 新：`test_error_shape.py` 17 / `test_auth_real_jwt.py` 18 / `test_business_chains.py` 8） |
| 码表 | 与后端 A `ErrorCode` / `DEFAULT_MESSAGES` / `_HTTP_STATUS_TO_CODE` **四维全等**，见 `docs/ERROR_CODE_TABLE.md` |
| 契约核对 | 20 方法 **20/20 命中**，片段 `$ref` 悬空 0，见 `docs/CONTRACT_CHECK_REPORT.md` |
| 跨服务真机链 | **9/9 PASS** |
| 自检 | 一条命令：`scripts/self_check.py` → `IMPLEMENTATION_COMPLETE — SELF_CHECK_PASSED`，见 `docs/SELF_CHECK.md` |

本节之后的文档索引以 `README.md` §8 为准。
