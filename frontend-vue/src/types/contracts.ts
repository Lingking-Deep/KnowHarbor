/**
 * 合并契约类型（与 `F:\DSH数据\workspace\knowharbor-demo-3d-a\openapi.yaml` 对齐）
 * 后端 A 20 操作 + 后端 B 21 方法 = 41 条接口 / 34 路径
 * 所有字段必须出自契约；页面代码不得发明字段。
 */

/* ==========================================================================
 * 一、公共基础类型（不属于某一条接口，被多条接口共享）
 * ========================================================================== */

/**
 * 统一响应包装。后端 A 与后端 B 均使用该信封。
 * `code === 0` 表示成功；非 0 由 httpA/httpB 的响应拦截器统一抛 ApiError。
 */
export interface ApiEnvelope<T> {
  code: number
  message: string
  data: T
  request_id?: string
}

/** 分页结果包装。page 从 1 开始计数。 */
export interface Paged<T> {
  items: T[]
  total: number
  page: number
  page_size: number
}

/** 风险等级。合同审查 / 条款风险共用。 */
export type RiskLevel = 'high' | 'medium' | 'low' | 'info'

/**
 * 合同解析器种类与文档状态机 —— 定义见本文件「二、后端 A」段
 * （ParserKind: markitdown / simple / fallback；DocStatus: pending / parsing / ready / failed）。
 */

/**
 * 9 类检索类型枚举。
 * 案例 / 法规 / 观点 / 法讯 / 行政处罚 / 检察文书 / 法官 / 律师 / 律所
 */
export type SearchCategory =
  | 'case'
  | 'statute'
  | 'opinion'
  | 'news'
  | 'penalty'
  | 'procuratorate'
  | 'judge'
  | 'lawyer'
  | 'firm'

/** 检索类型的展示元信息（A14 返回）。 */
export interface SearchCategoryMeta {
  key: SearchCategory
  label: string
  count: number
}

/** 用户主体。 */
export interface User {
  user_id: string
  username: string
  display_name: string
  role: string
  avatar_url?: string | null
}

/**
 * 引用（问答 / 检索引用点开原文的核心结构）。
 * `position` 为可读位置串，如 "第 3 页 第 2 段" 或 "offset 1200-1480"。
 */
export interface Citation {
  document_id: string
  document_name: string
  snippet: string
  position: string
  space_id: string
}

/**
 * 问答 SSE 流式事件 —— 定义见本文件「二、后端 A」的 QaStreamEvent
 * （事件名与后端实际推送一致：meta / delta / citations / done / error）。
 */

/**
 * ⚠️ 以下旧类型已按合并稿重写，实际定义在「二、后端 A」与「三、后端 B」两段：
 *
 *   Space / DocumentRow / UploadTask   →  SpaceSummary / DocumentModel / UploadData
 *   ReviewItem（clause_no/position/…） →  ClauseItem（clause_id/location/…）
 *   RiskDistribution（含 info 档）      →  RiskDistribution（只有 high/medium/low）
 *   ContractReview（/review 接口产物）  →  ContractDetail + ClauseItemListData
 *   ArchiveToSpaceResponse              →  ArchiveResult（target=space）
 *   DashboardSummary / DashboardTodo    →  OverviewData / OverviewTotals（A-12）
 */

/**
 * 首页数字（合并稿 A-12 `GET /api/v1/overview` 的 `OverviewTotals`）。
 *
 * ⚠️ 首页聚合属于**后端 A** 的职责（A-12），不是 B 侧。
 * 原 `DashboardSummary`（active_case_count / pending_contract_count / …）
 * 与契约里的 `OverviewTotals` 完全不是一套字段，这里按合并稿更正。
 * 所有值由后端 SQL 聚合产出，前端不得写死或本地兜底。
 */
export interface OverviewTotals {
  spaces: number
  documents: number
  chunks: number
  conversations: number
  answers: number
  citations: number
  questions_today: number
}

/** A-12 `OverviewData`（合并稿定义）。 */
export interface OverviewData {
  generated_at: string
  scope: Record<string, unknown>
  totals: OverviewTotals
  documents_by_status: Record<string, number>
  documents_by_type: Record<string, number>
  tasks: Record<string, number>
  todo: Record<string, number>
  spaces: Record<string, unknown>[]
  recent_documents: Record<string, unknown>[]
  recent_answers: Record<string, unknown>[]
  last_failed_task?: Record<string, unknown> | null
}

