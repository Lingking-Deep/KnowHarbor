<script setup lang="ts">
/**
 * 法律检索。
 *
 * 结构照抄冻结件 KnowHarbor_精简版.html L715-742：
 *   .pagehead + .card（.cat-filter 类型筛选 + .toolbar 关键词输入 + .filter-tip
 *   + #lawResults 结果列表 + .notice 说明）
 *
 * 数据来源（合并冻结总契约 A 侧）：
 *   A-09 POST /v1/retrieval/search  → SearchData{query, scope, top_k,
 *        total_candidates, items: SearchItem[], empty, took_ms}
 *   A-06 GET  /v1/documents/{document_id} → 「查看原文」弹层（文档元信息 + 命中片段）
 *
 * 契约适配说明：
 *   1. 契约**没有** `/search/categories` 与 `/search/{result_id}`：
 *      类型筛选改用 api/search.ts 的 DOC_TYPE_OPTIONS 常量（契约里 doc_types
 *      是自由字符串数组，没有分类枚举接口），单条原文改走 A-06 文档详情；
 *   2. SearchItem 自带 document_id / document_name / doc_type / space_id /
 *      seq / score / snippet / locator，不再有 result_id / source / published_at。
 */
import { t } from '@/i18n'
import { computed, onMounted, ref } from 'vue'
import { highlightHtml } from '@/utils/highlight'
import { useRouter } from 'vue-router'
import { search, DOC_TYPE_OPTIONS } from '@/api/search'
import { getDocument, getSpace, listSpaces, documentsOfSpace } from '@/api/spaces'
import type { DocumentDetailData, Locator, SearchData, SearchItem } from '@/types/contracts'

/** 引用到文书起草时落盘的 localStorage 键（与文书起草页约定）。 */
const CITED_BASIS_KEY = 'kh_cited_basis'

/** 类型筛选选项（契约无分类枚举接口，用静态常量）。 */
const TYPE_OPTIONS: readonly string[] = DOC_TYPE_OPTIONS

/** 已勾选的文书类型（多选，对应请求体的 doc_types）。 */
const selected = ref<string[]>([])
/** 关键词输入框。 */
const keyword = ref<string>('')

/** 检索结果（SearchData 原样保留，便于展示 empty / took_ms / total_candidates）。 */
const result = ref<SearchData | null>(null)
/** 命中行。 */
const hits = ref<SearchItem[]>([])
/** 检索中。 */
const loading = ref<boolean>(false)
/** 检索错误文案，空串表示无错误。 */
const errorMessage = ref<string>('')
/** 是否已至少成功检索过一次（用于区分「首屏未查」与「查了但为空」）。 */
const searched = ref<boolean>(false)

/**
 * 请求序号。快速连点 chip 会并发多个检索请求，
 * 只允许最后一次请求的结果落盘，避免旧响应覆盖新筛选结果。
 */
let requestSeq = 0

/** 前端本地维护的「已人工核验」chunk_id 集合。 */
const verifiedIds = ref<string[]>([])

/** 「查看原文」弹层。 */
const sourceModal = ref<{
  open: boolean
  loading: boolean
  error: string
  hit: SearchItem | null
  detail: DocumentDetailData | null
}>({ open: false, loading: false, error: '', hit: null, detail: null })

/** 轻量提示（引用成功 / 已标记等），2.4s 后自动消失。 */
const toast = ref<string>('')
let toastTimer: ReturnType<typeof setTimeout> | null = null

const router = useRouter()

/** 显示一条轻提示。 */
function showToast(message: string): void {
  toast.value = message
  if (toastTimer) clearTimeout(toastTimer)
  toastTimer = setTimeout(() => {
    toast.value = ''
  }, 2400)
}

/** 检索行的稳定键（同一文档可能命中多个片段，用 chunk_id 区分）。 */
function hitKey(hit: SearchItem): string {
  return hit.chunk_id
}

/** 定位 → 可读位置串。 */
function locatorText(locator: Locator | undefined): string {
  if (!locator) return ''
  if (typeof locator.page === 'number') return `第 ${locator.page} 页`
  if (typeof locator.line_start === 'number') {
    return typeof locator.line_end === 'number'
      ? `第 ${locator.line_start}–${locator.line_end} 行`
      : `第 ${locator.line_start} 行`
  }
  return ''
}

