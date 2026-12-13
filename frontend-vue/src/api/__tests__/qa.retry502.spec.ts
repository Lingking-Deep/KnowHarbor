/**
 * 问答流在网关 502/503/504 时的自动重试。
 *
 * 场景（2026-12-10 实测踩到）：后端重启窗口期，nginx 拿不到上游响应返回 502，
 * 用户点发送只看到「问答接口返回 502」。这里验证前端会退避重试，
 * 且重试期间不把错误抛给用户。
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const okStream = () =>
  new Response(
    'event: meta\ndata: {"conversation_id":"c1","message_id":"m1","retrieved":1}\n\n' +
      'event: delta\ndata: {"text":"你好"}\n\n' +
      'event: done\ndata: {"conversation_id":"c1","message_id":"m1","finish_reason":"stop"}\n\n',
    { status: 200, headers: { 'Content-Type': 'text/event-stream' } }
  )

describe('askStream 网关错误重试', () => {
  beforeEach(() => {
    vi.useFakeTimers()
    vi.stubGlobal('localStorage', {
      getItem: (k: string) => (k === 'kh_token' ? 'tok' : null),
      setItem: () => {},
      removeItem: () => {}
    })
  })

  afterEach(() => {
    vi.useRealTimers()
    vi.unstubAllGlobals()
    vi.restoreAllMocks()
  })

  it('遇到 502 会重试，后端恢复后正常返回答案', async () => {
    let calls = 0
    const fetchMock = vi.fn(async () => {
      calls += 1
      if (calls === 1) {
        return new Response('Bad Gateway', { status: 502 })
      }
      return okStream()
    })
    vi.stubGlobal('fetch', fetchMock)

    const { askStream } = await import('../qa')
    const events: string[] = []
    const promise = askStream(
      { question: '测试', space_ids: [], citations_enabled: false } as never,
      (e) => events.push(e.event)
    )
    // 推进重试等待（1.5s 退避）
    await vi.advanceTimersByTimeAsync(2000)
    await promise

    expect(calls).toBe(2)
    expect(events).toContain('delta')
    expect(events).toContain('done')
  })

  it('连续 502 超过重试次数才报错', async () => {
    const fetchMock = vi.fn(async () => new Response('Bad Gateway', { status: 502 }))
    vi.stubGlobal('fetch', fetchMock)

    const { askStream } = await import('../qa')
    const promise = askStream(
      { question: '测试', space_ids: [], citations_enabled: false } as never,
      () => {}
    )
    const settled = expect(promise).rejects.toThrow(/502/)
    await vi.advanceTimersByTimeAsync(6000)
    await settled
    // 首次 + 2 次重试 = 3 次
    expect(fetchMock).toHaveBeenCalledTimes(3)
  })
})
