# 知港 KnowHarbor Demo · 统一字段表（唯一基准）

> 生成时间：2026-12-05
> 基准来源：`workspace/knowharbor-demo-3d-a/openapi.yaml`（合并冻结总契约，40 操作 / 33 路径，version 1.0.0-demo）
> 本文件是**前端、后端、契约三方的唯一字段口径**。任何一方与本表冲突，以本表为准改代码。

---

## 一、核对结论

| 核对项 | 结论 |
|---|---|
| 合并稿操作数 | **40**（A-01..A-20 + B-01..B-20） |
| 合并稿路径数 | **33**（A 18 + B 15，无重叠） |
| `operationId` | 40/40 齐全，取值即 `A-xx` / `B-xx` |
| `x-kh-op-id` | 40/40 齐全 |
| `x-kh-owner` | 40/40 齐全（`backend-a` / `backend-b`） |
| B 侧引用的 schema | 12 个，**全部有定义，0 缺失** |
| 后端 B 实现 vs 合并稿 | **逐字段一致，0 偏离** |
| 前端类型 vs 合并稿 | **12 类字段名偏离**（见第五节，需修） |

**关键修正**：任务书提到「后端 B 无独立请求/响应 schema（`ContractUploadOut` 只在文字里出现）」「合并稿与后端 B 自有版本不一致」「`x-kh-id` 缺失」——
按磁盘实际核查：合并稿的 B 侧 12 个 schema **全部有定义**，标记用的是 `x-kh-op-id` + `x-kh-owner`（不是 `x-kh-id` / `x-kh-owned-by` 逐操作），后端 B 侧**没有自有 openapi 文件**（所以不存在版本冲突）。以磁盘实际为准。

---

## 二、B 侧 20 个操作（合并稿权威）

| 编号 | 方法 | 路径 | 说明 |
|---|---|---|---|
| B-01 | GET | `/api/v1/contracts` | 合同审查任务列表 |
| B-02 | POST | `/api/v1/contracts/upload` | 上传待审查合同（raw octet-stream，文件名走 query `name`） |
| B-03 | GET | `/api/v1/contracts/{contract_id}` | 合同详情 |
| B-04 | GET | `/api/v1/contracts/{contract_id}/clauses` | 条款清单 |
| B-05 | GET | `/api/v1/contracts/{contract_id}/report` | 审查报告 |
| B-06 | POST | `/api/v1/contracts/{contract_id}/archive` | 归档合同到案件 |
| B-07 | GET | `/api/v1/drafts` | 文书列表 |
| B-08 | POST | `/api/v1/drafts` | 新建文书 |
| B-09 | GET | `/api/v1/drafts/{draft_id}` | 文书详情 |
| B-10 | PUT | `/api/v1/drafts/{draft_id}` | 保存文书 |
| B-11 | POST | `/api/v1/drafts/{draft_id}/generate` | 生成文书框架 |
| B-12 | GET | `/api/v1/drafts/{draft_id}/export` | 导出文书 |
| B-13 | POST | `/api/v1/drafts/{draft_id}/archive` | 归档文书（`target=space|case`） |
| B-14 | GET | `/api/v1/cases` | 案件列表 |
| B-15 | POST | `/api/v1/cases` | 新建案件 |
| B-16 | GET | `/api/v1/cases/{case_id}` | 案件详情 |
| B-17 | PUT | `/api/v1/cases/{case_id}` | 更新案件 |
| B-18 | GET | `/api/v1/cases/{case_id}/materials` | 案件材料 |
| B-19 | POST | `/api/v1/cases/{case_id}/materials` | 归档材料到案件 |
| B-20 | GET | `/api/v1/cases/{case_id}/timeline` | 案件时间线 |

## 三、A 侧 20 个操作（合并稿权威）

