<script setup lang="ts">
/**
 * 案件管理。
 *
 * 结构照抄冻结件 KnowHarbor_精简版.html L766-793：
 *   .pagehead（＋新建案件）
 *   + .grid.stats（4 张统计卡）
 *   + .grid.cols（左「案件列表」/ 右「案件详情」含 .tabs 两个页签）
 *
 * 本页走 **后端 B（:8001）**，编号按合并冻结总契约，函数见 @/api/cases：
 *   B-14 GET  /cases                    案件列表（query: status / case_type / keyword）
 *   B-15 POST /cases                    新建案件（{name, case_no, case_type, owner_name?, description?}）
 *   B-16 GET  /cases/{id}               案件详情
 *   B-17 PUT  /cases/{id}               更新案件阶段（{stage?, status?, owner_name?}）
 *   B-18 GET  /cases/{id}/materials      案件关联材料
 *   B-19 POST /cases/{id}/materials      关联材料到案件（{source_type, source_id, title, snippet?}）
 *   B-20 GET  /cases/{id}/timeline       案件时间线
 *
 * ⚠️ 契约要点：
 *   1. 案件名用 `name`（不是 title）；不存在 client_name / court / filed_at / members / tags，
 *      当事人统一走 `CaseDetail.parties`，材料/时间线条数用 `materials_count` / `timeline_count`。
 *   2. **合并稿没有 `/cases/{id}/outputs`** —— 案件成果已并入材料（B-18 / B-19），
 *      用 `source_type` 区分来源（search / draft / contract / document），因此本页只有一个材料页签。
 *   3. 材料用 `title` / `source_type` / `snippet`；时间线用 `at`（没有 occurred_at / kind）。
 *   4. 案件状态只有三个字面量：办理中 / 待开庭 / 已结案；案件类型为中文枚举。
 */
import { t } from '@/i18n'
import { computed, onMounted, ref } from 'vue'
import {
  addCaseMaterial,
  createCase,
  getCase,
  getCaseTimeline,
  listCaseMaterials,
  listCases,
  updateCase
} from '@/api/cases'
import type {
  B14_ListQuery,
  B17_UpdateCaseRequest,
  CaseDetail,
  CaseStatus,
  CaseSummary,
  CaseType,
  MaterialItem,
  MaterialSourceType,
  TimelineItem
} from '@/types/contracts'

/* ==========================================================================
 * 枚举映射表（集中定义，模板里不写三元表达式）
 * ========================================================================== */

/** 案件状态 → 中文（契约三态，字面量本身就是中文）。 */
const STATUS_LABEL: Record<CaseStatus, string> = {
  办理中: '办理中',
  待开庭: '待开庭',
  已结案: '已结案'
}

/** 案件状态 → .pill 配色类。 */
const STATUS_PILL: Record<CaseStatus, string> = {
  办理中: 'ok',
  待开庭: 'warn',
  已结案: ''
}

/** 全部案件状态（下拉 / 筛选用）。 */
const STATUS_OPTIONS: CaseStatus[] = ['办理中', '待开庭', '已结案']

/** 全部案件类型（契约中文枚举）。 */
const CASE_TYPE_OPTIONS: CaseType[] = [
  '民商事',
  '劳动争议',
  '刑事案件',
  '行政案件',
  '知识产权',
  '合同纠纷',
  '婚姻家庭',
  '建设工程',
  '金融保险',
  '侵权责任',
  '公司股权',
  '其他'
]

/** 材料来源类型 → 中文（契约 MaterialItem.source_type）。 */
const MATERIAL_SOURCE_LABEL: Record<MaterialSourceType, string> = {
  search: '检索结果',
  draft: '文书',
  contract: '合同',
  document: '文档'
}

/** 材料来源下拉选项。 */
const MATERIAL_SOURCE_OPTIONS: MaterialSourceType[] = ['document', 'draft', 'contract', 'search']

/* ==========================================================================
 * B-14 —— 案件列表
 * ========================================================================== */

const allCases = ref<CaseSummary[]>([])
const listLoading = ref<boolean>(false)
const listError = ref<string>('')

/** 列表查询条件（B-14 全部走服务端过滤）。 */
const keyword = ref<string>('')
const statusFilter = ref<CaseStatus | ''>('')
const typeFilter = ref<CaseType | ''>('')

