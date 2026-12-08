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
  getSpace,
  listSpaceMembers,
  reparseDocument,
  uploadDocument,
  waitForParsed
} from '@/api/spaces'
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
      if (res.document.status !== 'parsed') {
        await waitForParsed(res.document.document_id, { timeoutMs: 45000 }).catch(() => null)
      }
      row.state = 'done'
      row.pct = 100
      row.message = '已完成'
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

async function removeDoc(doc: DocumentModel): Promise<void> {
  if (busy.value[doc.document_id]) return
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

async function reparse(doc: DocumentModel): Promise<void> {
  if (busy.value[doc.document_id]) return
  busy.value = { ...busy.value, [doc.document_id]: true }
  try {
    await reparseDocument(doc.document_id)
    flash('已提交重新解析')
    await waitForParsed(doc.document_id, { timeoutMs: 45000 }).catch(() => null)
    await load()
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
              <th style="width: 200px">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="d in docs" :key="d.document_id">
              <td>
                <b style="word-break: break-all">{{ d.name }}</b>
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
                  <span class="mini-link" :class="{ disabled: busy[d.document_id] }" @click="reparse(d)">重新解析</span>
                  &nbsp;
                  <span class="mini-link mini-danger" :class="{ disabled: busy[d.document_id] }" @click="removeDoc(d)">删除</span>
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
        <span class="pill">{{ m.role }}</span>
      </div>
    </div>

    <div class="notice">
      空间访问范围由成员授权决定；权限与具体空间授权分别控制。删除文档会同时删除其检索片段，不可恢复。
    </div>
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
</style>
