/**
 * 后端 A —— 设置中心 API 客户端（SETTINGS_FULL_TASK §3）。
 *
 * 覆盖 9 个模块：
 *   3.1 general   常规设置（语言 / 主题 / 字体 / 字号）
 *   3.2 profile   用户信息（显示名 / 头像 / 改密码）
 *   3.3 members   成员管理（邀请 / 改角色 / 移除）
 *   3.4 defaults  默认配置（对话 / Embedding / 重排 / 视觉 / 解析引擎）
 *   3.5 models    模型配置（四类 CRUD + 连通性测试，走 /v1/models）
 *   3.6 vector    向量 / 重排 / 视觉三段参数
 *   3.7 parsers   解析引擎 CRUD + 存储引擎
 *   3.8 system    系统设置（注册模式等）
 *   3.9 api-keys  平台 API Key（明文仅创建时返回一次）
 *
 * 约定：`requestA` 已经把 `{success, data}` 解包成 `data`，这里只描述 data 的结构。
 * 类型就近定义在本文件，**不改** `@/types/contracts`（那是零改动基线文件）。
 */
import { requestA } from './httpA'
import type {
  GeneralSettings,
  GeneralUpdateRequest,
  SettingsPanelData
} from '@/types/contracts'

/* ---------------------------------------------------------------- 公共类型 */
export interface ValueOption {
  value: string
  label: string
}

export interface GeneralPanel {
  panel: string
  values: Record<string, string>
  options: Record<string, ValueOption[]>
  editable: boolean
}

/* ---------------------------------------------------------------- 3.2 用户 */
export interface ProfileUser {
  user_id: string
  name: string
  email: string
  avatar: string
  role: string
  is_active: boolean
  is_system_admin: boolean
  created_at: string | null
  tenant_name: string
}

export interface ProfilePanel {
  panel: string
  user: ProfileUser
  tenant: { id: number; name: string } | null
  role: string
  spaces: Array<{ space_id: string; space_name: string }>
  capabilities: Record<string, boolean>
  avatar_presets: string[]
  editable: boolean
  password_changed?: boolean
}

export interface ProfilePatch {
  display_name?: string
  avatar?: string
  old_password?: string
  new_password?: string
}

/* ---------------------------------------------------------------- 3.3 成员 */
export interface MemberItem {
  user_id: string
  name: string
  email: string
  role: string
  status: string
  joined_at: string | null
  avatar: string
}

export interface MembersPanel {
  panel: string
  spaces: Array<{ space_id: number; space_name: string; members: MemberItem[] }>
  items: MemberItem[]
  total: number
  invitations: Array<{ email: string; role: string; status: string; created_at: string | null }>
  roles: ValueOption[]
  can_manage: boolean
  self_user_id: string
  editable: boolean
  member?: MemberItem | null
}

/* ---------------------------------------------------------------- 3.5 模型 */
export type ModelType = 'chat' | 'embedding' | 'rerank' | 'vision'

export interface ModelItem {
  id: string
  name: string
  display_name: string
  type: ModelType | string
  provider: string
  base_url: string
  dim: number | null
  status: string
  is_default: boolean
}

export interface ModelPayload {
  name?: string
  display_name?: string
  type?: ModelType
  provider?: string
  base_url?: string
  dim?: number | null
  status?: string
}

export interface ModelTestResult {
  ok: boolean
  model_id: string
  reason: string
  elapsed_ms: number
}

/* ------------------------------------------------------------ 3.4 默认配置 */
export interface DefaultsPanel {
  panel: string
  values: Record<string, string | null>
  options: {
    models: Record<string, ValueOption[]>
    parsers: Array<ValueOption & { enabled?: boolean; is_default?: boolean }>
  }
  editable: boolean
}

/* --------------------------------------------------------- 3.6 向量/重排/视觉 */
export interface VectorPanel {
  panel: string
  values: { engine: string; collection: string; dim: number; metric: string; vectors?: number; chunks?: number }
  options: { engine: string[]; metric: string[] }
  editable: boolean
}

export interface RerankPanel {
  panel: string
  values: { enabled: boolean; model: string; recall_top_n: number; final_top_k: number }
  options: { models: ValueOption[] }
  editable: boolean
}

export interface VisionPanel {
  panel: string
  values: { model: string; provider: string; forbidden_families: string[] }
  options: { models: ValueOption[]; providers: string[] }
  editable: boolean
}

export interface InfraPanel {
  panel: string
  models: { items: ModelItem[] }
  vector: Record<string, unknown>
  rerank: Record<string, unknown>
  vision: Record<string, unknown>
  readonly: boolean
}

/* ---------------------------------------------------------- 3.7 解析/存储 */
export interface ParserItem {
  id: string
  label: string
  description: string
  enabled: boolean
  priority: number
  is_default: boolean
}

export interface StorageItem {
  id: string
  name: string
  provider: string
  root: string
  status: string
}

export interface ParsersPanel {
  panel: string
  options: ParserItem[]
  selected: string | null
  available: string[]
  doc_types: string[]
  impls: string[]
  storage: { instances: StorageItem[] }
  editable: boolean
}

