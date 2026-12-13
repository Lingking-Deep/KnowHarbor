<script setup lang="ts">
/**
 * 知识收集。
 *
 * 结构照抄冻结件 KnowHarbor_精简版.html L796-805：
 *   .pagehead
 *   + .dropzone（拖拽 / 选择文件）
 *   + .section-title
 *   + .card > table（资料名称 / 资料类型 / 所属空间 / 收集时间 / 处理状态 / 操作）
 *
 * 接口（合并冻结总契约 A 侧，全部真实接口，不写死业务数据）：
 *   A-02 GET  /v1/spaces                         → 空间列表（space_id → 空间名 join）
 *   A-03 GET  /v1/spaces/{space_id}              → 空间详情里的 documents（文档行来源）
 *   A-05 POST /v1/spaces/{space_id}/documents    → 上传资料（返回 UploadData{document, task, space_id}）
 *   A-07 GET  /v1/documents/{document_id}/parse-status  → 解析进度轮询
 *   A-08 POST /v1/documents/{document_id}/reparse       → 解析重试
 *
 * 契约适配说明：
 *   1. 契约**没有**全局文档列表接口，跨空间的「最近收集」由 listAllDocuments()
 *      遍历 A-02 + A-03 汇总，每行自带 space_name；
 *   2. 文档行类型是 DocumentModel：status(pending/parsing/ready/failed)、
 *      chunk_count、parser、attempt/max_attempts、error；
 *   3. 上传 / 轮询 / 重试的键都是 **document_id**（不是 upload_id）。
 */
import { t } from '@/i18n'
import { computed, onMounted, ref } from 'vue'
import { listAllDocuments, type DocumentWithSpace } from '@/api/documents'
import { deleteDocument, listSpaces } from '@/api/spaces'
import { uploadFile, retryUpload, pollUploadUntilSettled } from '@/api/uploads'
import type { DocStatus, SpaceSummary } from '@/types/contracts'

/* ------------------------------ 列表状态 ------------------------------ */

/** 「最近收集」行（DocumentModel + 空间名）。 */
const rows = ref<DocumentWithSpace[]>([])
/** 空间列表，用于选择上传目标空间。 */
const spaces = ref<SpaceSummary[]>([])
/** 上传目标空间 ID（契约里是整数）。 */
const targetSpaceId = ref<number | null>(null)
/** 列表加载中。 */
const loading = ref<boolean>(false)
/** 列表加载错误。 */
const errorMessage = ref<string>('')

/** 空间名映射（listAllDocuments 已带 space_name，这里兜底用于上传行）。 */
const spaceNameOf = computed<Record<number, string>>(() => {
  const map: Record<number, string> = {}
  for (const s of spaces.value) map[s.space_id] = s.name
  return map
})

/** 加载文档汇总 + 空间列表。 */
async function loadAll(): Promise<void> {
  loading.value = true
  errorMessage.value = ''
  try {
    const [docs, spaceList] = await Promise.all([
      listAllDocuments(),
      listSpaces().catch(() => null)
    ])
    rows.value = docs
    if (spaceList) {
      spaces.value = spaceList.items ?? []
      if (targetSpaceId.value === null && spaces.value.length > 0) {
        targetSpaceId.value = spaces.value[0]?.space_id ?? null
      }
    }
  } catch (err) {
    rows.value = []
    errorMessage.value = err instanceof Error ? err.message : String(err)
  } finally {
    loading.value = false
  }
}

onMounted(loadAll)

/* ------------------------------ 展示映射 ------------------------------ */

/**
 * 扩展名 → 资料类型。
 *
 * 冻结件的「法规资料 / 合同范本 / 案例资料」是业务语义分类，
 * DocumentModel 契约里没有对应字段，不能凭空编造；
 * 这里展示真实可推导的文件格式类型。
 */
