/**
 * waitForParsed 终止态单测（2026-12-12 H5-2）。
 *
 * 用 axios adapter 注入假的 A-07 响应序列 + vitest 假定时器推进时间，
 * 不发真实网络、不真等 45 秒。
 */
import type { AxiosAdapter } from 'axios'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { httpA } from '@/api/httpA'
import { waitForParsed } from '@/api/spaces'

const ORIGINAL_ADAPTER = httpA.defaults.adapter as AxiosAdapter
let calls = 0

/** 依次返回给定状态；序列用完后一直返回最后一个。 */
function sequence(statuses: string[]): AxiosAdapter {
  return async (config) => {
    const status = statuses[Math.min(calls, statuses.length - 1)]
    calls += 1
    return {
      data: {
        success: true,
        data: {
          document_id: 'doc_x',
          space_id: 1,
          status,
          attempt: 1,
          max_attempts: 3,
          chunk_count: 0,
          error: status === 'failed' ? '解析器报错' : null,
          updated_at: ''
        }
      },
      status: 200,
      statusText: 'OK',
      headers: {},
      config
    }
  }
}

beforeEach(() => {
  calls = 0
  vi.useFakeTimers()
})

afterEach(() => {
  vi.useRealTimers()
  httpA.defaults.adapter = ORIGINAL_ADAPTER
})

describe('waitForParsed 终止态（A-07 轮询）', () => {
  it('pending → parsed：第 2 次轮询即返回，不睡到超时', async () => {
    httpA.defaults.adapter = sequence(['pending', 'parsed'])
    const p = waitForParsed('doc_x', { intervalMs: 1500, timeoutMs: 45_000 })
    await vi.advanceTimersByTimeAsync(1500)
    const last = await p
    expect(last.status).toBe('parsed')
    expect(calls).toBe(2)
  })

  it('ready（历史别名）同样算成功终止', async () => {
    httpA.defaults.adapter = sequence(['ready'])
    const last = await waitForParsed('doc_x', { intervalMs: 1500, timeoutMs: 45_000 })
    expect(last.status).toBe('ready')
    expect(calls).toBe(1)
  })

  it('pending → failed：一出现 failed 立即返回，之后不再轮询', async () => {
    httpA.defaults.adapter = sequence(['pending', 'failed', 'parsed'])
    const p = waitForParsed('doc_x', { intervalMs: 1500, timeoutMs: 45_000 })
    await vi.advanceTimersByTimeAsync(1500)
    const last = await p
    expect(last.status).toBe('failed')
    expect(last.error).toBe('解析器报错')
    expect(calls).toBe(2)
    await vi.advanceTimersByTimeAsync(10_000)
    expect(calls).toBe(2)
  })

  it('一直 pending：到超时返回最后一次状态（不 reject）', async () => {
    httpA.defaults.adapter = sequence(['pending'])
    const p = waitForParsed('doc_x', { intervalMs: 1500, timeoutMs: 6000 })
    await vi.advanceTimersByTimeAsync(20_000)
    const last = await p
    expect(last.status).toBe('pending')
    // t=0,1.5,3,4.5,6,7.5s 各一次；7.5s 时已过 6s 截止 → 返回
    expect(calls).toBe(6)
  })
})
