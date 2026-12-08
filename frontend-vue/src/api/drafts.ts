/**
 * 后端 B —— 文书起草域（B-07 .. B-13）
 * baseURL = VITE_API_B_BASE（独立服务端口 8001）
 *
 * 编号与路径严格按合并冻结总契约 openapi.yaml：
 *   B-07 GET    /drafts                          文书列表
 *   B-08 POST   /drafts                          新建文书（201）
 *   B-09 GET    /drafts/{draft_id}               文书详情
 *   B-10 PUT    /drafts/{draft_id}               保存草稿
 *   B-11 POST   /drafts/{draft_id}/generate       生成起草框架
 *   B-12 GET    /drafts/{draft_id}/export         导出 TXT（正文内联，不是文件流）
 *   B-13 POST   /drafts/{draft_id}/archive        归档（target=space|case，201）
 *
 * ⚠️ 合并稿只有一条 `/drafts/{id}/archive`，用 body 的 `target` 区分去向，
 *    没有 `/archive-to-space` 与 `/archive-to-case` 两条路径。
 *    归档到空间时返回 201，空间文档行由后端 A 在执行 `POST /spaces/{id}/documents`
 *    时同步创建，归档后即可在空间内检索（不再有 pending_space_document 中间态）。
 */
import { requestB } from './httpB'
import type {
  ArchiveResult,
  B07_ListQuery,
  B08_CreateDraftRequest,
  B10_SaveDraftRequest,
  B11_GenerateRequest,
  B13_ArchiveRequest,
  DraftDetail,
  DraftListData,
  ExportResult
} from '@/types/contracts'

/** B-07 GET /drafts —— 文书列表 */
export function listDrafts(query: B07_ListQuery = {}): Promise<DraftListData> {
  return requestB<DraftListData>({
    url: '/drafts',
    method: 'GET',
    params: query
  })
}

/** B-08 POST /drafts —— 新建文书（返回 201） */
export function createDraft(payload: B08_CreateDraftRequest): Promise<DraftDetail> {
  return requestB<DraftDetail>({
    url: '/drafts',
    method: 'POST',
    data: payload
  })
}

/** B-09 GET /drafts/{draft_id} —— 文书详情 */
export function getDraft(draftId: string): Promise<DraftDetail> {
  return requestB<DraftDetail>({
    url: `/drafts/${encodeURIComponent(draftId)}`,
    method: 'GET'
  })
}

/** B-10 PUT /drafts/{draft_id} —— 保存草稿（整体覆盖正文） */
export function saveDraft(draftId: string, payload: B10_SaveDraftRequest): Promise<DraftDetail> {
  return requestB<DraftDetail>({
    url: `/drafts/${encodeURIComponent(draftId)}`,
    method: 'PUT',
    data: payload
  })
}

/** B-11 POST /drafts/{draft_id}/generate —— 生成起草框架 */
export function generateDraft(
  draftId: string,
  payload: B11_GenerateRequest = {}
): Promise<DraftDetail> {
  return requestB<DraftDetail>({
    url: `/drafts/${encodeURIComponent(draftId)}/generate`,
    method: 'POST',
    data: payload
  })
}

/** B-12 GET /drafts/{draft_id}/export —— 导出 TXT（正文内联返回） */
export function exportDraft(draftId: string): Promise<ExportResult> {
  return requestB<ExportResult>({
    url: `/drafts/${encodeURIComponent(draftId)}/export`,
    method: 'GET'
  })
}

/**
 * B-13 POST /drafts/{draft_id}/archive —— 归档文书（返回 201）
 *
 * `target=space`：后端 B 调用后端 A 的 `POST /spaces/{id}/documents` 完成真实交接；
 * `target=case` ：存为案件关联材料（B-18 可见）。
 */
export function archiveDraft(
  draftId: string,
  payload: B13_ArchiveRequest
): Promise<ArchiveResult> {
  return requestB<ArchiveResult>({
    url: `/drafts/${encodeURIComponent(draftId)}/archive`,
    method: 'POST',
    data: payload
  })
}

/**
 * B-14 DELETE /drafts/{draft_id} —— 删除草稿文书（13.docx 第 11 条）。
 *
 * 只删草稿本体；已归档到知识空间/案件的产物（archive_links + A 侧文档）不动。
 */
export function deleteDraft(
  draftId: string
): Promise<{ draft_id: string; deleted: boolean; title?: string }> {
  return requestB<{ draft_id: string; deleted: boolean; title?: string }>({
    url: `/drafts/${encodeURIComponent(draftId)}`,
    method: 'DELETE'
  })
}