function extLabel(ext: string): string {
  const table: Record<string, string> = {
    pdf: 'PDF 文档',
    doc: 'Word 文档',
    docx: 'Word 文档',
    txt: '纯文本',
    md: 'Markdown',
    markdown: 'Markdown',
    xls: 'Excel 表格',
    xlsx: 'Excel 表格',
    ppt: '演示文稿',
    pptx: '演示文稿'
  }
  const key = (ext || '').toLowerCase()
  return table[key] || (key ? key.toUpperCase() : '未知')
}

/**
 * 资料类型：A-03 返回的 `doc_type` 是库内枚举码（law / case / contract），
 * 直接展示会变成一列英文代号，这里翻译成业务可读的中文；没有 doc_type 时退回扩展名推断。
 */
const DOC_TYPE_LABELS: Record<string, string> = {
  law: '法律文献',
  case: '案例材料',
  contract: '合同范本',
  draft: '文书草稿',
  doc: '业务文档'
}

function typeLabel(row: DocumentWithSpace): string {
  const docType = (row.doc_type || '').trim()
  if (docType) return DOC_TYPE_LABELS[docType.toLowerCase()] || docType
  const nameExt = (row.name || '').split('.').pop() || ''
  return extLabel(nameExt)
}

/** 状态 → 徽标文案。 */
function statusLabel(status: DocStatus): string {
  switch (status) {
    case 'parsed':
    case 'ready':
      return '已完成'
    case 'parsing':
      return '解析中'
    case 'failed':
      return '需重试'
    case 'pending':
      return '等待中'
    default:
      return '未知'
  }
}

/** 状态 → .pill 配色类。 */
function statusPill(status: DocStatus): string {
  switch (status) {
    case 'parsed':
    case 'ready':
      return 'ok'
    case 'parsing':
      return 'warn'
    case 'failed':
      return 'red'
    case 'pending':
      return ''
    default:
      return ''
  }
}

/**
 * 行状态覆盖表。
 *
 * 上传 / 重试后 A-07 返回的实时状态比列表快照新，按 document_id 覆盖，
 * 避免必须整表刷新才看到变化。
 */
const liveStatus = ref<
  Record<string, { status: DocStatus; chunkCount: number; attempt: number; parser: string }>
>({})

/** 取行的当前状态：优先实时覆盖，其次列表快照。 */
function rowStatus(row: DocumentWithSpace): DocStatus {
  return liveStatus.value[row.document_id]?.status ?? row.status
}

/** 取行的当前可检索片段数。 */
/** 空间角色（用于删除按钮置灰与 tooltip） */
function roleOf(row: DocumentWithSpace): string {
  // 优先用 listAllDocuments 回填的空间角色（夜间终审修复：A-03 文档行无 space_id，
  // 原先按 row.space_id 匹配永远落空，导致 owner 的删除按钮也被置灰）。
  if (row.space_role) return row.space_role
  const space = spaces.value.find((s) => s.space_id === row.space_id)
  return space?.role || 'viewer'
}

function deleteTip(row: DocumentWithSpace): string {
  if (roleOf(row) === 'viewer') return '当前空间为查看权限（viewer），删除资料需要编辑权限'
  return `删除后同时移除 ${rowChunkCount(row)} 条片段，不可恢复`
}

/** A-24 删除资料（二次确认；确认框里带片段数） */
async function handleDelete(row: DocumentWithSpace): Promise<void> {
  if (roleOf(row) === 'viewer') return
  const chunks = rowChunkCount(row)
  const ok = window.confirm(
    `确定删除「${row.name}」？\n将同时删除 ${chunks} 条检索片段，删除后不可恢复。`
  )
  if (!ok) return
  try {
    await deleteDocument(row.document_id)
    rows.value = rows.value.filter((r) => r.document_id !== row.document_id)
  } catch (err) {
    errorMessage.value = err instanceof Error ? err.message : String(err)
  }
}
function rowChunkCount(row: DocumentWithSpace): number {
  return liveStatus.value[row.document_id]?.chunkCount ?? row.chunk_count
}

