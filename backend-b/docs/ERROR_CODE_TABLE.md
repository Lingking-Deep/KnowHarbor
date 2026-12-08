# 后端 B 错误码表（合并契约 v2 · 与后端 A 逐条一致）

> 生成时间：2026-12-05
> 权威来源（只读引用，未改动 A 的任何文件）：
> - `F:\DSH数据\workspace\knowharbor-demo-3d-a\backend-a\app\errors.py`
>   - `class ErrorCode(IntEnum)`：第 22-33 行
>   - `DEFAULT_MESSAGES`：第 36 行起
>   - `_HTTP_STATUS_TO_CODE`：第 135 行起
> - 合并稿 `F:\DSH数据\workspace\knowharbor-demo-3d-a\openapi.yaml`
>   - `components.schemas.ErrorEnvelope`：第 3039 行起
> - 本包运行时导入：`backend-b/app/errors.py`（`ErrorCode` / `DEFAULT_MESSAGES` / `_HTTP_STATUS_TO_CODE`）
>  与 `backend-b/app/api/common.py::_HTTP_TO_ERROR`

抽取方式：**机械对照，不手抄编造**。
`tests/test_error_shape.py::test_code_table_is_identical_to_backend_a` 用 `ast` 只读解析 A 的
`errors.py`，把 `ErrorCode` 成员、`DEFAULT_MESSAGES`、`_HTTP_STATUS_TO_CODE` 三张表逐项与 B 的
运行时对象比对（枚举名 / 数值 / 中文文案 / HTTP 映射四维全等），任何一项不一致即失败。

---

## 一、主表：HTTP 状态 | 数字 code | 枚举名 | 默认中文 message | 出现在哪些 B 场景

| HTTP 状态 | 数字 code | 枚举名 | 默认中文 message | 出现在哪些 B 场景 |
|---|---|---|---|---|
| 400 | **1000** | `BAD_REQUEST` | 请求参数错误 | B **没有主动抛 `bad_request` 的分支**；仅当框架/网关抛出 400 `StarletteHTTPException` 时由 `http_exception_handler` 映射（码表保留、可用） |
| 401 | **1001** | `UNAUTHORIZED` | 未认证或凭证已失效 | 认证门禁 `middleware.py::_unauthorized`（无 Bearer / 验签失败 / 验库失败 / 用户停用）；`deps.py::get_principal`、`get_access_token`；`security.py::decode_access_claims`（过期 / type 非 access / 签名不符）；归档时 A 回 401（`services/archive.py`） |
| 403 | **1002** | `FORBIDDEN` | 无权访问该资源 | `deps.py::require_write`（viewer 有读无写）；归档时 A 回 403（无该空间写权限） |
| 404 | **1003** | `NOT_FOUND` | 资源不存在 | 所有资源定位查库失败（合同 / 文书 / 案件 / 案件材料来源）；归档时 A 回 404（空间不存在）；`http_exception_handler` 对未知路由统一回 `message="接口不存在"` |
| 405 | **1004** | `METHOD_NOT_ALLOWED` | 请求方法不允许 | `http_exception_handler`（如 `DELETE /api/v1/drafts`），实测于 `tests/test_errors.py` |
| 409 | **1005** | `CONFLICT` | 资源状态冲突 | 合同内容指纹重复上传（`contracts.upload`）；案号重复（`cases.create`）；重复归档到同一目标（`archive._assert_link_absent`，B-06 / B-13）；A 回 409 且无法定位已有 document_id |
| 413 | **1000** | `BAD_REQUEST` | 请求参数错误 | 映射存在（A 同款），B 的超限分支走 **422/1010**（`contracts.upload`：`文件超过大小上限`），故 B 运行时不产生 413 |
| 415 | **1000** | `BAD_REQUEST` | 请求参数错误 | 映射存在（A 同款），B 的上传体不经 `Content-Type` 分派（raw octet-stream 固定），故 B 运行时不产生 415 |
| 422 | **1010** | `VALIDATION` | 请求参数校验失败 | 业务校验：标题为空 / 必填缺失 / 上传内容为空 / 不支持的合同格式 / 超限 / 非法 `target` / 文书内容为空；框架校验：`validation_exception_handler`（Pydantic 校验失败、坏 JSON、非法枚举值、类型错误） |
| 429 | **1006** | `TOO_MANY_REQUESTS` | 请求过于频繁 | 映射存在（A 同款）；**B 未实现限流**，故运行时不产生 |
| 500 | **1007** | `INTERNAL_SERVER` | 服务器内部错误 | `unhandled_exception_handler`（未捕获异常，堆栈只进日志、响应体不含内部细节） |
| 503 | **1008** | `SERVICE_UNAVAILABLE` | 服务暂时不可用 | 归档/查空间时连不上后端 A（`a_client`）；A 若返回 201 但缺 `document_id`；A 返回非约定状态 |
| 504 | **1009** | `TIMEOUT` | 请求超时 | 调用后端 A 超时（`a_client`：归档 10s / 查空间 10s，`KH_A_TIMEOUT_SECONDS`） |

