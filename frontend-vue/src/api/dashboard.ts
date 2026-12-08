/**
 * 首页总览（A-12 `GET /api/v1/overview`）
 *
 * ⚠️ 首页数字属于**后端 A** 的职责，不是 B 侧。
 * 合并稿里 A-12 返回 `OverviewData`，其中 `totals`（`OverviewTotals`）就是首页要展示的
 * 空间数 / 文档数 / 片段数 / 会话数 / 回答数 / 引用数 / 今日提问数。
 * 全部由后端 SQL 聚合，页面直接渲染，不得用本地常量兜底。
 */
import { requestA } from './httpA'
import { requestB } from './httpB'
import type { OverviewData } from '@/types/contracts'

/** A-12 GET /api/v1/overview —— 工作台总览（首页数字唯一来源） */
export function getOverview(): Promise<OverviewData> {
  return requestA<OverviewData>({
    // httpA 的 baseURL 是 `/api`，故这里补 `/v1` 组成 `/api/v1/overview`
    url: '/v1/overview',
    method: 'GET'
  })
}

/** 兼容旧调用名，语义等同 getOverview（首页数字仍只来自 A-12）。 */
export const getDashboardSummary = getOverview

/** B-21 `GET /api/v1/overview/b` 的返回（B 侧跨模块总览）。 */
export interface BOverviewData {
  pending_contracts: number
  draft_drafts: number
  active_cases: number
  high_risk_clauses: number
  total_contracts?: number
  total_cases?: number
  generated_at: string
}

/** B-21 GET /api/v1/overview/b —— 合同 / 文书 / 案件 的跨模块总览（走 B 服务） */
export function getBOverview(): Promise<BOverviewData> {
  return requestB<BOverviewData>({
    url: '/overview/b',
    method: 'GET'
  })
}