/**
 * 评分字段的语义（2026-12-09 修复「相似度 900.0%」）。
 *
 * 后端的 `SearchItem.score` 是**同一字段承载两种量**，含义由本次检索的 `strategy` 决定：
 *   - `strategy = 'vector'`           → 向量余弦相似度，本身就在 0~1（实测 0.713243 → 71.3%）
 *   - `strategy = 'keyword'`          → 关键词在片段内的**命中次数**，无上界（实测 10 / 16）
 *   - `strategy = 'keyword-fallback'` → 同为命中次数（向量不可用时的降级路径）
 *
 * 旧实现无条件 `score * 100` 拼「相似度」，于是命中 9 次被渲染成「相似度 900.0%」。
 *
 * 现在的处理：两种策略都显示百分比，但**都必须落在 0–100%**。
 * 命中次数没有理论上界，直接用次数×100 必然溢出，因此用「本次结果集内的最高命中次数」
 * 作为 100% 基准做归一化 —— 这只是显示层换算，**不改变后端评分、排序与检索逻辑**。
 * 注意名称分开：`vector` 是余弦相似度，`keyword` 是关键词匹配度，两者不是同一个量。
 */
function scoreLabel(strategy: string | undefined): string {
  if (strategy === 'vector') return '相似度'
  if (strategy === 'keyword' || strategy === 'keyword-fallback') return '关键词匹配度'
  return '评分'
}

/** 本次结果集中关键词路径的最高命中次数（仅用作百分比归一化的基准）。 */
const keywordMaxHits = computed<number>(() => {
  const strategy = result.value?.strategy
  if (strategy !== 'keyword' && strategy !== 'keyword-fallback') return 0
  return hits.value.reduce((max, hit) => {
    const v = Number.isFinite(hit.score) ? hit.score : 0
    return v > max ? v : max
  }, 0)
})

/** 把任意数值夹到 0–100 之间（防御浮点误差与异常数据）。 */
function clampPercent(value: number): number {
  if (!Number.isFinite(value)) return 0
  if (value < 0) return 0
  if (value > 100) return 100
  return value
}

/** 评分 → 百分比文案，输出恒定落在 0–100%。 */
function scoreText(score: number, strategy: string | undefined): string {
  if (!Number.isFinite(score)) return '—'
  if (strategy === 'vector') {
    // 余弦相似度本身就是 0~1；夹一次防止异常值越界
    return `${clampPercent(score * 100).toFixed(1)}%`
  }
  if (strategy === 'keyword' || strategy === 'keyword-fallback') {
    const max = keywordMaxHits.value
    // 命中次数上限未知，以本次最高命中次数为 100% 基准做归一化
    if (max <= 0) return '0.0%'
    return `${clampPercent((score / max) * 100).toFixed(1)}%`
  }
  // 无法确认含义时不换算、不猜单位，保留原始数值
  return String(score)
}

/** 是否已被人工标记核验。 */
function isVerified(hit: SearchItem): boolean {
  return verifiedIds.value.includes(hitKey(hit))
}

/** 结果行徽标：已人工核验 → 现行有效；否则显示「需核验来源」。 */
function effectBadge(hit: SearchItem): { cls: string; text: string } {
  if (isVerified(hit)) return { cls: 'ok', text: '已核验' }
  const loc = locatorText(hit.locator)
  return loc ? { cls: 'ok', text: '可定位原文' } : { cls: 'warn', text: '需核验来源' }
}

/**
 * A-09：执行检索。
 *
 * @param targetPage 保留参数位（契约的检索不分页，保留以兼容既有调用点）
 */
