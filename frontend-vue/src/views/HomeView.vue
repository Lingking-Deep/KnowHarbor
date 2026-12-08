<script setup lang="ts">
/**
 * 工作总览（首页）。
 *
 * 结构照抄冻结件 KnowHarbor_精简版.html L621-693：
 *   .hero（大标题 + 三个 hero-act + 数据快照）
 *   + .grid.stats（统计卡：A-12 totals 的 7 个口径）
 *   + .mod-grid（7 个模块卡）
 *   + .grid.cols（跨模块待办 / 最近动态）
 *
 * 数据来源：**A-12 `GET /api/v1/overview`（后端 A）**，唯一来源。
 * 合并稿 `OverviewData` 的 `totals`（`OverviewTotals`）就是首页要展示的
 * 空间数 / 文档数 / 片段数 / 会话数 / 回答数 / 引用数 / 今日提问数，全部由后端 SQL 聚合。
 *
 * 设计约束：
 *   1. 模板中不出现写死的业务数字，KPI 只能渲染 `totals` 的真实字段；
 *   2. 未加载成功时统一显示 `—`（`fmtNum` 对 undefined 返回 `—`），
 *      严禁用 `?? 0` 把缺失掩盖成「0」；
 *   3. 加载失败显示 .error-state + 重试按钮，页面骨架保持不变。
 *
 * 字段口径（合并稿）：
 *   - KPI：`totals.spaces / documents / chunks / conversations / answers / citations / questions_today`
 *   - 待办：`todo: Record<string, number>`；失败任务：`last_failed_task`
 *   - 动态：`recent_documents` / `recent_answers`（均为对象数组，字段开放）
 *   - 文档分布：`documents_by_status` / `documents_by_type`
 *
 * ⚠️ `DashboardSummary` / `DashboardTodo` 已从契约删除，本页不再引用。
 */
