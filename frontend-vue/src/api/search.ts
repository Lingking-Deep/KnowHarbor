/**
 * 后端 A —— 知识检索域（A-09）
 *
 *   A-09 POST /api/v1/retrieval/search —— 知识检索
 *
 * ⚠️ 合并稿里检索只有 A-09 一条 `POST /retrieval/search`：
 *    没有 `/search`、`/search/categories`、`/search/{id}`。
 *    检索结果里的每条 `SearchItem` 自带 `document_id` + `locator` + `snippet`，
 *    要看原文直接调 A-06 `GET /documents/{document_id}`，
 *    不需要单独的「单条检索结果」接口。
 */
import { requestA } from './httpA'
import type { SearchData, SearchRequest } from '@/types/contracts'

/** A-09 POST /api/v1/retrieval/search —— 知识检索（返回片段 + 定位） */
export function search(payload: SearchRequest): Promise<SearchData> {
  return requestA<SearchData>({
    url: '/v1/retrieval/search',
    method: 'POST',
    data: payload
  })
}

/**
 * 检索类型筛选项（A-09 `doc_types` 的合法取值）。
 *
 * 后端把 `doc_types` 当作**字段过滤**：取值必须落在入库文档的 9 类 `doc_type` 里，
 * 否则返回 422（`validation_failed` / 1010）。所以这里列的是契约口径的 9 类，
 * 不是页面文案自造的"民法典/司法解释"等题材分类。
 */
export const DOC_TYPE_OPTIONS = [
  '法规',
  '合同',
  '案例',
  '文书',
  '观点',
  '法讯',
  '行政处罚',
  '检察文书',
  '其他'
] as const

export type DocTypeOption = (typeof DOC_TYPE_OPTIONS)[number]