/* ==========================================================================
 * 二、后端 A —— 20 个操作（A-01 .. A-20）
 *
 * 唯一基准：合并冻结总契约 openapi.yaml 的 A 侧 schema。
 * baseURL = VITE_API_A_BASE = /api，各函数自带 /v1 前缀 → /api/v1/xxx
 *
 * ⚠️ 与旧版前端类型的差异（全部按契约更正）：
 *   - 登录用 `email` + `password`（不是 username）；返回 `access_token` / `user` / `spaces`
 *   - 空间 ID 是 **整数**（不是字符串）；空间有 `purpose` / `parsed_count` / `failed_count`
 *   - 文档上传是 `POST /spaces/{id}/documents`（不是 `/uploads`），文件名走 query `name`
 *   - 上传返回 `{document, task, space_id}`，不是 `upload_id`
 *   - 检索是 `POST /retrieval/search`（不是 `/search`），返回 `SearchData`
 *   - 问答只有 `POST /qa/ask`（SSE）与 `GET /qa/{conversation_id}/citations`，
 *     **没有** conversation 的增删查列表接口
 *   - 首页是 A-12 `/overview`，用 `OverviewTotals`
 * ========================================================================== */

/* ---------------------------------------------------------------- 5.1 登录 */

/** A-01 登录请求（合并稿 LoginRequest：邮箱 + 密码）。 */
export interface LoginRequest {
  email: string
  password: string
}

/** 登录用户（合并稿 LoginUser）。user_id / tenant_id 是整数。 */
export interface LoginUser {
  user_id: number
  email: string
  name: string
  role: string
  tenant_id: number
}

/** A-01 登录返回（合并稿 LoginData）。 */
export interface LoginData {
  access_token: string
  token_type: string
  expires_in: number
  user: LoginUser
  spaces: SpaceSummary[]
  /**
   * 刷新令牌（2026-12-09 新增）。
   * 后端 `/auth/login` 与 `/auth/refresh` 都返回该字段（默认 7 天有效），
   * 前端必须落盘：access_token 默认 24h 过期，缺了它就无法自动续期，
   * 表现为首页反复弹「数据加载失败」。
   */
  refresh_token?: string
}

/* ---------------------------------------------------------------- 5.2 知识空间 */

/**
 * 空间角色（合并稿 SpaceSummary.role 枚举）。
 * owner = 工作空间 owner（可见全部空间）；其余取 kb_members 授权角色 viewer/editor/manager。
 */
export type SpaceRole = 'owner' | 'manager' | 'editor' | 'viewer'

/** 知识空间（合并稿 SpaceSummary）。space_id 是整数。 */
export interface SpaceSummary {
  space_id: number
  name: string
  description: string
  purpose: string
  /**
   * 来源作用域（13.docx 第 10 条，服务端下发）：
   *   law  = 公开法律文献（仅「法律检索」可见）
   *   case = 私有案件库（仅「案件管理」可见）
   *   ''   = 未标注（两类检索都不纳入）
   */
  source_scope?: string
  role?: SpaceRole
  doc_count: number
  parsed_count: number
  failed_count: number
  created_at: string
}

/** A-02 空间列表（合并稿 SpaceListData）。 */
export interface SpaceListData {
  items: SpaceSummary[]
  total: number
}

/** A-03 空间详情（合并稿 SpaceDetailData）。 */
export interface SpaceDetailData {
  space: SpaceSummary
  documents: DocumentModel[]
  member_count: number
}

/** 空间成员（合并稿 SpaceMembersData.items 元素）。 */
export interface SpaceMember {
  user_id: number
  name: string
  email: string
  role: SpaceRole
}

/** A-04 空间成员（合并稿 SpaceMembersData）。 */
export interface SpaceMembersData {
  space_id: number
  space_name: string
  items: SpaceMember[]
  total: number
}

/* ---------------------------------------------------------------- 5.3 文档 */

/** 解析器（合并稿 DocumentModel.parser，三选一）。 */
export type ParserKind = 'markitdown' | 'simple' | 'fallback'

