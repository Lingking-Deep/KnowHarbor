/**
 * 后端 B —— 案件管理域（B-14 .. B-20）
 * baseURL = VITE_API_B_BASE（独立服务端口 8001）
 *
 * 编号与路径严格按合并冻结总契约 openapi.yaml：
 *   B-14 GET    /cases                              案件列表
 *   B-15 POST   /cases                              新建案件（201）
 *   B-16 GET    /cases/{case_id}                    案件详情
 *   B-17 PUT    /cases/{case_id}                    更新案件阶段
 *   B-18 GET    /cases/{case_id}/materials           案件关联材料
 *   B-19 POST   /cases/{case_id}/materials           关联材料到案件（201）
 *   B-20 GET    /cases/{case_id}/timeline            案件时间线
 *
 * ⚠️ 合并稿没有 `/cases/{id}/outputs` —— 案件产物统一收敛到 materials，
 *    用 `source_type` 区分（search / draft / contract / document）。
 */
import { requestB } from './httpB'
import type {
  B14_ListQuery,
  B15_CreateCaseRequest,
  B17_UpdateCaseRequest,
  B19_AddMaterialRequest,
  CaseDetail,
  CaseListData,
  MaterialItem,
  MaterialListData,
  TimelineData
} from '@/types/contracts'

/** B-14 GET /cases —— 案件列表 */
export function listCases(query: B14_ListQuery = {}): Promise<CaseListData> {
  return requestB<CaseListData>({
    url: '/cases',
    method: 'GET',
    params: query
  })
}

/** B-15 POST /cases —— 新建案件（返回 201） */
export function createCase(payload: B15_CreateCaseRequest): Promise<CaseDetail> {
  return requestB<CaseDetail>({
    url: '/cases',
    method: 'POST',
    data: payload
  })
}

/** B-16 GET /cases/{case_id} —— 案件详情 */
export function getCase(caseId: string): Promise<CaseDetail> {
  return requestB<CaseDetail>({
    url: `/cases/${encodeURIComponent(caseId)}`,
    method: 'GET'
  })
}

/** B-17 PUT /cases/{case_id} —— 更新案件阶段（阶段流转写时间线） */
export function updateCase(caseId: string, payload: B17_UpdateCaseRequest): Promise<CaseDetail> {
  return requestB<CaseDetail>({
    url: `/cases/${encodeURIComponent(caseId)}`,
    method: 'PUT',
    data: payload
  })
}

/** B-18 GET /cases/{case_id}/materials —— 案件关联材料 */
export function listCaseMaterials(caseId: string): Promise<MaterialListData> {
  return requestB<MaterialListData>({
    url: `/cases/${encodeURIComponent(caseId)}/materials`,
    method: 'GET'
  })
}

/** B-19 POST /cases/{case_id}/materials —— 关联材料到案件（返回 201） */
export function addCaseMaterial(
  caseId: string,
  payload: B19_AddMaterialRequest
): Promise<MaterialItem> {
  return requestB<MaterialItem>({
    url: `/cases/${encodeURIComponent(caseId)}/materials`,
    method: 'POST',
    data: payload
  })
}

/** B-20 GET /cases/{case_id}/timeline —— 案件时间线 */
export function getCaseTimeline(caseId: string): Promise<TimelineData> {
  return requestB<TimelineData>({
    url: `/cases/${encodeURIComponent(caseId)}/timeline`,
    method: 'GET'
  })
}