/**
 * 「尝试次数 / 上限」文案。
 *
 * 2026-12-10：后端 knowledges 表没有尝试次数字段，此前 A-03/A-07 都写死返回
 * `attempt=1 / max_attempts=3`，导致每行都显示「尝试 1/3」这种假数据。
 * 后端已不再返回这两个键，这里如实显示为空 —，模板据此整段隐藏。
 */
function attemptLabel(row: DocumentWithSpace): string {
  const live = liveStatus.value[row.document_id]
  const attempt = live?.attempt ?? row.attempt
  if (attempt === undefined || attempt === null) return '—'
  const max = row.max_attempts
  return max === undefined || max === null ? String(attempt) : `${attempt}/${max}`
}

/** 解析器名称（契约三选一）。 */
function rowParser(row: DocumentWithSpace): string {
  return liveStatus.value[row.document_id]?.parser || row.parser || '—'
}

/** 取行所属空间名。 */
function spaceName(row: DocumentWithSpace): string {
  return row.space_name || spaceNameOf.value[row.space_id] || String(row.space_id)
}

/* ------------------------------ 上传流程 ------------------------------ */

/** 上传中的任务行（渲染在表格顶部）。 */
interface UploadingRow {
  key: string
  filename: string
  percent: number
  status: DocStatus
  /** A-05 返回的 document_id，后续轮询 / 重试的键 */
  documentId: string | null
  chunkCount: number
  errorMessage: string | null
}

const uploading = ref<UploadingRow[]>([])
const fileInput = ref<HTMLInputElement | null>(null)
const dragActive = ref<boolean>(false)
/** 正在重试的 document_id 集合。 */
const retrying = ref<Record<string, boolean>>({})
/** 重试失败提示。 */
const retryError = ref<string>('')

/** 打开系统文件选择器。 */
function triggerPick(): void {
  if (targetSpaceId.value === null) {
    retryError.value = '请先选择上传目标空间'
    return
  }
  fileInput.value?.click()
}

/** input change 后清空 value，保证同一文件可再次选择。 */
function onFileChange(event: Event): void {
  const target = event.target as HTMLInputElement
  const files = target.files
  if (files && files.length > 0) {
    void handleFiles(Array.from(files))
  }
  target.value = ''
}

/** 拖拽经过：阻止默认行为以允许 drop，并高亮。 */
function onDragOver(event: DragEvent): void {
  event.preventDefault()
  dragActive.value = true
}

/** 拖出区域：取消高亮。 */
function onDragLeave(event: DragEvent): void {
  event.preventDefault()
  dragActive.value = false
}

/** 松手投放。 */
function onDrop(event: DragEvent): void {
  event.preventDefault()
  dragActive.value = false
  if (targetSpaceId.value === null) {
    retryError.value = '请先选择上传目标空间'
    return
  }
  const files = event.dataTransfer?.files
  if (files && files.length > 0) {
    void handleFiles(Array.from(files))
  }
}

/**
 * 逐个上传文件。
 *
 * 流程：A-05 上传（onProgress 驱动进度条）→ 拿到 document_id
 *      → 若未进入终态则 A-07 轮询直到 ready / failed
 *      → 刷新列表。
 */
/**
 * 多文件上传并发度（13.docx 第 2 条）。
 *
 * 原实现是 `for (const file of files) { await uploadFile(...) }` —— 严格串行：
 * 第 2 个文件必须等第 1 个「上传 + 解析 + 轮询」全部走完才开始，一个慢文件就会让
 * 后面所有文件长时间停在 0%，看起来像「只解析了其中一个」。
 *
 * 现在改成**有界并发**：最多 3 个文件同时在传、同时在解析；每个文件独立 try/catch，
 * 单个失败不影响其余文件继续。
 */
const MAX_CONCURRENT_UPLOADS = 3