| 编号 | 方法 | 路径 |
|---|---|---|
| A-01 | POST | `/api/v1/auth/login` |
| A-02 | GET | `/api/v1/spaces` |
| A-03 | GET | `/api/v1/spaces/{space_id}` |
| A-04 | GET | `/api/v1/spaces/{space_id}/members` |
| A-05 | POST | `/api/v1/spaces/{space_id}/documents` |
| A-06 | GET | `/api/v1/documents/{document_id}` |
| A-07 | GET | `/api/v1/documents/{document_id}/parse-status` |
| A-08 | POST | `/api/v1/documents/{document_id}/reparse` |
| A-09 | POST | `/api/v1/retrieval/search` |
| A-10 | POST | `/api/v1/qa/ask` |
| A-11 | GET | `/api/v1/qa/{conversation_id}/citations` |
| A-12 | GET | `/api/v1/overview` |
| A-13 | GET | `/api/v1/settings/general` |
| A-14 | PUT | `/api/v1/settings/general` |
| A-15 | GET | `/api/v1/settings/profile` |
| A-16 | GET | `/api/v1/settings/members` |
| A-17 | GET | `/api/v1/settings/defaults` |
| A-18 | GET | `/api/v1/settings/infra` |
| A-19 | GET | `/api/v1/settings/parsers` |
| A-20 | PUT | `/api/v1/settings/parsers` |

---

## 四、统一字段表（合并稿 = 后端 B 实现，逐字段一致）

### 4.1 `ContractSummary` / `ContractDetail`

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `contract_id` | string | ✅ | |
| `name` | string | ✅ | 合同名 |
| `status` | enum | ✅ | `pending` / `reviewing` / `completed` / `failed` |
| `risk_level` | enum | ✅ | `high` / `medium` / `low` / `none` |
| `risk_count` | integer | | 风险条款数 |
| `case_id` | string \| null | | 关联案件 |
| `case_name` | string \| null | | 关联案件名（服务端已 join，前端不需再查） |
| `created_at` | date-time | ✅ | |
| `updated_at` | date-time | | |

`ContractDetail` 追加：

| 字段 | 类型 | 说明 |
|---|---|---|
| `parties` | string[] | 合同当事人 |
| `amount` | number \| null | 合同金额 |
| `clauses_count` | integer | 条款总数 |
| `risk_distribution` | `{high, medium, low}` | 风险分布（**只有三档，无 info**） |
| `review_task` | `{task_id, status, attempt}` \| null | 审查任务状态，`attempt` 为重试次数 |

### 4.2 `ClauseItem` —— **条款字段唯一口径**

> ⚠️ 这是任务书说的「三套说法」所在。**合并稿与后端 B 完全一致，只有前端用错。**

| 字段 | 类型 | 必填 | 说明 | 前端曾误用 |
|---|---|---|---|---|
| `clause_id` | string | ✅ | 条款 ID | ❌ 未用 |
| `location` | string | ✅ | 条款位置（第几条第几款） | ❌ 误用为 `position` |
| `risk_level` | enum | ✅ | `high` / `medium` / `low` | ✅ |
| `issue` | string | ✅ | 问题摘要 | ✅ |
| `suggestion` | string | ✅ | 建议动作 | ✅ |

**前端必须删除的非契约字段**：`clause_no`、`clause_title`、`position`、`original_text`（合并稿与后端 B 均无这四项）。

`ClauseItemListData`：`{ contract_id, items: ClauseItem[], total }`

### 4.3 `DraftSummary` / `DraftDetail`

| 字段 | 类型 | 必填 | 说明 | 前端曾误用 |
|---|---|---|---|---|
| `draft_id` | string | ✅ | | ✅ |
| `title` | string | ✅ | | ✅ |
| `doc_type` | string | ✅ | 文书类型（如 `civil_complaint`） | ❌ 误用为 `template_key` |
| `case_id` | string \| null | | | ✅ |
| `case_name` | string \| null | | | ❌ 未用 |
| `status` | enum | ✅ | `draft` / `finalized` / `archived` | ✅ |
| `word_count` | integer | | 字数 | ❌ 前端以为不存在 |
| `created_at` / `updated_at` | date-time | | | ✅ |

`DraftDetail` 追加：`facts: string`、`basis: string[]`、`content: string`、`archived_to: {target_type, target_id} | null`

**前端必须删除**：`content_format`、`version`（合并稿无乐观锁字段）。

### 4.4 `CaseSummary` / `CaseDetail`

| 字段 | 类型 | 必填 | 说明 | 前端曾误用 |
|---|---|---|---|---|
| `case_id` | string | ✅ | | ✅ |
| `name` | string | ✅ | 案件名 | ❌ 误用为 `title` |
| `case_no` | string | ✅ | 案号 | ✅ |
| `case_type` | enum | ✅ | `civil` / `criminal` / `administrative` / `arbitration` / `non_litigation` | ✅ |
| `owner_name` | string | ✅ | 承办人 | ✅ |
| `stage` | string | ✅ | 阶段 | ✅ |
| `status` | string | ✅ | 状态 | ✅ |
| `updated_at` | date-time | ✅ | | ✅ |

