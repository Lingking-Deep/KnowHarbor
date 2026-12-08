<script setup lang="ts">
/**
 * 智能合同。
 *
 * 结构照抄冻结件 KnowHarbor_精简版.html L670-713：
 *   .pagehead（标题 + 「＋ 上传合同」）
 *   + .grid.stats（4 张统计卡）
 *   + .grid.cols（左「合同审查任务」/ 右「风险分布」横条）
 *   + 全宽「审查结果」表格（位置 / 风险 / 问题 / 建议）
 *
 * 数据来源 —— 全部走**后端 B**（独立服务 :8001，src/api/contracts.ts），
 * 编号严格按合并冻结总契约：
 *   B-01 GET  /contracts                       → 合同审查任务列表
 *   B-02 POST /contracts/upload                → 上传待审查合同（raw octet-stream，文件名走 query name）
 *   B-03 GET  /contracts/{id}                  → 合同详情
 *   B-04 GET  /contracts/{id}/clauses          → 风险条款清单（ClauseItem[]）
 *   B-05 GET  /contracts/{id}/report           → 审查报告
 *   B-06 POST /contracts/{id}/archive          → 归档审查报告到案件（201）
 *
 * ⚠️ 合并稿**没有** `/contracts/{id}/review`：审查随上传完成，
 *    结果直接落在 B-03 详情 / B-04 条款 / B-05 报告里。因此本页不再有
 *    「触发审查」「解析器选择」「原文展开」这些非契约逻辑。
 *
 * 字段口径（只允许用契约字段）：
 *   - 条款：clause_id / location / risk_level / issue / suggestion
 *   - 合同状态：pending / reviewing / completed / failed
 *   - 风险等级：high / medium / low / none；分布只有三档，无 info
 */
import { t } from '@/i18n'
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import {
  archiveContract,
  getContract,
  getContractReport,
  listContractClauses,
  listContracts,
  uploadContract
} from '@/api/contracts'
import { listCases } from '@/api/cases'
import type {
  ArchiveResult,
  B01_ListQuery,
  CaseSummary,
  ClauseItem,
  ContractDetail,
  ContractRiskLevel,
  ContractStatus,
  ContractSummary,
  RiskDistribution
} from '@/types/contracts'

/* ==========================================================================
 * 状态：任务列表（B-01）
 * ========================================================================== */

const contracts = ref<ContractSummary[]>([])
const loading = ref<boolean>(false)
const errorMessage = ref<string>('')

/** B-01 查询条件（status / keyword 由服务端过滤）。 */
const keyword = ref<string>('')
const statusFilter = ref<ContractStatus | ''>('')

/* ==========================================================================
 * 状态：详情 / 条款 / 报告（B-03 / B-04 / B-05）
 * ========================================================================== */

const currentContractId = ref<string>('')
const detail = ref<ContractDetail | null>(null)
const clauses = ref<ClauseItem[]>([])
const clausesTotal = ref<number>(0)
/** B-05 审查报告。字段与 ContractDetail 同构，单独保存便于区分来源。 */
const report = ref<ContractDetail | null>(null)

const detailLoading = ref<boolean>(false)
const detailError = ref<string>('')
/** 非致命降级提示（条款或报告单独失败时不打断详情展示）。 */
const detailWarning = ref<string>('')

/* ==========================================================================
 * 状态：上传（B-02）
 * ========================================================================== */

const fileInput = ref<HTMLInputElement | null>(null)
const uploading = ref<boolean>(false)
const uploadProgress = ref<number>(0)
const uploadingName = ref<string>('')

/* ==========================================================================
 * 状态：归档到案件（B-06）
 * ========================================================================== */

const archiveOpen = ref<boolean>(false)
const cases = ref<CaseSummary[]>([])
const casesLoading = ref<boolean>(false)
const casesError = ref<string>('')
const selectedCaseId = ref<string>('')
const archiveNote = ref<string>('')
const archiving = ref<boolean>(false)
const archiveError = ref<string>('')
const archiveResult = ref<ArchiveResult | null>(null)

