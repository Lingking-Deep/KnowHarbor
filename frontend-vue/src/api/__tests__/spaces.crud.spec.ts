/**
 * 空间 CRUD 与单文档删除的 API 层单测（A-21 ~ A-25）。
 *
 * 只测"请求怎么发"：URL、方法、参数、请求体，以及 409/403 的 detail 经
 * `errorDetail.normalizeDetail` 归一后的可读信息。不触发真实网络。
 */
import type { AxiosAdapter, AxiosRequestConfig } from 'axios'
import { afterEach, beforeEach, describe, expect, it } from 'vitest'

import { ApiError, httpA } from '@/api/httpA'
import { normalizeDetail } from '@/api/errorDetail'
import {
  createSpace,
  deleteDocument,
  deleteSpace,
  renameSpace,
  restoreSpace
} from '@/api/spaces'

let captured: AxiosRequestConfig[] = []
const ORIGINAL_ADAPTER = httpA.defaults.adapter as AxiosAdapter

function respond(status: number, body: unknown): AxiosAdapter {
  return async (config) => {
    captured.push(config)
    const data = body
    return {
      data,
      status,
      statusText: String(status),
      headers: {},
      config
    }
  }
}

beforeEach(() => {
  captured = []
})

afterEach(() => {
  httpA.defaults.adapter = ORIGINAL_ADAPTER
})

describe('A-21 / A-22 空间新建与改名', () => {
  it('createSpace 打 POST /v1/spaces 且只带 name（描述可选）', async () => {
    httpA.defaults.adapter = respond(200, {
      code: 0,
      message: 'ok',
      data: { space_id: 9, name: '合同专区' },
      request_id: 'req_1'
    })
    await createSpace('合同专区')
    const cfg = captured[0]
    expect(cfg.method).toBe('post')
    expect(cfg.url).toBe('/v1/spaces')
    expect(JSON.parse(String(cfg.data))).toEqual({ name: '合同专区' })
  })

  it('renameSpace 打 PATCH /v1/spaces/{id}，同名冲突 409 的 detail 可归一', async () => {
    httpA.defaults.adapter = async (config) => {
      captured.push(config)
      const err = {
        response: {
          status: 409,
          data: {
            code: 1005,
            message: '同名空间已存在：法规与合规库',
            detail: { field: 'name', reason: '同名空间已存在' },
            request_id: 'req_2'
          }
        }
      }
      throw err
    }
    await expect(renameSpace(3, { name: '法规与合规库' })).rejects.toBeInstanceOf(ApiError)
    const cfg = captured[0]
    expect(cfg.method).toBe('patch')
    expect(cfg.url).toBe('/v1/spaces/3')
    const normalized = normalizeDetail({ field: 'name', reason: '同名空间已存在' })
    expect(normalized).toEqual([{ field: 'name', message: '同名空间已存在' }])
  })
})

describe('A-23 / A-25 空间删除与还原', () => {
  it('deleteSpace 默认 mode=archive，purge 时附带 force=true', async () => {
    httpA.defaults.adapter = respond(200, {
      code: 0,
      message: 'ok',
      data: { space_id: 8, mode: 'archive', deleted_documents: 0, deleted_chunks: 0 },
      request_id: 'req_3'
    })
    await deleteSpace(8)
    const cfg = captured[0]
    expect(cfg.method).toBe('delete')
    expect(cfg.url).toBe('/v1/spaces/8')
    expect(cfg.params).toEqual({ mode: 'archive' })

    captured = []
    await deleteSpace(8, { mode: 'purge', force: true })
    expect(captured[0].params).toEqual({ mode: 'purge', force: true })
  })

  it('restoreSpace 打 POST /v1/spaces/{id}/restore', async () => {
    httpA.defaults.adapter = respond(200, {
      code: 0,
      message: 'ok',
      data: { space_id: 9, restored: true },
      request_id: 'req_4'
    })
    const res = await restoreSpace(9)
    expect(res.restored).toBe(true)
    expect(captured[0].method).toBe('post')
    expect(captured[0].url).toBe('/v1/spaces/9/restore')
  })
})

describe('A-24 单文档删除', () => {
  it('deleteDocument 打 DELETE /v1/documents/{id} 并返回删除的片段数', async () => {
    httpA.defaults.adapter = respond(200, {
      code: 0,
      message: 'ok',
      data: { document_id: 'doc_1', deleted_chunks: 3 },
      request_id: 'req_5'
    })
    const res = await deleteDocument('doc_1')
    expect(res.deleted_chunks).toBe(3)
    expect(captured[0].method).toBe('delete')
    expect(captured[0].url).toBe('/v1/documents/doc_1')
  })
})