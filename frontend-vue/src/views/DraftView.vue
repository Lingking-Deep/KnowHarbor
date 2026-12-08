<script setup lang="ts">
/**
 * 文书起草 —— 走**后端 B（独立服务端口 8001）**，编号按合并冻结总契约：
 *   B-07 GET  /drafts                     文书列表（query: case_id / doc_type）
 *   B-08 POST /drafts                     新建文书（body: title / doc_type / case_id? / facts?）
 *   B-09 GET  /drafts/{draft_id}          文书详情
 *   B-10 PUT  /drafts/{draft_id}          保存草稿（body: title / content / facts / basis / status）
 *   B-11 POST /drafts/{draft_id}/generate 生成起草框架（body: facts? / basis?）
 *   B-12 GET  /drafts/{draft_id}/export   导出 TXT（正文内联在 ExportResult.content，前端自行下载）
 *   B-13 POST /drafts/{draft_id}/archive  归档（body: {target:'space'|'case', target_id}）
 *
 * 结构照抄冻结件 KnowHarbor_精简版.html L744-763：
 *   .pagehead + .grid.two
 *     左栏：文书列表（B-07）
 *     右栏：编辑区（.notice + 标题 input + textarea#draftText + .cite-box + .toolbar）
 *
 * ⚠️ 契约要点（与旧实现差异，必须遵守）：
 *   1. 文书类型是 `doc_type`，值即中文枚举「民事起诉状 / 民事答辩状 / 律师函」；
 *      不存在 `template_key`，也不存在 `content_format` / `version`（无乐观锁）。
 *   2. 归档只有一条 `/drafts/{id}/archive`，用 body 的 `target` 区分空间 / 案件；
 *      没有 `archive-to-space` / `archive-to-case` 两条路径。
 *   3. 导出返回 JSON（`ExportResult.content`），不是文件流 —— 前端拿到正文后自己造 Blob 下载。
 *
 * 依据区 `kh_cited_basis` 读取容错：
 *   该键由「法律检索」页 citeToDraft() 写入数组，元素形如
 *   { name, src, title, source, result_id, category, from, at }。
 *   读取时 JSON.parse 包 try/catch，非数组一律当空；渲染优先 name 再回退 title。
 *   写入 B-10 / B-11 时统一映射为 `basis: string[]`（名称数组）。
 */
import { t } from '@/i18n'
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import {
  archiveDraft,
  createDraft,
  deleteDraft,
  exportDraft,
  generateDraft,
  getDraft,
  listDrafts,
  saveDraft
} from '@/api/drafts'
import { listSpaces } from '@/api/spaces'
import { listCases } from '@/api/cases'
import type {
  ArchiveResult,
  CaseSummary,
  DraftArchivedTo,
  DraftDetail,
  DraftDocType,
  DraftStatus,
  DraftSummary,
  SpaceSummary
} from '@/types/contracts'

/* ============================== 常量 ============================== */

/** 引用依据的 localStorage 键（与 LawsearchView 约定一致）。 */
const CITED_BASIS_KEY = 'kh_cited_basis'

/** 文书类型下拉 —— 直接使用契约中文枚举，不做任何映射。 */
const DOC_TYPE_OPTIONS: DraftDocType[] = ['民事起诉状', '民事答辩状', '律师函']

/* ============================== 轻提示 ============================== */

const toast = ref<string>('')
let toastTimer: ReturnType<typeof setTimeout> | null = null

function showToast(message: string): void {
  toast.value = message
  if (toastTimer) clearTimeout(toastTimer)
  toastTimer = setTimeout(() => {
    toast.value = ''
  }, 2600)
}

onUnmounted(() => {
  if (toastTimer) clearTimeout(toastTimer)
})

/* ============================== B-07 文书列表 ============================== */

const drafts = ref<DraftSummary[]>([])
const listLoading = ref<boolean>(false)
const listError = ref<string>('')

/** 列表筛选（B-07 只支持 case_id / doc_type）。 */
const filterDocType = ref<DraftDocType | ''>('')

async function loadDrafts(): Promise<void> {
  listLoading.value = true
  listError.value = ''
  try {
    const res = await listDrafts(filterDocType.value ? { doc_type: filterDocType.value } : {})
    drafts.value = res.items
  } catch (err) {
    drafts.value = []
    listError.value = err instanceof Error ? err.message : String(err)
  } finally {
    listLoading.value = false
  }
}

onMounted(() => {
  // 从「知识空间 → 案件库」选完案件文档回来：query 带 case_doc_id / case_doc_name
  const q = route.query
  const docId = typeof q.case_doc_id === 'string' ? q.case_doc_id : ''
  const docName = typeof q.case_doc_name === 'string' ? q.case_doc_name : ''
  if (docId && docName) {
    caseLinked.value = true
    caseDocId.value = docId
    caseDocName.value = docName
  }
  void loadDrafts()
  readCitedBasis()
})

/** 状态 → 徽标配色类（契约三态：draft / generated / archived）。 */
function statusPill(status: DraftStatus): string {
  switch (status) {
    case 'draft':
      return ''
    case 'generated':
      return 'ok'
    case 'archived':
      return 'warn'
    default:
      return ''
  }
}