/** 文档处理状态（合并稿 DocumentModel.status）。 */
// 后端 A 的实际取值是 parsed（不是 ready）；ready 作为历史别名保留，避免旧数据渲染成「未知」
export type DocStatus = 'pending' | 'parsing' | 'parsed' | 'ready' | 'failed'

/** 文档（合并稿 DocumentModel）。 */
export interface DocumentModel {
  document_id: string
  space_id: number
  name: string
  doc_type: string
  ext: string
  size: number
  sha256: string
  status: DocStatus
  parser?: ParserKind | null
  attempt: number
  max_attempts: number
  chunk_count: number
  error?: string | null
  created_at: string
  updated_at: string
  parsed_at?: string | null
}

/** 任务台账（合并稿 TaskModel）。 */
export interface TaskModel {
  task_id: string
  task_type: string
  status: string
  attempt: number
  max_attempts: number
  resource_id?: string | null
  last_error?: string | null
  created_at: string
  updated_at: string
}

/** A-05 上传文档返回（合并稿 UploadData）。文件名走 query `name`。 */
export interface UploadData {
  document: DocumentModel
  task: TaskModel
  space_id: number
}

/** A-06 文档详情（合并稿 DocumentDetailData）。 */
export interface DocumentDetailData {
  document: DocumentModel
  task?: TaskModel | null
}

/** A-07 解析状态（合并稿 ParseStatusData）。 */
export interface ParseStatusData {
  document_id: string
  space_id: number
  status: DocStatus
  parser?: ParserKind | null
  attempt: number
  max_attempts: number
  chunk_count: number
  error?: string | null
  task?: TaskModel | null
  updated_at: string
}

/* ---------------------------------------------------------------- 5.4 检索 */

/** A-09 检索请求（合并稿 SearchRequest）。 */
export interface SearchRequest {
  query: string
  space_ids?: Array<number | string>
  top_k?: number
  doc_types?: string[]
  /**
   * 检索作用域（13.docx 第 10 条）：public=法律文献（法律检索），
   * case=案件库（案件管理）。服务端强制隔离，越界空间会被丢弃。
   */
  scope?: 'public' | 'case' | 'any'
}

/** 位置定位（合并稿 Locator）。 */
export interface Locator {
  page?: number | null
  line_start?: number | null
  line_end?: number | null
}

/** 检索命中片段（合并稿 SearchItem）。 */
export interface SearchItem {
  chunk_id: string
  document_id: string
  document_name: string
  doc_type: string
  space_id: number
  seq: number
  score: number
  snippet: string
  locator?: Locator
}

/** 检索范围（合并稿 SearchScope）。 */
export interface SearchScope {
  space_ids: number[]
}

/** A-09 检索结果（合并稿 SearchData）。 */
export interface SearchData {
  query: string
  scope: SearchScope
  top_k: number
  total_candidates: number
  items: SearchItem[]
  /** 无命中时 true —— 前端据此显示空结果态 */
  empty: boolean
  took_ms: number
  /**
   * 本次检索所用的策略（后端回传，决定 `SearchItem.score` 的含义）。
   *
   * 2026-12-09 补：后端的 `score` 字段在不同策略下**语义不同**——
   *   - `vector`           → 向量余弦相似度，0~1（实测 0.713243）
   *   - `keyword`          → 关键词在片段内的命中次数，整数（实测 9.0 / 10.0）
   *   - `keyword-fallback` → 同为命中次数
   * 前端必须据此区分命名与单位，否则命中 9 次会被显示成「相似度 900.0%」。
   */
  strategy?: string
  /** 排序加速实现（`numpy` / `python`），仅用于观测 */
  accelerator?: string
}

/* ---------------------------------------------------------------- 5.5 问答 */

/** A-10 提问请求（合并稿 AskRequest）。 */
export interface AskRequest {
  question: string
  space_ids?: number[]
  conversation_id?: string | null
  citations_enabled: boolean
  top_k?: number
}

