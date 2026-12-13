<script setup lang="ts">
/**
 * 空间详情主界面（用户要求：点「进入空间」应进入独立主界面，而不是小弹窗）。
 *
 *   顶部：空间名 / 用途 / 返回列表 / 刷新
 *   概览：资料数 · 可检索数 · 片段数 · 成员数
 *   上传：多选文件、逐个上传、逐条进度与结果（用户要求：一次可选多个文件，无上限）
 *   文档表：名称 / 类型 / 片段 / 解析器 / 状态 / 操作（查看原文·重新解析·删除）
 *   成员：来自 A-04
 *
 * 接口：A-03 getSpace / A-04 listSpaceMembers / A-05 uploadDocument / A-24 deleteDocument / reparseDocument
 */
import { computed, onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import {
  deleteDocument,
  documentsOfSpace,
  downloadDocumentRaw,
  getDocumentContent,
  getSpace,
  listSpaceMembers,
  reparseDocument,
  uploadDocument,
  waitForParsed
} from '@/api/spaces'
import type { DocumentContent } from '@/api/spaces'
import ConfirmDialog from '@/components/ConfirmDialog.vue'
import type { DocumentModel, SpaceDetailData, SpaceMember } from '@/types/contracts'

const route = useRoute()
const router = useRouter()

/** 挑选模式：从知识空间为「关联案件」选一份案件文档。 */
const pickMode = computed<boolean>(() => String(route.query.pick || '') === 'case')

/** 选中这份文档 → 带着 id/name 回到起草页。 */
function pickDocument(doc: { document_id: string; name: string }): void {
  void router.push({
    path: '/draft',
    query: { case_doc_id: String(doc.document_id), case_doc_name: String(doc.name) }
  })
}
const spaceId = computed<string>(() => String(route.params.id || ''))

const detail = ref<SpaceDetailData | null>(null)
const members = ref<SpaceMember[]>([])
const loading = ref(false)
const err = ref('')
const notice = ref('')

const docs = computed<DocumentModel[]>(() => (detail.value ? documentsOfSpace(detail.value) : []))
const chunks = computed<number>(() => docs.value.reduce((n, d) => n + Number(d.chunk_count || 0), 0))
const parsedCount = computed<number>(() => docs.value.filter((d) => d.status === 'parsed' || d.status === 'ready').length)
/**
 * 2026-12-12 H5-2：文档删除需要空间 editor 及以上（A-03 下发的 space.role：owner / manager / editor）。
 * viewer 不渲染删除入口；后端 _require_doc_write 仍是最终门禁。
 */
const canEditDocs = computed<boolean>(() => {
  const r = detail.value?.space.role
  return r === 'owner' || r === 'manager' || r === 'editor'
})

/* ------------------------------------------------------------------ 上传 */
interface UploadRow {
  name: string
  size: number
  state: 'uploading' | 'parsing' | 'done' | 'failed'
  message: string
  pct: number
}
const uploads = ref<UploadRow[]>([])
const uploading = ref(false)
const fileInput = ref<HTMLInputElement | null>(null)

function flash(message: string): void {
  notice.value = message
  window.setTimeout(() => {
    if (notice.value === message) notice.value = ''
  }, 2600)
}

async function load(): Promise<void> {
  loading.value = true
  err.value = ''
  try {
    const [d, m] = await Promise.all([getSpace(spaceId.value), listSpaceMembers(spaceId.value).catch(() => null)])
    detail.value = d
    members.value = m?.items ?? []
  } catch (e) {
    err.value = e instanceof Error ? e.message : '读取空间失败'
  } finally {
    loading.value = false
  }
}

function pickFiles(): void {
  fileInput.value?.click()
}

function onFiles(event: Event): void {
  const input = event.target as HTMLInputElement
  const files = Array.from(input.files ?? [])
  input.value = ''
  if (files.length) void uploadAll(files)
}

/** 逐个上传（无数量上限）：串行执行，避免并发打爆解析队列 */
/**
 * 2026-12-12 H5-2：解析轮询结果归类。
 * waitForParsed 超时不会 reject，而是返回最后一次状态，所以必须看返回值本身；
 * 成功值以后端 A 实际取值 parsed 为准（ready 为历史别名）。
 */
type PollOutcome = 'ok' | 'failed' | 'timeout' | 'error'
async function pollParsed(documentId: string): Promise<{ outcome: PollOutcome; error?: string | null }> {
  return waitForParsed(documentId, { timeoutMs: 45000 }).then(
    (last) => {
      if (last.status === 'parsed' || last.status === 'ready') return { outcome: 'ok' as const }
      if (last.status === 'failed') return { outcome: 'failed' as const, error: last.error }
      return { outcome: 'timeout' as const }
    },
    () => ({ outcome: 'error' as const })
  )
}
function pollMessage(r: { outcome: PollOutcome; error?: string | null }): string {
  if (r.outcome === 'ok') return '已完成'
  if (r.outcome === 'failed') return r.error ? `解析失败：${r.error}` : '解析失败'
  if (r.outcome === 'timeout') return '解析超时，请稍后在文档列表确认'
  return '解析状态查询失败，请刷新查看'
}

async function uploadAll(files: File[]): Promise<void> {
  uploading.value = true
  err.value = ''
  for (const file of files) {
    const row: UploadRow = {
      name: file.name,
      size: file.size,
      state: 'uploading',
      message: '上传中…',
      pct: 10
    }
    uploads.value.unshift(row)
    try {
      const res = await uploadDocument(spaceId.value, file)
      row.state = 'parsing'
      row.pct = 60
      row.message = `${res.document.status === 'parsed' ? '已解析' : '解析中'} · ${res.document.chunk_count ?? 0} 片段`
      // 2026-12-12 H5-2：只有真正到达 parsed 才标「已完成」；超时 / 失败 / 查询失败都可见
      const polled =
        res.document.status === 'parsed'
          ? { outcome: 'ok' as const }
          : await pollParsed(res.document.document_id)
      row.pct = 100
      row.state = polled.outcome === 'ok' ? 'done' : 'failed'
      row.message = pollMessage(polled)
    } catch (e) {
      row.state = 'failed'
      row.message = e instanceof Error ? e.message : '上传失败'
      row.pct = 100
    }
    await load()
  }
  uploading.value = false
  const failed = uploads.value.filter((u) => u.state === 'failed').length
  flash(failed ? `本次上传完成，${failed} 个失败` : '本次上传全部完成')
}

/* ------------------------------------------------------------ 文档操作 */
const busy = ref<Record<string, boolean>>({})

/** 待确认删除的文档；非空时弹出居中确认框。 */
const confirmDoc = ref<DocumentModel | null>(null)

function removeDoc(doc: DocumentModel): void {
  if (!canEditDocs.value || busy.value[doc.document_id]) return
  // 2026-12-10：改为项目内的居中确认弹窗（原生 confirm 在页面顶部、颜色不跟主题）。
  // 这个动作会连同该文档的检索分片一起删除，且不可恢复。
  confirmDoc.value = doc
}

async function doRemoveDoc(): Promise<void> {
  const doc = confirmDoc.value
  if (!doc) return
  confirmDoc.value = null
  busy.value = { ...busy.value, [doc.document_id]: true }
  try {
    await deleteDocument(doc.document_id)
    flash(`已删除「${doc.name}」`)
    await load()
  } catch (e) {
    err.value = e instanceof Error ? e.message : '删除失败'
  } finally {
    busy.value = { ...busy.value, [doc.document_id]: false }
  }
}

/* ------------------------------------------------------------ 文档查看 */
/**
 * 查看文档正文（2026-12-10 新增）。
 *
 * 正文来自后端把 chunks 按 chunk_index 拼好的全文 —— 任何格式（md/docx/pdf）
 * 都能直接看，前端不需要再解析。想用本地程序打开原始排版，用「下载原文件」。
 */
const preview = ref<{
  open: boolean
  loading: boolean
  error: string
  data: DocumentContent | null
  doc: DocumentModel | null
}>({ open: false, loading: false, error: '', data: null, doc: null })

async function openPreview(doc: DocumentModel): Promise<void> {
  preview.value = { open: true, loading: true, error: '', data: null, doc }
  try {
    const data = await getDocumentContent(doc.document_id)
    preview.value = { ...preview.value, loading: false, data }
  } catch (e) {
    preview.value = {
      ...preview.value,
      loading: false,
      error: e instanceof Error ? e.message : '正文加载失败'
    }
  }
}

function closePreview(): void {
  preview.value = { open: false, loading: false, error: '', data: null, doc: null }
}

const downloading = ref<boolean>(false)

async function downloadRaw(): Promise<void> {
  const doc = preview.value.doc
  if (!doc || downloading.value) return
  downloading.value = true
  try {
    await downloadDocumentRaw(doc.document_id, doc.name)
  } catch (e) {
    preview.value = {
      ...preview.value,
      error: e instanceof Error ? e.message : '下载失败'
    }
  } finally {
    downloading.value = false
  }
}

async function reparse(doc: DocumentModel): Promise<void> {
  if (busy.value[doc.document_id]) return
  busy.value = { ...busy.value, [doc.document_id]: true }
  try {
    await reparseDocument(doc.document_id)
    flash('已提交重新解析')
    // 2026-12-12 H5-2：非 parsed 终止态可见（load() 会清空 err，所以在其后设置）
    const polled = await pollParsed(doc.document_id)
    await load()
    if (polled.outcome !== 'ok') err.value = pollMessage(polled)
  } catch (e) {
    err.value = e instanceof Error ? e.message : '重新解析失败'
  } finally {
    busy.value = { ...busy.value, [doc.document_id]: false }
  }
}

/* ------------------------------------------------------------------ 展示 */
function statusLabel(s: string): string {
  if (s === 'parsed' || s === 'ready') return '已完成'
  if (s === 'parsing') return '解析中'
  if (s === 'pending') return '待处理'
  if (s === 'failed') return '失败'
  return s || '—'
}

function statusPill(s: string): string {
  if (s === 'parsed' || s === 'ready') return 'ok'
  if (s === 'failed') return 'red'
  return 'warn'
}

/** 成员角色中文显示（kb_members.role / 空间 owner）；未知值原样显示。2026-12-12 H5-1 */
function memberRoleLabel(r: string): string {
  if (r === 'owner') return '所有者'
  if (r === 'manager') return '可管理'
  if (r === 'editor') return '可编辑'
  if (r === 'viewer') return '只读'
  return r
}

function fmtSize(n: number): string {
  if (!n) return '—'
  if (n > 1024 * 1024) return `${(n / 1024 / 1024).toFixed(1)} MB`
  return `${Math.max(1, Math.round(n / 1024))} KB`
}

function fmtTime(raw: string): string {
  if (!raw) return '—'
  const d = new Date(raw)
  if (Number.isNaN(d.getTime())) return String(raw).slice(0, 19)
  const p = (x: number): string => String(x).padStart(2, '0')
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`
}

onMounted(load)
</script>

<template>
  <section class="page" id="space-detail">
    <div class="pagehead">
      <div>
        <h1>{{ detail?.space.name || '空间详情' }}</h1>
        <div class="sub">
          {{ detail?.space.description || detail?.space.purpose || '空间资料、成员与解析状态' }}
        </div>
      </div>
      <div style="display: flex; gap: 8px">
        <button class="btn ghost" @click="router.push(pickMode ? '/spaces?pick=case' : '/spaces')">
          {{ pickMode ? '返回选空间' : '返回列表' }}
        </button>
        <button class="btn ghost" :disabled="loading" @click="load">{{ loading ? '刷新中…' : '刷新' }}</button>
        <button class="btn" :disabled="uploading" @click="pickFiles">＋ 上传文档</button>
        <input ref="fileInput" type="file" multiple hidden @change="onFiles" />
      </div>
    </div>

    <div v-if="notice" class="save-hint">{{ notice }}</div>
    <p v-if="err" class="pwd-msg err">{{ err }}</p>

    <!-- 概览 -->
    <div class="grid stats">
      <div class="card stat">
        <div><small>空间资料</small><strong>{{ docs.length }}</strong><div class="foot">份 · 本空间</div></div>
      </div>
      <div class="card stat">
        <div><small>可检索资料</small><strong>{{ parsedCount }}</strong><div class="foot">份 · 已完成解析</div></div>
      </div>
      <div class="card stat">
        <div><small>可检索片段</small><strong>{{ chunks }}</strong><div class="foot">条 · 本空间</div></div>
      </div>
      <div class="card stat">
        <div><small>空间成员</small><strong>{{ detail?.member_count ?? members.length }}</strong><div class="foot">人 · A-04</div></div>
      </div>
    </div>

    <!-- 上传队列 -->
    <div v-if="uploads.length" class="card" style="margin-top: 14px">
      <div class="head-row"><h3>上传队列</h3><span class="muted">{{ uploads.length }} 个文件</span></div>
      <div v-for="(u, i) in uploads" :key="`${u.name}-${i}`" class="upload-progress" :class="{ done: u.state === 'done', failed: u.state === 'failed' }">
        <div class="up-head">
          <span class="up-name">{{ u.name }}</span>
          <span class="up-pct">{{ u.pct }}%</span>
        </div>
        <div class="up-bar"><i :style="{ width: `${u.pct}%` }"></i></div>
        <div class="up-meta"><span>{{ u.message }}</span><span>{{ fmtSize(u.size) }}</span></div>
      </div>
    </div>

    <!-- 文档表 -->
    <div class="card" style="margin-top: 14px">
      <div class="head-row">
        <h3>空间内文档</h3>
        <span class="link" @click="load">刷新</span>
      </div>
      <div v-if="!docs.length && !loading" class="empty-state" style="border: 0">
        <span class="es-ico"><svg><use href="#i-layers" /></svg></span>
        <h4>空间内暂无文档</h4>
        <p>点右上「＋ 上传文档」可选多个文件一次上传（数量不限）；也可从文书起草归档到此空间。</p>
      </div>
      <div v-else class="card table-wrap" style="padding: 0">
        <div v-if="pickMode" class="pick-hint">点一行右侧的「选择此文档」即可把它关联到起草任务。</div>
        <table>
          <thead>
            <tr>
              <th>资料名称</th>
              <th>类型</th>
              <th>片段</th>
              <th>解析器</th>
              <th>状态</th>
              <th>更新时间</th>
              <th style="width: 260px">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="d in docs" :key="d.document_id">
              <td>
                <b
                  style="word-break: break-all; cursor: pointer"
                  title="点击查看文档内容"
                  @click="openPreview(d)"
                >{{ d.name }}</b>
                <div class="muted">{{ d.ext ? d.ext.toUpperCase() : '未知格式' }} · {{ fmtSize(d.size) }}</div>
              </td>
              <td>{{ d.doc_type || '未分类' }}</td>
              <td>{{ d.chunk_count }}</td>
              <td>{{ d.parser || '—' }}</td>
              <td><span class="pill" :class="statusPill(d.status)">{{ statusLabel(d.status) }}</span></td>
              <td>{{ fmtTime(d.updated_at || d.created_at) }}</td>
              <td>
                <!-- 挑选模式：这一列只显示「选择此文档」，避免挑错/误删 -->
                <button v-if="pickMode" class="btn sm" @click="pickDocument(d)">选择此文档</button>
                <template v-else>
                  <span class="mini-link" @click="openPreview(d)">查看</span>
                  &nbsp;
                  <span class="mini-link" :class="{ disabled: busy[d.document_id] }" @click="reparse(d)">重新解析</span>
                  <template v-if="canEditDocs">
                    &nbsp;
                    <span class="mini-link mini-danger" :class="{ disabled: busy[d.document_id] }" @click="removeDoc(d)">删除</span>
                  </template>
                </template>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- 成员 -->
    <div class="card" style="margin-top: 14px">
      <div class="head-row"><h3>空间成员</h3><span class="muted">{{ members.length }} 人</span></div>
      <div v-if="!members.length" class="muted" style="font-size: 12.5px">暂无成员信息</div>
      <div v-for="m in members" :key="m.user_id" class="row">
        <div>
          <b>{{ m.name }}</b>
          <div class="muted">{{ m.email }}</div>
        </div>
        <span class="pill">{{ memberRoleLabel(m.role) }}</span>
      </div>
    </div>

    <div class="notice">
      空间访问范围由成员授权决定；权限与具体空间授权分别控制。删除文档会同时删除其检索片段，不可恢复。
    </div>

    <!-- 文档查看弹层（2026-12-10 新增）：显示解析后全文；原始排版用「下载原文件」本地打开 -->
    <div v-if="preview.open" class="doc-modal" @click.self="closePreview">
      <div class="doc-modal-panel">
        <div class="doc-modal-head">
          <div style="min-width: 0">
            <b style="word-break: break-all">{{ preview.doc?.name }}</b>
            <div class="muted">
              <template v-if="preview.data">
                {{ preview.data.chars }} 字 · {{ preview.data.chunk_count }} 个片段 · 状态 {{ preview.data.status }}
              </template>
              <template v-else>加载中…</template>
            </div>
          </div>
          <div class="doc-modal-actions">
            <button class="btn sm ghost" :disabled="downloading" @click="downloadRaw">
              {{ downloading ? '下载中…' : '下载原文件' }}
            </button>
            <button class="btn sm" @click="closePreview">关闭</button>
          </div>
        </div>
        <div class="doc-modal-body">
          <div v-if="preview.loading" class="muted">正在读取正文…</div>
          <div v-else-if="preview.error" class="doc-error">{{ preview.error }}</div>
          <pre v-else class="doc-text">{{ preview.data?.text || '（该文档没有可显示的正文，可能尚未解析完成）' }}</pre>
        </div>
      </div>
    </div>

    <!-- 删除文档：居中确认弹窗，配色跟随主题（深色墨绿 / 浅色白） -->
    <ConfirmDialog
      :open="confirmDoc !== null"
      title="删除文档"
      :message="`即将删除「${confirmDoc?.name || ''}」。\n\n该文档的 ${confirmDoc?.chunk_count ?? 0} 个检索分片会一并删除，删除后无法恢复。`"
      confirm-text="确认删除"
      danger
      @confirm="doRemoveDoc"
      @cancel="confirmDoc = null"
    />
  </section>
</template>

<style scoped>
.mini-danger {
  color: #ef8b82;
}
.mini-link.disabled {
  opacity: 0.45;
  pointer-events: none;
}

.pick-hint {
  margin: 6px 0 10px;
  padding: 8px 12px;
  border-radius: 8px;
  border: 1px solid rgba(31, 160, 106, 0.35);
  background: rgba(31, 160, 106, 0.08);
  font-size: calc(12.5px + var(--fs, 0px));
  color: var(--text2);
}

/* 文档查看弹层 */
.doc-modal {
  position: fixed;
  inset: 0;
  z-index: 60;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 24px;
  background: rgba(0, 0, 0, 0.55);
}

.doc-modal-panel {
  display: flex;
  flex-direction: column;
  width: min(920px, 96vw);
  max-height: 86vh;
  overflow: hidden;
  border: 1px solid var(--border);
  border-radius: 12px;
  background: var(--card);
}

.doc-modal-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
  padding: 14px 16px;
  border-bottom: 1px solid var(--border);
}

.doc-modal-actions {
  display: flex;
  flex-shrink: 0;
  gap: 8px;
}

.doc-modal-body {
  padding: 14px 16px;
  overflow: auto;
}

.doc-text {
  margin: 0;
  white-space: pre-wrap;
  word-break: break-word;
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: calc(12.5px + var(--fs, 0px));
  line-height: 1.75;
}

.doc-error {
  color: #ef8b82;
  font-size: calc(12.5px + var(--fs, 0px));
}
</style>
