/**
 * 文档状态归一化单测。
 *
 * 背景：后端 A 的文档状态是 `parsed`，前端历史代码按 `ready` 判断（进度轮询、徽标、等待完成），
 * 结果整列显示「未知」且轮询永不结束。归一化收在 API 边界（api/status.ts），这里钉住映射表。
 */
import { describe, expect, it } from 'vitest'

import { toUiStatus, toUiTaskStatus, withUiStatus } from '@/api/status'

describe('toUiStatus', () => {
  it('parsed → ready（后端真实取值）', () => {
    expect(toUiStatus('parsed')).toBe('ready')
  })

  it('其余状态原样透传', () => {
    expect(toUiStatus('pending')).toBe('pending')
    expect(toUiStatus('parsing')).toBe('parsing')
    expect(toUiStatus('failed')).toBe('failed')
    expect(toUiStatus('ready')).toBe('ready')
  })

  it('大小写不敏感', () => {
    expect(toUiStatus('PARSED')).toBe('ready')
  })

  it('未知/空值按 failed 兜底（不让页面显示「未知」）', () => {
    expect(toUiStatus(undefined)).toBe('failed')
    expect(toUiStatus(null)).toBe('failed')
    expect(toUiStatus('weird')).toBe('failed')
  })
})

describe('toUiTaskStatus', () => {
  it('succeeded → ready，running/pending → parsing', () => {
    expect(toUiTaskStatus('succeeded')).toBe('ready')
    expect(toUiTaskStatus('failed')).toBe('failed')
    expect(toUiTaskStatus('running')).toBe('parsing')
    expect(toUiTaskStatus('pending')).toBe('parsing')
  })
})

describe('withUiStatus', () => {
  it('返回新对象且不改原引用', () => {
    const row = { document_id: 'doc_1', status: 'parsed', name: 'a.txt' }
    const mapped = withUiStatus(row)
    expect(mapped.status).toBe('ready')
    expect(mapped.name).toBe('a.txt')
    expect(row.status).toBe('parsed')
    expect(mapped).not.toBe(row)
  })
})