/**
 * 运行时翻译层（补齐模板里没有写 `t()` 的长尾文案）。
 *
 * 为什么需要它：`t()` 是显式调用，模板里 400+ 处文案不可能一次全改完。这里用
 * 「文本节点 → 字典」的被动翻译把长尾补齐，与显式 `t()` **共用同一本字典**，
 * 因此不会出现「两套翻译对不上」的问题。字典里没有的字符串原样保留（中文兜底），
 * 绝不机翻、绝不伪造。
 *
 * 翻译范围（只翻界面文案，不翻数据）：
 *   - 文本节点（含 <option> 文本）
 *   - placeholder / title / aria-label 三个属性
 *
 * 明确跳过：
 *   - script / style / svg / symbol / use / code / pre
 *   - contenteditable 区域与 input/textarea 的 value
 *   - 带 `data-no-i18n` 的子树（文件名、案号、时间戳等数据）
 *   - 长度 > 600 的文本（正文段落）
 */

import { locale, EN, PATTERNS } from './index'

const SKIP_TAGS = new Set([
  'script', 'style', 'svg', 'symbol', 'use', 'code', 'pre', 'kbd',
  'input', 'textarea', 'select'
])

const ATTRS = ['placeholder', 'title', 'aria-label'] as const
const MAX_TEXT = 600

/** 记录节点原文，切回中文时还要还原。 */
const textOrigin = new WeakMap<Text, string>()
const attrOrigin = new WeakMap<Element, Map<string, string>>()

let installed = false
let observer: MutationObserver | null = null
let scheduled = false


/** 查字典 + 套数字模板规则；都没有则返回 null（保持中文原样）。 */
function lookup(core: string): string | null {
  const direct = EN[core]
  if (direct) return direct
  for (const [re, rep] of PATTERNS) {
    if (re.test(core)) return core.replace(re, rep)
  }
  return null
}

function normalize(raw: string): { lead: string; core: string; tail: string } {
  const lead = raw.match(/^\s*/)?.[0] ?? ''
  const tail = raw.match(/\s*$/)?.[0] ?? ''
  const core = raw.slice(lead.length, raw.length - tail.length)
  return { lead, core, tail }
}

function shouldSkipText(node: Text): boolean {
  const parent = node.parentElement
  if (!parent) return true
  if (SKIP_TAGS.has(parent.tagName.toLowerCase())) return true
  if (parent.closest('[data-no-i18n]')) return true
  if (parent.isContentEditable) return true
  return false
}

function translateTextNode(node: Text): void {
  if (shouldSkipText(node)) return
  const raw = node.nodeValue ?? ''
  if (!raw.trim() || raw.length > MAX_TEXT) return

  const original = textOrigin.get(node) ?? raw
  if (!textOrigin.has(node)) textOrigin.set(node, raw)

  if (locale.value === 'zh-CN') {
    if (node.nodeValue !== original) node.nodeValue = original
    return
  }

  const { lead, core, tail } = normalize(original)
  const hit = lookup(core)
  if (!hit) {
    if (node.nodeValue !== original) node.nodeValue = original
    return
  }
  node.nodeValue = lead + hit + tail
}

function translateAttrs(el: Element): void {
  if (el.closest('[data-no-i18n]')) return
  let store = attrOrigin.get(el)
  for (const attr of ATTRS) {
    const raw = el.getAttribute(attr)
    if (raw === null) continue
    if (!store) {
      store = new Map<string, string>()
      attrOrigin.set(el, store)
    }
    if (!store.has(attr)) store.set(attr, raw)
    const original = store.get(attr) as string

    if (locale.value === 'zh-CN') {
      if (raw !== original) el.setAttribute(attr, original)
      continue
    }

    const { lead, core, tail } = normalize(original)
    const hit = lookup(core)
    const next = hit ? lead + hit + tail : original
    if (raw !== next) el.setAttribute(attr, next)
  }
}

function walk(root: ParentNode): void {
  const walker = document.createTreeWalker(root as Node, NodeFilter.SHOW_TEXT, {
    acceptNode(node: Node): number {
      const parent = (node as Text).parentElement
      if (!parent) return NodeFilter.FILTER_REJECT
      if (SKIP_TAGS.has(parent.tagName.toLowerCase())) return NodeFilter.FILTER_REJECT
      if (parent.closest('[data-no-i18n]')) return NodeFilter.FILTER_REJECT
      return NodeFilter.FILTER_ACCEPT
    }
  })
  let node = walker.nextNode()
  while (node) {
    translateTextNode(node as Text)
    node = walker.nextNode()
  }
  if (root instanceof Element) translateAttrs(root)
  const els = (root as Element).querySelectorAll?.('[placeholder],[title],[aria-label]') ?? []
  for (const el of Array.from(els)) translateAttrs(el)
}

function translateAll(): void {
  if (typeof document === 'undefined') return
  walk(document.body)
}

function schedule(): void {
  if (scheduled) return
  scheduled = true
  // 用 setTimeout 而不是 requestAnimationFrame：无头浏览器的 rAF 会被当作
  // 后台标签页节流，导致观察器触发的翻译迟迟不执行（实测覆盖率全靠这条路时只有一半生效）。
  setTimeout(() => {
    scheduled = false
    translateAll()
  }, 0)
}

/** 在 main.ts 里调用一次。 */
export function installAutoTranslate(): void {
  if (installed || typeof document === 'undefined') return
  installed = true

  translateAll()

  observer = new MutationObserver((records) => {
    let touched = false
    for (const r of records) {
      if (r.type === 'childList' || r.type === 'characterData') {
        touched = true
        break
      }
      if (r.type === 'attributes') {
        touched = true
        break
      }
    }
    if (touched) schedule()
  })
  // 首屏 + 懒加载数据会分多波渲染，观察器时序不可靠（尤其无头/后台标签页）。
  // 前 4 秒按 400ms 兜底重扫一遍，之后交给 MutationObserver —— 幂等，重复扫描无副作用。
  for (let i = 1; i <= 10; i += 1) {
    setTimeout(translateAll, i * 400)
  }

  observer.observe(document.body, {
    childList: true,
    subtree: true,
    characterData: true,
    attributes: true,
    attributeFilter: [...ATTRS]
  })
}

/** 切语言时由 store 主动触发一次全量重译。 */
export function refreshTranslations(): void {
  translateAll()
}