> 说明：`400/413/415` 三个 HTTP 状态在 A 的映射里都落到 **1000**（同一个码），所以上表有 13 行
> 却只有 11 个数字码 —— 与 A 的 `_HTTP_STATUS_TO_CODE` 完全一致，**没有一个是编造的**。

---

## 二、码表全文（逐条抄录，含 A 的行号）

### 2.1 `ErrorCode(IntEnum)`（A `errors.py` 第 22-33 行，共 11 项）

| 数字 | 枚举名 | A 行号 | B 是否已用 |
|---|---|---|---|
| 1000 | `BAD_REQUEST` | 23 | 码表 + 400/413/415 映射（无主动分支） |
| 1001 | `UNAUTHORIZED` | 24 | 已用（认证门禁 / 验签 / 查库 / A 回 401） |
| 1002 | `FORBIDDEN` | 25 | 已用（写权限 / A 回 403） |
| 1003 | `NOT_FOUND` | 26 | 已用（查库为空 / A 回 404 / 未知路由） |
| 1004 | `METHOD_NOT_ALLOWED` | 27 | 已用（405 处理器） |
| 1005 | `CONFLICT` | 28 | 已用（重复上传 / 案号重复 / 重复归档） |
| 1006 | `TOO_MANY_REQUESTS` | 29 | 码表 + 429 映射（无限流分支） |
| 1007 | `INTERNAL_SERVER` | 30 | 已用（未捕获异常处理器） |
| 1008 | `SERVICE_UNAVAILABLE` | 31 | 已用（A 不可达 / 异常状态） |
| 1009 | `TIMEOUT` | 32 | 已用（A 超时） |
| 1010 | `VALIDATION` | 33 | 已用（业务校验 + 框架校验） |

### 2.2 `DEFAULT_MESSAGES`（A `errors.py` 第 36 行起，共 11 条）

```
1000 BAD_REQUEST           请求参数错误
1001 UNAUTHORIZED          未认证或凭证已失效
1002 FORBIDDEN             无权访问该资源
1003 NOT_FOUND             资源不存在
1004 METHOD_NOT_ALLOWED    请求方法不允许
1005 CONFLICT              资源状态冲突
1006 TOO_MANY_REQUESTS     请求过于频繁
1007 INTERNAL_SERVER       服务器内部错误
1008 SERVICE_UNAVAILABLE   服务暂时不可用
1009 TIMEOUT               请求超时
1010 VALIDATION            请求参数校验失败
```

### 2.3 `_HTTP_STATUS_TO_CODE`（A `errors.py` 第 135 行起，共 13 条）

```
400 -> 1000 BAD_REQUEST          401 -> 1001 UNAUTHORIZED
403 -> 1002 FORBIDDEN            404 -> 1003 NOT_FOUND
405 -> 1004 METHOD_NOT_ALLOWED   409 -> 1005 CONFLICT
413 -> 1000 BAD_REQUEST          415 -> 1000 BAD_REQUEST
422 -> 1010 VALIDATION           429 -> 1006 TOO_MANY_REQUESTS
500 -> 1007 INTERNAL_SERVER      503 -> 1008 SERVICE_UNAVAILABLE
504 -> 1009 TIMEOUT
```

`app/api/common.py::_HTTP_TO_ERROR` 是同一张表的逐条副本（13/13），
`error_responses(422)` 若查不到映射会直接 `KeyError` —— 因此「表被抄全」有静态失败兜底。

### 2.4 合并稿 `ErrorEnvelope`（`openapi.yaml` 第 3039 行起）与本包片段

合并稿原文：

```yaml
ErrorEnvelope:
  type: object
  required: [code, message]
  description: 合并契约 v2 错误体：字段固定 code / message / detail（+request_id 追踪）
  properties:
    code: {type: integer, description: 1000-1010，与 Go 后端一致}
    message: {type: string}
    detail: {description: 可选细节：参数错误列表 / 冲突资源信息等}
    request_id: {type: string}
```