async function doSearch(targetPage = 1): Promise<void> {
  // 每次检索自增序号；只有序号仍是最新的响应才允许写回状态
  requestSeq += 1
  const seq = requestSeq
  void targetPage

  // 契约 A-09 的 query 必填（空 -> 422 validation_failed）。空关键词不是错误，
  // 首屏/清空筛选时直接回到"待检索"空态，不向后端发无意义请求、也不弹错误。
  const trimmed = keyword.value.trim()
  lastQuery.value = trimmed
  if (!trimmed) {
    result.value = null
    hits.value = []
    searched.value = false
    loading.value = false
    errorMessage.value = ''
    return
  }

  loading.value = true
  errorMessage.value = ''
  try {
    const data = await search({
      query: trimmed,
      // 13.docx 第 10 条：法律检索只查公开法律文献，服务端强制隔离
      scope: 'public' as const,
      // 无勾选时不传 doc_types，交由后端返回全部类型
      doc_types: selected.value.length > 0 ? [...selected.value] : undefined
    })
    if (seq !== requestSeq) return // 已有更新的检索在途，丢弃本次结果
    result.value = data
    hits.value = data.items ?? []
    searched.value = true
  } catch (err) {
    if (seq !== requestSeq) return
    result.value = null
    hits.value = []
    searched.value = true
    errorMessage.value = err instanceof Error ? err.message : String(err)
  } finally {
    // 只有最新一次请求才能结束 loading，避免旧请求提前把 loading 关掉
    if (seq === requestSeq) loading.value = false
  }
}

/** 点击类型 chip：切换选中并**立即重新检索**（不等用户再点「检索」）。 */
function toggleCat(key: string): void {
  const index = selected.value.indexOf(key)
  if (index >= 0) {
    selected.value.splice(index, 1)
  } else {
    selected.value.push(key)
  }
  void doSearch(1)
}

/** 清除全部筛选并立即重新检索。 */
function clearCats(): void {
  if (selected.value.length === 0 && !keyword.value.trim()) return
  selected.value = []
  void doSearch(1)
}

/** 空结果时提示换关键词：聚焦输入框。 */
const keywordInput = ref<HTMLInputElement | null>(null)
function focusKeyword(): void {
  keywordInput.value?.focus()
  showToast('试试更短的关键词或清除类型筛选')
}

/**
 * 读取本地引用清单。结构（超集，兼容冻结件的 `{name,src}` 口径）：
 * `{ name, src, title, source, result_id, category, from, at }`
 */
interface CitedBasis {
  /** 冻结件口径：依据名称 */
  name: string
  /** 冻结件口径：来源模块 */
  src: string
  /** 语义化字段（本页去重用） */
  title: string
  source: string
  result_id: string
  category: string
  from: string
  at: string
}

/** 安全读取 localStorage 中的引用清单。 */
function readCitedBasis(): CitedBasis[] {
  try {
    const raw = localStorage.getItem(CITED_BASIS_KEY)
    if (!raw) return []
    const parsed: unknown = JSON.parse(raw)
    if (!Array.isArray(parsed)) return []
    return parsed as CitedBasis[]
  } catch {
    // 存储被禁用或脏数据：当作空清单，不打断用户操作
    return []
  }
}

/** 引用到文书起草：写入 localStorage 后跳转 /draft。 */
function citeToDraft(hit: SearchItem): void {
  const list = readCitedBasis()
  const key = `search_${hit.chunk_id}`
  const exists = list.some((item) => item && item.result_id === key)
  if (!exists) {
    list.push({
      name: hit.document_name,
      src: '法律检索',
      title: hit.document_name,
      source: hit.doc_type,
      // 契约无 result_id，用 chunk_id 组一个稳定的去重键
      result_id: key,
      category: hit.doc_type,
      from: '法律检索',
      at: new Date().toISOString()
    })
    try {
      localStorage.setItem(CITED_BASIS_KEY, JSON.stringify(list))
    } catch {
      showToast('本地存储不可用，引用未能保存')
      return
    }
  }
  showToast(exists ? `已在起草依据中：${hit.document_name}` : `已引用到起草：${hit.document_name}`)
  router.push('/draft')
}

/** 标记已核验（前端本地状态，切换式）。 */
function markVerified(hit: SearchItem): void {
  const key = hitKey(hit)
  if (isVerified(hit)) {
    verifiedIds.value = verifiedIds.value.filter((id) => id !== key)
    showToast(`已取消核验标记：${hit.document_name}`)
    return
  }
  verifiedIds.value = [...verifiedIds.value, key]
  showToast(`已标记核验：${hit.document_name}`)
}

