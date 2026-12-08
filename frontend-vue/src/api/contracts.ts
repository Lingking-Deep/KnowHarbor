/**
 * 后端 B —— 合同审查域（B-01 .. B-06）
 * baseURL = VITE_API_B_BASE（独立服务端口 8001）
 *
 * 编号与路径严格按合并冻结总契约 openapi.yaml：
 *   B-01 GET    /contracts                              合同审查任务列表
 *   B-02 POST   /contracts/upload                       上传待审查合同（raw octet-stream，文件名走 query name）
 *   B-03 GET    /contracts/{contract_id}                合同审查详情
 *   B-04 GET    /contracts/{contract_id}/clauses         风险条款清单
 *   B-05 GET    /contracts/{contract_id}/report          审查报告
 *   B-06 POST   /contracts/{contract_id}/archive         归档审查报告到案件（201）
 *
 * ⚠️ 合并稿没有 `/contracts/{id}/review` 这条路径，审查随上传同步完成，
 *    结果直接体现在 B-03 详情与 B-04 条款清单里。
 */
import { requestB } from './httpB'
import type {
  ArchiveResult,
  B01_ListQuery,
  B02_UploadQuery,
  B06_ArchiveRequest,
  ClauseItemListData,
  ContractDetail,
  ContractListData
} from '@/types/contracts'

/** B-01 GET /contracts —— 合同审查任务列表 */
export function listContracts(query: B01_ListQuery = {}): Promise<ContractListData> {
  return requestB<ContractListData>({
    url: '/contracts',
    method: 'GET',
    params: query
  })
}

/**
 * B-02 POST /contracts/upload —— 上传待审查合同
 *
 * 契约规定请求体是 `application/octet-stream` 原始字节，文件名走 query `name`。
 * 用 `file.arrayBuffer()` 把 File 读成字节后直接发送，不使用 multipart。
 * 上传进度通过 axios 的 onUploadProgress 暴露给调用方（前端显示进度条）。
 */
export async function uploadContract(
  file: File,
  query: B02_UploadQuery,
  onProgress?: (percent: number) => void
): Promise<ContractDetail> {
  const body = await file.arrayBuffer()
  return requestB<ContractDetail>({
    url: '/contracts/upload',
    method: 'POST',
    params: query,
    data: body,
    headers: { 'Content-Type': 'application/octet-stream' },
    onUploadProgress: (event) => {
      if (!onProgress) return
      const total = event.total ?? file.size
      if (!total) {
        onProgress(0)
        return
      }
      onProgress(Math.min(100, Math.round((event.loaded / total) * 100)))
    }
  })
}

/** B-03 GET /contracts/{contract_id} —— 合同审查详情 */
export function getContract(contractId: string): Promise<ContractDetail> {
  return requestB<ContractDetail>({
    url: `/contracts/${encodeURIComponent(contractId)}`,
    method: 'GET'
  })
}

/** B-04 GET /contracts/{contract_id}/clauses —— 风险条款清单 */
export function listContractClauses(contractId: string): Promise<ClauseItemListData> {
  return requestB<ClauseItemListData>({
    url: `/contracts/${encodeURIComponent(contractId)}/clauses`,
    method: 'GET'
  })
}

/** B-05 GET /contracts/{contract_id}/report —— 审查报告 */
export function getContractReport(contractId: string): Promise<ContractDetail> {
  return requestB<ContractDetail>({
    url: `/contracts/${encodeURIComponent(contractId)}/report`,
    method: 'GET'
  })
}

/**
 * B-06 POST /contracts/{contract_id}/archive —— 归档审查报告到案件
 *
 * 返回 HTTP 201 Created（axios 2xx 全通过，视为成功）。
 */
export function archiveContract(
  contractId: string,
  payload: B06_ArchiveRequest
): Promise<ArchiveResult> {
  return requestB<ArchiveResult>({
    url: `/contracts/${encodeURIComponent(contractId)}/archive`,
    method: 'POST',
    data: payload
  })
}