/* ==========================================================================
 * 轻提示
 * ========================================================================== */

const toast = ref<string>('')
let toastTimer: ReturnType<typeof setTimeout> | null = null

function showToast(message: string): void {
  toast.value = message
  if (toastTimer) clearTimeout(toastTimer)
  toastTimer = setTimeout(() => {
    toast.value = ''
  }, 2400)
}

/* ==========================================================================
 * 展示辅助
 * ========================================================================== */

/** 数字补零到 2 位；异常值原样返回。 */
function fmt2(n: number | null | undefined): string {
  if (n === null || n === undefined || Number.isNaN(n)) return '—'
  if (n < 0) return String(n)
  if (n < 10) return `0${n}`
  return String(n)
}

/** 数字原样展示；null / undefined 回 —。 */
function fmtNum(n: number | null | undefined): string {
  if (n === null || n === undefined || Number.isNaN(n)) return '—'
  return String(n)
}

/** ISO 时间 → `YYYY-MM-DD HH:mm`；解析失败原样返回。 */
function fmtTime(iso: string | null | undefined): string {
  if (!iso) return '—'
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return iso
  const pad = (v: number): string => (v < 10 ? `0${v}` : String(v))
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(
    d.getHours()
  )}:${pad(d.getMinutes())}`
}

/** 合同金额（number | null）→ 千分位字符串。 */
function fmtAmount(amount: number | null | undefined): string {
  if (amount === null || amount === undefined || Number.isNaN(amount)) return '—'
  return `¥ ${amount.toLocaleString('zh-CN')}`
}

/** 合同状态 → 中文标签（契约四态）。 */
function statusLabel(status: ContractStatus): string {
  switch (status) {
    case 'pending':
      return '待审查'
    case 'reviewing':
      return '审查中'
    case 'completed':
      return '已完成'
    case 'failed':
      return '审查失败'
    default:
      return '未知状态'
  }
}

/** 合同状态 → `.pill` 配色类。 */
function statusPill(status: ContractStatus): string {
  switch (status) {
    case 'pending':
      return 'warn'
    case 'reviewing':
      return 'warn'
    case 'completed':
      return 'ok'
    case 'failed':
      return 'red'
    default:
      return ''
  }
}

/** 风险等级 → 中文标签（无 info 档）。 */
function riskLabel(level: ContractRiskLevel): string {
  switch (level) {
    case 'high':
      return '高风险'
    case 'medium':
      return '中风险'
    case 'low':
      return '低风险'
    case 'none':
      return '无风险'
    default:
      return '未知'
  }
}

/** 风险等级 → `.pill` 配色类。 */
function riskPill(level: ContractRiskLevel): string {
  switch (level) {
    case 'high':
      return 'red'
    case 'medium':
      return 'warn'
    case 'low':
      return ''
    case 'none':
      return 'ok'
    default:
      return ''
  }
}

/* ==========================================================================
 * 统计卡（全部由 B-01 列表真实派生，禁止写死）
 * ========================================================================== */

const totalCount = computed<number>(() => contracts.value.length)

/** 待审查（pending）。 */
const pendingCount = computed<number>(
  () => contracts.value.filter((c) => c.status === 'pending').length
)

/** 审查中（reviewing，可并入「进行中」提示）。 */
const reviewingCount = computed<number>(
  () => contracts.value.filter((c) => c.status === 'reviewing').length
)

/** 已完成审查（completed）。 */
const completedCount = computed<number>(
  () => contracts.value.filter((c) => c.status === 'completed').length
)

/** 高风险合同（risk_level 为 high）。 */
const highRiskCount = computed<number>(
  () => contracts.value.filter((c) => c.risk_level === 'high').length
)

/** 审查失败数（用于提示）。 */
const failedCount = computed<number>(
  () => contracts.value.filter((c) => c.status === 'failed').length
)

/* ==========================================================================
 * 风险分布（三档，宽度按真实占比计算）
 * ========================================================================== */

/**
 * 三档风险分布。
 *
 * 优先取 B-03 / B-05 返回的 `risk_distribution`（服务端聚合）；
 * 服务端未给时按 B-04 条款清单本地计数，保证进度条不空转。
 * 两处都没有才是 0，不伪造数字。
 */
const distribution = computed<RiskDistribution>(() => {
  const fromServer = detail.value?.risk_distribution ?? report.value?.risk_distribution
  if (fromServer) {
    return {
      high: fromServer.high,
      medium: fromServer.medium,
      low: fromServer.low
    }
  }
  return {
    high: clauses.value.filter((i) => i.risk_level === 'high').length,
    medium: clauses.value.filter((i) => i.risk_level === 'medium').length,
    low: clauses.value.filter((i) => i.risk_level === 'low').length
  }
})

const distributionTotal = computed<number>(() => {
  const d = distribution.value
  return d.high + d.medium + d.low
})

/** 某一档占全部风险条款的百分比；分母为 0 时返回 0%。 */
function shareOf(count: number): string {
  const total = distributionTotal.value
  if (total <= 0) return '0%'
  return `${Math.round((count / total) * 100)}%`
}

/** 条款表按等级统计（与 risk_distribution 分开展示，便于核对）。 */
const clausesByLevel = computed(() => ({
  high: clauses.value.filter((i) => i.risk_level === 'high').length,
  medium: clauses.value.filter((i) => i.risk_level === 'medium').length,
  low: clauses.value.filter((i) => i.risk_level === 'low').length
}))

/** 当前合同名（审查结果标题用）。 */
const currentContractName = computed<string>(() => {
  if (detail.value) return detail.value.name
  const found = contracts.value.find((c) => c.contract_id === currentContractId.value)
  return found ? found.name : '未选择合同'
})

/** 审查任务的可读文案（B-03 / B-05 的 review_task）。 */
const reviewTaskText = computed<string>(() => {
  const task = detail.value?.review_task ?? report.value?.review_task
  if (!task) return '—'
  return `${task.status}（重试 ${task.attempt} 次）`
})

/* ==========================================================================
 * B-01 —— 任务列表
 * ========================================================================== */

/**
 * 拉取合同任务列表。
 *
 * @param silent 静默刷新，不切换 loading 三态（上传 / 归档后对齐用）
 */
async function loadList(silent = false): Promise<void> {
  if (!silent) {
    loading.value = true
    errorMessage.value = ''
  }
  const query: B01_ListQuery = { page: 1, size: 100 }
  if (statusFilter.value) query.status = statusFilter.value
  if (keyword.value.trim()) query.keyword = keyword.value.trim()

  try {
    const res = await listContracts(query)
    contracts.value = res.items
    errorMessage.value = ''
  } catch (err) {
    if (!silent) {
      contracts.value = []
      errorMessage.value = err instanceof Error ? err.message : String(err)
    }
  } finally {
    if (!silent) loading.value = false
  }
}

/** 清空筛选并重新加载。 */
async function resetFilter(): Promise<void> {
  keyword.value = ''
  statusFilter.value = ''
  await loadList()
}

/* ==========================================================================
 * B-03 / B-04 / B-05 —— 详情、条款、报告
 * ========================================================================== */

/** 清空详情区状态。 */
function resetDetail(): void {
  detail.value = null
  clauses.value = []
  clausesTotal.value = 0
  report.value = null
  detailError.value = ''
  detailWarning.value = ''
  archiveResult.value = null
}

/**
 * 选中合同并加载详情 + 条款 + 报告。
 *
 * B-03 为致命依赖（失败即整块报错）；
 * B-04 / B-05 失败降级为空 + 一条提示，不让详情整体白掉。
 */
async function selectContract(row: ContractSummary): Promise<void> {
  const contractId = row.contract_id
  resetDetail()
  currentContractId.value = contractId
  detailLoading.value = true

  try {
    const d = await getContract(contractId)
    if (currentContractId.value !== contractId) return
    detail.value = d

    const failed: string[] = []
    const [cl, rp] = await Promise.all([
      listContractClauses(contractId).catch(() => {
        failed.push('风险条款')
        return null
      }),
      getContractReport(contractId).catch(() => {
        failed.push('审查报告')
        return null
      })
    ])
    if (currentContractId.value !== contractId) return
    if (cl) {
      clauses.value = cl.items
      clausesTotal.value = cl.total
    }
    if (rp) report.value = rp
    if (failed.length) {
      detailWarning.value = `${failed.join(' / ')}加载失败，可点击「刷新结果」重试。`
    }
  } catch (err) {
    if (currentContractId.value !== contractId) return
    detailError.value = err instanceof Error ? err.message : String(err)
  } finally {
    if (currentContractId.value === contractId) detailLoading.value = false
  }
}

/** 手动刷新当前合同的详情、条款与报告。 */
async function refreshDetail(): Promise<void> {
  const contractId = currentContractId.value
  if (!contractId) return
  const row: ContractSummary =
    contracts.value.find((c) => c.contract_id === contractId) ?? {
      contract_id: contractId,
      name: currentContractName.value,
      status: 'pending',
      risk_level: 'none',
      created_at: ''
    }
  await selectContract(row)
  void loadList(true)
}

/* ==========================================================================
 * B-02 —— 上传（含进度条）
 * ========================================================================== */

function triggerUpload(): void {
  if (uploading.value) {
    showToast('正在上传，请稍候')
    return
  }
  fileInput.value?.click()
}

/**
 * 文件选择回调：上传 → 刷新列表 → 自动选中新合同。
 *
 * B-02 契约：原始字节走 body，文件名走 query `name`；审查随上传完成，
 * 因此这里不再有「触发审查」步骤，直接展示 B-03 / B-04 结果。
 */
async function onFileChange(event: Event): Promise<void> {
  const inputEl = event.target as HTMLInputElement
  const file = inputEl.files?.[0]
  if (!file) return
  inputEl.value = ''

  uploading.value = true
  uploadProgress.value = 0
  uploadingName.value = file.name
  errorMessage.value = ''

  try {
    const created = await uploadContract(file, { name: file.name }, (percent: number) => {
      uploadProgress.value = percent
    })
    showToast(`已上传：${file.name}（${created.name}）`)

    // 刷新 B-01，并把新合同设为当前（列表已含则用列表行，否则用返回值）
    await loadList(true)
    const row: ContractSummary =
      contracts.value.find((c) => c.contract_id === created.contract_id) ?? created
    await selectContract(row)
  } catch (err) {
    errorMessage.value = err instanceof Error ? err.message : String(err)
  } finally {
    uploading.value = false
    uploadingName.value = ''
  }
}

/* ==========================================================================
 * B-06 —— 归档审查报告到案件
 * ========================================================================== */

async function openArchive(): Promise<void> {
  if (!currentContractId.value) return
  archiveOpen.value = true
  archiveError.value = ''
  selectedCaseId.value = detail.value?.case_id ?? ''
  archiveNote.value = ''
  if (cases.value.length > 0) return

  casesLoading.value = true
  casesError.value = ''
  try {
    const res = await listCases()
    cases.value = res.items
  } catch (err) {
    casesError.value = err instanceof Error ? err.message : String(err)
  } finally {
    casesLoading.value = false
  }
}

function closeArchive(): void {
  if (archiving.value) return
  archiveOpen.value = false
  archiveError.value = ''
}

async function submitArchive(): Promise<void> {
  const contractId = currentContractId.value
  if (!contractId || !selectedCaseId.value || archiving.value) return
  archiving.value = true
  archiveError.value = ''
  try {
    const res = await archiveContract(contractId, {
      case_id: selectedCaseId.value,
      note: archiveNote.value.trim() || undefined
    })
    archiveResult.value = res
    archiveOpen.value = false
    showToast('已归档审查报告到案件')
    // 归档后详情里的 case_id 可能变化，重新拉一次
    await refreshDetail()
  } catch (err) {
    archiveError.value = err instanceof Error ? err.message : String(err)
  } finally {
    archiving.value = false
  }
}

/* ==========================================================================
 * 生命周期
 * ========================================================================== */

onMounted(async () => {
  await loadList()
  const first = contracts.value[0]
  if (first) await selectContract(first)
})

onBeforeUnmount(() => {
  if (toastTimer) clearTimeout(toastTimer)
})
</script>

<template>
  <section class="page" id="contract">
    <div class="pagehead">
      <div>
        <h1>{{ t("智能合同") }}</h1>
        <div class="sub">{{ t("管理合同上传、审查与风险条款") }}</div>
      </div>
      <div style="display: flex; gap: 9px">
        <button class="btn ghost" :disabled="loading" @click="loadList()">
          {{ loading ? '刷新中…' : '刷新' }}
        </button>
        <button class="btn" :disabled="uploading" @click="triggerUpload()">
          {{ uploading ? `上传中 ${uploadProgress}%` : '＋ 上传合同' }}
        </button>
      </div>
    </div>

    <input ref="fileInput" type="file" accept=".pdf,.txt,.md,.markdown,.doc,.docx" hidden @change="onFileChange" />

    <!-- 上传进度（B-02 onProgress） -->
    <div v-if="uploading" class="card" style="margin-bottom: 14px">
      <div class="row" style="border-bottom: 0; padding: 0 0 8px">
        <div>
          <b>正在上传：{{ uploadingName }}</b>
          <div class="muted">上传完成后自动进入审查队列，结果见下方条款清单</div>
        </div>
        <span class="pill warn">{{ uploadProgress }}%</span>
      </div>
      <div class="progress"><i :style="{ width: `${uploadProgress}%` }"></i></div>
    </div>

    <!-- 列表加载失败 -->
    <div v-if="errorMessage" class="error-state" style="margin-bottom: 14px">
      <span class="er-ico"><svg><use href="#i-x" /></svg></span>
      <h4>合同数据加载失败，请重试</h4>
      <p>无法从后端 B（:8001）的 B-01 合同列表接口获取数据。</p>
      <div class="er-detail">{{ errorMessage }}</div>
      <div class="er-act">
        <button class="btn" :disabled="loading" @click="loadList()">重新加载</button>
      </div>
    </div>

    <!-- 4 张统计卡：全部由 B-01 列表真实计算 -->
    <div class="grid stats five">
      <div class="card stat">
        <div>
          <small>合同总数</small>
          <strong>{{ loading ? '—' : fmt2(totalCount) }}</strong>
        </div>
      </div>
      <div class="card stat">
        <div>
          <small>待审查</small>
          <strong>{{ loading ? '—' : fmt2(pendingCount) }}</strong>
        </div>
      </div>
      <div class="card stat">
        <div>
          <small>审查中</small>
          <strong>{{ loading ? '—' : fmt2(reviewingCount) }}</strong>
        </div>
      </div>
      <div class="card stat">
        <div>
          <small>已完成审查</small>
          <strong>{{ loading ? '—' : fmt2(completedCount) }}</strong>
        </div>
      </div>
      <div class="card stat">
        <div>
          <small>高风险合同</small>
          <strong style="color: var(--danger)">{{ loading ? '—' : fmt2(highRiskCount) }}</strong>
        </div>
      </div>
    </div>

    <div class="grid cols">
      <!-- 左：合同审查任务 -->
      <div class="card">
        <div class="head-row">
          <h3>合同审查任务</h3>
          <span class="muted" style="font-size: 11.5px">点击任务查看审查结果</span>
        </div>

        <!-- B-01 查询条件：status / keyword 由服务端过滤 -->
        <div class="toolbar" style="margin-bottom: 12px">
          <input
            v-model="keyword"
            class="field search"
            placeholder="搜索合同名称"
            :disabled="loading"
            @keyup.enter="loadList()"
          />
          <select v-model="statusFilter" class="field" :disabled="loading" @change="loadList()">
            <option value="">全部状态</option>
            <option value="pending">待审查</option>
            <option value="reviewing">审查中</option>
            <option value="completed">已完成</option>
            <option value="failed">审查失败</option>
          </select>
          <button class="btn ghost sm" :disabled="loading" @click="resetFilter()">清空</button>
        </div>

        <div v-if="loading" class="empty-state" style="margin: 0">
          <span class="es-ico"><svg><use href="#i-activity" /></svg></span>
          <h4>加载中…</h4>
          <p>正在从 B-01 合同列表接口获取任务。</p>
        </div>

        <div v-else-if="contracts.length === 0" class="empty-state" style="margin: 0">
          <span class="es-ico"><svg><use href="#i-file" /></svg></span>
          <h4>暂无合同任务，点击右上角上传</h4>
          <p>支持 PDF、TXT、Markdown、DOCX；上传后自动解析并进入审查队列。</p>
          <div class="es-act">
            <button class="btn" @click="triggerUpload()">＋ 上传合同</button>
          </div>
        </div>

        <template v-else>
          <div
            v-for="c in contracts"
            :key="c.contract_id"
            class="row"
            style="cursor: pointer"
            @click="selectContract(c)"
          >
            <div>
              <b>{{ c.name }}</b>
              <div class="muted">
                风险条款 {{ fmtNum(c.risk_count) }} 条 ·
                <template v-if="c.case_name">案件 {{ c.case_name }} · </template>
                {{ fmtTime(c.updated_at ?? c.created_at) }}
              </div>
            </div>
            <div style="display: flex; align-items: center; gap: 8px">
              <span
                v-if="c.contract_id === currentContractId"
                class="pill"
                style="background: rgba(31, 160, 106, 0.16); color: var(--accent2)"
              >
                当前
              </span>
              <span class="pill" :class="statusPill(c.status)">{{ statusLabel(c.status) }}</span>
            </div>
          </div>
        </template>
      </div>

      <!-- 右：风险分布（三档，宽度按真实占比计算） -->
      <div class="card">
        <div class="head-row">
          <h3>风险分布</h3>
          <span class="muted" style="font-size: 11.5px">
            <template v-if="detail || report">共 {{ distributionTotal }} 条</template>
            <template v-else>—</template>
          </span>
        </div>

        <template v-if="detail || report">
          <div class="row" style="border-bottom: 0; padding-bottom: 2px">
            <span>高风险</span>
            <b style="color: var(--danger)">{{ distribution.high }}</b>
          </div>
          <div class="progress">
            <i :style="{ width: shareOf(distribution.high), background: '#c96b60' }"></i>
          </div>

          <div class="row" style="border-bottom: 0; padding-bottom: 2px">
            <span>中风险</span>
            <b style="color: var(--warn)">{{ distribution.medium }}</b>
          </div>
          <div class="progress">
            <i :style="{ width: shareOf(distribution.medium), background: '#d3a047' }"></i>
          </div>

          <div class="row" style="border-bottom: 0; padding-bottom: 2px">
            <span>低风险</span>
            <b>{{ distribution.low }}</b>
          </div>
          <div class="progress">
            <i :style="{ width: shareOf(distribution.low) }"></i>
          </div>

          <div class="notice" style="margin-top: 12px; font-size: 11.5px">
            当前合同共 {{ distributionTotal }} 条风险条款，按等级统计如上；下方条款表逐条列出
            {{ clauses.length }} 条明细。
          </div>
        </template>

        <div v-else class="empty-state" style="margin: 0">
          <span class="es-ico"><svg><use href="#i-activity" /></svg></span>
          <h4>{{ detailLoading ? '正在获取风险分布…' : '尚无风险分布数据' }}</h4>
          <p>选定一份合同后，这里会显示它的风险条款分布。</p>
        </div>
      </div>
    </div>

    <!-- 审查结果 -->
    <div class="card" style="margin-top: 14px">
      <div class="head-row">
        <h3>审查结果 · {{ currentContractName }}</h3>
        <div style="display: flex; align-items: center; gap: 9px">
          <span v-if="detail" class="pill" :class="statusPill(detail.status)">
            {{ statusLabel(detail.status) }}
          </span>
          <span v-if="detail" class="pill" :class="riskPill(detail.risk_level)">
            {{ riskLabel(detail.risk_level) }}
          </span>
          <button
            class="btn ghost sm"
            :disabled="detailLoading || !currentContractId"
            @click="refreshDetail()"
          >
            刷新结果
          </button>
          <button class="btn ghost sm" :disabled="!detail" @click="openArchive()">
            归档到案件
          </button>
        </div>
      </div>

      <div class="notice">
        AI 审查结果仅供律师辅助核验。风险判断需结合完整合同、交易背景及现行法律规定人工复核。
      </div>

      <div v-if="detail?.summary" class="notice" style="margin-top: 12px">
        <b>审查摘要</b>：{{ detail.summary }}
      </div>

      <!-- 归档结果（B-06） -->
      <div v-if="archiveResult" class="notice" style="margin-top: 12px">
        已归档至{{ archiveResult.target_type === 'case' ? '案件' : '空间' }}
        <b>{{ archiveResult.target_id }}</b> · 归档时间 {{ fmtTime(archiveResult.archived_at) }}
        <template v-if="archiveResult.archived_id">
          · 归档产物 {{ archiveResult.archived_id }}
        </template>
      </div>

      <div v-if="detailWarning" class="notice" style="margin-top: 12px">{{ detailWarning }}</div>

      <div v-if="detailLoading" class="empty-state" style="margin-top: 12px">
        <span class="es-ico"><svg><use href="#i-activity" /></svg></span>
        <h4>正在获取审查结果…</h4>
        <p>正在从 B-03 / B-04 / B-05 接口拉取详情、条款与报告。</p>
      </div>

      <div v-else-if="detailError" class="error-state" style="margin-top: 12px">
        <span class="er-ico"><svg><use href="#i-x" /></svg></span>
        <h4>该合同详情加载失败</h4>
        <p>B-03 未返回有效数据，条款与报告暂不可用。</p>
        <div class="er-detail">{{ detailError }}</div>
        <div class="er-act">
          <button class="btn" :disabled="detailLoading" @click="refreshDetail()">重新加载</button>
        </div>
      </div>

      <template v-else-if="detail">
        <!-- 合同详情（B-03） -->
        <div class="row"><span>合同状态</span><b>{{ statusLabel(detail.status) }}</b></div>
        <div class="row"><span>风险等级</span><b>{{ riskLabel(detail.risk_level) }}</b></div>
        <div class="row"><span>风险条款</span><b>{{ fmtNum(detail.risk_count) }} 条</b></div>
        <div class="row"><span>条款总数</span><b>{{ fmtNum(detail.clauses_count) }} 条</b></div>
        <div class="row">
          <span>合同当事人</span>
          <b>{{ detail.parties && detail.parties.length ? detail.parties.join('、') : '—' }}</b>
        </div>
        <div class="row"><span>合同金额</span><b>{{ fmtAmount(detail.amount) }}</b></div>
        <div class="row"><span>关联案件</span><b>{{ detail.case_name ?? '—' }}</b></div>
        <div class="row"><span>审查任务</span><b>{{ reviewTaskText }}</b></div>
        <div class="row"><span>更新时间</span><b>{{ fmtTime(detail.updated_at ?? detail.created_at) }}</b></div>

        <!-- 条款清单（B-04） -->
        <div v-if="clauses.length" class="table-wrap" style="margin-top: 12px">
          <table>
            <thead>
              <tr>
                <th>位置</th>
                <th>风险</th>
                <th>问题</th>
                <th>建议</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="item in clauses" :key="item.clause_id">
                <td class="muted">{{ item.location || '—' }}</td>
                <td>
                  <span class="pill" :class="riskPill(item.risk_level)">
                    {{ riskLabel(item.risk_level) }}
                  </span>
                </td>
                <td>{{ item.issue || '—' }}</td>
                <td>{{ item.suggestion || '—' }}</td>
              </tr>
            </tbody>
          </table>

          <div class="notice" style="margin-top: 12px; font-size: 11.5px">
            条款表共 {{ clauses.length }} 条（高风险 {{ clausesByLevel.high }} / 中风险
            {{ clausesByLevel.medium }} / 低风险 {{ clausesByLevel.low }}）。 报告生成时间：{{
              fmtTime(report?.updated_at ?? detail.updated_at ?? detail.created_at)
            }}
          </div>
        </div>

        <div v-else class="empty-state" style="margin-top: 12px">
          <span class="es-ico"><svg><use href="#i-file" /></svg></span>
          <h4>该合同暂无风险条款</h4>
          <p>B-04 未返回条款记录；若刚上传，请稍后点击「刷新结果」。</p>
        </div>
      </template>

      <div v-else class="empty-state" style="margin-top: 12px">
        <span class="es-ico"><svg><use href="#i-file" /></svg></span>
        <h4>请选择一份合同查看审查结果</h4>
        <p>点击左侧「合同审查任务」中的任意一条，即可查看条款级风险定位与建议动作。</p>
      </div>
    </div>

    <!-- 归档到案件（B-06：body {case_id, note}） -->
    <div v-if="archiveOpen" class="modal-mask" @click.self="closeArchive()">
      <div class="modal-box">
        <div class="modal-head">
          <div>
            <h3>归档审查报告到案件</h3>
            <p>报告会作为关联材料写入所选案件，可在案件详情「材料」页签查看。</p>
          </div>
          <span class="x" @click="closeArchive()"><svg class="ico"><use href="#i-x" /></svg></span>
        </div>
        <div class="modal-body">
          <div v-if="casesError" class="er-detail">案件列表加载失败：{{ casesError }}</div>
          <template v-else>
            <label class="sub" for="archiveCase">目标案件 *</label>
            <select
              id="archiveCase"
              v-model="selectedCaseId"
              class="input"
              :disabled="archiving || casesLoading"
            >
              <option value="">{{ casesLoading ? '案件列表加载中…' : '请选择案件' }}</option>
              <option v-for="item in cases" :key="item.case_id" :value="item.case_id">
                {{ item.name }}（{{ item.case_no }}）
              </option>
            </select>

            <label class="sub" for="archiveNote" style="display: block; margin-top: 12px">
              归档备注（可选）
            </label>
            <input
              id="archiveNote"
              v-model="archiveNote"
              class="input"
              type="text"
              placeholder="例如：一审前风险复核"
              :disabled="archiving"
            />
          </template>
          <div v-if="archiveError" class="er-detail" style="margin-top: 10px">{{ archiveError }}</div>
        </div>
        <div class="modal-foot">
          <button class="btn ghost" :disabled="archiving" @click="closeArchive()">取消</button>
          <button class="btn" :disabled="archiving || !selectedCaseId" @click="submitArchive()">
            {{ archiving ? '归档中…' : '确认归档' }}
          </button>
        </div>
      </div>
    </div>

    <!-- 轻提示 -->
    <div v-if="toast" class="toast-host">
      <div class="toast">{{ toast }}</div>
    </div>
  </section>
</template>