/** 问答引用项（合并稿 CitationItem）。 */
export interface CitationItem {
  index: number
  document_id?: string | null
  document_name: string
  chunk_id?: string | null
  seq?: number | null
  snippet: string
  /** 原文定位是否可用（不可用时前端不给「查看原文」链接） */
  locator_ok: boolean
  locator?: Record<string, unknown>
  /**
   * 答案是否真的引用了这条（2026-12-10）。
   * 召回条数 ≠ 引用条数：检索固定返回 top_k 条，答案可能只用其中一条。
   * 后端保留全部召回并逐条标注，前端据此区分「已引用」与「仅召回」。
   */
  cited?: boolean
}

/** A-11 会话引用（合并稿 CitationData）。 */
export interface CitationData {
  conversation_id: string
  message_id?: string | null
  answer?: string | null
  count: number
  items: CitationItem[]
}

/**
 * A-10 的 SSE 流式事件 —— 与后端 `app/services/qa.py` 实际推送的事件名逐字一致。
 *
 * 事件序列：`meta` → `delta`* → `citations` → `done`（异常时插 `error` 再收 `done`）
 *   meta      {conversation_id, message_id, question, scope, retrieved, citations_enabled}
 *   delta     {text}
 *   citations {message_id, conversation_id, count, items[]}
 *   done      {message_id, conversation_id, finish_reason, answer_chars, citations, error}
 *   error     {code, message}
 */
export type QaStreamEvent =
  | {
      event: 'meta'
      data: {
        conversation_id: string
        message_id: string
        retrieved: number
        citations_enabled: boolean
      }
    }
  | { event: 'delta'; data: { text: string } }
  | {
      event: 'citations'
      data: {
        conversation_id: string
        message_id: string
        count: number
        items: CitationItem[]
      }
    }
  | {
      event: 'done'
      data: {
        conversation_id: string
        message_id: string
        finish_reason: string
      }
    }
  | { event: 'error'; data: { code: number; message: string } }

/* ---------------------------------------------------------------- 5.6 设置 */

/** A-13 / A-14 常规设置：四个可写项（合并稿 GeneralUpdateRequest 逐字对应）。 */
export type GeneralLanguage = 'zh-CN' | 'en-US' | 'system'
export type GeneralTheme = 'light' | 'dark' | 'system'
export type GeneralFontFamily = 'system' | 'microsoft-yahei' | 'pingfang'
export type GeneralFontSize = 'small' | 'normal' | 'large'

/** A-13 返回的单选项（后端 options 数组元素）。 */
export interface GeneralOption {
  value: string
  label: string
}

/** A-13 `values` 段：四项当前值。 */
export interface GeneralSettingsValues {
  language: GeneralLanguage
  theme: GeneralTheme
  font_family: GeneralFontFamily
  font_size: GeneralFontSize
}

/** A-13 / A-14 常规设置面板（SettingsPanelData 的 general 段）。 */
export interface GeneralSettings {
  panel: string
  title?: string
  values: Partial<GeneralSettingsValues>
  options?: Partial<Record<keyof GeneralSettingsValues, GeneralOption[]>>
  editable?: boolean
}

/** A-13 / A-14 请求体（合并稿 GeneralUpdateRequest）。 */
export interface GeneralUpdateRequest {
  language?: GeneralLanguage
  theme?: GeneralTheme
  font_family?: GeneralFontFamily
  font_size?: GeneralFontSize
}

/** A-20 解析引擎切换请求（合并稿 ParserUpdateRequest）。 */
export interface ParserUpdateRequest {
  parser: ParserKind
}

/** 设置面板通用返回（合并稿 SettingsPanelData，各面板结构不同，用 Record 兜底）。 */
export interface SettingsPanelData {
  panel: string
  [key: string]: unknown
}

/* ==========================================================================
 * 三、后端 B —— 20 个方法（B-01 .. B-20）
 *
 * 唯一基准：合并冻结总契约 openapi.yaml 的 B 侧 18 个 schema。
 * baseURL = VITE_API_B_BASE = http://127.0.0.1:8001（独立服务，不并进 backend-python/）
 *
 * ⚠️ 本段字段名与合并稿逐字一致，禁止改写：
 *   - 条款用 clause_id / location（不是 clause_no / position / original_text）
 *   - 合同状态 pending / reviewing / completed / failed；风险 high / medium / low / none
 *   - 案件名用 name（不是 title）；文书类型用 doc_type（不是 template_key）
 *   - 材料用 title / source_type / snippet；时间线用 at（不是 occurred_at）
 *   - 合并稿没有 CaseOutput 资源，案件产物统一走 materials（B-18 / B-19）
 * ========================================================================== */

