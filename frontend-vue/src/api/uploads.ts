/**
 * 上传与解析进度（基于契约 A-05 / A-07 / A-08）
 *
 * ⚠️ 合并稿里 **没有** `/uploads` 系列接口。旧前端的
 * `POST /uploads` → `GET /uploads/{id}` → `POST /uploads/{id}/retry`
 * 三件套在契约里不存在，已按契约改写为：
 *
 *   上传  A-05 POST /spaces/{space_id}/documents?name=xxx    → 返回 {document, task, space_id}
 *   进度  A-07 GET  /documents/{document_id}/parse-status      → 轮询 status 到 ready/failed
 *   重试  A-08 POST /documents/{document_id}/reparse
 *
 * 也就是说：上传拿到的是 **document_id**（不是 upload_id），
 * 后续进度与重试都以 document_id 为准。
 */
import { requestA } from './httpA'
import type { DocStatus, ParseStatusData, UploadData } from '@/types/contracts'

/**
 * A-05 POST /api/v1/spaces/{space_id}/documents —— 上传资料（返回 201）
 *
 * @param spaceId 目标空间 ID（契约里是整数）
 * @param file    必填文件
 * @param docType 可选文书类型（写入 query doc_type）
 * @param onProgress 可选进度回调；percent 0-100，status 为当前解析状态
 */
export function uploadFile(
  spaceId: number | string,
  file: File,
  docType?: string,
  onProgress?: (percent: number, status?: DocStatus) => void
): Promise<UploadData> {
  return file.arrayBuffer().then((body) =>
    requestA<UploadData>({
      url: `/v1/spaces/${encodeURIComponent(String(spaceId))}/documents`,
      method: 'POST',
      params: { name: file.name, ...(docType ? { doc_type: docType } : {}) },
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
  )
}

/** A-07 GET /api/v1/documents/{document_id}/parse-status —— 解析进度（供进度条轮询） */
export function getUploadStatus(documentId: string): Promise<ParseStatusData> {
  return requestA<ParseStatusData>({
    url: `/v1/documents/${encodeURIComponent(documentId)}/parse-status`,
    method: 'GET'
  })
}

/** A-08 POST /api/v1/documents/{document_id}/reparse —— 解析失败后重试 */
export function retryUpload(documentId: string, docType?: string): Promise<ParseStatusData> {
  return requestA<ParseStatusData>({
    url: `/v1/documents/${encodeURIComponent(documentId)}/reparse`,
    method: 'POST',
    params: docType ? { doc_type: docType } : {}
  })
}

/**
 * 轮询解析任务直到进入终态（ready / failed）或超时。
 *
 * @param documentId 文档 ID（A-05 返回的 document.document_id）
 * @param onTick     每次拿到状态时的回调
 * @param intervalMs 轮询间隔，默认 1200ms
 * @param maxWaitMs  最长等待，默认 5 分钟
 */
export function pollUploadUntilSettled(
  documentId: string,
  onTick: (res: ParseStatusData) => void,
  intervalMs = 1200,
  maxWaitMs = 300_000
): Promise<ParseStatusData> {
  const startedAt = Date.now()
  return new Promise<ParseStatusData>((resolve, reject) => {
    const tick = async (): Promise<void> => {
      try {
        const res = await getUploadStatus(documentId)
        onTick(res)
        // 终态判定必须包含 'parsed'：后端 parse_status 映射出来的成功态就是
        // parsed（见后端 _status_of），只认 'ready' 会让轮询一直转到超时，
        // 明明解析成功却被标记成失败。
        if (res.status === 'ready' || res.status === 'parsed' || res.status === 'failed') {
          resolve(res)
          return
        }
        if (Date.now() - startedAt >= maxWaitMs) {
          reject(new Error('轮询超时：解析任务仍未完成'))
          return
        }
        setTimeout(() => {
          void tick()
        }, intervalMs)
      } catch (error) {
        reject(error)
      }
    }
    void tick()
  })
}