`CaseDetail` 追加：`description: string`、`parties: string[]`、`materials_count: int`、`timeline_count: int`、`created_at: date-time`

**前端必须删除**：`title`（改 `name`）、`client_name`（合并稿用 `parties`）、`court`、`filed_at`、`members`、`tags`、`material_count`、`output_count`

### 4.5 `MaterialItem`

| 字段 | 类型 | 说明 | 前端曾误用 |
|---|---|---|---|
| `material_id` | string | | ✅ |
| `case_id` | string | | ✅ |
| `source_type` | enum | `upload` / `draft` / `contract` | ❌ 误用为 `kind` |
| `source_id` | string | 来源实体 ID | ✅ |
| `title` | string | 材料标题 | ❌ 误用为 `name` |
| `snippet` | string | 摘要片段 | ❌ 未用 |
| `created_at` | date-time | | ✅ |

**前端必须删除**：`name`（改 `title`）、`kind`（改 `source_type`）、`size`、`document_id`

### 4.6 `TimelineItem`

| 字段 | 类型 | 说明 | 前端曾误用 |
|---|---|---|---|
| `timeline_id` | string | | ✅ |
| `case_id` | string | | ✅ |
| `at` | date-time | 发生时间 | ❌ 误用为 `occurred_at` |
| `title` | string | | ✅ |
| `detail` | string | | ✅ |
| `actor` | string | 操作人 | ✅ |

**前端必须删除**：`occurred_at`（改 `at`）、`kind`

### 4.7 `ArchiveResult`（B-06 / B-13 共用）

| 字段 | 类型 | 说明 |
|---|---|---|
| `target_type` | enum | `space` / `case` |
| `target_id` | string | 归档目标 ID |
| `archived_id` | string | 归档产物 ID |
| `archived_at` | date-time | |

> ⚠️ 合并稿 `ArchiveResult` **没有 `pending_space_document` 字段**。
> 任务书说「B-13 返回 201 + `pending_space_document:true`」，但合并稿的 `ArchiveResult` 只定义 4 个字段。
> 按任务书「以合并稿为准」+「不确定项选最简单实现记为假设」：
> **保留 201 状态码语义**，`pending_space_document` 作为**可选响应头/额外字段**，前端按「201 + 重新拉 A-05 文档列表确认」处理，不依赖该字段。

### 4.8 `ExportResult`（B-12）

| 字段 | 类型 | 说明 |
|---|---|---|
| `draft_id` | string | |
| `filename` | string | 建议文件名 |
| `content_type` | string | MIME |
| `content` | string | 正文（JSON 内联返回，不是文件流） |

### 4.9 统一响应封装

```json
{ "code": 0, "message": "ok", "data": {...}, "request_id": "..." }
```

错误体：`{ "code": <非0>, "message": "...", "detail": ..., "request_id": "..." }`

---

## 五、前端偏离与修正状态

### 5.1 已完成修正（2026-12-05）

前端 `src/types/contracts.ts`、`src/api/*` 已按合并稿**整体重写**，不再是局部修补：