/* ---------------------------------------------------------------- 4.1 合同 */

/** 合同审查状态机（合并稿 ContractSummary.status）。 */
export type ContractStatus = 'pending' | 'reviewing' | 'completed' | 'failed'

/** 合同风险等级（合并稿 ContractSummary.risk_level，无 info 档）。 */
export type ContractRiskLevel = 'high' | 'medium' | 'low' | 'none'

/** 合同审查任务（合并稿 ContractSummary）。B-01 / B-03 / B-05 复用。 */
export interface ContractSummary {
  contract_id: string
  name: string
  status: ContractStatus
  risk_level: ContractRiskLevel
  risk_count?: number
  case_id?: string | null
  /** 服务端已 join，前端不需再查 */
  case_name?: string | null
  created_at: string
  updated_at?: string
}

/** 风险分布（合并稿只有三档，无 info）。 */
export interface RiskDistribution {
  high: number
  medium: number
  low: number
}

/** 审查任务状态（合并稿 ContractDetail.review_task）。 */
export interface ContractReviewTask {
  task_id: string
  status: string
  /** 重试次数 */
  attempt: number
}

/** 合同详情（合并稿 ContractDetail = ContractSummary + 5 字段）。 */
export interface ContractDetail extends ContractSummary {
  parties?: string[]
  amount?: number | null
  clauses_count?: number
  risk_distribution?: RiskDistribution
  review_task?: ContractReviewTask | null
  /** 审查摘要；远程审查以「（DashScope 审查）」开头 */
  summary?: string
}

/** 合并稿 ClauseItem —— 条款字段唯一口径。 */
export interface ClauseItem {
  clause_id: string
  /** 条款位置（第几条第几款） */
  location: string
  risk_level: 'high' | 'medium' | 'low'
  /** 问题摘要 */
  issue: string
  /** 建议动作 */
  suggestion: string
}

/** 合并稿 ClauseItemListData（B-04）。 */
export interface ClauseItemListData {
  contract_id: string
  items: ClauseItem[]
  total: number
}

/** 合并稿 ContractListData（B-01）。 */
export interface ContractListData {
  items: ContractSummary[]
  total: number
}

/* ---------------------------------------------------------------- 4.2 文书 */

/** 文书类型（合并稿 DraftSummary.doc_type 枚举，中文值）。 */
export type DraftDocType = '民事起诉状' | '民事答辩状' | '律师函'

/** 文书状态机（合并稿 DraftSummary.status）。 */
export type DraftStatus = 'draft' | 'generated' | 'archived'

/** 文书列表项（合并稿 DraftSummary）。B-07 / B-09 复用。 */
export interface DraftSummary {
  draft_id: string
  title: string
  doc_type: DraftDocType
  case_id?: string | null
  case_name?: string | null
  status: DraftStatus
  word_count?: number
  created_at: string
  updated_at?: string
}

/** 文书归档去向（合并稿 DraftDetail.archived_to）。 */
export interface DraftArchivedTo {
  target_type: 'space' | 'case'
  target_id: string
}

/** 文书详情（合并稿 DraftDetail）。 */
export interface DraftDetail extends DraftSummary {
  facts?: string
  basis?: string[]
  content?: string
  archived_to?: DraftArchivedTo | null
}

/** 合并稿 DraftListData（B-07）。 */
export interface DraftListData {
  items: DraftSummary[]
  total: number
}

/* ---------------------------------------------------------------- 4.3 案件 */

/** 案件类型（合并稿中文枚举）。 */
export type CaseType =
  | '民商事'
  | '劳动争议'
  | '刑事案件'
  | '行政案件'
  | '知识产权'
  | '合同纠纷'
  | '婚姻家庭'
  | '建设工程'
  | '金融保险'
  | '侵权责任'
  | '公司股权'
  | '其他'

/** 案件状态（合并稿中文枚举）。 */
export type CaseStatus = '办理中' | '待开庭' | '已结案'