/** 状态 → 中文文案。 */
function statusLabel(status: DraftStatus): string {
  switch (status) {
    case 'draft':
      return '草稿'
    case 'generated':
      return '已生成'
    case 'archived':
      return '已归档'
    default:
      return '未知'
  }
}

/** ISO 时间 → 「YYYY-MM-DD HH:mm」；解析失败原样返回，不编造时间。 */
function formatTime(raw: string | null | undefined): string {
  if (!raw) return '—'
  const date = new Date(raw)
  if (Number.isNaN(date.getTime())) return raw
  const pad = (n: number): string => String(n).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(
    date.getHours()
  )}:${pad(date.getMinutes())}`
}

/* ============================== 右栏编辑区状态 ============================== */

const activeDraftId = ref<string>('')
const draftTitle = ref<string>('')
const draftContent = ref<string>('')
const draftFacts = ref<string>('')
/** 服务端返回的依据列表（`DraftDetail.basis`）。 */
const draftBasis = ref<string[]>([])
const currentDocType = ref<DraftDocType>('民事起诉状')
const currentCaseName = ref<string>('')
const currentStatus = ref<DraftStatus>('draft')
const currentArchivedTo = ref<DraftArchivedTo | null>(null)

const detailLoading = ref<boolean>(false)
const detailError = ref<string>('')
const saving = ref<boolean>(false)
const saveError = ref<string>('')
const generating = ref<boolean>(false)
const generateError = ref<string>('')

/** 用 B-09 返回值填充编辑区（B-08 / B-10 / B-11 成功后复用）。 */
function applyDetail(res: DraftDetail): void {
  activeDraftId.value = res.draft_id
  draftTitle.value = res.title
  draftContent.value = res.content ?? ''
  draftFacts.value = res.facts ?? ''
  draftBasis.value = res.basis ?? []
  currentDocType.value = res.doc_type
  currentCaseName.value = res.case_name ?? ''
  currentStatus.value = res.status
  currentArchivedTo.value = res.archived_to ?? null
  detailError.value = ''
}

/** B-09 载入详情。 */
async function selectDraft(draftId: string): Promise<void> {
  detailLoading.value = true
  detailError.value = ''
  saveError.value = ''
  generateError.value = ''
  try {
    const res = await getDraft(draftId)
    applyDetail(res)
  } catch (err) {
    detailError.value = err instanceof Error ? err.message : String(err)
  } finally {
    detailLoading.value = false
  }
}

/** 详情加载失败后的重试。 */
async function reloadActiveDraft(): Promise<void> {
  if (!activeDraftId.value) return
  await selectDraft(activeDraftId.value)
  if (!detailError.value) showToast('已刷新为服务端最新版本')
}

/* ============================== 依据（kh_cited_basis） ============================== */

interface CitedBasisItem {
  name?: string
  title?: string
  src?: string
  source?: string
  result_id?: string
  category?: string
  from?: string
  at?: string
}

const citedBasis = ref<CitedBasisItem[]>([])

/** 安全读取引用清单：解析失败 / 非数组一律当空，脏数据不打断编辑。 */
function readCitedBasis(): void {
  try {
    const raw = localStorage.getItem(CITED_BASIS_KEY)
    if (!raw) {
      citedBasis.value = []
      return
    }
    const parsed: unknown = JSON.parse(raw)
    if (!Array.isArray(parsed)) {
      citedBasis.value = []
      return
    }
    citedBasis.value = parsed.filter(
      (item): item is CitedBasisItem => typeof item === 'object' && item !== null
    )
  } catch {
    citedBasis.value = []
  }
}

/** 依据显示文案：优先 name，回退 title，都没有返回空串（调用处跳过）。 */
function basisText(item: CitedBasisItem): string {
  const name = typeof item.name === 'string' ? item.name.trim() : ''
  if (name) return name
  const title = typeof item.title === 'string' ? item.title.trim() : ''
  return title
}

/** 依据来源角标：src / from / source 依次兜底。 */
function basisSource(item: CitedBasisItem): string {
  const src = typeof item.src === 'string' ? item.src.trim() : ''
  if (src) return src
  const from = typeof item.from === 'string' ? item.from.trim() : ''
  if (from) return from
  const source = typeof item.source === 'string' ? item.source.trim() : ''
  return source
}

/** 剔除无名称的脏条目，保证 cite-box 里不出现空胶囊。 */
const visibleBasis = computed<CitedBasisItem[]>(() =>
  citedBasis.value.filter((item) => basisText(item) !== '')
)

/** 本地依据 + 服务端依据合并成 `basis: string[]`，供 B-10 / B-11 提交。 */
const mergedBasis = computed<string[]>(() => {
  const merged = [
    ...visibleBasis.value.map((item) => basisText(item)),
    ...draftBasis.value
  ].filter((text) => text !== '')
  return Array.from(new Set(merged))
})

function removeBasis(index: number): void {
  const target = visibleBasis.value[index]
  if (!target) return
  const next = citedBasis.value.filter((item) => item !== target)
  citedBasis.value = next
  try {
    localStorage.setItem(CITED_BASIS_KEY, JSON.stringify(next))
  } catch {
    showToast('本地存储不可用，依据未能同步')
  }
}

function clearBasis(): void {
  citedBasis.value = []
  try {
    localStorage.removeItem(CITED_BASIS_KEY)
  } catch {
    // 忽略：隐私模式下删除失败不影响当前会话
  }
  showToast('已清空引用依据')
}

/* ============================== 1) 保存草稿 → B-10 ============================== */

async function submitSave(): Promise<void> {
  if (!activeDraftId.value || saving.value) return
  saving.value = true
  saveError.value = ''
  try {
    const res = await saveDraft(activeDraftId.value, {
      title: draftTitle.value.trim() || undefined,
      content: draftContent.value,
      facts: draftFacts.value.trim() || undefined,
      basis: mergedBasis.value
    })
    applyDetail(res)
    showToast('已保存')
    void loadDrafts()
  } catch (err) {
    saveError.value = err instanceof Error ? err.message : String(err)
  } finally {
    saving.value = false
  }
}

/* ============================== 2) 生成起草框架 → B-11 ============================== */

async function submitGenerate(): Promise<void> {
  if (!activeDraftId.value || generating.value) return
  generating.value = true
  generateError.value = ''
  try {
    const res = await generateDraft(activeDraftId.value, {
      facts: draftFacts.value.trim() || undefined,
      basis: mergedBasis.value
    })
    applyDetail(res)
    showToast('已生成起草框架，请在正文中补全待补充内容')
    void loadDrafts()
  } catch (err) {
    generateError.value = err instanceof Error ? err.message : String(err)
  } finally {
    generating.value = false
  }
}

/* ============================== 3) 导出 TXT → B-12 ============================== */

async function submitExport(): Promise<void> {
  if (!activeDraftId.value) return
  try {
    const res = await exportDraft(activeDraftId.value)
    // 契约：ExportResult.content 是内联正文，不是文件流；前端自行触发下载
    const baseName = (res.filename || draftTitle.value.trim() || '法律文书草稿').replace(
      /\.txt$/i,
      ''
    )
    const safeName = baseName.replace(/[\\/:*?"<>|]/g, '_')
    // \uFEFF BOM + charset=utf-8：避免 Windows 记事本打开中文乱码
    const blob = new Blob(['\uFEFF' + res.content], { type: 'text/plain;charset=utf-8' })
    const url = URL.createObjectURL(blob)
    const anchor = document.createElement('a')
    anchor.href = url
    anchor.download = `${safeName}.txt`
    document.body.appendChild(anchor)
    anchor.click()
    document.body.removeChild(anchor)
    // 必须释放，否则 blob 常驻内存造成泄漏
    setTimeout(() => URL.revokeObjectURL(url), 0)
    showToast(`已导出 ${safeName}.txt`)
  } catch (err) {
    showToast(`导出失败：${err instanceof Error ? err.message : String(err)}`)
  }
}

/* ============================== 4) 归档 → B-13 ============================== */

const archiveOpen = ref<boolean>(false)
const archiveTarget = ref<'space' | 'case'>('space')
const spaces = ref<SpaceSummary[]>([])
const route = useRoute()
const router = useRouter()
const cases = ref<CaseSummary[]>([])
const targetsLoading = ref<boolean>(false)
const targetsError = ref<string>('')
const selectedSpaceId = ref<string>('')
const selectedCaseId = ref<string>('')
const archiving = ref<boolean>(false)
const archiveError = ref<string>('')
const archiveResult = ref<ArchiveResult | null>(null)

/** 当前选中的归档目标 ID（随 target 切换）。 */
const selectedTargetId = computed<string>(() =>
  archiveTarget.value === 'space' ? selectedSpaceId.value : selectedCaseId.value
)

async function openArchive(): Promise<void> {
  if (!activeDraftId.value) return
  archiveOpen.value = true
  archiveError.value = ''
  selectedSpaceId.value =
    currentArchivedTo.value?.target_type === 'space' ? currentArchivedTo.value.target_id : ''
  selectedCaseId.value =
    currentArchivedTo.value?.target_type === 'case' ? currentArchivedTo.value.target_id : ''

  targetsLoading.value = true
  targetsError.value = ''
  try {
    const [spaceRes, caseRes] = await Promise.all([listSpaces(), listCases({})])
    spaces.value = spaceRes.items
    cases.value = caseRes.items
  } catch (err) {
    targetsError.value = err instanceof Error ? err.message : String(err)
  } finally {
    targetsLoading.value = false
  }
}

function closeArchive(): void {
  if (archiving.value) return
  archiveOpen.value = false
  archiveError.value = ''
}

async function submitArchive(): Promise<void> {
  if (!activeDraftId.value || !selectedTargetId.value || archiving.value) return
  archiving.value = true
  archiveError.value = ''
  try {
    const res = await archiveDraft(activeDraftId.value, {
      target: archiveTarget.value,
      target_id: selectedTargetId.value
    })
    archiveResult.value = res
    archiveOpen.value = false
    showToast(
      `已归档到${res.target_type === 'space' ? '知识空间' : '案件'}（归档产物 ${res.archived_id ?? '—'}）`
    )
    // 归档后 status / archived_to 会变化，重拉 B-09 + B-07 对齐服务端
    await selectDraft(activeDraftId.value)
    void loadDrafts()
  } catch (err) {
    archiveError.value = err instanceof Error ? err.message : String(err)
  } finally {
    archiving.value = false
  }
}

/* ============================== 4.6) 删除文书 → B-14 ============== */

/** 正在删除的 draft_id（用于禁用按钮 + 二次确认态）。 */
const deletingId = ref<string>('')

/**
 * 删除草稿文书（13.docx 第 11 条）。
 * 就地二次确认（不用 window.confirm，避免阻塞渲染与自动化巡检）。
 */
async function removeDraft(item: DraftDetail): Promise<void> {
  if (deletingId.value !== item.draft_id) {
    deletingId.value = item.draft_id
    window.setTimeout(() => {
      if (deletingId.value === item.draft_id) deletingId.value = ''
    }, 4000)
    return
  }
  deletingId.value = ''
  try {
    await deleteDraft(item.draft_id)
    if (activeDraftId.value === item.draft_id) {
      activeDraftId.value = ''
      draftTitle.value = ''
      draftFacts.value = ''
      draftContent.value = ''
    }
    await loadDrafts()
    showToast(`已删除文书：${item.title}`)
  } catch (err) {
    saveError.value = err instanceof Error ? err.message : String(err)
  }
}

/* ============================== 5) 新建文书 → B-08 ============================== */

const createOpen = ref<boolean>(false)
const newTitle = ref<string>('')
const newDocType = ref<DraftDocType>('民事起诉状')
const newCaseId = ref<string>('')
/**
 * 关联案件两态（13.docx 第 1 条）：
 *   caseLinked=false → 不关联（不显示案件下拉，也不带 case_id）
 *   caseLinked=true  → 关联（必须从下拉里指定具体案件文档）
 * 切到「不关联」时清空已选案件，避免残留历史选择。
 */
/**
 * 关联案件：下拉两态（反馈要求：跟「文书类型」一样是个下拉框）
 *   'none' → 不关联
 *   'link' → 去「知识空间 → 案件库」里挑一份案件文档
 * 选中后带回 case_doc_id / case_doc_name，并在本行右侧显示已选文档。
 */
const caseLinked = ref<boolean>(false)
/** 从知识空间带回的案件文档（不是 B 侧 case 行）。 */
const caseDocId = ref<string>('')
const caseDocName = ref<string>('')

function setCaseLinked(linked: boolean): void {
  caseLinked.value = linked
  if (!linked) {
    newCaseId.value = ''
    caseDocId.value = ''
    caseDocName.value = ''
  }
}

/** 下拉框当前值：none / link（选中文档后仍显示 link）。 */
const caseSelectValue = computed<string>(() => (caseLinked.value ? 'link' : 'none'))

function onCaseSelect(event: Event): void {
  const value = (event.target as HTMLSelectElement).value
  if (value === 'link') {
    // 立即跳去知识空间挑案件文档；回来时由 query 带 case_doc_id / case_doc_name
    caseLinked.value = true
    void router.push({
      path: '/spaces',
      query: { pick: 'case', return: '/draft' }
    })
    return
  }
  setCaseLinked(false)
}

/** 清掉已选的案件文档（保留「关联」状态，方便重新挑）。 */
function clearCaseDoc(): void {
  caseDocId.value = ''
  caseDocName.value = ''
}
const newFacts = ref<string>('')
const creating = ref<boolean>(false)
const createError = ref<string>('')

function openCreate(): void {
  createOpen.value = true
  newTitle.value = ''
  newDocType.value = '民事起诉状'
  newCaseId.value = ''
  caseLinked.value = false
  caseDocId.value = ''
  caseDocName.value = ''
  newFacts.value = ''
  createError.value = ''
  // 新建时也需要案件下拉，复用归档弹层拉到的列表；为空则静默补拉
  if (cases.value.length === 0) {
    void listCases({})
      .then((res) => {
        cases.value = res.items
      })
      .catch(() => {
        // 案件列表只用于可选的关联，取不到不影响新建文书
      })
  }
}

function closeCreate(): void {
  if (creating.value) return
  createOpen.value = false
  createError.value = ''
}

async function submitCreate(): Promise<void> {
  if (!newTitle.value.trim() || creating.value) return
  creating.value = true
  createError.value = ''
  try {
    const res = await createDraft({
      title: newTitle.value.trim(),
      doc_type: newDocType.value,
      case_id: caseLinked.value && newCaseId.value ? newCaseId.value : undefined,
      // 反馈要求：关联的案件文档来自知识空间挑选，随草稿一起落库
      ...(caseLinked.value && caseDocId.value
        ? { case_doc_id: caseDocId.value, case_doc_name: caseDocName.value }
        : {}),
      facts: newFacts.value.trim() || undefined
    })
    createOpen.value = false
    applyDetail(res)
    saveError.value = ''
    archiveResult.value = null
    showToast(`已新建文书：${res.title}`)
    void loadDrafts()
  } catch (err) {
    createError.value = err instanceof Error ? err.message : String(err)
  } finally {
    creating.value = false
  }
}

/**
 * 左栏「生成起草框架」：先 B-08 新建，再 B-11 生成框架。
 * 参考 image15 的交互（一个按钮完成"建任务 + 生成初稿"）。
 */
async function createAndGenerate(): Promise<void> {
  if (!newTitle.value.trim() || creating.value) return
  const title = newTitle.value.trim()
  creating.value = true
  createError.value = ''
  try {
    const created = await createDraft({
      title,
      doc_type: newDocType.value,
      case_id: caseLinked.value && newCaseId.value ? newCaseId.value : undefined,
      facts: newFacts.value.trim() || undefined
    })
    applyDetail(created)
    saveError.value = ''
    archiveResult.value = null
    await loadDrafts()
    // 接着生成起草框架（B-11）；失败不吞掉，页面显示原因
    await submitGenerate()
    showToast(`已创建并生成起草框架：${title}`)
  } catch (err) {
    createError.value = err instanceof Error ? err.message : String(err)
  } finally {
    creating.value = false
  }
}

/* ============================== 计算属性 ============================== */

const hasActive = computed<boolean>(() => activeDraftId.value !== '')
const saveDisabled = computed<boolean>(() => !hasActive.value || saving.value)
</script>

<template>
  <section class="page" id="draft">
    <div class="pagehead">
      <div>
        <h1>{{ t("文书起草") }}</h1>
        <div class="sub">{{ t("基于知识空间起草、编辑与归档法律文书") }}</div>
      </div>
      <button class="btn" @click="openCreate()">＋ 新建文书</button>
    </div>

    <div class="grid two">
      <!-- ============ 左栏上：创建起草任务（设计源 image15 的表单布局） ============ -->
      <div style="display: flex; flex-direction: column; gap: 14px">
        <div class="card">
          <div class="head-row">
            <h3>创建起草任务</h3>
          </div>
          <div class="grid two" style="gap: 14px; margin-bottom: 12px">
            <div>
              <label class="sub" for="taskDocType">{{ t("文书类型") }}</label>
              <select id="taskDocType" v-model="newDocType" class="field" :disabled="creating">
                <option v-for="opt in DOC_TYPE_OPTIONS" :key="opt" :value="opt">{{ opt }}</option>
              </select>
            </div>
            <div>
              <label class="sub" for="taskCase">{{ t("关联案件") }}</label>
              <!-- 与「文书类型」同款下拉：不关联 / 关联（选「关联」跳到知识空间挑案件文档） -->
              <select
                id="taskCase"
                class="field"
                :value="caseSelectValue"
                :disabled="creating"
                @change="onCaseSelect"
              >
                <option value="none">{{ t("不关联") }}</option>
                <option value="link">{{ t("关联") }}</option>
              </select>
              <div v-if="caseLinked" class="case-doc-picked">
                <template v-if="caseDocName">
                  <span class="cd-name" :title="caseDocName">📄 {{ caseDocName }}</span>
                  <button class="btn ghost sm" type="button" @click="clearCaseDoc">{{ t("清空") }}</button>
                </template>
                <template v-else>
                  <span class="cd-empty">{{ t("尚未选择案件文档") }}</span>
                  <button class="btn ghost sm" type="button" @click="onCaseSelect({ target: { value: 'link' } } as unknown as Event)">
                    {{ t("去挑选") }}
                  </button>
                </template>
              </div>
            </div>
          </div>

          <label class="sub" for="taskFacts">案件事实与已确认信息</label>
          <textarea
            id="taskFacts"
            v-model="newFacts"
            class="field"
            rows="4"
            style="width: 100%"
            :disabled="creating"
            placeholder="填写当事人、时间、交易过程、争议事实、诉求等已核实信息；不确定内容请明确标注。"
          ></textarea>

          <div style="margin-top: 12px">
            <label class="sub">参考法律依据 / 知识范围</label>
            <div class="cite-box" :class="{ 'is-empty': visibleBasis.length === 0 }">
              <template v-if="visibleBasis.length > 0">
                <span
                  v-for="(item, index) in visibleBasis"
                  :key="`task-${index}-${basisText(item)}`"
                  class="cite-chip"
                >
                  {{ basisText(item) }}
                  <i @click.stop="removeBasis(index)">×</i>
                </span>
              </template>
              <span v-else class="muted">
                尚未引用依据。
                <a class="cite-go" @click.stop="router.push('/lawsearch')">去法律检索 ↗</a>
                <a class="cite-go" @click.stop="router.push('/qa')">去智能问答 ↗</a>
              </span>
            </div>
          </div>

          <label class="sub" for="taskTitle" style="display: block; margin-top: 12px">文书标题</label>
          <input
            id="taskTitle"
            v-model="newTitle"
            class="field"
            type="text"
            style="width: 100%"
            :disabled="creating"
            placeholder="例如：张某诉某贸易公司买卖合同纠纷起诉状"
          />

          <div class="toolbar" style="margin-top: 12px">
            <button class="btn" :disabled="creating || !newTitle.trim()" @click="createAndGenerate()">
              {{ creating ? '创建中…' : '生成起草框架' }}
            </button>
          </div>
          <div v-if="createError" class="er-detail" style="margin-top: 8px">{{ createError }}</div>
        </div>

        <!-- 左栏下：文书列表 -->
        <div class="card">
          <div class="head-row">
            <h3>文书列表</h3>
            <span class="link" @click="loadDrafts()">刷新</span>
          </div>

        <div class="toolbar" style="margin-bottom: 12px">
          <select
            v-model="filterDocType"
            class="field"
            :disabled="listLoading"
            @change="loadDrafts()"
          >
            <option value="">全部文书类型</option>
            <option v-for="opt in DOC_TYPE_OPTIONS" :key="opt" :value="opt">{{ opt }}</option>
          </select>
        </div>

        <div v-if="listError" class="error-state">
          <span class="er-ico"><svg><use href="#i-x" /></svg></span>
          <h4>文书列表加载失败</h4>
          <div class="er-detail">{{ listError }}</div>
          <div class="er-act">
            <button class="btn" :disabled="listLoading" @click="loadDrafts()">
              {{ listLoading ? '加载中…' : '重新加载' }}
            </button>
          </div>
        </div>

        <div v-else-if="listLoading && drafts.length === 0" class="empty-state">
          <span class="es-ico"><svg><use href="#i-file" /></svg></span>
          <h4>正在加载文书…</h4>
          <p>从后端 B 拉取文书列表。</p>
        </div>

        <div v-else-if="drafts.length === 0" class="empty-state">
          <span class="es-ico"><svg><use href="#i-file" /></svg></span>
          <h4>暂无文书</h4>
          <p>点击上方「＋ 新建文书」创建第一份法律文书草稿。</p>
        </div>

        <div v-else class="draft-list">
          <div
            v-for="item in drafts"
            :key="item.draft_id"
            class="list-item"
            :class="{ sel: item.draft_id === activeDraftId }"
            @click="selectDraft(item.draft_id)"
          >
            <div style="min-width: 0">
              <div class="lt" style="word-break: break-all">{{ item.title }}</div>
              <div class="ld">
                {{ formatTime(item.updated_at ?? item.created_at) }}
                · {{ item.doc_type }}
                <template v-if="item.case_name"> · {{ item.case_name }}</template>
                <template v-if="item.word_count !== undefined">
                  · {{ item.word_count }} 字
                </template>
              </div>
            </div>
            <span class="pill" :class="statusPill(item.status)">{{ statusLabel(item.status) }}</span>
            <!-- 13.docx 第 11 条：草稿需提供「删除」操作（点击两次确认，第二次才真删） -->
            <button
              class="btn ghost sm draft-del"
              :class="{ 'draft-del-armed': deletingId === item.draft_id }"
              :title="deletingId === item.draft_id ? '再点一次确认删除' : '删除这份文书'"
              @click.stop="removeDraft(item)"
            >
              {{ deletingId === item.draft_id ? '确认删除' : '删除' }}
            </button>
            <span class="chev"><svg class="ico"><use href="#i-chev" /></svg></span>
          </div>
        </div>
        </div>
      </div>

      <!-- ============ 右栏：编辑区（B-09 / B-10 / B-11 / B-12 / B-13） ============ -->
      <div class="card">
        <div class="head-row">
          <h3>文书编辑区</h3>
          <span v-if="hasActive" class="pill" :class="statusPill(currentStatus)">
            {{ statusLabel(currentStatus) }}
          </span>
        </div>

        <div class="notice">
          生成内容为工作初稿。系统不得补造当事人信息、证据、日期或法律依据；缺失内容应以待补充标记呈现。
        </div>

        <!-- B-09 加载 / 报错 -->
        <div v-if="detailError" class="error-state" style="margin-top: 12px">
          <span class="er-ico"><svg><use href="#i-x" /></svg></span>
          <h4>文书详情加载失败</h4>
          <div class="er-detail">{{ detailError }}</div>
          <div class="er-act">
            <button class="btn" :disabled="detailLoading" @click="reloadActiveDraft()">
              {{ detailLoading ? '加载中…' : '重新加载' }}
            </button>
          </div>
        </div>

        <template v-else>
          <!-- 元信息 -->
          <!-- 未选中文书时这两行整块隐藏：空态块已说明"尚未选择文书"，避免同一句话重复三遍 -->
          <template v-if="hasActive">
            <div class="row" style="margin-top: 12px">
              <span>文书类型</span>
              <b>{{ currentDocType }}</b>
            </div>
            <div class="row">
              <span>关联案件</span>
              <b>{{ currentCaseName || '未关联' }}</b>
            </div>
          </template>
          <div v-if="currentArchivedTo" class="row">
            <span>归档去向</span>
            <b>
              {{ currentArchivedTo.target_type === 'space' ? '知识空间' : '案件' }} ·
              {{ currentArchivedTo.target_id }}
            </b>
          </div>

          <!-- 标题 -->
          <div style="margin-top: 12px">
            <label class="sub" for="draftTitle">文书标题</label>
            <input
              id="draftTitle"
              v-model="draftTitle"
              class="field"
              type="text"
              style="width: 100%"
              :disabled="!hasActive || detailLoading || saving"
              placeholder="输入文书标题"
            />
          </div>

          <!-- 案件事实（B-08 / B-10 / B-11 共用） -->
          <div style="margin-top: 12px">
            <label class="sub" for="draftFacts">案件事实</label>
            <textarea
              id="draftFacts"
              v-model="draftFacts"
              class="field"
              rows="4"
              style="width: 100%"
              :disabled="!hasActive || detailLoading || saving || generating"
              placeholder="简述当事人、争议焦点与已核实的事实（不补造未提供的信息）"
            ></textarea>
          </div>

          <!-- 未选中文书时的空态提示（此前这里只有三个「—」和一块无标题的空白编辑区） -->
          <div v-if="!hasActive" class="empty-state" style="margin-top: 14px">
            <h4>尚未选择文书</h4>
            <p>
              从左侧「文书列表」点任意一条开始编辑；也可以点右上角「＋ 新建文书」，或在左侧填写
              「创建起草任务」后点「生成起草框架」。
            </p>
          </div>

          <!-- 正文：id 必须保留（冻结件契约） -->
          <label v-if="hasActive" class="sub" for="draftText" style="display: block; margin-top: 12px">正文</label>
          <textarea
            id="draftText"
            v-model="draftContent"
            :style="{ width: '100%', minHeight: hasActive ? '260px' : '96px', marginTop: hasActive ? '6px' : '12px' }"
            :disabled="!hasActive || detailLoading || saving || generating"
            placeholder="选择左侧文书开始编辑，或新建文书……"
          ></textarea>

          <!-- 保存 / 生成状态提示 -->
          <div v-if="saveError" class="er-detail" style="margin-top: 8px">{{ saveError }}</div>
          <div v-if="generateError" class="er-detail" style="margin-top: 8px">{{ generateError }}</div>
          <div v-if="detailLoading" class="muted" style="margin-top: 8px; font-size: 12px">
            正在载入服务端版本……
          </div>

          <!-- 依据区（localStorage: kh_cited_basis + 服务端 basis） -->
          <div style="margin-top: 12px">
            <div class="head-row" style="margin-bottom: 8px">
              <label class="sub">参考法律依据 / 知识范围</label>
              <span
                v-if="visibleBasis.length > 0"
                class="mini-link"
                style="cursor: pointer"
                @click="clearBasis()"
              >
                清空依据
              </span>
            </div>
            <div class="cite-box" :class="{ 'is-empty': visibleBasis.length === 0 }">
              <template v-if="visibleBasis.length > 0">
                <span
                  v-for="(item, index) in visibleBasis"
                  :key="`${index}-${basisText(item)}`"
                  class="cite-chip"
                >
                  {{ basisText(item) }}
                  <template v-if="basisSource(item)">· {{ basisSource(item) }}</template>
                  <i @click.stop="removeBasis(index)">×</i>
                </span>
              </template>
              <span v-else class="muted">
                尚未引用依据。
                <a class="cite-go" @click.stop="router.push('/lawsearch')">去法律检索 ↗</a>
                <a class="cite-go" @click.stop="router.push('/qa')">去智能问答 ↗</a>
              </span>
            </div>
            <div v-if="draftBasis.length" class="notice" style="margin-top: 8px">
              服务端已记录 {{ draftBasis.length }} 条依据：{{ draftBasis.join('、') }}
            </div>
            <div class="notice" style="margin-top: 8px">
              引用依据仅作起草参考，落笔前须逐条核验效力状态与适用范围。
            </div>
          </div>

          <!-- 归档结果常驻展示（B-13） -->
          <div v-if="archiveResult" class="row" style="margin-top: 12px; align-items: flex-start; gap: 10px">
            <div style="min-width: 0">
              <b style="display: block">
                已归档到{{ archiveResult.target_type === 'space' ? '知识空间' : '案件' }}。
              </b>
              <div class="muted" style="font-size: 12px; line-height: 1.6">
                目标 ID：{{ archiveResult.target_id }} · 归档时间
                {{ formatTime(archiveResult.archived_at) }}
                <template v-if="archiveResult.archived_id">
                  · 归档产物：{{ archiveResult.archived_id }}
                </template>
              </div>
            </div>
            <span class="pill ok">已归档</span>
          </div>

          <!-- 按钮组 -->
          <div class="toolbar" style="margin-top: 12px">
            <button class="btn light" :disabled="saveDisabled" @click="submitSave()">
              {{ saving ? '保存中…' : '保存草稿' }}
            </button>
            <button
              class="btn light"
              :disabled="!hasActive || generating || saving"
              @click="submitGenerate()"
            >
              {{ generating ? '生成中…' : '生成起草框架' }}
            </button>
            <button class="btn ghost" :disabled="!hasActive" @click="submitExport()">
              导出 TXT
            </button>
            <button class="btn light" :disabled="!hasActive" @click="openArchive()">归档</button>
          </div>
        </template>
      </div>
    </div>

    <!-- ============ 新建文书（B-08） ============ -->
    <div v-if="createOpen" class="modal-mask" @click.self="closeCreate()">
      <div class="modal-box">
        <div class="modal-head">
          <div>
            <h3>新建文书</h3>
            <p>选择文书类型并填写标题；创建后可直接在右侧编辑。</p>
          </div>
          <span class="x" @click="closeCreate()"><svg class="ico"><use href="#i-x" /></svg></span>
        </div>
        <div class="modal-body">
          <label class="sub" for="newDraftTitle">文书标题 *</label>
          <input
            id="newDraftTitle"
            v-model="newTitle"
            class="input"
            type="text"
            placeholder="例如：张某诉某贸易公司买卖合同纠纷起诉状"
            :disabled="creating"
          />

          <label class="sub" for="newDraftDocType" style="display: block; margin-top: 12px">
            文书类型
          </label>
          <select id="newDraftDocType" v-model="newDocType" class="input" :disabled="creating">
            <option v-for="opt in DOC_TYPE_OPTIONS" :key="opt" :value="opt">{{ opt }}</option>
          </select>

          <label class="sub" for="newDraftCase" style="display: block; margin-top: 12px">
            关联案件（可选）
          </label>
          <select id="newDraftCase" v-model="newCaseId" class="input" :disabled="creating">
            <option value="">不关联案件</option>
            <option v-for="item in cases" :key="item.case_id" :value="item.case_id">
              {{ item.name }}（{{ item.case_no }}）
            </option>
          </select>

          <label class="sub" for="newDraftFacts" style="display: block; margin-top: 12px">
            案件事实（可选）
          </label>
          <textarea
            id="newDraftFacts"
            v-model="newFacts"
            class="input"
            rows="3"
            placeholder="简述当事人、争议焦点与已核实事实"
            :disabled="creating"
          ></textarea>

          <div v-if="createError" class="er-detail" style="margin-top: 10px">{{ createError }}</div>
        </div>
        <div class="modal-foot">
          <button class="btn ghost" :disabled="creating" @click="closeCreate()">取消</button>
          <button class="btn" :disabled="creating || !newTitle.trim()" @click="submitCreate()">
            {{ creating ? '创建中…' : '创建文书' }}
          </button>
        </div>
      </div>
    </div>

    <!-- ============ 归档（B-13：{target, target_id}） ============ -->
    <div v-if="archiveOpen" class="modal-mask" @click.self="closeArchive()">
      <div class="modal-box">
        <div class="modal-head">
          <div>
            <h3>归档文书</h3>
            <p>选择去向：知识空间用于后续检索，案件用于归入该案材料。</p>
          </div>
          <span class="x" @click="closeArchive()"><svg class="ico"><use href="#i-x" /></svg></span>
        </div>
        <div class="modal-body">
          <div v-if="targetsError" class="er-detail">归档目标加载失败：{{ targetsError }}</div>
          <template v-else>
            <label class="sub" for="archiveTarget">归档去向 *</label>
            <select
              id="archiveTarget"
              v-model="archiveTarget"
              class="input"
              :disabled="archiving || targetsLoading"
            >
              <option value="space">知识空间</option>
              <option value="case">案件</option>
            </select>

            <template v-if="archiveTarget === 'space'">
              <label class="sub" for="archiveSpace" style="display: block; margin-top: 12px">
                目标空间 *
              </label>
              <select
                id="archiveSpace"
                v-model="selectedSpaceId"
                class="input"
                :disabled="archiving || targetsLoading"
              >
                <option value="">{{ targetsLoading ? '空间列表加载中…' : '请选择知识空间' }}</option>
                <option v-for="space in spaces" :key="space.space_id" :value="space.space_id">
                  {{ space.name }}（{{ space.doc_count }} 份资料）
                </option>
              </select>
            </template>

            <template v-else>
              <label class="sub" for="archiveCaseSelect" style="display: block; margin-top: 12px">
                目标案件 *
              </label>
              <select
                id="archiveCaseSelect"
                v-model="selectedCaseId"
                class="input"
                :disabled="archiving || targetsLoading"
              >
                <option value="">{{ targetsLoading ? '案件列表加载中…' : '请选择案件' }}</option>
                <option v-for="item in cases" :key="item.case_id" :value="item.case_id">
                  {{ item.name }}（{{ item.case_no }}）
                </option>
              </select>
            </template>

            <div class="notice" style="margin-top: 10px">
              归档成功后文书状态变为「已归档」，归档产物 ID 由服务端返回。
            </div>
          </template>
          <div v-if="archiveError" class="er-detail" style="margin-top: 10px">{{ archiveError }}</div>
        </div>
        <div class="modal-foot">
          <button class="btn ghost" :disabled="archiving" @click="closeArchive()">取消</button>
          <button class="btn" :disabled="archiving || !selectedTargetId" @click="submitArchive()">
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

<style scoped>
/* 仅补 3 处冻结件没有的交互态，其余全部复用 layout.css / components.css */
.draft-list{max-height:520px;overflow-y:auto;padding-right:4px}
.list-item.sel{background:var(--accent-soft);border-radius:8px;padding-left:9px;padding-right:9px}
.list-item.sel .lt{color:var(--accent2)}

.draft-del {
  flex: none;
  color: var(--danger);
}
.draft-del-armed {
  border-color: rgba(224, 107, 96, 0.5);
  background: rgba(224, 107, 96, 0.12);
  font-weight: 600;
}

.case-doc-picked {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-top: 6px;
  font-size: calc(12px + var(--fs, 0px));
  color: var(--text2);
}
.cd-name {
  max-width: 240px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.cd-empty {
  color: var(--text3);
}
</style>