本包片段（`openapi/openapi_b_fragment.yaml`）在这个骨架上补了**显式枚举**与码名映射，
使「1000-1010 是可枚举的」不再只靠一句描述：

```yaml
code:
  type: integer
  description: 1000-1010，与后端 B app/errors.py ErrorCode 逐项一致
  enum: [1000, 1001, 1002, 1003, 1004, 1005, 1006, 1007, 1008, 1009, 1010]
  x-kh-code-map:
    '1000': BAD_REQUEST
    ...
    '1010': VALIDATION
```

四个字段 `code / message / detail / request_id` 与合并稿一致，未新增、未改名。

---

## 三、B 的运行时信封事实

| 场景 | 体 | 键集（实测） |
|---|---|---|
| 成功 | `{"code":0,"message":"ok","data":...,"request_id":"req_..."}` | `{code, message, data, request_id}` |
| 失败 | `{"code":<int>,"message":"...","detail":<any|null>,"request_id":"req_..."}` | `{code, message, detail, request_id}` |

- `code` 一律 `int`（`error_body()` 里 `int(code)` 强制转换，`IntEnum` 落到 JSON 也是数字）；
- `detail` 键**恒存在**，值可为 `null`；有信息时**不丢**（参数错误列表、冲突资源 id、A 的异常体等）；
- `request_id` 与响应头 `X-Request-ID` 一致（含 500；见 `docs/SELF_CHECK.md` 的修复记录）；
- HTTP 状态码不变（信封只加字段，不改语义）。

---

## 四、结论（任务书要求明确写出的两条）

### 4.1 1000 / 1004 / 1006 / 1007 在后端 A 的实现里都有定义，所以可用，非编造

| 码 | A 的定义位置 | 结论 |
|---|---|---|
| **1000** `BAD_REQUEST` | `ErrorCode.BAD_REQUEST`（第 23 行）+ `DEFAULT_MESSAGES` + `_HTTP_STATUS_TO_CODE` 的 400/413/415 三项 | A 已定义；B 的码表与 13 条映射逐条保留，**可用** |
| **1004** `METHOD_NOT_ALLOWED` | `ErrorCode.METHOD_NOT_ALLOWED`（第 27 行）+ 405 映射 | A 已定义；B 的 405 处理器真实产出，**运行时实测可达** |
| **1006** `TOO_MANY_REQUESTS` | `ErrorCode.TOO_MANY_REQUESTS`（第 29 行）+ 429 映射 | A 已定义；B 保留码表与映射，**当前无限流分支不产出** |
| **1007** `INTERNAL_SERVER` | `ErrorCode.INTERNAL_SERVER`（第 30 行）+ 500 映射 | A 已定义；B 的未捕获异常处理器真实产出，**运行时实测可达（500/1007）** |

B 侧共用到 11 个码中的全部 11 个（其中 1000 / 1006 只在码表与映射中保留、无触发分支），
**没有任何一个码是 A 里不存在、由本包臆造的**。可对照第 2.1 节「B 是否已用」列。

### 4.2 B 是否所有路径都用对

**是，20 个操作全部用对**，四份独立证据：

| 证据 | 位置 | 结论 |
|---|---|---|
| 码表逐项等值 | `tests/test_error_shape.py::test_code_table_is_identical_to_backend_a` | 枚举 11 项 / 文案 11 条 / HTTP 映射 13 条，四维全等；A 的码集 = B 的码集 = `range(1000,1011)` |
| 成功一律 code 0 | `tests/test_error_shape.py::test_success_envelope_shape*`、`scripts/check_contract.py` | 21/21 操作成功响应 `code==0`、`message=="ok"`、键集恰为 4 项 |
| 失败一律数字码 + 6 态实测 | `tests/test_error_shape.py`（401/403/404/409/422/500 各 ≥1 例）、`scripts/check_contract.py` | 六种状态全部 `int` ∈ [1000,1010]，`detail` 键存在，`request_id` 与头一致 |
| 源码层无字符串码 | `tests/test_error_shape.py::test_no_string_error_codes_in_source` | `app/` 全量扫描：`"code": "1001"` / `code='1001'` / `code=str(...)` 形态 **0 处** |

补充：`app/api.py`（487 行历史遗留）**未被引用**，且被同名包 `app/api/` 完全遮蔽
（`import app.api` 解析到 `app/api/__init__.py`，`__path__` 存在），因此它里面的
`raise validation_error(...)` 不可能进入运行时链路。详见 `docs/CONTRACT_CHECK_REPORT.md` 第 4 节。