/**
 * 后端 A —— 知识空间与文档域（A-02 .. A-08）
 *
 * 编号与路径严格按合并冻结总契约 openapi.yaml：
 *   A-02 GET    /api/v1/spaces                          空间列表
 *   A-03 GET    /api/v1/spaces/{space_id  source_scope?: string
}               空间详情（含文档行）
 *   A-04 GET    /api/v1/spaces/{space_id}/members       空间成员
 *   A-05 POST   /api/v1/spaces/{space_id}/documents      上传资料（文件名走 query name，201）
 *   A-06 GET    /api/v1/documents/{document_id}         文档详情
 *   A-07 GET    /api/v1/documents/{document_id}/parse-status   解析状态
 *   A-08 POST   /api/v1/documents/{document_id}/reparse        解析重试
 *
 * ⚠️ 契约里 **没有** `/uploads` 系列（旧前端的 upload_id 轮询模型不存在），
 *    也没有 `GET /spaces/{id}/documents` 与 `POST /spaces`。
 *    空间内文档列表通过 A-03 空间详情的 `documents` 字段返回。
 */
import { getToken, requestA } from './httpA'
import { toUiStatus, toUiTaskStatus, withUiStatus } from './status'
import type {
  DocumentDetailData,
  DocumentModel,
  ParseStatusData,
  ParserKind,
  SpaceDetailData,
  SpaceListData,
  SpaceMembersData,
  UploadData
} from '@/types/contracts'

/** A-02 GET /api/v1/spaces —— 知识空间列表 */
export function listSpaces(): Promise<SpaceListData> {
  return requestA<SpaceListData>({
    url: '/v1/spaces',
    method: 'GET'
  })
}

/** A-03 GET /api/v1/spaces/{space_id} —— 空间详情（含文档行 documents） */
export function getSpace(spaceId: number | string): Promise<SpaceDetailData> {
  return requestA<SpaceDetailData>({
    url: `/v1/spaces/${encodeURIComponent(String(spaceId))}`,
    method: 'GET'
  })
}

/** A-04 GET /api/v1/spaces/{space_id}/members —— 空间成员 */
export function listSpaceMembers(spaceId: number | string): Promise<SpaceMembersData> {
  return requestA<SpaceMembersData>({
    url: `/v1/spaces/${encodeURIComponent(String(spaceId))}/members`,
    method: 'GET'
  })
}

/**
 * A-05 POST /api/v1/spaces/{space_id}/documents —— 上传资料（返回 201）
 *
 * 契约：请求体是文档原始字节，文件名走 query `name`，可选 `doc_type`。
 * 上传进度通过 onUploadProgress 暴露（前端显示进度条）。
 */