/** A-06：查看命中所在文档的详情（契约无单条检索结果接口）。 */
async function openSource(hit: SearchItem): Promise<void> {
  sourceModal.value = { open: true, loading: true, error: '', hit, detail: null }
  try {
    const detail = await getDocument(hit.document_id)
    sourceModal.value = { open: true, loading: false, error: '', hit, detail }
  } catch (err) {
    const message = err instanceof Error ? err.message : String(err)
    // 文档详情拉取失败时降级展示命中片段，弹层不空着
    sourceModal.value = { open: true, loading: false, error: message, hit, detail: null }
  }
}

/** 关闭原文弹层。 */
function closeSource(): void {
  sourceModal.value = { open: false, loading: false, error: '', hit: null, detail: null }
}

/** 筛选提示文案（冻结件口径）。 */
const filterTip = computed<string>(() => {
  const parts: string[] = []
  if (selected.value.length === 0) {
    parts.push('显示全部类型')
  } else {
    parts.push(`已筛选 ${selected.value.length} 类：${selected.value.join('、')}`)
  }
  if (result.value) {
    parts.push(
      `命中 ${result.value.items.length} 条 · 候选 ${result.value.total_candidates} 条 · 耗时 ${result.value.took_ms}ms`
    )
  }
  return parts.join(' · ')
})

/** 空结果判定：以后端 empty 字段为准。 */
const isEmptyResult = computed<boolean>(
  () => searched.value && !errorMessage.value && (result.value?.empty === true || hits.value.length === 0)
)

/** 近期文档（未检索时列出，用户要求这里的空白要有内容） */
interface RecentDoc {
  document_id: string
  name: string
  doc_type: string
  space_name: string
  chunk_count: number
  created_at: string
  status: string
}
const recentDocs = ref<RecentDoc[]>([])
const recentLoading = ref(false)

function statusText(s: string): string {
  if (s === 'parsed' || s === 'completed') return '已入库'
  if (s === 'pending' || s === 'processing') return '处理中'
  if (s === 'failed') return '失败'
  return s || '—'
}