async function handleFiles(files: File[]): Promise<void> {
  const spaceId = targetSpaceId.value
  if (spaceId === null) {
    retryError.value = '请先选择上传目标空间'
    return
  }
  retryError.value = ''

  // 先一次性把所有行铺到界面上，让用户立刻看到「3 个文件都在队列里」
  const queue: File[] = []
  for (const file of files) {
    const key = `${file.name}-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`
    fileQueueKeys.set(file, key)
    uploading.value = [
      {
        key,
        filename: file.name,
        percent: 0,
        status: 'pending',
        documentId: null,
        chunkCount: 0,
        errorMessage: null
      },
      ...uploading.value
    ]
    queue.push(file)
  }

  // 有界并发消费队列
  let cursor = 0
  const worker = async (): Promise<void> => {
    while (cursor < queue.length) {
      const file = queue[cursor]
      cursor += 1
      const key = fileQueueKeys.get(file)
      if (!key) continue
      await uploadOne(spaceId, file, key)
    }
  }
  const lanes = Math.min(MAX_CONCURRENT_UPLOADS, queue.length)
  await Promise.all(Array.from({ length: lanes }, () => worker()))
}

/** file → 上传行 key 的临时映射（并发时用于定位行）。 */
const fileQueueKeys = new WeakMap<File, string>()

/** 上传并等待单个文件解析结算。 */
async function uploadOne(spaceId: number | string, file: File, key: string): Promise<void> {
  {
    /** 局部更新某个上传行的字段。 */
    const patch = (next: Partial<UploadingRow>): void => {
      uploading.value = uploading.value.map((item) =>
        item.key === key ? { ...item, ...next } : item
      )
    }

    try {
      const res = await uploadFile(spaceId, file, undefined, (percent, status) => {
        patch({ percent, status: status ?? 'pending' })
      })
      const docId = res.document.document_id
      patch({
        documentId: docId,
        percent: 100,
        status: res.document.status,
        chunkCount: res.document.chunk_count,
        errorMessage: res.document.error ?? null
      })

      // 终态包含 parsed：后端成功态是 parsed，只认 ready 会让轮询空转到超时
      if (
        res.document.status !== 'ready' &&
        res.document.status !== 'parsed' &&
        res.document.status !== 'failed'
      ) {
        // 解析已改为后端后台任务，大文件可能耗时数分钟，轮询上限放宽到 5 分钟
        await pollUploadUntilSettled(
          docId,
          (tick) => {
            patch({
              percent: 100,
              status: tick.status,
              chunkCount: tick.chunk_count,
              errorMessage: tick.error ?? null
            })
          },
          900,
          300_000
        )
      }

      // 上传 / 解析结束：刷新列表，把新行并入表格
      await loadAll()

      // 成功项 1.5s 后自动收起（后端成功态是 parsed，不能只认 ready），失败项保留供用户重试
      const finished = uploading.value.find((item) => item.key === key)
      if (finished && (finished.status === 'ready' || finished.status === 'parsed')) {
        setTimeout(() => {
          uploading.value = uploading.value.filter((item) => item.key !== key)
        }, 1500)
      }
    } catch (err) {
      patch({
        status: 'failed',
        errorMessage: err instanceof Error ? err.message : String(err)
      })
    }
  }
}

/** 收起一条上传提示。 */
function dismissUpload(key: string): void {
  uploading.value = uploading.value.filter((item) => item.key !== key)
}

/** 上传行的重试：已拿到 document_id 时走 A-08。 */
async function retryUploadRow(row: UploadingRow): Promise<void> {
  if (!row.documentId) {
    showUploadError(row.key, '上传尚未返回 document_id，请重新选择文件')
    return
  }
  handleRetry(row.documentId)
}

/** 给上传行写错误信息。 */
function showUploadError(key: string, message: string): void {
  uploading.value = uploading.value.map((item) =>
    item.key === key ? { ...item, errorMessage: message } : item
  )
}

/**
 * 重试某一行（A-08 `POST /documents/{document_id}/reparse`）。
 *
 * 契约以 document_id 为重试键（不是旧版的 upload_id）。
 */
