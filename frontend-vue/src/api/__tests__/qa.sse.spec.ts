/**
 * 后端 A 的 SSE 帧解析单测（A-10）。
 *
 * 为什么先测这个：联调前最大的坑就是帧格式——后端发的是
 * `event: meta\ndata: {...}\n\n` 双行结构，旧前端只读 `data:` 且要求 JSON 里带
 * `type` 字段，结果每帧都被丢弃，表现为"问答一帧都收不到"。
 * 这里把五类帧（meta / delta / citations / done / error）+ 噪声帧全部钉住。
 */
import { describe, expect, it } from 'vitest'

import { parseSseFrame } from '@/api/qa'

function frame(event: string, data: unknown): string {
  return `event: ${event}\ndata: ${JSON.stringify(data)}`
}

describe('parseSseFrame', () => {
  it('解析 meta 帧', () => {
    const ev = parseSseFrame(
      frame('meta', { conversation_id: 'conv_1', message_id: 'msg_1', retrieved: 3 })
    )
    expect(ev).not.toBeNull()
    expect(ev?.event).toBe('meta')
    if (ev?.event === 'meta') {
      expect(ev.data.conversation_id).toBe('conv_1')
      expect(ev.data.message_id).toBe('msg_1')
    }
  })

  it('解析 delta 增量帧', () => {
    const ev = parseSseFrame(frame('delta', { text: '违约方应当' }))
    expect(ev?.event).toBe('delta')
    if (ev?.event === 'delta') {
      expect(ev.data.text).toBe('违约方应当')
    }
  })

  it('解析 citations 引用帧', () => {
    const ev = parseSseFrame(
      frame('citations', {
        message_id: 'msg_1',
        conversation_id: 'conv_1',
        count: 1,
        items: [
          {
            index: 1,
            document_name: '民法典合同编通则节选.txt',
            snippet: '第五百七十七条 …',
            locator_ok: true,
            locator: { ok: true, label: '片段 #0', seq: 0 }
          }
        ]
      })
    )
    expect(ev?.event).toBe('citations')
    if (ev?.event === 'citations') {
      expect(ev.data.count).toBe(1)
      expect(ev.data.items[0]?.document_name).toContain('民法典')
    }
  })

  it('解析 done 帧并保留 finish_reason', () => {
    const ev = parseSseFrame(frame('done', { finish_reason: 'stop', answer_chars: 42 }))
    expect(ev?.event).toBe('done')
    if (ev?.event === 'done') {
      expect(ev.data.finish_reason).toBe('stop')
    }
  })

  it('解析 error 帧（数字码 1009 超时）', () => {
    const ev = parseSseFrame(frame('error', { code: 1009, message: '模型服务响应超时' }))
    expect(ev?.event).toBe('error')
    if (ev?.event === 'error') {
      expect(ev.data.code).toBe(1009)
    }
  })

  it('忽略噪声帧：心跳 / 非 JSON / [DONE] / 只有 data 没有 event', () => {
    expect(parseSseFrame(': keep-alive')).toBeNull()
    expect(parseSseFrame('data: [DONE]')).toBeNull()
    expect(parseSseFrame('data: not-json')).toBeNull()
    expect(parseSseFrame('')).toBeNull()
  })

  it('多行 data 按 SSE 规范拼接后再解析', () => {
    const ev = parseSseFrame('event: delta\ndata: {"text":\ndata: "分段"}')
    expect(ev?.event).toBe('delta')
    if (ev?.event === 'delta') {
      expect(ev.data.text).toBe('分段')
    }
  })
})