/** 案件列表项（合并稿 CaseSummary）。B-14 / B-16 复用。 */
export interface CaseSummary {
  case_id: string
  /** 案件名（不是 title） */
  name: string
  case_no: string
  case_type: CaseType
  owner_name: string
  /** 当前阶段，自由文本（如「立案审查」「一审开庭」） */
  stage: string
  status: CaseStatus
  updated_at: string
}

/** 案件详情（合并稿 CaseDetail）。 */
export interface CaseDetail extends CaseSummary {
  description?: string
  parties?: string[]
  materials_count?: number
  timeline_count?: number
  created_at?: string
}

/** 合并稿 CaseListData（B-14）。 */
export interface CaseListData {
  items: CaseSummary[]
  total: number
}

/* ---------------------------------------------------------------- 4.4 材料 */

/** 材料来源（合并稿 MaterialItem.source_type）。 */
export type MaterialSourceType = 'search' | 'draft' | 'contract' | 'document'

/** 案件关联材料（合并稿 MaterialItem）。 */
export interface MaterialItem {
  material_id: string
  case_id: string
  source_type: MaterialSourceType
  source_id?: string
  /** 材料标题（不是 name） */
  title: string
  snippet?: string
  created_at?: string
}

/** 合并稿 MaterialListData（B-18）。 */
export interface MaterialListData {
  case_id: string
  items: MaterialItem[]
  total: number
}

/* ---------------------------------------------------------------- 4.5 时间线 */

/** 案件时间线节点（合并稿 TimelineItem）。 */
export interface TimelineItem {
  timeline_id: string
  case_id: string
  /** 发生时间（不是 occurred_at） */
  at: string
  title: string
  detail?: string
  actor?: string
}

/** 合并稿 TimelineData（B-20）。 */
export interface TimelineData {
  case_id: string
  items: TimelineItem[]
}

/* ---------------------------------------------------------------- 4.6 归档与导出 */

/** 归档结果（合并稿 ArchiveResult）。B-06 / B-13 共用。 */
export interface ArchiveResult {
  target_type: 'space' | 'case'
  target_id: string
  archived_id?: string
  archived_at: string
}

/** 导出结果（合并稿 ExportResult，B-12）。正文内联返回，不是文件流。 */
export interface ExportResult {
  draft_id: string
  filename: string
  content_type?: 'text/plain'
  content: string
}

/* ---------------------------------------------------------------- 4.7 请求体 */

/** B-02 上传：原始字节走 body，文件名走 query `name`。 */
export interface B02_UploadQuery {
  name: string
  case_id?: string
}

/** B-06 归档审查报告到案件。 */
export interface B06_ArchiveRequest {
  case_id: string
  note?: string
}

/** B-08 新建文书。 */
export interface B08_CreateDraftRequest {
  title: string
  doc_type: DraftDocType
  case_id?: string
  facts?: string
}

/** B-10 保存草稿（整体覆盖正文）。 */
export interface B10_SaveDraftRequest {
  title?: string
  content?: string
  facts?: string
  basis?: string[]
  status?: DraftStatus
}

/** B-11 生成文书框架。 */
export interface B11_GenerateRequest {
  facts?: string
  basis?: string[]
}

/** B-13 归档文书（target=space 走 A 交接；target=case 存案件成果）。 */
export interface B13_ArchiveRequest {
  target: 'space' | 'case'
  target_id: string
}

/** B-15 新建案件。 */
export interface B15_CreateCaseRequest {
  name: string
  case_no: string
  case_type: CaseType
  owner_name?: string
  description?: string
}

/** B-17 更新案件（阶段流转）。 */
export interface B17_UpdateCaseRequest {
  stage?: string
  status?: CaseStatus
  owner_name?: string
}

/** B-19 关联材料到案件。 */
export interface B19_AddMaterialRequest {
  source_type: MaterialSourceType
  source_id: string
  title: string
  snippet?: string
}

/* ---------------------------------------------------------------- 4.8 查询参数 */

/** B-01 列表查询（合并稿 page/size）。 */
export interface B01_ListQuery {
  status?: ContractStatus
  keyword?: string
  page?: number
  size?: number
}

/** B-07 列表查询。 */
export interface B07_ListQuery {
  case_id?: string
  doc_type?: DraftDocType
}

/** B-14 列表查询。 */
export interface B14_ListQuery {
  status?: CaseStatus
  case_type?: CaseType
  keyword?: string
}