export interface StoragePanel {
  panel: string
  values: StorageItem | null
  instances: StorageItem[]
  editable: boolean
}

/* ---------------------------------------------------------------- 3.8 系统 */
export interface SystemPanel {
  panel: string
  values: {
    registration_mode: string
    complex_password_enabled: boolean
    self_service_creation_enabled: boolean
    /** 注册默认空间策略：create_personal / tenantless / none（真落库） */
    space_strategy?: string
    space_quota: number
    default_role: string
  }
  options: { registration_mode: ValueOption[]; default_role: ValueOption[] }
  editable: boolean
}

/* ------------------------------------------------------------- 3.9 API Key */
export interface ApiKeyItem {
  id: string
  name: string
  masked: string
  prefix: string
  last4: string
  scopes: string[]
  expires_at: string | null
  last_used_at: string | null
  revoked: boolean
  revoked_at: string | null
  created_at: string
}

export interface ApiKeysPanel {
  panel: string
  items: ApiKeyItem[]
  total: number
  scopes?: string[]
  editable: boolean
}

export interface ApiKeyCreated {
  panel: string
  key: ApiKeyItem
  plaintext: string
  notice: string
}

/* ==================================================================== 3.1 */
export function getGeneralSettings(): Promise<GeneralSettings> {
  return requestA<GeneralSettings>({ url: '/v1/settings/general', method: 'GET' })
}

export function updateGeneralSettings(payload: GeneralUpdateRequest): Promise<GeneralSettings> {
  return requestA<GeneralSettings>({ url: '/v1/settings/general', method: 'PUT', data: payload })
}

/* ==================================================================== 3.2 */
export function getProfile(): Promise<ProfilePanel> {
  return requestA<ProfilePanel>({ url: '/v1/settings/profile', method: 'GET' })
}

export function patchProfile(payload: ProfilePatch): Promise<ProfilePanel> {
  return requestA<ProfilePanel>({ url: '/v1/settings/profile', method: 'PATCH', data: payload })
}

/* ==================================================================== 3.3 */
export function listMembers(): Promise<MembersPanel> {
  return requestA<MembersPanel>({ url: '/v1/settings/members', method: 'GET' })
}

export function inviteMember(payload: { email: string; role: string }): Promise<MembersPanel> {
  return requestA<MembersPanel>({ url: '/v1/settings/members', method: 'POST', data: payload })
}

/**
 * 创建成员（仅 Owner）：建号 + 初始密码，账号直接 active 可登录。
 * 与 inviteMember 的区别：邀请是 `password_hash=''` + `status='invited'`，创建则是可登录账号。
 */
export function createMember(payload: {
  email: string
  name?: string
  role: string
  password: string
}): Promise<MembersPanel> {
  return requestA<MembersPanel>({
    url: '/v1/settings/members/create',
    method: 'POST',
    data: payload
  })
}

export function updateMemberRole(userId: string, role: string): Promise<MembersPanel> {
  return requestA<MembersPanel>({
    url: `/v1/settings/members/${encodeURIComponent(userId)}`,
    method: 'PATCH',
    data: { role }
  })
}

export function removeMember(userId: string): Promise<MembersPanel> {
  return requestA<MembersPanel>({
    url: `/v1/settings/members/${encodeURIComponent(userId)}`,
    method: 'DELETE'
  })
}

/* ==================================================================== 3.4 */
export function getDefaults(): Promise<DefaultsPanel> {
  return requestA<DefaultsPanel>({ url: '/v1/settings/defaults', method: 'GET' })
}

export function updateDefaults(
  payload: Partial<Record<'chat' | 'embedding' | 'rerank' | 'vision' | 'parser', string | null>>
): Promise<DefaultsPanel> {
  return requestA<DefaultsPanel>({ url: '/v1/settings/defaults', method: 'PUT', data: payload })
}

/* ==================================================================== 3.5 */
/** 注意：`/v1/models` 直接返回数组（不是 `{items}`）。 */
export function listModels(): Promise<ModelItem[]> {
  return requestA<ModelItem[]>({ url: '/v1/models', method: 'GET' })
}

export function createModel(payload: ModelPayload): Promise<ModelItem> {
  return requestA<ModelItem>({ url: '/v1/models', method: 'POST', data: payload })
}

export function updateModel(id: string, payload: ModelPayload): Promise<ModelItem> {
  return requestA<ModelItem>({
    url: `/v1/models/${encodeURIComponent(id)}`,
    method: 'PATCH',
    data: payload
  })
}

export function deleteModel(id: string): Promise<{ id: string; deleted: boolean }> {
  return requestA<{ id: string; deleted: boolean }>({
    url: `/v1/models/${encodeURIComponent(id)}`,
    method: 'DELETE'
  })
}

export function testModel(id: string): Promise<ModelTestResult> {
  return requestA<ModelTestResult>({
    url: `/v1/models/${encodeURIComponent(id)}/test`,
    method: 'POST',
    timeout: 20_000
  })
}