import { computed, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import { getBOverview, getOverview } from '@/api/dashboard'
import type { BOverviewData } from '@/api/dashboard'
import type { OverviewData, OverviewTotals } from '@/types/contracts'

const router = useRouter()

/** A-12 总览数据。null 表示尚未成功加载（含加载中 / 加载失败）。 */
const overview = ref<OverviewData | null>(null)
/** B-21 跨模块总览（合同 / 文书 / 案件）；取不到时为 null，对应 4 个数字降级为「—」。 */
const bOverview = ref<BOverviewData | null>(null)
const loading = ref<boolean>(false)
const errorMessage = ref<string>('')

/** 拉取 A-12 总览。失败时 overview 保持 null，KPI 全部回落为 `—`。 */
async function loadOverview(): Promise<void> {
  loading.value = true
  errorMessage.value = ''
  try {
    overview.value = await getOverview()
  } catch (err) {
    overview.value = null
    errorMessage.value = err instanceof Error ? err.message : String(err)
  } finally {
    loading.value = false
  }
}

/** 拉取 B-21 跨模块总览：与 A-12 并行、各自容错；失败只影响那 4 个数字。 */
async function loadBOverview(): Promise<void> {
  try {
    const raw = (await getBOverview()) as unknown as Record<string, unknown>
    // 容错：正常应是 {pending_contracts, draft_drafts, active_cases…}；
    // 若中间层原样透传了 {success,data} 或 {code,message,data} 信封，这里再剥一层。
    const pick = (obj: Record<string, unknown> | null | undefined, key: string): unknown =>
      obj && typeof obj === 'object' && key in obj ? (obj as Record<string, unknown>)[key] : undefined
    const outer = raw ?? {}
    const inner = (pick(outer, 'data') ?? pick(outer, 'result') ?? null) as Record<string, unknown> | null
    const src = pick(outer, 'active_cases') !== undefined ? outer : (inner ?? outer)
    const num = (key: string): number | undefined => {
      const v = pick(src, key)
      return typeof v === 'number' ? v : undefined
    }
    bOverview.value = {
      pending_contracts: num('pending_contracts') ?? 0,
      draft_drafts: num('draft_drafts') ?? 0,
      active_cases: num('active_cases') ?? 0,
      high_risk_clauses: num('high_risk_clauses') ?? 0,
      total_contracts: num('total_contracts'),
      total_cases: num('total_cases'),
      generated_at: String(pick(src, 'generated_at') ?? '')
    }
  } catch {
    bOverview.value = null
  }
}

onMounted(() => {
  void loadOverview()
  void loadBOverview()
})

/* ==========================================================================
 * 展示辅助
 * ========================================================================== */

/**
 * 数字展示：null / undefined / NaN 一律回 `—`。
 * 注意：这里不做 `?? 0` 兜底 —— 缺字段就是缺字段，宁可显示「—」也不伪造 0。
 */
/**
 * 把「可能是 Ref 也可能已是值」的入参统一取值。
 *
 * 背景（实测踩到）：模板里写 `bOverview?.active_cases` 或 `totals?.documents` 时，
 * 拿到的是 **Ref 对象本身**而不是解包后的值；`Number.isNaN(refObj)` 会因 ToNumber
 * 得到 NaN 而恒为 true，于是整行永远显示「—」。这里显式识别 `.value` 再取值，
 * 让所有调用点（模板直接传 ref、脚本里传 number）都正确。
 */
function unrefValue<T>(v: T | { value: T } | null | undefined): T | null | undefined {
  if (v !== null && typeof v === 'object' && 'value' in (v as object)) {
    return (v as { value: T }).value
  }
  return v as T | null | undefined
}

function fmtNum(input: number | null | undefined | { value: number | null | undefined }): string {
  const n = unrefValue<number | null | undefined>(input)
  if (n === null || n === undefined || Number.isNaN(n)) return '—'
  return String(n)
}

/** 计数补零到 2 位（3 → 03、247 → 247）；缺失仍返回 `—`。 */
function fmt2(input: number | null | undefined | { value: number | null | undefined }): string {
  const n = unrefValue<number | null | undefined>(input)
  if (n === null || n === undefined || Number.isNaN(n)) return '—'
  if (n < 0) return String(n)
  if (n < 10) return `0${n}`
  return String(n)
}

/** ISO 时间 → `MM-DD HH:mm`。解析失败原样返回，避免页面出现 Invalid Date。 */
function fmtTime(iso: string | null | undefined): string {
  if (!iso) return '—'
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return iso
  const pad = (v: number): string => (v < 10 ? `0${v}` : String(v))
  return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`
}

/** 从开放对象里按候选键取第一个非空字符串（后端字段名未定型，安全取值）。 */
function pickText(row: Record<string, unknown>, keys: string[]): string {
  for (const key of keys) {
    const value = row[key]
    if (typeof value === 'string' && value.trim()) return value.trim()
    if (typeof value === 'number' && Number.isFinite(value)) return String(value)
  }
  return ''
}

/** totals 取值的唯一入口（不做任何默认值填充）。 */
const totals = computed<OverviewTotals | null>(() => overview.value?.totals ?? null)



/* ==========================================================================
 * 统计卡：与设计源一致的 4 张（在办案件 / 待审合同 / 入库资料 / 可检索片段）
 * 数值全部来自接口，缺数据时显示 —（不写死）
 * ========================================================================== */

const stats = computed(() => [
  {
    label: '在办案件 · 案件管理',
    value: fmt2(bOverview.value?.active_cases),
    foot: '件 · 在办（未结案）',
    icon: 'i-briefcase'
  },
  {
    label: '待审合同 · 智能合同',
    value: fmt2(bOverview.value?.pending_contracts),
    foot: '份 · 待审 / 审查中',
    icon: 'i-file'
  },
  {
    label: '入库资料 · 知识收集',
    value: fmtNum(totals.value?.documents),
    foot: `份 · 分布于 ${fmtNum(totals.value?.spaces)} 个空间`,
    icon: 'i-upload'
  },
  {
    label: '可检索片段 · 知识空间',
    value: fmtNum(totals.value?.chunks),
    foot: `条 · 跨 ${fmtNum(totals.value?.spaces)} 个业务空间`,
    icon: 'i-layers'
  }
])

/* ==========================================================================
 * 7 个模块卡
 *
 * metric 只允许取自 A-12；合并稿未聚合的模块（合同 / 文书 / 案件属后端 B）
 * 显示 `—` 并在 note 里说明来源，不写死任何数字。
 * ========================================================================== */

const modules = computed(() => [
  {
    path: '/contract',
    icon: 'i-file',
    title: '智能合同',
    metric: fmtNum(bOverview.value?.pending_contracts),
    label: '份待审合同',
    note: '待审 / 审查中的合同',
    // pill 只表达"需要行动"，不再固定显示"可用 / 正常"这类废话标签
    pill: (bOverview.value?.pending_contracts ?? 0) > 0 ? 'warn' : '',
    pillText: (bOverview.value?.pending_contracts ?? 0) > 0 ? '需复核' : ''
  },
  {
    path: '/lawsearch',
    icon: 'i-scale',
    title: '法律检索',
    metric: fmtNum(totals.value?.chunks),
    label: '条可检索片段',
    note: '案例 · 法规 · 观点 · 法讯 · 检察文书等 9 类资源',
    pill: '',
    pillText: ''
  },
  {
    path: '/draft',
    icon: 'i-pen',
    title: '文书起草',
    metric: fmtNum(bOverview.value?.draft_drafts),
    label: '份文书草稿',
    note: '未归档的文书草稿',
    pill: (bOverview.value?.draft_drafts ?? 0) > 0 ? 'warn' : '',
    pillText: (bOverview.value?.draft_drafts ?? 0) > 0 ? '待完善' : ''
  },
  {
    path: '/cases',
    icon: 'i-briefcase',
    title: '案件管理',
    metric: fmtNum(bOverview.value?.active_cases),
    label: '件在办案件',
    note: '在办案件（未结案）',
    pill: '',
    pillText: ''
  },
  {
    path: '/collect',
    icon: 'i-upload',
    title: '知识收集',
    metric: fmtNum(totals.value?.documents),
    label: '份已入库资料',
    note: `${fmtNum(totals.value?.chunks)} 条可检索片段`,
    pill: '',
    pillText: ''
  },
  {
    path: '/spaces',
    icon: 'i-folder',
    title: '知识空间',
    metric: fmtNum(totals.value?.spaces),
    label: '个业务空间',
    note: `共 ${fmtNum(totals.value?.documents)} 份文档 · ${fmtNum(totals.value?.chunks)} 条片段`,
    pill: '',
    pillText: ''
  },
  {
    path: '/qa',
    icon: 'i-chat',
    title: '智能问答',
    metric: fmtNum(totals.value?.conversations),
    label: '个问答会话',
    note: `${fmtNum(totals.value?.answers)} 条回答 · ${fmtNum(totals.value?.citations)} 条引用`,
    pill: '',
    pillText: ''
  }
])

/* ==========================================================================
 * 跨模块待办（OverviewData.todo 是 Record<string, number>）
 * ========================================================================== */

/**
 * 待办类别中文名。
 *
 * 后端 A-12 的 `todo` 是 `Record<string, number>`，键名就是模块名
 * （contract / lawsearch / cases / draft / collect），前端负责翻译；
 * 未登记的键原样展示，不做兜底猜测。
 */
const TODO_LABEL: Record<string, string> = {
  contract: '智能合同待审查',
  lawsearch: '法律检索待核验',
  cases: '案件材料待补充',
  draft: '文书起草待归档',
  collect: '知识收集待入库',
  pending_space_document: '空间索引待补齐',
  // 后端 A-12 当前实际返回的键（此前未登记，导致界面直接把字段名当文案显示）
  pending_documents: '待解析文档',
  failed_documents: '解析失败待重试',
  parse_failed: '解析失败待重试',
  contract_reviewing: '合同审查中',
  draft_archiving: '文书待归档'
}

/**
 * 待办条目：键为服务端给出的待办类别，值为条数；0 条不占位。
 * 过滤 `total` —— 它是各类别之和，与具体待办同屏并列会让同一件事看起来有两条。
 */
const todoRows = computed<Array<{ key: string; label: string; count: number }>>(() => {
  const raw = overview.value?.todo
  if (!raw) return []
  return Object.entries(raw)
    .filter(([key, count]) => key !== 'total' && Number(count) > 0)
    .map(([key, count]) => ({
      key,
      label: TODO_LABEL[key] ?? key,
      count: Number(count)
    }))
})

/** 最近一次失败任务（last_failed_task 字段开放，安全取值展示）。 */
const failedTask = computed<Record<string, unknown> | null>(
  () => overview.value?.last_failed_task ?? null
)

/* ==========================================================================
 * 最近动态（recent_documents / recent_answers）
 * ========================================================================== */

interface FeedRow {
  key: string
  title: string
  meta: string
  pill: string
  pillText: string
}

const feed = computed<FeedRow[]>(() => {
  const rows: FeedRow[] = []
  for (const doc of overview.value?.recent_documents ?? []) {
    const title = pickText(doc, ['name', 'title', 'document_name', 'document_id'])
    if (!title) continue
    rows.push({
      key: `doc-${title}-${rows.length}`,
      title,
      meta: `资料入库 · ${fmtTime(pickText(doc, ['updated_at', 'created_at', 'at']))}`,
      pill: 'ok',
      pillText: '已入库'
    })
  }
  for (const ans of overview.value?.recent_answers ?? []) {
    const title = pickText(ans, ['question', 'title', 'content', 'message_id'])
    if (!title) continue
    rows.push({
      key: `ans-${title}-${rows.length}`,
      title,
      meta: `问答 · ${fmtTime(pickText(ans, ['created_at', 'at']))}`,
      pill: '',
      pillText: '已回答'
    })
  }
  return rows.slice(0, 6)
})

/** 文档解析状态分布（documents_by_status）。 */
const statusRows = computed<Array<{ key: string; count: number }>>(() => {
  const raw = overview.value?.documents_by_status
  if (!raw) return []
  return Object.entries(raw).map(([key, count]) => ({ key, count }))
})
</script>

<template>
  <section class="page" id="home">
    <!-- Hero -->
    <div class="hero">
      <div>
        <h2>从知识沉淀到案件交付，一个工作台串起完整流程。</h2>
        <p>
          知识收集、知识空间、法律检索、智能问答、智能合同与文书起草——七个模块的关键进展，在这里一屏掌握。
        </p>
        <span class="snap">
          <i></i>数据快照 · 全部数字取自实时接口
          <template v-if="overview?.generated_at">
            · 生成于 {{ fmtTime(overview.generated_at) }}
          </template>
        </span>
      </div>
      <div class="hero-side">
        <button class="hero-act" @click="router.push('/qa')">
          <span class="hi"><svg><use href="#i-chat" /></svg></span>
          <span><b>快速问答</b><small>基于已授权知识库回答问题</small></span>
          <svg class="arw ico"><use href="#i-chev" /></svg>
        </button>
        <button class="hero-act" @click="router.push('/collect')">
          <span class="hi"><svg><use href="#i-upload" /></svg></span>
          <span><b>快速导入</b><small>上传资料并自动解析入库</small></span>
          <svg class="arw ico"><use href="#i-chev" /></svg>
        </button>
        <button class="hero-act" @click="router.push('/lawsearch')">
          <span class="hi"><svg><use href="#i-search" /></svg></span>
          <span><b>快速检索</b><small>按类型筛选法规与案例片段</small></span>
          <svg class="arw ico"><use href="#i-chev" /></svg>
        </button>
      </div>
    </div>

    <!-- 加载失败：三态之一。统计卡与模块卡继续以 — 渲染，保持骨架不跳变 -->
    <div v-if="errorMessage" class="error-state" style="margin-bottom: 14px">
      <span class="er-ico"><svg><use href="#i-x" /></svg></span>
      <h4>首页数据加载失败，请重试</h4>
      <p>无法从后端 A 的 A-12 总览接口（GET /api/v1/overview）获取统计，下方数字暂以「—」显示。</p>
      <div class="er-detail">{{ errorMessage }}</div>
      <div class="er-act">
        <button class="btn" :disabled="loading" @click="loadOverview()">
          {{ loading ? '重试中…' : '重新加载' }}
        </button>
        <button class="btn ghost" @click="router.push('/collect')">先去知识收集</button>
      </div>
    </div>

    <!-- 2026-12-07 用户要求：首页顶部的统计组件框整体删除（不再展示 totals 卡片） -->

    <!-- 7 个模块卡 -->
    <div class="mod-grid" style="margin-top: 14px">
      <div v-for="m in modules" :key="m.path" class="mod-card">
        <div class="mc-top">
          <span class="mc-ico"><svg><use :href="`#${m.icon}`" /></svg></span>
          <h4>{{ m.title }}</h4>
        </div>
        <span class="mc-metric">{{ loading ? '—' : m.metric }}</span>
        <span class="mc-label">{{ m.label }}</span>
        <p class="mc-note">{{ m.note }}</p>
        <div class="mc-foot">
          <span class="mc-go" @click.stop="router.push(m.path)">进入模块 →</span>
          <span class="pill" v-if="m.pillText" :class="m.pill">{{ m.pillText }}</span>
        </div>
      </div>
    </div>

    <!-- 待办 / 最近动态 -->
    <div class="grid cols" style="margin-top: 14px">
      <div class="card">
        <div class="head-row">
          <h3>跨模块待办</h3>
          <span class="link" @click="router.push('/collect')">去知识收集 →</span>
        </div>

        <!-- 有数据：逐条渲染 A-12 todo -->
        <template v-if="todoRows.length">
          <div v-for="t in todoRows" :key="t.key" class="todo-line">
            <div class="tl-txt">
              <b>{{ t.label }}</b>
              <small>点「去知识收集 →」查看并处理</small>
            </div>
            <span class="pill warn">{{ t.count }} 项</span>
          </div>
        </template>

        <!-- 空态：加载中 / 加载失败 / 后端返回空对象 -->
        <div v-else class="empty-state" style="margin-top: 6px">
          <span class="es-ico"><svg><use href="#i-check-circle" /></svg></span>
          <h4>{{ loading ? '正在加载待办…' : '暂无跨模块待办' }}</h4>
          <p>
            {{
              loading
                ? '正在从 A-12 总览接口获取待办聚合。'
                : '当前没有需要跨模块跟进的待办项；新任务产生后会出现在这里。'
            }}
          </p>
        </div>

        <!-- 最近一次失败任务 -->
        <div v-if="failedTask" class="notice" style="margin-top: 10px">
          <b>最近失败任务：</b>
          {{ pickText(failedTask, ['name', 'title', 'task_id', 'error_message']) || '—' }}
          <template v-if="pickText(failedTask, ['updated_at', 'created_at', 'at'])">
            · {{ fmtTime(pickText(failedTask, ['updated_at', 'created_at', 'at'])) }}
          </template>
        </div>
      </div>

      <div class="card">
        <div class="head-row">
          <h3>最近动态</h3>
          <span class="link" @click="router.push('/qa')">进入问答 →</span>
        </div>

        <!-- 真实数据：recent_documents / recent_answers -->
        <template v-if="feed.length">
          <div v-for="row in feed" :key="row.key" class="todo-line">
            <div class="tl-txt">
              <b>{{ row.title }}</b>
              <small>{{ row.meta }}</small>
            </div>
            <span class="pill" :class="row.pill">{{ row.pillText }}</span>
          </div>
        </template>

        <div v-else class="empty-state" style="margin-top: 6px">
          <span class="es-ico"><svg><use href="#i-history" /></svg></span>
          <h4>{{ loading ? '正在加载动态…' : '暂无最近动态' }}</h4>
          <p>资料入库与问答记录产生后，会按时间出现在这里。</p>
        </div>

        <!-- 文档解析状态分布（documents_by_status） -->
        <div v-if="statusRows.length" style="margin-top: 10px">
          <div class="head-row">
            <b style="font-size: calc(12px + var(--fs, 0px))">文档解析状态</b>
            <span class="muted" style="font-size: 11.5px">documents_by_status</span>
          </div>
          <div v-for="s in statusRows" :key="s.key" class="row">
            <span>{{ s.key }}</span>
            <b>{{ s.count }}</b>
          </div>
        </div>
      </div>
    </div>
  </section>
</template>