| # | 位置 | 旧（偏离） | 新（契约） | 状态 |
|---|---|---|---|---|
| 1 | 条款 | `ReviewItem{clause_no,clause_title,position,original_text}` | `ClauseItem{clause_id,location,risk_level,issue,suggestion}` | ✅ 已改 |
| 2 | 合同状态 | `uploaded/reviewing/reviewed/failed/archived` | `pending/reviewing/completed/failed` | ✅ 已改 |
| 3 | 风险等级 | `high/medium/low/info` | `high/medium/low/none` | ✅ 已改 |
| 4 | 合同详情 | `size/ext/parser/text_excerpt/archive_document_id` | `parties/amount/clauses_count/risk_distribution/review_task` | ✅ 已改 |
| 5 | 合同接口 | `POST/GET /contracts/{id}/review` | 契约无此路径；审查随上传完成，结果在 B-03/B-04/B-05 | ✅ 已删 |
| 6 | 文书字段 | `template_key` / `content_format` / `version` | `doc_type`(中文枚举) / `facts` / `basis` / `archived_to` | ✅ 已改 |
| 7 | 文书归档 | `archive-to-space` + `archive-to-case` 两条 | `POST /drafts/{id}/archive` + body `{target,target_id}` | ✅ 已改 |
| 8 | 文书状态 | `draft/finalized/archived` | `draft/generated/archived` | ✅ 已改 |
| 9 | 案件名 | `title` | `name` | ✅ 已改 |
| 10 | 案件类型 | `civil/criminal/administrative/arbitration/non_litigation` | 中文枚举（民商事/劳动争议/…12 项） | ✅ 已改 |
| 11 | 案件状态 | `open/in_progress/suspended/closed` | `办理中/待开庭/已结案` | ✅ 已改 |
| 12 | 案件详情 | `material_count`/`output_count`/`members`/`tags`/`client_name`/`court`/`filed_at` | `materials_count`/`timeline_count`/`parties`/`description` | ✅ 已改 |
| 13 | 案件成果 | `CaseOutput` + `GET /cases/{id}/outputs` | 契约无 outputs 资源，统一并入 `materials` | ✅ 已删 |
| 14 | 材料 | `name`/`kind`/`size`/`document_id` | `title`/`source_type`(search/draft/contract/document)/`snippet` | ✅ 已改 |
| 15 | 时间线 | `occurred_at` / `kind` | `at`，删除 `kind` | ✅ 已改 |
| 16 | 首页 | `DashboardSummary` 9 字段 + `GET /dashboard/summary` | `OverviewData.totals`（7 字段）+ **A-12** `GET /overview` | ✅ 已改 |
| 17 | 登录 | `{username,password}` | `{email,password}`（LoginRequest） | ✅ 已改 |
| 18 | 空间 ID | `string` | **`number`**（SpaceSummary.space_id） | ✅ 已改 |
| 19 | 上传 | `POST /uploads` → `upload_id` 轮询 | **A-05** `POST /spaces/{id}/documents?name=` → `document_id` 轮询（A-07） | ✅ 已改 |
| 20 | 检索 | `POST /search` + `/search/categories` + `/search/{id}` | **A-09** `POST /retrieval/search`（单接口） | ✅ 已改 |
| 21 | 问答会话 | `/qa/conversations` 增删查列表 | 契约无；`conversation_id` 由 A-10 `meta` 事件返回 | ✅ 已删 |
| 22 | 引用 | `Citation{document_id,document_name,snippet,position,space_id}` | `CitationItem{index,document_id,document_name,chunk_id,seq,snippet,locator_ok,locator}` | ✅ 已改 |
| 23 | SSE 事件 | `{type:'delta'|'citation'|'done'|'error'}` | `{event:'meta'|'delta'|'citations'|'done'|'error', data}` | ✅ 已改 |
| 24 | 新建空间 | `POST /spaces` | 契约无此接口，删除入口 | ✅ 已删 |
| 25 | 空间文档列表 | `GET /spaces/{id}/documents` | 契约无；用 A-03 详情的 `documents` 字段 | ✅ 已改 |
| 26 | B 侧 baseURL | 无 `/api/v1` 前缀 | `http://127.0.0.1:8001/api/v1` | ✅ 已改 |

### 5.2 剩余的视图/mock 同步改造（进行中）

类型与 API 层已 0 编译错误；`src/mock/*` 与 `src/views/*` 因字段改名需要同步，
正在按上表逐项重写（`__e2e.spec.ts` 一并更新）。

---

## 六、Error code 枚举

后端 B 实现 11 项（`app/errors.py` `ErrorCode`），合并稿用 `description: 1000-1010`
描述性写法，实际一致；B 片段已补成显式枚举 + `x-kh-code-map`。

| 码 | 名称 | HTTP | 含义 |
|---|---|---|---|
| 1000 | BAD_REQUEST | 400 | 请求参数错误 |
| 1001 | UNAUTHORIZED | 401 | 未认证 / token 无效或过期 |
| 1002 | FORBIDDEN | 403 | 已认证但无权限 |
| 1003 | NOT_FOUND | 404 | 资源不存在 |
| 1004 | METHOD_NOT_ALLOWED | 405 | 方法不允许 |
| 1005 | CONFLICT | 409 | 冲突（重复归档 / 案号重复 / 重复上传） |
| 1006 | TOO_MANY_REQUESTS | 429 | 限流 |
| 1007 | INTERNAL_SERVER | 500 | 服务内部错误 |
| 1008 | SERVICE_UNAVAILABLE | 503 | 依赖服务不可用（如归档时 A 不可达） |
| 1009 | TIMEOUT | 504 | 上游超时 |
| 1010 | VALIDATION | 422 | 参数校验失败（Pydantic） |