function shortTime(raw: string): string {
  if (!raw) return '—'
  const d = new Date(raw)
  if (Number.isNaN(d.getTime())) return String(raw).slice(0, 19)
  const p = (n: number): string => String(n).padStart(2, '0')
  return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`
}

async function loadRecentDocs(): Promise<void> {
  recentLoading.value = true
  try {
    const spaces = await listSpaces()
    const out: RecentDoc[] = []
    // 13.docx 第 10 条：法律检索只列「法律文献」来源的空间，
    // 私有案件库的文档不得出现在这里。
    const lawSpaces = (spaces.items ?? []).filter(
      (sp) => (sp.source_scope || '').toLowerCase() === 'law'
    )
    for (const space of lawSpaces) {
      const detail = await getSpace(String(space.space_id))
      for (const doc of documentsOfSpace(detail)) {
        out.push({
          document_id: String(doc.document_id),
          name: String(doc.name ?? ''),
          doc_type: String(doc.doc_type ?? 'document'),
          space_name: String(space.name ?? ''),
          chunk_count: Number(doc.chunk_count ?? 0),
          created_at: String(doc.created_at ?? ''),
          status: String(doc.status ?? '')
        })
      }
    }
    out.sort((a, b) => String(b.created_at).localeCompare(String(a.created_at)))
    recentDocs.value = out.slice(0, 12)
  } catch {
    recentDocs.value = []
  } finally {
    recentLoading.value = false
  }
}

function searchByTitle(doc: RecentDoc): void {
  keyword.value = doc.name.replace(/\.[^.]+$/, '')
  void doSearch(1)
}

onMounted(async () => {
  // 首屏不发无关键词的检索（A-09 的 query 必填，空值会 422）；
  // 页面先列出「近期文档」，用户输入关键词或勾选类型后再检索。
  void loadRecentDocs()
})

/**
 * 关键字高亮（13.docx 第 4 条）。
 *
 * 用「上一次实际发起检索的词」而不是输入框实时值：结果来自哪个词，就应该亮哪个词，
 * 否则用户改了输入框但没点检索，高亮会和结果对不上。
 */
const lastQuery = ref<string>('')
function hl(text: string | null | undefined): string {
  return highlightHtml(text, lastQuery.value)
}
</script>

<template>
  <section class="page" id="lawsearch">
    <div class="pagehead">
      <div>
        <h1>{{ t("法律检索") }}</h1>
        <div class="sub">{{ t("法规、司法解释、规范性文件与案例的统一检索") }}</div>
      </div>
    </div>

    <div class="card">
      <!-- 类型筛选（DOC_TYPE_OPTIONS 常量，契约无分类枚举接口） -->
      <div class="cat-filter">
        <span class="cf-label">类型筛选：</span>
        <span
          v-for="c in TYPE_OPTIONS"
          :key="c"
          class="cat-chip"
          :class="{ active: selected.includes(c) }"
          @click="toggleCat(c)"
        >
          {{ c }}
        </span>
        <span class="cf-clear" @click="clearCats">清除筛选</span>
        <button class="btn ghost sm cf-refresh" :disabled="recentLoading" @click="loadRecentDocs(); clearCats()">
          {{ recentLoading ? '刷新中…' : '刷新' }}
        </button>
      </div>

      <!-- 关键词 + 检索 -->
      <div class="toolbar">
        <input
          ref="keywordInput"
          v-model="keyword"
          class="field search"
          placeholder="输入法条名称、关键词、案由或争议焦点；勾选类型后即时筛选"
          @keyup.enter="doSearch(1)"
        />
        <button class="btn" :disabled="loading" @click="doSearch(1)">
          {{ loading ? '检索中…' : '检索' }}
        </button>
      </div>

      <div class="filter-tip">{{ filterTip }}</div>

      <div id="lawResults">
        <!-- 三态之一：加载中 -->
        <div v-if="loading" class="row">
          <div>
            <b>检索中…</b>
            <div class="muted">正在按当前关键词与类型筛选请求 A-09 知识检索接口。</div>
          </div>
          <span class="pill">请稍候</span>
        </div>

        <!-- 三态之二：失败 -->
        <div v-else-if="errorMessage" class="error-state">
          <span class="er-ico"><svg><use href="#i-x" /></svg></span>
          <h4>检索失败，请重试</h4>
          <p>无法从 A-09 检索接口获取结果，请检查网络或稍后重试。</p>
          <div class="er-detail">{{ errorMessage }}</div>
          <div class="er-act">
            <button class="btn" :disabled="loading" @click="doSearch(1)">重新检索</button>
          </div>
        </div>

        <!-- 三态之三：空结果（契约 empty=true） -->
        <div v-else-if="isEmptyResult" class="empty-state">
          <span class="es-ico"><svg><use href="#i-search" /></svg></span>
          <h4>未找到匹配结果，请换个关键词</h4>
          <p>当前关键词与已勾选的类型组合下没有命中，可清除部分筛选或缩短关键词后重试。</p>
          <div class="es-act">
            <button class="btn ghost" @click="focusKeyword">换个关键词</button>
            <button class="btn ghost" @click="clearCats">清除筛选</button>
          </div>
        </div>

        <!-- 尚未检索：列举近期入库的文档（用户要求：这里不能空白） -->
        <template v-else-if="!hits.length">
          <div class="section-title" style="margin: 4px 0 8px">
            <h3>近期文档</h3>
            <span class="muted">共 {{ recentDocs.length }} 份 · 点一行即可按该文档名检索</span>
          </div>
          <div v-if="recentLoading" class="row">
            <div><b>正在读取近期文档…</b><div class="muted">数据来自知识空间文档列表</div></div>
          </div>
          <div v-else-if="recentDocs.length">
            <div v-for="doc in recentDocs" :key="doc.document_id" class="row" @click="searchByTitle(doc)">
              <div>
                <b>{{ doc.name }}</b>
                <div class="muted">
                  {{ (doc.doc_type || 'document').toUpperCase() }} · {{ doc.space_name }} · {{ doc.chunk_count }} 条片段 · {{ shortTime(doc.created_at) }}
                </div>
              </div>
              <span class="pill">{{ statusText(doc.status) }}</span>
            </div>
          </div>
          <div v-else class="empty-state" style="border: 0">
            <h4>还没有入库文档</h4>
            <p>先到「知识收集」上传资料，这里会自动列出最近的文档。</p>
          </div>
        </template>

        <!-- 结果列表 -->
        <template v-else>
          <div v-for="hit in hits" :key="hitKey(hit)" class="row">
            <div>
              <b v-html="hl(hit.document_name)"></b>
              <div class="muted">
                ［{{ hit.doc_type }}］片段 {{ hit.seq }} · {{ scoreLabel(result?.strategy) }} {{ scoreText(hit.score, result?.strategy) }}
                <template v-if="locatorText(hit.locator)">
                  · {{ locatorText(hit.locator) }}
                </template>
              </div>
              <small v-html="hl(hit.snippet)"></small>
              <div class="loop-actions">
                <span class="mini-link" @click="citeToDraft(hit)">引用到起草</span>
                <span
                  class="mini-link"
                  :class="{ verified: isVerified(hit) }"
                  @click="markVerified(hit)"
                >
                  {{ isVerified(hit) ? '已标记核验' : '标记已核验' }}
                </span>
                <span class="mini-link" @click="openSource(hit)">查看原文</span>
              </div>
            </div>
            <span class="pill" :class="effectBadge(hit).cls">{{ effectBadge(hit).text }}</span>
          </div>
        </template>
      </div>

      <div class="notice">
        A-09 检索按语义相似度返回片段与定位，不分页；每条结果保留文档名、片段、相似度与原文定位。
        演示数据不代表实时法律数据库。
      </div>
    </div>

    <!-- 原文弹层（A-06 文档详情） -->
    <div v-if="sourceModal.open" class="modal-mask" @click.self="closeSource">
      <div class="modal-box">
        <div class="modal-head">
          <div>
            <h3>{{ sourceModal.detail?.document.name || sourceModal.hit?.document_name }}</h3>
            <p>
              {{ sourceModal.hit?.doc_type }}
              <template v-if="locatorText(sourceModal.hit?.locator)">
                · {{ locatorText(sourceModal.hit?.locator) }}
              </template>
            </p>
          </div>
          <button class="x" title="关闭" @click="closeSource">
            <svg><use href="#i-x" /></svg>
          </button>
        </div>

        <div class="modal-body">
          <div v-if="sourceModal.loading" class="muted">正在加载文档详情…</div>

          <div v-else-if="sourceModal.detail">
            <div class="modal-tip">
              文档类型：{{ sourceModal.detail.document.doc_type }} · 状态：{{
                sourceModal.detail.document.status
              }}
              · 解析器：{{ sourceModal.detail.document.parser || '—' }}
              · 可检索片段 {{ sourceModal.detail.document.chunk_count }} 条
            </div>
            <div class="notice" style="margin-top: 12px">
              <b>命中片段：</b><span v-html="hl(sourceModal.hit?.snippet)"></span>
            </div>
            <div class="muted" style="font-size: 12px; margin-top: 8px">
              A-06 文档详情接口只返回文档元信息（不含正文），原文请按定位在源文件中核对。
            </div>
          </div>

          <div v-else>
            <div class="error-state" style="margin: 0">
              <span class="er-ico"><svg><use href="#i-x" /></svg></span>
              <h4>文档详情加载失败，以下为命中片段</h4>
              <p>无法从 A-06 接口获取文档详情，暂以检索结果中的片段代替。</p>
              <div class="er-detail">{{ sourceModal.error }}</div>
            </div>
            <div
              class="code-block"
              style="white-space: pre-wrap; margin-top: 12px"
              v-html="hl(sourceModal.hit?.snippet)"
            ></div>
          </div>
        </div>

        <div class="modal-foot">
          <button class="btn ghost" @click="closeSource">关闭</button>
        </div>
      </div>
    </div>

    <!-- 轻提示 -->
    <div v-if="toast" class="toast-host">
      <div class="toast">{{ toast }}</div>
    </div>
  </section>
</template>