/** 拉取案件列表。query 严格用 B14_ListQuery 的三个字段。 */
async function loadCases(): Promise<void> {
  listLoading.value = true
  listError.value = ''
  const query: B14_ListQuery = {}
  if (statusFilter.value) query.status = statusFilter.value
  if (typeFilter.value) query.case_type = typeFilter.value
  if (keyword.value.trim()) query.keyword = keyword.value.trim()

  try {
    const res = await listCases(query)
    allCases.value = res.items
  } catch (err) {
    allCases.value = []
    listError.value = err instanceof Error ? err.message : String(err)
  } finally {
    listLoading.value = false
  }
}

onMounted(loadCases)

/** 清空筛选并重新加载。 */
async function resetFilter(): Promise<void> {
  keyword.value = ''
  statusFilter.value = ''
  typeFilter.value = ''
  await loadCases()
}

/* ==========================================================================
 * 统计卡 —— 全部由 B-14 列表真实计算
 * ========================================================================== */

/** 加载中显示 —，避免首屏闪出 0 造成误解。 */
function statText(n: number): string {
  return listLoading.value ? '—' : String(n)
}

const stats = computed(() => {
  const all = allCases.value
  const active = all.filter((c) => c.status === '办理中').length
  const waiting = all.filter((c) => c.status === '待开庭').length
  const closed = all.filter((c) => c.status === '已结案').length
  return [
    { label: '案件总数', value: statText(all.length), foot: '件 · 全部案件', icon: 'i-briefcase' },
    { label: '办理中', value: statText(active), foot: '件 · 状态办理中', icon: 'i-activity' },
    { label: '待开庭', value: statText(waiting), foot: '件 · 状态待开庭', icon: 'i-history' },
    { label: '已结案', value: statText(closed), foot: '件 · 状态已结案', icon: 'i-check-circle' }
  ]
})

/* ==========================================================================
 * B-16 / B-18 / B-20 —— 案件详情
 * ========================================================================== */

/** 当前选中案件 ID。 */
const activeCaseId = ref<string>('')
/** 当前页签（契约无 outputs 资源，只有两个页签）。 */
const activeTab = ref<'timeline' | 'materials'>('timeline')

const detail = ref<CaseDetail | null>(null)
const timeline = ref<TimelineItem[]>([])
const materials = ref<MaterialItem[]>([])

const detailLoading = ref<boolean>(false)
const detailError = ref<string>('')
/** 非致命降级提示（时间线 / 材料单独失败时用，不打断详情展示）。 */
const detailWarning = ref<string>('')

/**
 * 选中并加载案件详情。
 *
 * B-16 是致命依赖（失败则整块报错）；
 * B-18 / B-20 失败降级为空数组 + 一条提示，不让详情页整体白掉。
 */
async function selectCase(row: CaseSummary): Promise<void> {
  const caseId = row.case_id
  activeCaseId.value = caseId
  activeTab.value = 'timeline'
  detail.value = null
  timeline.value = []
  materials.value = []
  detailError.value = ''
  detailWarning.value = ''
  detailLoading.value = true
  try {
    const d = await getCase(caseId)
    if (activeCaseId.value !== caseId) return
    detail.value = d

    const failed: string[] = []
    const [tl, mt] = await Promise.all([
      getCaseTimeline(caseId).catch(() => {
        failed.push('时间线')
        return null
      }),
      listCaseMaterials(caseId).catch(() => {
        failed.push('材料')
        return null
      })
    ])
    if (activeCaseId.value !== caseId) return
    if (tl) timeline.value = tl.items
    if (mt) materials.value = mt.items
    if (failed.length) {
      detailWarning.value = `${failed.join(' / ')}加载失败，可点击「刷新」重试。`
    }
    syncStageDraft()
  } catch (err) {
    if (activeCaseId.value !== caseId) return
    detailError.value = err instanceof Error ? err.message : String(err)
  } finally {
    if (activeCaseId.value === caseId) detailLoading.value = false
  }
}

/** 时间线按 at 倒序（新的在上）；解析失败的节点保留在末尾。 */
const sortedTimeline = computed<TimelineItem[]>(() => {
  return [...timeline.value].sort((a, b) => {
    const ta = new Date(a.at).getTime()
    const tb = new Date(b.at).getTime()
    if (Number.isNaN(ta) && Number.isNaN(tb)) return 0
    if (Number.isNaN(ta)) return 1
    if (Number.isNaN(tb)) return -1
    return tb - ta
  })
})

