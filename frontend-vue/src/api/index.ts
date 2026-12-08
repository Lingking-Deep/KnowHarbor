/**
 * API 层统一出口。
 *
 * 页面与 store 一律从这里 import，不要直接引用具体域文件，
 * 集中出口便于统一调整 baseURL 与错误处理策略。
 */

// ---- 后端 A：httpA / 错误类型 / token 工具 ----
export { default as httpA, requestA, ApiError, getToken, setToken, clearToken, TOKEN_STORAGE_KEY } from './httpA'

// ---- 后端 B：httpB ----
export { default as httpB, requestB } from './httpB'

// ---- 后端 A 域函数（A-01 .. A-20）----
export * from './auth'
export * from './spaces'
export * from './uploads'
export * from './documents'
export * from './search'
export * from './qa'
export * from './settings'

// ---- 后端 B 域函数（B-01 .. B-21）----
export * from './contracts'
export * from './drafts'
export * from './cases'
export { getOverview, getBOverview, getDashboardSummary } from './dashboard'
export type { BOverviewData } from './dashboard'

// ---- 契约类型统一再导出，页面可直接 from '@/api' 取类型 ----
export type * from '@/types/contracts'
