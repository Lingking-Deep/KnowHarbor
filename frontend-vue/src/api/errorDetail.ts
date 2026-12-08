/**
 * 错误 detail 归一化（前端只认一种"字段级错误"形态）。
 *
 * 后端两类服务对 422 的 detail 写法不完全一致：
 *   - 列表形态：`[{loc:[...], msg:"...", type:"..."}]`（FastAPI 框架校验 / A 侧业务校验）
 *   - 字典形态：`{field:"name", reason:"..."}`（B 侧部分业务校验）
 * 如果页面逐个分支判断，渲染代码会分叉。这里在 API 边界统一转成
 * `Array<{field, message}>`，页面只按这一种结构渲染。
 */
export interface FieldError {
  /** 出错的字段/位置（取 loc 末段或 field） */
  field: string
  /** 可直接展示的中文/英文原因 */
  message: string
}

/** 把任意 detail 归一成字段错误数组；无法识别时返回空数组（调用方只展示 message）。 */
export function normalizeDetail(detail: unknown): FieldError[] {
  if (!detail) return []

  if (Array.isArray(detail)) {
    const rows: FieldError[] = []
    for (const item of detail) {
      if (!item || typeof item !== 'object') continue
      const row = item as { loc?: unknown; msg?: unknown; message?: unknown; field?: unknown; reason?: unknown }
      const loc = Array.isArray(row.loc) ? row.loc : []
      const field = String(row.field ?? loc[loc.length - 1] ?? loc[0] ?? 'body')
      const message = String(row.msg ?? row.message ?? row.reason ?? '')
      if (message) rows.push({ field, message })
    }
    return rows
  }

  if (typeof detail === 'object') {
    const row = detail as { field?: unknown; reason?: unknown; message?: unknown }
    const message = String(row.reason ?? row.message ?? '')
    if (message) return [{ field: String(row.field ?? 'body'), message }]
    return []
  }

  // 字符串 detail（兜底：极少见）
  return typeof detail === 'string' && detail ? [{ field: 'body', message: detail }] : []
}

/** 因为 409 会带已有资源 id，单独给一个取值器，避免页面各处 `as any`。 */
export function detailOf(payload: unknown): Record<string, unknown> | null {
  const body = payload as { detail?: unknown } | null
  const detail = body?.detail
  if (detail && typeof detail === 'object' && !Array.isArray(detail)) {
    return detail as Record<string, unknown>
  }
  return null
}