/** ISO 时间 → `YYYY-MM-DD HH:mm`；解析失败原样返回。 */
function fmtTime(raw: string | null | undefined): string {
  if (!raw) return '—'
  const d = new Date(raw)
  if (Number.isNaN(d.getTime())) return raw
  const pad = (v: number): string => (v < 10 ? `0${v}` : String(v))
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(
    d.getHours()
  )}:${pad(d.getMinutes())}`
}

/** 展示文本兜底：空串 / null 统一显示 —。 */
function orDash(v: string | null | undefined): string {
  return v && v.trim() ? v : '—'
}

/** 计数展示：undefined 时显示 —，与 0 区分开。 */
function fmt2Count(n: number | null | undefined): string {
  if (n === null || n === undefined || Number.isNaN(n)) return '—'
  return String(n)
}

/**
 * 详情加载失败后的重试。
 *
 * 用 allCases 查找而不是 computed 筛选结果：筛选条件变化后仍能重试当前案件。
 */
async function retryDetail(): Promise<void> {
  const id = activeCaseId.value
  if (!id) return
  const row = allCases.value.find((c) => c.case_id === id)
  if (!row) {
    detailError.value = '该案件已不在当前列表中，请刷新案件列表后重试。'
    return
  }
  await selectCase(row)
}

/** 刷新当前案件详情（含时间线 / 材料）。 */
async function refreshDetail(): Promise<void> {
  if (!activeCaseId.value) return
  const row = allCases.value.find((c) => c.case_id === activeCaseId.value)
  if (row) {
    await selectCase(row)
    return
  }
  await retryDetail()
}

/* ==========================================================================
 * B-17 —— 阶段流转
 * ========================================================================== */

const stageDraft = ref<string>('')
const statusDraft = ref<CaseStatus>('办理中')
const updatingStage = ref<boolean>(false)
const stageError = ref<string>('')
const stageNotice = ref<string>('')

/** 进入编辑态时用详情当前值初始化。 */
function syncStageDraft(): void {
  stageDraft.value = detail.value?.stage ?? ''
  statusDraft.value = detail.value?.status ?? '办理中'
  stageError.value = ''
  stageNotice.value = ''
}

/** 提交阶段流转：`{stage?, status?}`，成功后重拉 B-16 + B-20（时间线会新增节点）。 */
async function submitStage(): Promise<void> {
  const caseId = activeCaseId.value
  if (!caseId || updatingStage.value) return
  const payload: B17_UpdateCaseRequest = {}
  if (stageDraft.value.trim() && stageDraft.value.trim() !== detail.value?.stage) {
    payload.stage = stageDraft.value.trim()
  }
  if (statusDraft.value !== detail.value?.status) {
    payload.status = statusDraft.value
  }
  if (Object.keys(payload).length === 0) {
    stageNotice.value = '阶段与状态均未变化'
    return
  }

  updatingStage.value = true
  stageError.value = ''
  stageNotice.value = ''
  try {
    const updated = await updateCase(caseId, payload)
    if (activeCaseId.value === caseId) detail.value = updated
    // 阶段流转会写时间线，重拉 B-20 并刷新列表状态
    const tl = await getCaseTimeline(caseId).catch(() => null)
    if (tl && activeCaseId.value === caseId) timeline.value = tl.items
    await loadCases()
    if (activeCaseId.value === caseId) {
      syncStageDraft()
      stageNotice.value = `已更新为「${updated.status}」· 阶段 ${updated.stage || '—'}`
    }
  } catch (err) {
    stageError.value = err instanceof Error ? err.message : String(err)
  } finally {
    updatingStage.value = false
  }
}

/* ==========================================================================
 * B-19 —— 关联材料到本案（成果并入材料）
 * ========================================================================== */

const materialOpen = ref<boolean>(false)
const materialSource = ref<MaterialSourceType>('document')
const materialSourceId = ref<string>('')
const materialTitle = ref<string>('')
const materialSnippet = ref<string>('')
const addingMaterial = ref<boolean>(false)
const materialError = ref<string>('')
/** 关联成功提示，含材料总条数。 */
const materialNotice = ref<string>('')

function openMaterial(): void {
  materialOpen.value = true
  materialSource.value = 'document'
  materialSourceId.value = ''
  materialTitle.value = ''
  materialSnippet.value = ''
  materialError.value = ''
  stageNotice.value = ''
}

function closeMaterial(): void {
  if (addingMaterial.value) return
  materialOpen.value = false
  materialError.value = ''
}

/** 关联表单是否可提交（B-19 必填 source_id / title）。 */
const canAddMaterial = computed<boolean>(
  () => materialSourceId.value.trim().length > 0 && materialTitle.value.trim().length > 0
)

/**
 * 提交关联材料。
 *
 * 硬验收点：B-19 成功后**立刻重拉 B-18**，用接口返回值覆盖本地 materials，
 * 保证「关联后案件里可查」是真链路上可验证的，而不是本地 push 假象。
 * 同时重拉 B-16 同步 materials_count。
 */
async function submitMaterial(): Promise<void> {
  const caseId = activeCaseId.value
  if (!caseId || !canAddMaterial.value) return
  addingMaterial.value = true
  materialError.value = ''
  try {
    await addCaseMaterial(caseId, {
      source_type: materialSource.value,
      source_id: materialSourceId.value.trim(),
      title: materialTitle.value.trim(),
      snippet: materialSnippet.value.trim() || undefined
    })

    const mt = await listCaseMaterials(caseId)
    if (activeCaseId.value === caseId) materials.value = mt.items

    const d = await getCase(caseId)
    if (activeCaseId.value === caseId) detail.value = d

    activeTab.value = 'materials'
    materialNotice.value = `已关联到本案，当前共 ${mt.items.length} 份材料`
    materialOpen.value = false
  } catch (err) {
    materialError.value = err instanceof Error ? err.message : String(err)
  } finally {
    addingMaterial.value = false
  }
}

/* ==========================================================================
 * B-15 —— 新建案件
 * ========================================================================== */

const createOpen = ref<boolean>(false)
const formCaseNo = ref<string>('')
const formName = ref<string>('')
const formType = ref<CaseType>('民商事')
const formOwner = ref<string>('')
const formDesc = ref<string>('')
const creating = ref<boolean>(false)
const createError = ref<string>('')

function openCreate(): void {
  createOpen.value = true
  formCaseNo.value = ''
  formName.value = ''
  formType.value = '民商事'
  formOwner.value = ''
  formDesc.value = ''
  createError.value = ''
}

function closeCreate(): void {
  if (creating.value) return
  createOpen.value = false
  createError.value = ''
}

/** 必填项校验：案号 + 案件名称（B-15 的 name / case_no / case_type 必填）。 */
const canSubmit = computed<boolean>(
  () => formCaseNo.value.trim().length > 0 && formName.value.trim().length > 0
)

async function submitCreate(): Promise<void> {
  if (!canSubmit.value || creating.value) return
  creating.value = true
  createError.value = ''
  try {
    const created = await createCase({
      name: formName.value.trim(),
      case_no: formCaseNo.value.trim(),
      case_type: formType.value,
      owner_name: formOwner.value.trim() || undefined,
      description: formDesc.value.trim() || undefined
    })
    createOpen.value = false
    await loadCases()
    // 服务端未把新案件放进列表时，乐观插入一行，保证演示可用
    if (!allCases.value.some((c) => c.case_id === created.case_id)) {
      allCases.value = [created, ...allCases.value]
    }
    await selectCase(created)
  } catch (err) {
    createError.value = err instanceof Error ? err.message : String(err)
  } finally {
    creating.value = false
  }
}
</script>

<template>
  <section class="page" id="cases">
    <div class="pagehead">
      <div>
        <h1>{{ t("案件管理") }}</h1>
        <div class="sub">{{ t("管理案件档案、关联材料与办理时间线") }}</div>
      </div>
      <button class="btn" @click="openCreate()">＋ 新建案件</button>
    </div>

    <!-- 列表加载失败：替换统计卡区域，只报错一次 -->
    <div v-if="listError" class="error-state" style="margin-bottom: 14px">
      <span class="er-ico"><svg><use href="#i-x" /></svg></span>
      <h4>案件列表加载失败，请重试</h4>
      <p>无法从案件服务获取案件列表，统计数字暂以「—」显示。</p>
      <div class="er-detail">{{ listError }}</div>
      <div class="er-act">
        <button class="btn" :disabled="listLoading" @click="loadCases()">
          {{ listLoading ? '重试中…' : '重新加载' }}
        </button>
      </div>
    </div>

    <!-- 4 张统计卡：数值全部来自 B-14 真实计算 -->
    <div v-else class="grid stats">
      <div v-for="s in stats" :key="s.label" class="card stat">
        <div>
          <small>{{ s.label }}</small>
          <strong>{{ s.value }}</strong>
          <div class="foot">{{ s.foot }}</div>
        </div>
        <span class="si"><svg><use :href="`#${s.icon}`" /></svg></span>
      </div>
    </div>

    <div class="grid cols" style="margin-top: 14px">
      <!-- ==================== 左：案件列表 ==================== -->
      <div class="card">
        <div class="head-row">
          <h3>案件列表</h3>
          <span class="sub">{{ allCases.length }} 件</span>
        </div>

        <!-- 筛选条：status / case_type / keyword 全部交给 B-14 服务端过滤 -->
        <div class="toolbar" style="margin-bottom: 12px">
          <input
            v-model="keyword"
            class="field search"
            placeholder="搜索案件名称、案号"
            :disabled="listLoading"
            @keyup.enter="loadCases()"
          />
          <select
            v-model="statusFilter"
            class="field"
            :disabled="listLoading"
            @change="loadCases()"
          >
            <option value="">全部案件状态</option>
            <option v-for="o in STATUS_OPTIONS" :key="o" :value="o">{{ STATUS_LABEL[o] }}</option>
          </select>
          <select v-model="typeFilter" class="field" :disabled="listLoading" @change="loadCases()">
            <option value="">全部案件类型</option>
            <option v-for="o in CASE_TYPE_OPTIONS" :key="o" :value="o">{{ o }}</option>
          </select>
          <button class="btn ghost sm" :disabled="listLoading" @click="resetFilter()">清空</button>
        </div>

        <!-- 三态之一：加载中 -->
        <div v-if="listLoading && allCases.length === 0" class="empty-state">
          <span class="es-ico"><svg><use href="#i-briefcase" /></svg></span>
          <h4>加载中…</h4>
          <p>正在获取案件列表。</p>
        </div>

        <!-- 三态之二：空（服务端已按条件过滤，此处即「无匹配结果」） -->
        <div v-else-if="allCases.length === 0" class="empty-state">
          <span class="es-ico"><svg><use href="#i-briefcase" /></svg></span>
          <h4>暂无案件</h4>
          <p>当前条件下没有案件；可清空筛选，或点击右上角「＋ 新建案件」录入第一件案件。</p>
          <div class="es-act">
            <button class="btn light" @click="openCreate()">新建案件</button>
            <button class="btn ghost" @click="resetFilter()">清空筛选</button>
          </div>
        </div>

        <!-- 列表 -->
        <div v-else>
          <div
            v-for="c in allCases"
            :key="c.case_id"
            class="list-item"
            :style="c.case_id === activeCaseId ? { background: 'rgba(31,160,106,.06)' } : undefined"
            @click="selectCase(c)"
          >
            <div style="min-width: 0; flex: 1">
              <div class="lt">{{ c.name }}</div>
              <div class="ld">
                {{ c.case_no }} · 承办人 {{ c.owner_name }} · {{ c.case_type }} ·
                {{ fmtTime(c.updated_at) }}
              </div>
              <div style="margin-top: 6px; display: flex; gap: 6px; flex-wrap: wrap">
                <span class="pill" :class="STATUS_PILL[c.status]">{{ STATUS_LABEL[c.status] }}</span>
                <span v-if="c.stage" class="pill">{{ c.stage }}</span>
                <span class="pill">{{ c.case_type }}</span>
              </div>
            </div>
            <svg class="chev ico"><use href="#i-chev" /></svg>
          </div>
        </div>
      </div>

      <!-- ==================== 右：案件详情 ==================== -->
      <div class="card">
        <!-- 未选中 -->
        <div v-if="!activeCaseId" class="empty-state">
          <span class="es-ico"><svg><use href="#i-briefcase" /></svg></span>
          <h4>未选择案件</h4>
          <p>从左侧列表点击一个案件，查看时间线与关联材料。</p>
        </div>

        <!-- 详情加载失败 -->
        <div v-else-if="detailError" class="error-state">
          <span class="er-ico"><svg><use href="#i-x" /></svg></span>
          <h4>案件详情加载失败</h4>
          <p>无法从 B-16 获取该案件详情。</p>
          <div class="er-detail">{{ detailError }}</div>
          <div class="er-act">
            <button class="btn" :disabled="detailLoading" @click="retryDetail()">
              {{ detailLoading ? '重试中…' : '重新加载' }}
            </button>
          </div>
        </div>

        <!-- 详情加载中 -->
        <div v-else-if="detailLoading && !detail" class="empty-state">
          <span class="es-ico"><svg><use href="#i-briefcase" /></svg></span>
          <h4>加载中…</h4>
          <p>正在获取案件详情、时间线与材料。</p>
        </div>

        <!-- 详情主体 -->
        <div v-else-if="detail">
          <div class="head-row">
            <h3>{{ detail.name }}</h3>
            <span class="tdlink" @click="detailLoading ? undefined : refreshDetail()">刷新</span>
          </div>

          <div class="sub" style="margin-bottom: 10px">
            {{ detail.case_no }} · {{ detail.case_type }} · 承办人 {{ orDash(detail.owner_name) }}
          </div>

          <div style="display: flex; gap: 6px; flex-wrap: wrap; margin-bottom: 14px">
            <span class="pill" :class="STATUS_PILL[detail.status]">
              {{ STATUS_LABEL[detail.status] }}
            </span>
            <span v-if="detail.stage" class="pill">{{ detail.stage }}</span>
            <span class="pill">{{ detail.case_type }}</span>
          </div>

          <!-- 信息行（全部为契约字段） -->
          <div class="row">
            <span>当前阶段</span><b>{{ orDash(detail.stage) }}</b>
          </div>
          <div class="row">
            <span>案件状态</span><b>{{ STATUS_LABEL[detail.status] }}</b>
          </div>
          <div class="row">
            <span>当事人</span>
            <b>{{ detail.parties && detail.parties.length ? detail.parties.join('、') : '—' }}</b>
          </div>
          <div class="row">
            <span>材料 / 时间线</span>
            <b>{{ fmt2Count(detail.materials_count) }} 份 / {{ fmt2Count(detail.timeline_count) }} 条</b>
          </div>
          <div class="row">
            <span>更新时间</span><b>{{ fmtTime(detail.updated_at) }}</b>
          </div>

          <!-- 案件事由（2026-12-10）：原来是一整块纯文本，现改为「白色标题标识 + 下方正文」，
               与下方时间线条目（绿点 + 加粗标题 + 次要色正文）保持同一套视觉语言。 -->
          <div v-if="detail.description" class="cr-block">
            <div class="cr-title">案件事由</div>
            <p class="cr-text">{{ detail.description }}</p>
          </div>

          <!-- B-17 阶段流转 -->
          <div class="notice" style="margin-top: 10px">
            <b>阶段流转</b>
            <div class="toolbar" style="margin-top: 8px">
              <input
                v-model="stageDraft"
                class="field"
                placeholder="阶段，如 一审开庭"
                :disabled="updatingStage"
                @focus="syncStageDraft()"
              />
              <select v-model="statusDraft" class="field" :disabled="updatingStage">
                <option v-for="o in STATUS_OPTIONS" :key="o" :value="o">{{ STATUS_LABEL[o] }}</option>
              </select>
              <button class="btn sm" :disabled="updatingStage" @click="submitStage()">
                {{ updatingStage ? '更新中…' : '更新阶段' }}
              </button>
            </div>
            <div v-if="stageError" class="er-detail" style="margin-top: 8px">{{ stageError }}</div>
            <div v-if="stageNotice" class="muted" style="margin-top: 8px; font-size: 12px">
              {{ stageNotice }}
            </div>
          </div>

          <div v-if="detailWarning" class="notice">{{ detailWarning }}</div>
          <div v-if="materialNotice" class="notice">{{ materialNotice }}</div>

          <!-- 两个页签（契约无 outputs 资源，成果并入材料） -->
          <div class="tabs" style="margin-top: 14px">
            <button :class="{ active: activeTab === 'timeline' }" @click="activeTab = 'timeline'">
              时间线
            </button>
            <button :class="{ active: activeTab === 'materials' }" @click="activeTab = 'materials'">
              材料 / 成果
            </button>
          </div>

          <!-- ========== 时间线（B-20，按 at 倒序） ========== -->
          <div v-if="activeTab === 'timeline'">
            <div v-if="sortedTimeline.length === 0" class="empty-state">
              <span class="es-ico"><svg><use href="#i-history" /></svg></span>
              <h4>暂无时间线记录</h4>
              <p>案件立案、开庭、证据交换等节点产生后会出现在这里。</p>
            </div>
            <div v-else>
              <div v-for="t in sortedTimeline" :key="t.timeline_id" class="tl-item">
                <span class="tl-dot"></span>
                <div class="tl-main">
                  <b>{{ t.title }}</b>
                  <small>
                    <template v-if="t.actor">{{ t.actor }}</template>
                    <template v-else>—</template>
                    <template v-if="t.detail"> · {{ t.detail }}</template>
                  </small>
                </div>
                <span class="tl-time">{{ fmtTime(t.at) }}</span>
              </div>
            </div>
          </div>

          <!-- ========== 材料 / 成果（B-18 + B-19） ========== -->
          <div v-else>
            <div style="display: flex; justify-content: flex-end; margin-bottom: 10px">
              <button class="btn light" @click="openMaterial()">＋ 关联材料到本案</button>
            </div>

            <div v-if="materials.length === 0" class="empty-state">
              <span class="es-ico"><svg><use href="#i-upload" /></svg></span>
              <h4>本案暂无材料</h4>
              <p>点击「关联材料到本案」，把上传文档、检索结果、文书或合同归入本案。</p>
            </div>

            <div v-else class="table-wrap">
              <table>
                <thead>
                  <tr>
                    <th>材料标题</th>
                    <th>来源</th>
                    <th>摘要</th>
                    <th>关联时间</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="m in materials" :key="m.material_id">
                    <td>{{ m.title || '—' }}</td>
                    <td>
                      <span class="pill">{{ MATERIAL_SOURCE_LABEL[m.source_type] }}</span>
                    </td>
                    <td class="muted">{{ m.snippet || '—' }}</td>
                    <td class="muted">{{ fmtTime(m.created_at) }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
          </div>
        </div>
      </div>
    </div>

    <!-- ==================== B-19 关联材料弹层 ==================== -->
    <div v-if="materialOpen" class="modal-mask" @click.self="closeMaterial">
      <div class="modal-box">
        <div class="modal-head">
          <div>
            <h3>关联材料到本案</h3>
            <p>选择来源类型与其实体 ID，关联后可在本案材料列表中查到。</p>
          </div>
          <span class="x" @click="closeMaterial"><svg><use href="#i-x" /></svg></span>
        </div>

        <div class="modal-body">
          <label class="sub" for="material-source-type">来源类型</label>
          <select
            id="material-source-type"
            v-model="materialSource"
            class="field"
            :disabled="addingMaterial"
          >
            <option v-for="o in MATERIAL_SOURCE_OPTIONS" :key="o" :value="o">
              {{ MATERIAL_SOURCE_LABEL[o] }}
            </option>
          </select>

          <label class="sub" for="material-source-id">来源实体 ID（必填）</label>
          <input
            id="material-source-id"
            v-model="materialSourceId"
            class="field"
            type="text"
            placeholder="例如 doc_1 / draft_1 / contract_1 / result_1"
            :disabled="addingMaterial"
          />

          <label class="sub" for="material-title">材料标题（必填）</label>
          <input
            id="material-title"
            v-model="materialTitle"
            class="field"
            type="text"
            placeholder="例如 买卖合同及补充协议.pdf"
            :disabled="addingMaterial"
          />

          <label class="sub" for="material-snippet">摘要片段（可选）</label>
          <input
            id="material-snippet"
            v-model="materialSnippet"
            class="field"
            type="text"
            placeholder="材料要点，便于在案件内快速识别"
            :disabled="addingMaterial"
          />

          <div v-if="materialError" class="er-detail">{{ materialError }}</div>
        </div>

        <div class="modal-foot">
          <button class="btn ghost" :disabled="addingMaterial" @click="closeMaterial">取消</button>
          <button
            class="btn"
            :disabled="addingMaterial || !canAddMaterial"
            @click="submitMaterial()"
          >
            {{ addingMaterial ? '关联中…' : '确认关联' }}
          </button>
        </div>
      </div>
    </div>

    <!-- ==================== B-15 新建案件弹层 ==================== -->
    <div v-if="createOpen" class="modal-mask" @click.self="closeCreate">
      <div class="modal-box">
        <div class="modal-head">
          <div>
            <h3>新建案件</h3>
            <p>录入案号、案件名称与类型，创建后可关联材料并推进阶段。</p>
          </div>
          <span class="x" @click="closeCreate"><svg><use href="#i-x" /></svg></span>
        </div>

        <div class="modal-body">
          <label class="sub" for="case-no">案号（必填）</label>
          <input
            id="case-no"
            v-model="formCaseNo"
            class="field"
            type="text"
            placeholder="例如 （2026）粤0106民初128号"
            :disabled="creating"
          />

          <label class="sub" for="case-name">案件名称（必填）</label>
          <input
            id="case-name"
            v-model="formName"
            class="field"
            type="text"
            placeholder="例如 张某诉某贸易公司买卖合同纠纷"
            :disabled="creating"
          />

          <label class="sub" for="case-type">案件类型</label>
          <select id="case-type" v-model="formType" class="field" :disabled="creating">
            <option v-for="o in CASE_TYPE_OPTIONS" :key="o" :value="o">{{ o }}</option>
          </select>

          <label class="sub" for="case-owner">承办人（可选）</label>
          <input
            id="case-owner"
            v-model="formOwner"
            class="field"
            type="text"
            placeholder="例如 王律师"
            :disabled="creating"
          />

          <label class="sub" for="case-desc">案情简述（可选）</label>
          <textarea
            id="case-desc"
            v-model="formDesc"
            class="field"
            rows="3"
            placeholder="简述争议焦点与当前进展"
            :disabled="creating"
          ></textarea>

          <div v-if="createError" class="er-detail">{{ createError }}</div>
        </div>

        <div class="modal-foot">
          <button class="btn ghost" :disabled="creating" @click="closeCreate">取消</button>
          <button class="btn" :disabled="creating || !canSubmit" @click="submitCreate()">
            {{ creating ? '创建中…' : '创建案件' }}
          </button>
        </div>
      </div>
    </div>
  </section>
</template>

<style scoped>
/* 案件事由：标题标识（白字）+ 正文。
   正文规格与下方时间线条目 `.tl-main small` 严格一致（字号 11.5px + --text3 + 行高 1.5），
   保证同一屏内两处说明文字阅读感统一；配色走主题变量，深浅主题自动适配。 */
.cr-block{margin-top:12px;padding:11px 13px;border:1px solid rgba(31,160,106,.2);border-radius:8px;background:rgba(31,160,106,.07)}
.cr-title{display:flex;align-items:center;gap:8px;font-size:calc(12.5px + var(--fs,0px));font-weight:600;color:var(--text);margin-bottom:6px}
.cr-title::before{content:'';flex:none;width:8px;height:8px;border-radius:50%;background:var(--accent)}
.cr-text{margin:0;font-size:calc(11.5px + var(--fs,0px));line-height:1.5;color:var(--text3)}

/* 时间线圆点与标签行：布局层未覆盖这两组，补最小增量（不覆盖任何既有样式） */
.tl-item{display:flex;gap:10px;padding:11px 0;border-bottom:1px solid var(--border)}
.tl-item:last-child{border-bottom:0}
.tl-dot{flex:none;width:9px;height:9px;border-radius:50%;margin-top:5px;background:var(--accent)}
.tl-dot.warn{background:#d3a047}
.tl-dot.info{background:var(--text3)}
.tl-main{flex:1;min-width:0}
.tl-main b{display:block;font-size:calc(13px + var(--fs,0px));font-weight:550}
.tl-main small{display:block;font-size:calc(11.5px + var(--fs,0px));color:var(--text3);margin-top:3px;line-height:1.5}
.tl-time{flex:none;font-size:calc(11.5px + var(--fs,0px));color:var(--text3);font-family:var(--mono)}
.tagrow{display:flex;flex-wrap:wrap;gap:6px}
.tagrow .cat-chip{cursor:default}
</style>