export async function uploadDocument(
  spaceId: number | string,
  file: File,
  docType?: string,
  onProgress?: (percent: number) => void
): Promise<UploadData> {
  const body = await file.arrayBuffer()
  const data = await requestA<UploadData>({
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
  // 后端返回 parsed，统一成 UI 用的 ready（见 api/status.ts）
  return {
    ...data,
    document: withUiStatus(data.document),
    task: { ...data.task, status: toUiTaskStatus(data.task?.status) }
  }
}

/** A-06 GET /api/v1/documents/{document_id} —— 文档详情 */
export function getDocument(documentId: string): Promise<DocumentDetailData> {
  return requestA<DocumentDetailData>({
    url: `/v1/documents/${encodeURIComponent(documentId)}`,
    method: 'GET'
  })
}

/** A-07 GET /api/v1/documents/{document_id}/parse-status —— 解析状态（轮询用） */
export function getParseStatus(documentId: string): Promise<ParseStatusData> {
  return requestA<ParseStatusData>({
    url: `/v1/documents/${encodeURIComponent(documentId)}/parse-status`,
    method: 'GET'
  })
}

/** A-08 POST /api/v1/documents/{document_id}/reparse —— 解析重试 */
export function reparseDocument(
  documentId: string,
  docType?: string
): Promise<ParseStatusData> {
  return requestA<ParseStatusData>({
    url: `/v1/documents/${encodeURIComponent(documentId)}/reparse`,
    method: 'POST',
    params: docType ? { doc_type: docType } : {}
  })
}

/**
 * 便捷：轮询解析状态直到终止态。供页面在页签内展示进度用。
 * 2026-12-12 H5-2：后端 A 的成功值是 parsed（ready 为历史别名），两者都算成功终止；
 * failed 立即终止；其余状态继续轮询，超时返回最后一次状态（不 reject）。
 */
const PARSE_TERMINAL: ReadonlySet<string> = new Set(['parsed', 'ready', 'failed'])

export async function waitForParsed(
  documentId: string,
  options: { intervalMs?: number; timeoutMs?: number } = {}
): Promise<ParseStatusData> {
  const interval = options.intervalMs ?? 1500
  const deadline = Date.now() + (options.timeoutMs ?? 120_000)
  let last = await getParseStatus(documentId)
  while (!PARSE_TERMINAL.has(String(last.status))) {
    if (Date.now() > deadline) return last
    await new Promise((resolve) => setTimeout(resolve, interval))
    last = await getParseStatus(documentId)
  }
  return last
}

/** 便捷：把 A-03 空间详情里的文档行取出（契约无独立的空间文档列表接口）。 */
export function documentsOfSpace(detail: SpaceDetailData): DocumentModel[] {
  return detail.documents ?? []
}

/* ==========================================================================
 * A-21 ~ A-24（空间 CRUD 与单文档删除；A-25 restore 后端未实现，2026-12-12 H5-3 已移除前端调用）
 *   A-21 POST    /v1/spaces                       新建空间
 *   A-22 PATCH   /v1/spaces/{space_id}            改名/改描述
 *   A-23 DELETE  /v1/spaces/{space_id}?mode=…     删除（archive 默认 / purge 需 force）
 *   A-24 DELETE  /v1/knowledge/{document_id}      删除单文档（解析中 409；/v1/documents/{id} 只挂 GET）
 * ========================================================================== */

export interface SpaceMutationResult {
  space_id: number
  name?: string
  description?: string
  mode?: 'archive' | 'purge'
  deleted_documents?: number
  deleted_chunks?: number
  restored?: boolean
  archived_at?: string
}

/** A-21 新建空间（editor 及以上；同名 409/1005） */
export function createSpace(name: string, description?: string): Promise<SpaceMutationResult> {
  return requestA<SpaceMutationResult>({
    url: '/v1/spaces',
    method: 'POST',
    data: { name, ...(description ? { description } : {}) }
  })
}

/** A-22 空间改名（editor 及以上） */
export function renameSpace(
  spaceId: number | string,
  payload: { name?: string; description?: string }
): Promise<SpaceMutationResult> {
  return requestA<SpaceMutationResult>({
    url: `/v1/spaces/${encodeURIComponent(String(spaceId))}`,
    method: 'PATCH',
    data: payload
  })
}

/** A-23 归档空间（软删；purge 需 force=true 且空间为空） */
export function deleteSpace(
  spaceId: number | string,
  options: { mode?: 'archive' | 'purge'; force?: boolean } = {}
): Promise<SpaceMutationResult> {
  return requestA<SpaceMutationResult>({
    url: `/v1/spaces/${encodeURIComponent(String(spaceId))}`,
    method: 'DELETE',
    params: { mode: options.mode ?? 'archive', ...(options.force ? { force: true } : {}) }
  })
}

export interface DocumentDeleteResult {
  document_id: string
  deleted_chunks: number
}

/** 删除单文档。后端真实路由是 `DELETE /v1/knowledge/{id}`（`/v1/documents/{id}` 只挂 GET，DELETE 会 405）。 */
export function deleteDocument(documentId: string): Promise<DocumentDeleteResult> {
  return requestA<DocumentDeleteResult>({
    url: `/v1/knowledge/${encodeURIComponent(documentId)}`,
    method: 'DELETE'
  })
}

/** 文档正文（解析后全文）。2026-12-10 新增：供空间内「查看」使用。 */
export interface DocumentContent {
  document_id: string
  space_id: string
  name: string
  file_type: string
  size: number
  status: string
  chunk_count: number
  chars: number
  text: string
}

export function getDocumentContent(documentId: string): Promise<DocumentContent> {
  return requestA<DocumentContent>({
    url: `/v1/documents/${encodeURIComponent(documentId)}/content`,
    method: 'GET'
  })
}

/** 原文件下载地址（相对路径）——下载后用本地程序打开原始文档。 */
export function documentRawUrl(documentId: string): string {
  return `/v1/documents/${encodeURIComponent(documentId)}/raw`
}

/**
 * 下载原文件（2026-12-10）。
 *
 * 为什么不用 requestA：下载返回的是二进制，会走 JSON 拦截器把 blob 解坏；
 * 这里直接 fetch，自己带 Bearer 头，拿到 blob 后交给浏览器另存为。
 */
export async function downloadDocumentRaw(
  documentId: string,
  fileName: string
): Promise<void> {
  const base = (import.meta.env.VITE_API_A_BASE as string | undefined) || '/api'
  const normalizedBase = base.endsWith('/') ? base.slice(0, -1) : base
  const token = getToken()
  const res = await fetch(`${normalizedBase}${documentRawUrl(documentId)}`, {
    headers: token ? { Authorization: `Bearer ${token}` } : {}
  })
  if (!res.ok) {
    throw new Error(`下载失败（HTTP ${res.status}）`)
  }
  const blob = await res.blob()
  const url = URL.createObjectURL(blob)
  const anchor = document.createElement('a')
  anchor.href = url
  anchor.download = fileName || 'document'
  document.body.appendChild(anchor)
  anchor.click()
  anchor.remove()
  URL.revokeObjectURL(url)
}

export type { ParserKind }
