/**
 * 上传进度（A-05）单测。
 *
 * 为什么这么测：浏览器里 `onUploadProgress` 依赖真实 XHR 上传事件，自动化环境无法
 * 稳定驱动文件选择器；这里给 axios 注入一个**自定义 adapter**，在 adapter 内部按
 * axios 的语义回调 `config.onUploadProgress({loaded, total})`，从而验证我们自己的
 * 百分比换算（0→100、封顶 100、无 total 时降级、请求体与 query 正确）。
 */
import { afterEach, describe, expect, it } from 'vitest'

import httpA from '@/api/httpA'
import { uploadFile } from '@/api/uploads'

const ORIGINAL_ADAPTER = httpA.defaults.adapter

function fileOf(name: string, content: string): File {
  return new File([content], name, { type: 'text/plain' })
}

describe('uploadFile（A-05 原始字节上传 + 进度）', () => {
  afterEach(() => {
    httpA.defaults.adapter = ORIGINAL_ADAPTER
  })

  it('按 loaded/total 推进 0→100，并带上 name/doc_type/octet-stream', async () => {
    const seen: number[] = []
    let captured: any = null
    httpA.defaults.adapter = async (config: any) => {
      captured = config
      // 模拟浏览器上传事件序列
      for (const loaded of [0, 25, 50, 100]) {
        config.onUploadProgress?.({ loaded, total: 100 })
      }
      return {
        data: { code: 0, message: 'ok', data: { document: {}, task: {}, space_id: 1 }, request_id: 'r1' },
        status: 201,
        statusText: 'Created',
        headers: {},
        config
      }
    }

    await uploadFile(1, fileOf('上传进度.txt', 'hello'), '法规', (percent) => seen.push(percent))

    expect(seen).toEqual([0, 25, 50, 100])
    // axios 在 config 里把 method 归一成小写
    expect(String(captured.method).toUpperCase()).toBe('POST')
    expect(captured.url).toBe('/v1/spaces/1/documents')
    expect(captured.params).toEqual({ name: '上传进度.txt', doc_type: '法规' })
    expect(captured.headers['Content-Type']).toBe('application/octet-stream')
    expect(captured.data).toBeInstanceOf(ArrayBuffer)
  })

  it('浏览器没给 total 时用 file.size 兜底（本例 1 字节 → 100%）', async () => {
    const seen: number[] = []
    httpA.defaults.adapter = async (config: any) => {
      config.onUploadProgress?.({ loaded: 10, total: undefined })
      return { data: { code: 0, message: 'ok', data: {}, request_id: 'r' }, status: 201, statusText: 'Created', headers: {}, config }
    }
    await uploadFile(2, fileOf('无total.txt', 'x'), undefined, (percent) => seen.push(percent))
    expect(seen).toEqual([100])
  })

  it('百分比封顶 100（loaded > total 时不溢出）', async () => {
    const seen: number[] = []
    httpA.defaults.adapter = async (config: any) => {
      config.onUploadProgress?.({ loaded: 120, total: 100 })
      return { data: { code: 0, message: 'ok', data: {}, request_id: 'r' }, status: 201, statusText: 'Created', headers: {}, config }
    }
    await uploadFile(3, fileOf('溢出.txt', 'x'), undefined, (percent) => seen.push(percent))
    expect(seen).toEqual([100])
  })

  it('未给 onProgress 时不报错（进度回调可选）', async () => {
    httpA.defaults.adapter = async (config: any) => {
      config.onUploadProgress?.({ loaded: 5, total: 10 })
      return { data: { code: 0, message: 'ok', data: {}, request_id: 'r' }, status: 201, statusText: 'Created', headers: {}, config }
    }
    await expect(uploadFile(4, fileOf('无回调.txt', 'x'))).resolves.toBeTruthy()
  })
})