async function handleRetry(documentId: string): Promise<void> {
  retryError.value = ''
  retrying.value = { ...retrying.value, [documentId]: true }
  try {
    const res = await retryUpload(documentId)
    liveStatus.value = {
      ...liveStatus.value,
      [documentId]: {
        status: res.status,
        chunkCount: res.chunk_count,
        attempt: res.attempt,
        parser: res.parser ?? '—'
      }
    }
    await pollUploadUntilSettled(
      documentId,
      (tick) => {
        liveStatus.value = {
          ...liveStatus.value,
          [documentId]: {
            status: tick.status,
            chunkCount: tick.chunk_count,
            attempt: tick.attempt,
            parser: tick.parser ?? '—'
          }
        }
      },
      900,
      300_000
    )
    await loadAll()
  } catch (err) {
    retryError.value = err instanceof Error ? err.message : String(err)
  } finally {
    const next = { ...retrying.value }
    delete next[documentId]
    retrying.value = next
  }
}

/* ------------------------------ 汇总 ------------------------------ */

/** 需重试行数，供 section-title 右侧提示。 */
const failedCount = computed<number>(
  () => rows.value.filter((r) => rowStatus(r) === 'failed').length
)
</script>

<template>
  <section class="page" id="collect">
    <div class="pagehead">
      <div>
        <h1>{{ t("知识收集") }}</h1>
        <div class="sub">{{ t("上传资料、查看解析状态与最近收集") }}</div>
      </div>
    </div>

    <!-- 拖拽 / 选择文件 -->
    <div class="card">
      <div class="toolrow" style="margin-bottom: 10px">
        <span class="sub">{{ t("上传到空间") }}：</span>
        <select v-model="targetSpaceId" class="field" :disabled="spaces.length === 0">
          <option v-for="s in spaces" :key="s.space_id" :value="s.space_id">
            {{ s.name }}
          </option>
          <option v-if="spaces.length === 0" :value="null">（无可上传空间）</option>
        </select>
        <span class="sub" style="margin-left: auto">上传前请先选择目标空间</span>
      </div>

      <div
        class="dropzone"
        :class="{ drag: dragActive }"
        @dragover="onDragOver"
        @dragenter="onDragOver"
        @dragleave="onDragLeave"
        @drop="onDrop"
      >
        <div class="dz">⇧</div>
        <b>拖拽文件到此处，或点击下方「选择文件」</b>
        <p class="sub">支持 PDF、DOCX、TXT、Markdown 等常见格式</p>
        <button class="btn light" :disabled="targetSpaceId === null" @click="triggerPick">
          选择文件
        </button>
        <input
          ref="fileInput"
          type="file"
          multiple
          style="display: none"
          @change="onFileChange"
        />
      </div>
    </div>

    <div class="section-title">
      <h3>最近收集</h3>
      <span class="sub">
        处理状态实时展示
        <template v-if="failedCount > 0"> · {{ failedCount }} 份需重试</template>
      </span>
    </div>

    <!-- 重试失败提示 -->
    <div v-if="retryError" class="error-state" style="margin-bottom: 12px">
      <span class="er-ico"><svg><use href="#i-x" /></svg></span>
      <h4>重试失败</h4>
      <p>无法重新发起解析，请确认该文档仍存在且状态允许重试。</p>
      <div class="er-detail">{{ retryError }}</div>
      <div class="er-act">
        <button class="btn ghost" @click="retryError = ''">关闭</button>
      </div>
    </div>

    <div class="card">
      <!-- 加载失败 -->
      <div v-if="errorMessage" class="error-state">
        <span class="er-ico"><svg><use href="#i-x" /></svg></span>
        <h4>资料列表加载失败，请重试</h4>
        <p>无法从 A-02 / A-03 汇总「最近收集」列表。</p>
        <div class="er-detail">{{ errorMessage }}</div>
        <div class="er-act">
          <button class="btn" :disabled="loading" @click="loadAll">
            {{ loading ? '重试中…' : '重新加载' }}
          </button>
        </div>
      </div>

      <!-- 加载中 -->
      <div v-else-if="loading && rows.length === 0" class="empty-state">
        <span class="es-ico"><svg><use href="#i-upload" /></svg></span>
        <h4>加载中…</h4>
        <p>正在遍历各知识空间获取最近收集的资料。</p>
      </div>

      <!-- 空态 -->
      <div v-else-if="rows.length === 0 && uploading.length === 0" class="empty-state">
        <span class="es-ico"><svg><use href="#i-upload" /></svg></span>
        <h4>暂无资料</h4>
        <p>拖拽文件到上方区域开始收集。</p>
      </div>

      <!-- 列表 -->
      <table v-else>
        <thead>
          <tr>
            <th>资料名称</th>
            <th>资料类型</th>
            <th>所属空间</th>
            <th>收集时间</th>
            <th>处理状态</th>
            <th>操作</th>
          </tr>
        </thead>
        <tbody>
          <!-- 上传中行：插在表格顶部 -->
          <tr v-for="task in uploading" :key="task.key">
            <td colspan="6">
              <div
                class="upload-progress"
                :class="{
                  done: task.status === 'ready',
                  failed: task.status === 'failed'
                }"
              >
                <div class="up-head">
                  <span class="up-name">{{ task.filename }}</span>
                  <span class="up-pct">{{ task.percent }}%</span>
                  <span class="tdlink" style="font-size: 11px" @click="dismissUpload(task.key)">收起</span>
                </div>
                <div class="up-bar">
                  <i :style="{ width: `${Math.max(2, task.percent)}%` }"></i>
                </div>
                <div class="up-meta">
                  <span>{{ statusLabel(task.status) }}</span>
                  <span>{{ task.errorMessage || '解析完成后自动入库' }}</span>
                  <span
                    v-if="task.status === 'failed' && task.documentId"
                    class="tdlink"
                    @click="retryUploadRow(task)"
                  >重试解析</span>
                </div>
              </div>
            </td>
          </tr>

          <!-- 资料行 -->
          <tr v-for="row in rows" :key="row.document_id">
            <td>
              {{ row.name }}
              <div class="muted" style="font-size: 11px">
                片段 {{ rowChunkCount(row) }} · 解析器 {{ rowParser(row) }}<template
                  v-if="attemptLabel(row) !== '—'"
                > · 尝试 {{ attemptLabel(row) }}</template>
              </div>
            </td>
            <td>{{ typeLabel(row) }}</td>
            <td>{{ spaceName(row) }}</td>
            <td class="muted" :title="row.created_at">{{ row.created_at }}</td>
            <td>
              <span class="pill" :class="statusPill(rowStatus(row))">
                {{ statusLabel(rowStatus(row)) }}
              </span>
              <span
                v-if="row.error && rowStatus(row) === 'failed'"
                class="muted"
                style="margin-left: 6px; font-size: 11px"
                :title="row.error"
              >{{ row.error }}</span>
            </td>
            <td>
              <span
                v-if="rowStatus(row) === 'failed'"
                class="tdlink"
                @click="handleRetry(row.document_id)"
              >{{ retrying[row.document_id] ? '重试中…' : '重试解析' }}</span>
              <span v-else class="muted">—</span>
            </td>
            <td>
              <span
                class="tdlink"
                :class="{ disabled: roleOf(row) === 'viewer' }"
                :title="deleteTip(row)"
                @click="handleDelete(row)"
              >删除</span>
            </td>
          </tr>
        </tbody>
      </table>
    </div>

    <div class="notice">
      列表按空间汇总全部资料；「资料类型」按资料入库时的业务分类显示，上传后会自动解析并生成可检索片段。
    </div>
  </section>
</template>

<style scoped>
/* 拖拽高亮：布局层的 .dropzone 未定义激活态，这里补一个最小增量。
   仅改边框色与底色，不覆盖布局层已有的 padding / border-style 等。 */
.dropzone.drag {
  border-color: var(--accent2);
  background: rgba(31, 160, 106, 0.12);
}
</style>
