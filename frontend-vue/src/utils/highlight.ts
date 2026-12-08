/**
 * 关键字高亮（13.docx 第 4 条）。
 *
 * 需求：检索结果里，无论标题还是正文命中关键字都要高亮；「查看原文」弹层里同步高亮。
 *
 * 设计要点：
 * - **先转义再插标记**，避免把用户输入当 HTML 执行（XSS）。
 * - 候选词按长度降序处理，长词优先，避免「利率争议」被拆成两段互相覆盖。
 * - 中文没有空格：除了整串查询，还会尝试 2 字滑窗，这样查「利率争议」时正文里的
 *   「利率」「争议」也能亮；窗口只在真的命中时才产生标记，不会乱标。
 */

const SEP = /[\s,，、;；:：/|]+/

function escapeHtml(input: string): string {
  return input
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;')
}

function escapeRegExp(input: string): string {
  return input.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
}

const CJK = /[\u4e00-\u9fff]/

/** 把查询串拆成候选关键词（去重、去空、长词在前）。 */
export function highlightTerms(query: string): string[] {
  const raw = (query || '').trim()
  if (!raw) return []
  const set = new Set<string>()
  const push = (term: string): void => {
    const t = term.trim()
    if (t.length >= 1) set.add(t)
  }
  push(raw)
  for (const part of raw.split(SEP)) push(part)

  // 中文长查询：补 2 字滑窗（「利率争议」→「利率」「率争」「争议」）
  if (raw.length >= 3 && CJK.test(raw)) {
    for (let i = 0; i + 2 <= raw.length; i += 1) {
      const gram = raw.slice(i, i + 2)
      if (/^[\u4e00-\u9fff]{2}$/.test(gram)) set.add(gram)
    }
  }
  return [...set].sort((a, b) => b.length - a.length)
}

/**
 * 返回可直接用于 `v-html` 的高亮片段（已转义，安全）。
 *
 * @param text  原文（标题 / 片段 / 正文）
 * @param query 用户输入的检索词
 */
export function highlightHtml(text: string | null | undefined, query: string): string {
  const source = text ?? ''
  if (!source) return ''
  const terms = highlightTerms(query)
  if (terms.length === 0) return escapeHtml(source)

  const escaped = escapeHtml(source)
  let out = escaped
  // 已插入标记的位置用占位符保护，避免后续短词再次匹配到标记内部的文字
  const placed: string[] = []
  for (const term of terms) {
    const needle = escapeHtml(term)
    if (!needle) continue
    const re = new RegExp(escapeRegExp(needle), 'g')
    out = out.replace(re, (m) => {
      placed.push(m)
      return `\u0000${placed.length - 1}\u0000`
    })
  }
  out = out.replace(/\u0000(\d+)\u0000/g, (_m, idx: string) => {
    const original = placed[Number(idx)] ?? ''
    return `<mark class="hl">${original}</mark>`
  })
  return out
}

/** 是否命中（用于「无高亮时不要假装命中」这类判断）。 */
export function hasHit(text: string | null | undefined, query: string): boolean {
  const source = text ?? ''
  if (!source) return false
  return highlightTerms(query).some((term) => source.includes(term))
}