/* ==================================================================== 3.6 */
export function getInfra(): Promise<InfraPanel> {
  return requestA<InfraPanel>({ url: '/v1/settings/infra', method: 'GET' })
}

export function getVector(): Promise<VectorPanel> {
  return requestA<VectorPanel>({ url: '/v1/settings/vector', method: 'GET' })
}

export function updateVector(payload: {
  engine?: string
  collection?: string
  dim?: number
  metric?: string
}): Promise<VectorPanel> {
  return requestA<VectorPanel>({ url: '/v1/settings/vector', method: 'PUT', data: payload })
}

export function getRerank(): Promise<RerankPanel> {
  return requestA<RerankPanel>({ url: '/v1/settings/rerank', method: 'GET' })
}

export function updateRerank(payload: {
  enabled?: boolean
  model?: string
  recall_top_n?: number
  final_top_k?: number
}): Promise<RerankPanel> {
  return requestA<RerankPanel>({ url: '/v1/settings/rerank', method: 'PUT', data: payload })
}

export function getVision(): Promise<VisionPanel> {
  return requestA<VisionPanel>({ url: '/v1/settings/vision', method: 'GET' })
}

export function updateVision(payload: {
  model?: string
  provider?: string
  forbidden_families?: string[]
}): Promise<VisionPanel> {
  return requestA<VisionPanel>({ url: '/v1/settings/vision', method: 'PUT', data: payload })
}

/* ==================================================================== 3.7 */
export function getParsers(): Promise<ParsersPanel> {
  return requestA<ParsersPanel>({ url: '/v1/settings/parsers', method: 'GET' })
}

/** 兼容旧签名：只切换默认解析引擎（A-20）。 */
export function updateParsers(payload: { parser: string }): Promise<ParsersPanel> {
  return requestA<ParsersPanel>({ url: '/v1/settings/parsers', method: 'PUT', data: payload })
}

export function createParser(payload: {
  id: string
  label: string
  description?: string
  priority?: number
  enabled?: boolean
}): Promise<ParsersPanel> {
  return requestA<ParsersPanel>({ url: '/v1/settings/parsers', method: 'POST', data: payload })
}

export function updateParser(
  id: string,
  payload: Partial<{ label: string; description: string; priority: number; enabled: boolean; is_default: boolean }>
): Promise<ParsersPanel> {
  return requestA<ParsersPanel>({
    url: `/v1/settings/parsers/${encodeURIComponent(id)}`,
    method: 'PATCH',
    data: payload
  })
}

export function deleteParser(id: string): Promise<ParsersPanel> {
  return requestA<ParsersPanel>({
    url: `/v1/settings/parsers/${encodeURIComponent(id)}`,
    method: 'DELETE'
  })
}

export function getStorage(): Promise<StoragePanel> {
  return requestA<StoragePanel>({ url: '/v1/settings/storage', method: 'GET' })
}

export function updateStorage(payload: {
  id?: string
  provider?: string
  root?: string
  status?: string
}): Promise<StoragePanel> {
  return requestA<StoragePanel>({ url: '/v1/settings/storage', method: 'PUT', data: payload })
}

/* ==================================================================== 3.8 */
export function getSystem(): Promise<SystemPanel> {
  return requestA<SystemPanel>({ url: '/v1/settings/system', method: 'GET' })
}

export function updateSystem(payload: Partial<SystemPanel['values']>): Promise<SystemPanel> {
  return requestA<SystemPanel>({ url: '/v1/settings/system', method: 'PUT', data: payload })
}

/* ==================================================================== 3.9 */
export function listApiKeys(): Promise<ApiKeysPanel> {
  return requestA<ApiKeysPanel>({ url: '/v1/settings/api-keys', method: 'GET' })
}

export function createApiKey(payload: {
  name: string
  scopes: string[]
  days?: number | null
}): Promise<ApiKeyCreated> {
  return requestA<ApiKeyCreated>({ url: '/v1/settings/api-keys', method: 'POST', data: payload })
}

export function revokeApiKey(id: string): Promise<ApiKeysPanel> {
  return requestA<ApiKeysPanel>({
    url: `/v1/settings/api-keys/${encodeURIComponent(id)}`,
    method: 'DELETE'
  })
}

export type { SettingsPanelData }

/** 审计日志（真实表 overlay_audit_events）。 */
export interface AuditEvent {
  id: number
  actor: string
  action: string
  target_type: string
  target_id: string
  detail: Record<string, unknown>
  created_at: string | null
}

export function listAuditEvents(limit = 50): Promise<{ items: AuditEvent[]; total: number }> {
  return requestA<{ items: AuditEvent[]; total: number }>({
    url: '/v1/settings/audit',
    method: 'GET',
    params: { limit }
  })
}

export function appendAuditEvent(payload: {
  action: string
  target_type?: string
  target_id?: string
  detail?: Record<string, unknown>
}): Promise<{ recorded: boolean }> {
  return requestA<{ recorded: boolean }>({ url: '/v1/settings/audit', method: 'POST', data: payload })
}
