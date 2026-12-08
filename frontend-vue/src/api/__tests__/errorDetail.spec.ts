/**
 * 错误 detail 归一化单测。
 *
 * 目的：无论后端返回"列表形态"还是"字典形态"，页面拿到的都是同一种结构
 * `Array<{field,message}>`，渲染代码只有一条路径。
 */
import { describe, expect, it } from 'vitest'

import { detailOf, normalizeDetail } from '@/api/errorDetail'

describe('normalizeDetail', () => {
  it('列表形态（FastAPI / A 侧 422）', () => {
    const out = normalizeDetail([
      { loc: ['body', 'query'], msg: 'query 不能为空', type: 'value_error' }
    ])
    expect(out).toEqual([{ field: 'query', message: 'query 不能为空' }])
  })

  it('字典形态（B 侧 422）', () => {
    expect(normalizeDetail({ field: 'name', reason: '不支持的合同格式 .exe' })).toEqual([
      { field: 'name', message: '不支持的合同格式 .exe' }
    ])
  })

  it('null / undefined / 空串都返回空数组', () => {
    expect(normalizeDetail(null)).toEqual([])
    expect(normalizeDetail(undefined)).toEqual([])
    expect(normalizeDetail('')).toEqual([])
  })

  it('字符串 detail 兜底为一个 body 字段', () => {
    expect(normalizeDetail('参数不合法')).toEqual([{ field: 'body', message: '参数不合法' }])
  })

  it('列表里缺 msg 的条目被丢弃，不影响其它条目', () => {
    const out = normalizeDetail([{ loc: ['body'] }, { loc: ['body'], msg: 'ok' }])
    expect(out).toEqual([{ field: 'body', message: 'ok' }])
  })
})

describe('detailOf（409 已有资源 id）', () => {
  it('从 payload.detail 取字典', () => {
    expect(detailOf({ detail: { document_id: 'doc_1', name: 'a.txt' } })).toEqual({
      document_id: 'doc_1',
      name: 'a.txt'
    })
  })

  it('列表/缺失时返回 null', () => {
    expect(detailOf({ detail: [{ msg: 'x' }] })).toBeNull()
    expect(detailOf({})).toBeNull()
    expect(detailOf(null)).toBeNull()
  })
})