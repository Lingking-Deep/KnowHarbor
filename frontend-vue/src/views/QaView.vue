<script setup lang="ts">
/**
 * 智能问答。
 *
 * 结构照抄冻结件 KnowHarbor_精简版.html L818-855：
 *   .pagehead（eyebrow + h1 + sub）
 *   + .qa-layout（.qa-side / .qa-main：.qa-scope + .qa-body + .qa-input-wrap）
 *
 * 数据来源（合并冻结总契约，全部真实接口，不写死业务数据）：
 *   A-02 GET  /v1/spaces                       → 知识范围 chips（space_ids）
 *   A-10 POST /v1/qa/ask（SSE）                 → meta / delta / citations / done / error
 *   A-06 GET  /v1/documents/{document_id}       → 引用点开原文（文档详情）
 *
 * 契约适配说明：
 *   1. 契约**没有**会话列表 / 新建 / 删除 / 消息历史接口，因此本页改为
 *      **单一对话流**：首次提问不带 conversation_id，从 meta 事件拿到后记住，
 *      后续提问带上它续接同一会话；「新对话」只清本地 conversation_id 与消息列表。
 *   2. SSE 事件按后端实际推送的 `event` 名分发（meta / delta / citations / done / error）。
 *   3. 引用项是 CitationItem（index / document_id / document_name / snippet /
 *      locator_ok / locator）；`locator_ok === false` 时不给「查看原文」入口，
 *      只显示文档名 —— 因为后端已明确原文定位不可用。
 *   4. A-06 只返回文档元信息（DocumentDetailData{ document, task }），不含正文；
 *      弹层展示文档元信息 + 引用命中的片段，不伪造正文。
 */
import { t } from '@/i18n'
import { computed, nextTick, onBeforeUnmount, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import {
  askStream,
  deleteSession,
  listSessionMessages,
  listSessions,
  uploadAttachment,
  type QaAttachment
} from '@/api/qa'
import { getDocument, listSpaces } from '@/api/spaces'
import type {
  AskRequest,
  CitationItem,
  DocumentModel,
  QaStreamEvent,
  SpaceSummary
} from '@/types/contracts'

/** 引用到文书起草时落盘的 localStorage 键（与法律检索页约定一致）。 */
const CITED_BASIS_KEY = 'kh_cited_basis'

/** 一条用户消息里携带的附件（每个附件在界面上独占一个消息位）。 */
interface MessageAttachment {
  name: string
  kind: 'text' | 'image'
  /** 解析出的正文字数（仅展示用） */
  chars?: number
  /** 本地预览地址：仅本轮发送时由 File 生成，历史回放没有（后端不存原图） */
  previewUrl?: string
}

/** 消息在 UI 层的形态（契约无消息模型，纯本地渲染结构）。 */
interface ChatMessage {
  /** 本地消息 ID */
  id: string
  role: 'user' | 'assistant'
  content: string
  /** 该条回答的引用清单 */
  citations: CitationItem[]
  /** 本条用户消息携带的附件（历史从 messages.attachments 还原） */
  attachments?: MessageAttachment[]
  /** 是否已收到 citations 事件（用于区分「暂无引用」与「还没到」） */
  citationsSettled?: boolean
  /** 仍在流式接收中 */
  streaming?: boolean
  /** 用户主动停止生成 */
  stopped?: boolean
  /** 流式出错文案 */
  failed?: string
}

/** A-06 拉到的文档详情（引用原文弹层展示用）。 */
interface CitationSourceDetail {
  document_id: string
  name: string
  docType: string
  status: string
  parser: string
  chunkCount: number
  size: number
  snippet: string
  locatorText: string
}

/* ---------------- 状态：知识范围 ---------------- */

/** 可访问的知识空间。 */
const spaces = ref<SpaceSummary[]>([])
/** 当前参与问答的空间 ID（契约里是整数）。 */
const selectedSpaceIds = ref<number[]>([])

/* ---------------- 状态：单一对话流 ---------------- */

/** 当前会话 ID。空串表示新一轮对话（下次提问不带 conversation_id）。 */
const conversationId = ref<string>('')
/** 当前回答的消息 ID（A-10 meta 事件返回）。 */
const messageId = ref<string>('')
/** 本轮会话的起始时间，用于侧栏展示。 */
const conversationStartedAt = ref<string>('')
/** 消息列表。 */
const messages = ref<ChatMessage[]>([])

/**
 * 流式回答的实时缓冲。
 *
 * 实测：`appendDelta` 把增量写进 message 对象后，DOM 仍停在第一个增量（状态里已是
 * 283 字、界面只有「-」）。这里用一个独立的 ref 承载流式文本，模板直接读它，
 * 结束后再回写到 message.content 作为最终值。
 */
const streamText = ref<string>('')
/** 当前正在流式输出的消息 id（用于判断哪一条读 streamText）。 */
const streamId = ref<string>('')
/** 渲染版本号：增量时自增并拼进 v-for key，强制重建节点（规避属性更新不刷新）。 */
const msgVersion = ref(0)
/** 输入框内容。 */
const input = ref<string>('')
/** 正在流式生成。 */
const streaming = ref<boolean>(false)
/** 用户点了「停止生成」。 */
const stopRequested = ref<boolean>(false)
/** 问答错误提示（流式失败）。 */
const askError = ref<string>('')

/** 消息滚动容器。 */
const bodyRef = ref<HTMLElement | null>(null)
/** 当前流式的 AbortController。 */
let abortController: AbortController | null = null

/* ---------------- 状态：引用原文弹层 ---------------- */

const citeModal = ref<{
  open: boolean
  loading: boolean
  error: string
  citation: CitationItem | null
  detail: CitationSourceDetail | null
}>({ open: false, loading: false, error: '', citation: null, detail: null })

/** 轻提示。 */
const toast = ref<string>('')
let toastTimer: ReturnType<typeof setTimeout> | null = null

const router = useRouter()

/** 显示轻提示。 */
function showToast(message: string): void {
  toast.value = message
  if (toastTimer) clearTimeout(toastTimer)
  toastTimer = setTimeout(() => {
    toast.value = ''
  }, 2400)
}

/** ISO 时间 → `YYYY/MM/DD HH:mm:ss`（冻结件会话条的口径）。 */
function fmtTime(iso: string | null | undefined): string {
  if (!iso) return '—'
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return iso
  const pad = (v: number): string => (v < 10 ? `0${v}` : String(v))
  return `${d.getFullYear()}/${d.getMonth() + 1}/${d.getDate()} ${pad(d.getHours())}:${pad(
    d.getMinutes()
  )}:${pad(d.getSeconds())}`
}

/** 滚动消息区到底部。 */
function scrollToBottom(): void {
  const el = bodyRef.value
  if (!el) return

  // 本页的对话区高度由内容撑开（.qa-body 自身 sh===ch，不可滚），
  // 真正能滚的是外层容器（.main，overflow:auto）。所以逐级向上找
  // 第一个「确实可滚」的祖先并贴底；找不到再退回窗口滚动。
  el.scrollTop = el.scrollHeight
  let node: HTMLElement | null = el.parentElement
  while (node) {
    const overflowY = getComputedStyle(node).overflowY
    const scrollable = /(auto|scroll)/.test(overflowY) && node.scrollHeight > node.clientHeight + 2
    if (scrollable) {
      node.scrollTop = node.scrollHeight
      return
    }
    node = node.parentElement
  }

  const doc = document.documentElement
  if (window.innerHeight + window.scrollY < doc.scrollHeight - 8) {
    window.scrollTo({ top: doc.scrollHeight, behavior: 'auto' })
  }
}

/** 内容变化后下一帧滚到底（流式时每片都调一次）。 */
function scheduleScroll(): void {
  void nextTick(scrollToBottom)
}

/** 本地生成一个流式占位消息 ID。 */
function makeLocalId(prefix: string): string {
  return `${prefix}_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`
}

/* ---------------- 知识范围 ---------------- */

/** A-02：加载知识空间，作为 A-10 的 space_ids 范围。 */
async function loadSpaces(): Promise<void> {
  try {
    const res = await listSpaces()
    spaces.value = res.items ?? []
    // 默认全选：语义上「基于全部可访问空间提问」，用户可逐个取消
    selectedSpaceIds.value = spaces.value.map((s) => s.space_id)
  } catch {
    // 知识范围拿不到时不影响提问：A-10 的 space_ids 是可选参数
    spaces.value = []
    selectedSpaceIds.value = []
  }
}

/** 切换某个知识范围 chip。 */
function toggleSpace(spaceId: number): void {
  const index = selectedSpaceIds.value.indexOf(spaceId)
  if (index >= 0) {
    selectedSpaceIds.value.splice(index, 1)
  } else {
    selectedSpaceIds.value.push(spaceId)
  }
}

/** 「调整」：全选 / 清空知识范围。 */
function toggleAllSpaces(): void {
  if (selectedSpaceIds.value.length === spaces.value.length) {
    selectedSpaceIds.value = []
    showToast('已清空知识范围')
  } else {
    selectedSpaceIds.value = spaces.value.map((s) => s.space_id)
    showToast('已选中全部知识范围')
  }
}

/* ---------------- 对话流 ---------------- */

/** 追加一段 delta 文本到指定 assistant 消息（边回边显示的核心）。 */
function appendDelta(id: string, text: string): void {
  if (!text) return
  if (streamId.value === id) streamText.value += text
  const target = messages.value.find((m) => m.id === id)
  if (!target) return
  target.content = `${target.content}${text}`
  // 显式替换数组：实测对 message 对象做属性赋值不会触发这个组件的重渲染
  // （状态里已有全文、DOM 仍停在首段），换成新数组引用才稳定刷新。
  msgVersion.value += 1
  scheduleScroll()
}

/** 用 citations 事件的完整清单覆盖某条回答的引用（后端给的是全量）。 */
function setCitations(id: string, items: CitationItem[]): void {
  const target = messages.value.find((m) => m.id === id)
  if (!target) return
  target.citations = items
  target.citationsSettled = true
  scheduleScroll()
}

/** 「新对话」：清空本地 conversation_id 与消息列表（契约无会话 CRUD，纯前端重置）。 */
function newChat(): void {
  if (streaming.value) {
    showToast('正在生成回答，请先停止或等待完成')
    return
  }
  // 上一轮若已经有内容，保留成一个历史会话条目（不覆盖，往下追加）
  rememberConversation()
  conversationId.value = ''
  messageId.value = ''
  conversationStartedAt.value = ''
  messages.value = []
  askError.value = ''
  input.value = ''
  streamText.value = ''
  streamId.value = ''
  showToast('已开始新对话')
}

/** 会话列表（前端内存 + localStorage；标题=该会话第一个问题，按用户要求不显示时间/条数） */
interface QaConversationItem {
  key: string
  title: string
  conversationId: string
}
const CONV_KEY = 'kh_qa_conversations'
const conversationList = ref<QaConversationItem[]>([])

function loadConversations(): void {
  try {
    const raw = localStorage.getItem(CONV_KEY)
    const parsed = raw ? JSON.parse(raw) : []
    if (Array.isArray(parsed)) {
      conversationList.value = parsed
        .filter((x) => x && typeof x.title === 'string')
        .map((x) => ({ key: String(x.key || x.conversationId || x.title), title: String(x.title), conversationId: String(x.conversationId || '') }))
    }
  } catch {
    conversationList.value = []
  }
}

/**
 * 把数据库里的历史会话并进左栏。
 *
 * 左栏原本只靠 localStorage 记（隐式会话模型），一旦清了缓存历史就"消失"。
 * 记录本身在库里，所以这里以数据库为准补齐缺失项，保证「聊天记录一直保留」。
 */
async function syncConversationsFromServer(): Promise<void> {
  try {
    const rows = await listSessions()
    let added = 0
    for (const r of rows) {
      if (!r?.id) continue
      const exists = conversationList.value.find(
        (c) => c.conversationId === r.id || c.key === r.id
      )
      if (!exists) {
        conversationList.value.push({
          key: r.id,
          title: String(r.title || '未命名对话'),
          conversationId: r.id
        })
        added += 1
      }
    }
    // 去重：同一个会话可能既有本地条目又有库里的条目（key 形态不同），按 conversationId 收敛
    const seen = new Set<string>()
    conversationList.value = conversationList.value.filter((c) => {
      const id = c.conversationId || c.key
      if (!id) return true
      if (seen.has(id)) return false
      seen.add(id)
      return true
    })
    if (added) persistConversations()
  } catch {
    // 拉不到就只用本地列表，不影响提问
  }
}

function persistConversations(): void {
  try {
    localStorage.setItem(CONV_KEY, JSON.stringify(conversationList.value.slice(0, 30)))
  } catch {
    /* 存不下就算了，不影响提问 */
  }
}

/** 把当前会话登记为一条历史（标题取第一条用户消息，去掉换行） */
function rememberConversation(): void {
  const firstUser = messages.value.find((m) => m.role === 'user')
  const title = (firstUser?.content || '').trim().split('\n')[0].slice(0, 40)
  if (!title) return
  const key = conversationId.value || `local-${Date.now()}`
  const exists = conversationList.value.find((c) => c.key === key)
  if (exists) {
    exists.title = title
    exists.conversationId = conversationId.value
  } else {
    conversationList.value.unshift({ key, title, conversationId: conversationId.value })
  }
  persistConversations()
}

/**
 * 删除一条历史会话。
 *
 * 关键：必须真的调后端删除接口。此前这里只做 `conversationList.filter()` +
 * `persistConversations()`，数据库记录原封不动；而页面挂载时
 * `syncConversationsFromServer()` 以库为准补齐缺失项，于是「删掉的对话一刷新又回来」。
 *
 * 删除失败时**不在本地移除**：只删本地会造成"看起来删掉了、刷新又出现"的假象。
 */
async function removeConversation(item: QaConversationItem): Promise<void> {
  if (streaming.value) {
    showToast('正在生成回答，请先停止或等待完成')
    return
  }
  // 纯本地条目（还没落库，key 形如 local-xxx）没有服务端记录，只删本地
  const id = item.conversationId || (/^local-/.test(item.key) ? '' : item.key)
  if (!id) {
    conversationList.value = conversationList.value.filter((c) => c.key !== item.key)
    persistConversations()
    showToast('已删除该对话')
    return
  }
  try {
    await deleteSession(id)
  } catch (err) {
    showToast(`删除失败：${(err as Error)?.message || '未知错误'}`)
    return
  }
  conversationList.value = conversationList.value.filter(
    (c) => c.key !== item.key && c.conversationId !== id
  )
  persistConversations()
  // 删的正是当前打开的会话：就地清空。
  // 这里不能调 newChat()，因为它会把当前会话重新 rememberConversation() 登记回历史。
  if (conversationId.value === id) {
    conversationId.value = ''
    messageId.value = ''
    conversationStartedAt.value = ''
    messages.value = []
    askError.value = ''
    streamText.value = ''
    streamId.value = ''
  }
  showToast('已删除该对话')
}

/** 历史回放：正在加载某个会话的历史消息。 */
const loadingHistory = ref(false)

/**
 * 把后端存下来的 messages 行转成本页的气泡消息。
 *
 * 引用存在 `messages.knowledge_references`（写库时一并落盘），字段与
 * `CitationItem` 同名，这里只做空值兜底，避免历史里缺字段导致渲染异常。
 */
function toChatMessage(row: {
  id: string
  role: string
  content: string | null
  knowledge_references?: CitationItem[] | null
  attachments?: Array<{ name?: string; kind?: string; chars?: number }> | null
}): ChatMessage {
  const role: 'user' | 'assistant' = row.role === 'user' ? 'user' : 'assistant'
  const refs = Array.isArray(row.knowledge_references) ? row.knowledge_references : []
  // 历史附件：后端只存 name/kind/chars，没有原图，因此不提供 previewUrl，
  // 渲染时自动降级为文件卡片（见模板 attach-bubble 的 v-else 分支）。
  const atts: MessageAttachment[] = Array.isArray(row.attachments)
    ? row.attachments
        .filter((a) => a && (a.name || a.kind))
        .map((a) => ({
          name: String(a?.name ?? '附件'),
          kind: (a?.kind === 'image' ? 'image' : 'text') as 'text' | 'image',
          chars: Number(a?.chars ?? 0) || undefined
        }))
    : []
  return {
    id: row.id,
    role,
    content: row.content ?? '',
    attachments: atts,
    citations: refs.map((c, i) => ({
      index: Number(c?.index ?? i + 1),
      document_id: c?.document_id ?? null,
      document_name: String(c?.document_name ?? ''),
      chunk_id: c?.chunk_id ?? null,
      seq: c?.seq ?? null,
      snippet: String(c?.snippet ?? ''),
      locator_ok: Boolean(c?.locator_ok),
      locator: c?.locator ?? {},
      /**
       * 2026-12-10：历史消息的重建必须带上 cited，否则刷新后
       * 引用区永远显示「已引用 0」、所有片段都被弱化成虚线。
       * 旧数据没有这个字段时保持 undefined（不弱化，标题按 0 计）。
       */
      cited: typeof c?.cited === 'boolean' ? c.cited : undefined
    })),
    citationsSettled: true,
    streaming: false
  }
}

/**
 * 点历史会话：拉取该会话的全部历史消息并渲染，随后贴底。
 *
 * 历史来源是数据库（sessions + messages），不是前端内存；
 * 只有会话本身没有记录（刚新建、还没提问）时才显示空态引导。
 */
async function pickConversation(item: QaConversationItem): Promise<void> {
  if (streaming.value) {
    showToast('正在生成回答，请先停止或等待完成')
    return
  }
  const targetId = item.conversationId || item.key
  conversationId.value = targetId
  conversationStartedAt.value = ''
  input.value = ''
  streamText.value = ''
  streamId.value = ''
  askError.value = ''

  if (!targetId) {
    messages.value = []
    showToast(`已切换到「${item.title}」`)
    return
  }

  loadingHistory.value = true
  try {
    const rows = await listSessionMessages(targetId)
    messages.value = rows
      .filter((r) => r && (r.role === 'user' || r.role === 'assistant'))
      .map((r) => toChatMessage(r))
    await nextTick()
    scrollToBottom()
    showToast(
      messages.value.length
        ? `已切换到「${item.title}」（共 ${messages.value.length} 条历史消息）`
        : `已切换到「${item.title}」（该会话还没有消息）`
    )
  } catch (err) {
    messages.value = []
    showToast(`历史消息加载失败：${(err as Error)?.message || '未知错误'}`)
  } finally {
    loadingHistory.value = false
    await nextTick()
    scrollToBottom()
  }
}

/**
 * 执行一次流式提问。
 *
 * @param question 用户问题
 */
/* ------------------------------------------------------------------ 附件 */
/**
 * 产品要求（12.docx 润色版 Page 3 图6）：输入框的「＋ 上传附件」与「粘贴图片」
 * 必须是真实交互 —— 选文件 / Ctrl+V 粘贴 → 调 /qa/attach 解析 → 作为本轮提问上下文。
 */
interface PendingAttachment extends QaAttachment {
  key: string
  uploading?: boolean
  error?: string
  /** 图片本地预览地址（objectURL，仅本轮有效，刷新后失效） */
  previewUrl?: string
}
const attachments = ref<PendingAttachment[]>([])
const fileInput = ref<HTMLInputElement | null>(null)

/** 允许的扩展名（与后端 /qa/attach 的 TEXT_EXTS + IMAGE_EXTS 一致）。 */
const ACCEPT = '.txt,.md,.markdown,.docx,.pdf,.png,.jpg,.jpeg,.webp,.gif'

function pickFiles(): void {
  fileInput.value?.click()
}

function onFiles(event: Event): void {
  const input = event.target as HTMLInputElement
  const files = Array.from(input.files ?? [])
  input.value = ''
  void addFiles(files)
}

/** 粘贴：从剪贴板取图片（截图粘贴）。 */
function onPaste(event: ClipboardEvent): void {
  const items = Array.from(event.clipboardData?.items ?? [])
  const files: File[] = []
  for (const item of items) {
    if (item.kind !== 'file') continue
    const f = item.getAsFile()
    if (!f) continue
    if (!f.type.startsWith('image/')) continue
    // 剪贴板里的图片常常没有文件名，补一个可识别的扩展名
    const ext = (f.type.split('/')[1] || 'png').replace('jpeg', 'jpg')
    files.push(new File([f], `粘贴图片-${Date.now()}.${ext}`, { type: f.type }))
  }
  if (files.length) {
    event.preventDefault()
    void addFiles(files)
  }
}

async function addFiles(files: File[]): Promise<void> {
  for (const file of files) {
    const key = `${file.name}-${Date.now()}-${Math.random().toString(36).slice(2, 7)}`
    const isImage = file.type.startsWith('image/')
    const row: PendingAttachment = {
      key,
      kind: isImage ? 'image' : 'text',
      name: file.name,
      size: file.size,
      text: '',
      uploading: true,
      // 图片留一份本地预览地址，发送后气泡里能显示缩略图（后端不存原图）
      previewUrl: isImage ? URL.createObjectURL(file) : undefined
    }
    attachments.value = [...attachments.value, row]
    try {
      const parsed = await uploadAttachment(file)
      // 注意：parsed 是后端返回的解析结果，不含本地预览地址，
      // 直接展开会覆盖掉 previewUrl，导致气泡里的图片缩略图退化成文件卡片。
      attachments.value = attachments.value.map((a) =>
        a.key === key
          ? { ...parsed, key, uploading: false, previewUrl: a.previewUrl }
          : a
      )
    } catch (e) {
      const message = e instanceof Error ? e.message : '附件解析失败'
      attachments.value = attachments.value.map((a) =>
        a.key === key ? { ...a, uploading: false, error: message } : a
      )
      showToast(message)
    }
  }
}

function removeAttachment(key: string): void {
  attachments.value = attachments.value.filter((a) => a.key !== key)
}

/** 可用于提交的附件（已解析且无错误）。返回完整行以便发送后按 key 精确移除。 */
function usableAttachments(): PendingAttachment[] {
  return attachments.value.filter((a) => !a.uploading && !a.error && a.text.trim())
}

async function runStream(question: string): Promise<void> {
  streaming.value = true
  stopRequested.value = false
  askError.value = ''
  if (!conversationStartedAt.value) {
    conversationStartedAt.value = new Date().toISOString()
  }

  const controller = new AbortController()
  abortController = controller

  // 1) 先取出本轮要随消息发出的附件（发送后待发区会立即清空）
  const ready = usableAttachments()

  // 2) 立刻把用户消息与空的 assistant 消息 push 进列表，界面不等首帧就有反馈。
  //    附件挂在这条用户消息上，渲染时每个附件独占一个消息位（见模板 attach-bubble）。
  const userMessage: ChatMessage = {
    id: makeLocalId('u'),
    role: 'user',
    content: question,
    citations: [],
    attachments: ready.map((a) => ({
      name: a.name,
      kind: a.kind,
      chars: a.text.length,
      previewUrl: a.previewUrl
    }))
  }
  const assistantId = makeLocalId('a')
  const assistantMessage: ChatMessage = {
    id: assistantId,
    role: 'assistant',
    content: '',
    citations: [],
    streaming: true
  }
  streamText.value = ''
  streamId.value = assistantId
  messages.value = [...messages.value, userMessage, assistantMessage]
  scheduleScroll()

  // 3) 首次提问不带 conversation_id；后续带上之前 meta 拿到的值续接同一会话
  const req: AskRequest & { attachments?: Array<{ name: string; kind: string; text: string }> } = {
    question,
    space_ids: selectedSpaceIds.value.length > 0 ? [...selectedSpaceIds.value] : undefined,
    conversation_id: conversationId.value || null,
    citations_enabled: true
  }
  // 附件上下文：后端 _build_prompt 会作为【附件】段落拼进 prompt，
  // 并按同样的 name/kind 写进 messages.attachments，供历史回放还原附件消息。
  if (ready.length) {
    req.attachments = ready.map((a) => ({ name: a.name, kind: a.kind, text: a.text }))
    // 2026-12-10 修复「图片已上传却没进对话、还停在问答界面」：
    // 附件随本轮提问一次性消费，提交后必须立即从待发区移除，原因有两个——
    //   1) 此前从不清空，解析成功的附件卡片一直挂在输入框上方，看上去像没发出去；
    //   2) usableAttachments() 每轮都会再取一次，导致同一份附件被重复附加到之后
    //      每一轮提问，污染后续问答的上下文。
    // 仍在解析中（uploading）或解析失败（error）的保留在待发区，不静默丢弃。
    const sentKeys = new Set(ready.map((a) => a.key))
    attachments.value = attachments.value.filter((a) => !sentKeys.has(a.key))
  }

  /** 统一事件分发：meta / delta / citations / done / error（与后端实际推送一致）。 */
  const handleEvent = (event: QaStreamEvent): void => {
    switch (event.event) {
      case 'meta': {
        // 首帧给出会话与消息 ID，后续提问带上它续接同一会话
        const cid = event.data.conversation_id
        if (cid) conversationId.value = cid
        const mid = event.data.message_id
        if (mid) messageId.value = mid
        break
      }
      case 'delta':
        appendDelta(assistantId, event.data.text)
        break
      case 'citations':
        setCitations(assistantId, event.data.items ?? [])
        break
      case 'done': {
        const target = messages.value.find((m) => m.id === assistantId)
        if (target) {
          // 用缓冲里的完整文本兜底（防 message 对象未刷新导致只显示首段）
          if (streamText.value.length > target.content.length) {
            target.content = streamText.value
          }
          target.streaming = false
          // citations 事件缺失时也标记结算，避免一直显示「检索中」
          if (!target.citationsSettled) target.citationsSettled = true
        }
        break
      }
      case 'error':
        askError.value = event.data.message
        break
      default:
        break
    }
  }

  try {
    await askStream(req, handleEvent, controller.signal)
  } catch (err) {
    const isAbort = err instanceof DOMException && err.name === 'AbortError'
    const target = messages.value.find((m) => m.id === assistantId)
    if (isAbort || stopRequested.value) {
      if (target) target.stopped = true
    } else {
      const message = err instanceof Error ? err.message : String(err)
      askError.value = message
      if (target) {
        target.failed = message
        if (!target.content) {
          target.content = `回答生成失败：${message}`
        }
      }
    }
  } finally {
    const target = messages.value.find((m) => m.id === assistantId)
    if (target) {
      target.streaming = false
      if (stopRequested.value && !target.failed) {
        target.stopped = true
      }
      if (!target.citationsSettled) target.citationsSettled = true
    }
    streaming.value = false
    abortController = null
    stopRequested.value = false
    scheduleScroll()
  }
}

/** 点击「发送」：发起流式提问（会话由 meta 事件隐式创建 / 续接）。 */
async function send(): Promise<void> {
  const question = input.value.trim()
  if (streaming.value) return
  if (!question) {
    showToast('请输入问题')
    return
  }
  input.value = ''
  askError.value = ''
  await runStream(question)
}

/** 停止生成：中断流。 */
function stopGeneration(): void {
  if (!streaming.value) return
  stopRequested.value = true
  abortController?.abort()
  showToast('已停止生成')
}

/** 输入框按键：Enter 发送，Shift + Enter 换行。 */
function onKeydown(event: KeyboardEvent): void {
  if (event.key !== 'Enter' || event.shiftKey) return
  // 中文输入法组词中不发送
  if (event.isComposing) return
  event.preventDefault()
  void send()
}

/* ---------------- 引用：点开原文 ---------------- */

/** 引用是否可追溯到原文（locator_ok 为 false 时后端明确不给定位）。 */
function canOpenSource(citation: CitationItem): boolean {
  return citation.locator_ok === true && !!citation.document_id
}

/** locator 对象 → 可读位置串；无定位时返回空串。 */
function locatorText(locator: Record<string, unknown> | undefined): string {
  if (!locator) return ''
  const page = locator.page
  if (typeof page === 'number') return `第 ${page} 页`
  const lineStart = locator.line_start
  const lineEnd = locator.line_end
  if (typeof lineStart === 'number') {
    return typeof lineEnd === 'number'
      ? `第 ${lineStart}–${lineEnd} 行`
      : `第 ${lineStart} 行`
  }
  return ''
}

/** 文档状态 → 中文文案。 */
function docStatusLabel(status: DocumentModel['status']): string {
  switch (status) {
    case 'ready':
      return '可检索'
    case 'parsing':
      return '解析中'
    case 'failed':
      return '解析失败'
    case 'pending':
      return '等待解析'
    default:
      return '未知'
  }
}

/** 引用 chip 上展示的位置串：优先 locator，其次序号。 */
function citationLabel(citation: CitationItem): string {
  const loc = locatorText(citation.locator)
  if (loc) return `${citation.document_name} · ${loc}`
  if (typeof citation.seq === 'number') return `${citation.document_name} · 片段 ${citation.seq}`
  return citation.document_name
}

/** 答案真正引用了多少条召回片段（后端逐条标注 cited）。 */
function citedCountOf(m: { citations: CitationItem[] }): number {
  return m.citations.filter((c) => c.cited).length
}

/**
 * 只列「答案真正引用过」的条目（2026-12-11）。
 *
 * 此前「引用来源」把召回结果全量列出（含 cited=false 的），于是一条都没用到时
 * 仍然挂着 5 条无关文档 —— 和正文「资料中未提及」自相矛盾，会误导评审。
 *
 * 2026-12-11 第二轮：连「可展开的低相关召回」也去掉。用户明确指出，
 * 问住房公积金第十八条却把《监察法实施条例》《网络名誉权侵权》列出来，
 * 与事实完全不符。检索没命中就是没命中，不该把沾边的文档摆出来凑数。
 * 现在：有引用只列被引用的；一条都没有就只写一行提示。
 */
function citedItemsOf(m: { citations: CitationItem[] }): CitationItem[] {
  return m.citations.filter((c) => c.cited)
}

/** chip 悬浮提示：区分「已被答案引用」与「仅召回」。 */
function citationTitle(citation: CitationItem): string {
  const base = citationLabel(citation)
  if (citation.cited === undefined) return base
  return citation.cited ? `${base}（已被答案引用）` : `${base}（仅召回，未被答案引用）`
}

/**
 * 点击引用 chip → A-06 按 document_id 取文档详情，弹层展示元信息 + 引用片段。
 *
 * 契约 A-06 只返回 DocumentDetailData{ document, task }，不含正文；
 * 因此弹层展示文档元信息与命中片段，不伪造正文。
 */
async function openCitation(citation: CitationItem): Promise<void> {
  if (!canOpenSource(citation)) {
    showToast('该引用未提供可用的原文定位')
    return
  }
  const docId = citation.document_id
  if (!docId) return
  citeModal.value = { open: true, loading: true, error: '', citation, detail: null }
  try {
    const res = await getDocument(docId)
    const doc = res.document
    citeModal.value = {
      open: true,
      loading: false,
      error: '',
      citation,
      detail: {
        document_id: doc.document_id,
        name: doc.name || citation.document_name,
        docType: doc.doc_type,
        status: docStatusLabel(doc.status),
        parser: doc.parser ?? '—',
        chunkCount: doc.chunk_count,
        size: doc.size,
        snippet: citation.snippet,
        locatorText: locatorText(citation.locator)
      }
    }
  } catch (err) {
    const message = err instanceof Error ? err.message : String(err)
    citeModal.value = {
      open: true,
      loading: false,
      error: message,
      citation,
      detail: {
        document_id: docId,
        name: citation.document_name,
        docType: '—',
        status: '—',
        parser: '—',
        chunkCount: 0,
        size: 0,
        snippet: citation.snippet,
        locatorText: locatorText(citation.locator)
      }
    }
  }
}

/** 关闭引用弹层。 */
function closeCitation(): void {
  citeModal.value = { open: false, loading: false, error: '', citation: null, detail: null }
}

/** 把一条回答引用到文书起草：写 localStorage 后跳 /draft。 */
function citeToDraft(message: ChatMessage): void {
  const title = message.content.slice(0, 40) || '智能问答结论'
  interface CitedBasis {
    /** 冻结件口径 */
    name: string
    src: string
    /** 语义化字段 */
    title: string
    source: string
    result_id: string
    category: string
    from: string
    at: string
  }
  let list: CitedBasis[] = []
  try {
    const raw = localStorage.getItem(CITED_BASIS_KEY)
    const parsed: unknown = raw ? JSON.parse(raw) : []
    if (Array.isArray(parsed)) list = parsed as CitedBasis[]
  } catch {
    list = []
  }
  // 与法律检索页共用同一份清单，result_id 前缀区分来源，避免误去重
  const key = `qa_${message.id}`
  if (!list.some((item) => item && item.result_id === key)) {
    list.push({
      name: title,
      src: '智能问答',
      title,
      source: '智能问答',
      result_id: key,
      category: 'opinion',
      from: '智能问答',
      at: new Date().toISOString()
    })
    try {
      localStorage.setItem(CITED_BASIS_KEY, JSON.stringify(list))
    } catch {
      showToast('本地存储不可用，引用未能保存')
      return
    }
  }
  showToast('已引用到起草')
  router.push('/draft')
}

/* ---------------- 计算属性 ---------------- */

/** 当前会话标题：取本会话第一个问题（用户要求只显示开头的问题，不显示乱码/时间）。 */
const currentConversationTitle = computed<string>(() => {
  const firstUser = messages.value.find((m) => m.role === 'user')
  return (firstUser?.content || '').trim().split('\n')[0].slice(0, 40)
})

/** 本次会话累计引用条数（侧栏展示）。 */
const sessionCitations = computed<{ messageId: string; citation: CitationItem }[]>(() => {
  const out: { messageId: string; citation: CitationItem }[] = []
  for (const m of messages.value) {
    for (const c of m.citations) out.push({ messageId: m.id, citation: c })
  }
  return out
})

/** 是否展示消息区空态。 */
const showEmptyHint = computed<boolean>(() => !askError.value && messages.value.length === 0)

/** 发送按钮可用性。 */
const canSend = computed<boolean>(() => !streaming.value && input.value.trim().length > 0)

onMounted(async () => {
  loadConversations()
  await syncConversationsFromServer()
  await loadSpaces()
  // 进入页面就贴底：有历史消息时也直接看到最新一轮（气泡变高后尤其需要）
  await nextTick()
  scrollToBottom()
})

onBeforeUnmount(() => {
  // 离开页面时释放未结束的流，避免悬挂 fetch
  if (abortController) {
    abortController.abort()
    abortController = null
  }
  if (toastTimer) clearTimeout(toastTimer)
})
</script>

<template>
  <section class="page" id="qa">
    <div class="pagehead">
      <div>
        <div class="eyebrow">INTELLIGENT Q&amp;A</div>
        <h1>{{ t("智能问答") }}</h1>
        <div class="sub">{{ t("基于真实知识库的引用式问答") }}</div>
      </div>
    </div>

    <div class="qa-layout">
      <!-- 左：新建对话 + 会话列表（与设计源 .qa-side 同构：只有 .qa-new 与 .qa-conv，没有「引用框」组件） -->
      <aside class="qa-side">
        <button class="qa-new" :disabled="streaming" @click="newChat">＋ 新建对话</button>

        <div class="qa-conv">
          <!-- 当前会话（标题=第一个问题；按用户要求不显示时间/条数） -->
          <div v-if="currentConversationTitle" class="qa-conv-item active">
            <b>{{ currentConversationTitle }}</b>
            <span
              class="qa-conv-del"
              title="删除该会话"
              @click.stop="removeConversation({ key: conversationId, title: currentConversationTitle, conversationId })"
            >🗑</span>
          </div>

          <!-- 历史会话：每次「新建对话」往下追加一条，不覆盖 -->
          <div
            v-for="item in conversationList"
            :key="item.key"
            class="qa-conv-item"
            :title="item.title"
            @click="pickConversation(item)"
          >
            <b>{{ item.title }}</b>
            <span
              class="qa-conv-del"
              title="删除该会话记录"
              @click.stop="removeConversation(item)"
            >🗑</span>
          </div>
        </div>
      </aside>

      <!-- 右：消息区 + 输入区 -->
      <div class="qa-main">
        <!-- 知识范围 -->
        <div class="qa-scope">
          <span class="qs-label">▤ 知识范围</span>
          <button
            v-for="s in spaces"
            :key="s.space_id"
            class="qs-chip"
            :class="{ active: selectedSpaceIds.includes(s.space_id) }"
            @click="toggleSpace(s.space_id)"
          >
            {{ s.name }}
          </button>
          <span v-if="spaces.length === 0" class="qs-label">（未获取到可访问空间）</span>
          <span class="qs-adjust" title="全选 / 清空知识范围" @click="toggleAllSpaces">调整</span>
        </div>

        <!-- 消息区 -->
        <div ref="bodyRef" class="qa-body">
          <!-- 空态引导（对照冻结件 #qaEmpty 文案） -->
          <div v-if="loadingHistory" class="qa-empty">正在加载历史消息…</div>
          <div v-else-if="showEmptyHint" class="qa-empty">
            输入问题开始一次真实问答，回答会显示引用，并可打开原文切片。
          </div>

          <!-- 消息列表 -->
          <template v-else>
            <div
              v-for="m in messages"
              :key="`${m.id}-${m.streaming ? msgVersion : 0}`"
              class="qa-msg"
              :class="{ mine: m.role === 'user', 'is-user': m.role === 'user', 'is-ai': m.role !== 'user' }"
            >
              <!-- 头像：用户在右，AI 在左（行方向由 CSS 控制） -->
              <div class="msg-avatar" aria-hidden="true">
                {{ m.role === 'user' ? '你' : '知' }}
              </div>

              <div class="msg-col">
                <b class="msg-name">{{ m.role === 'user' ? '你' : '知港助手' }}</b>

                <!-- 附件气泡：一个图片 / 一个附件独占一个消息位（本轮有本地缩略图，历史回放降级为文件卡片） -->
                <template v-if="m.role === 'user' && m.attachments && m.attachments.length">
                  <div
                    v-for="(a, ai) in m.attachments"
                    :key="`${m.id}_att_${ai}`"
                    class="msg-bubble attach-bubble"
                  >
                    <img
                      v-if="a.kind === 'image' && a.previewUrl"
                      :src="a.previewUrl"
                      :alt="a.name"
                      class="attach-thumb"
                    />
                    <div v-else class="attach-file">
                      <span class="attach-ico">{{ a.kind === 'image' ? '🖼' : '📄' }}</span>
                      <span class="attach-name" :title="a.name">{{ a.name }}</span>
                      <span class="attach-meta">
                        {{ a.chars ? `${a.chars} 字` : a.kind === 'image' ? '图片' : '附件' }}
                      </span>
                    </div>
                  </div>
                </template>

                <!-- 气泡正文（用户消息若只有附件、没有文字，则不渲染空气泡） -->
                <div v-if="m.role !== 'user' || !!m.content" class="msg-bubble">
                  {{ m.streaming && streamId === m.id ? streamText : m.content
                  }}<span v-if="m.streaming" class="muted">▍</span>
                </div>

                <!-- 气泡下方：失败 / 停止 / 引用 / 动作，全部跟随气泡同侧 -->
                <div class="msg-extra">
                  <!-- 流式失败 -->
                  <div v-if="m.failed" class="notice" style="margin-top: 8px">
                    回答生成失败：{{ m.failed }}
                  </div>
                  <!-- 用户主动停止 -->
                  <div v-else-if="m.stopped" class="muted" style="margin-top: 6px; font-size: 12px">
                    已停止生成
                  </div>

                  <!-- 引用区：只展示「答案真正引用」的资料；无关召回一律不展示 -->
                  <div v-if="m.role === 'assistant' && m.citations.length" style="margin-top: 8px">
                    <template v-if="citedCountOf(m) > 0">
                      <div class="muted" style="font-size: 12px; margin-bottom: 5px">
                        引用来源（{{ citedCountOf(m) }}）· 点击查看原文
                      </div>
                      <div style="display: flex; flex-wrap: wrap; gap: 7px">
                        <span
                          v-for="(c, ci) in citedItemsOf(m)"
                          :key="`${m.id}_cite_${ci}`"
                          class="cite-chip"
                          :style="{ cursor: canOpenSource(c) ? 'pointer' : 'default' }"
                          :title="citationTitle(c)"
                          @click="openCitation(c)"
                        >
                          <svg style="width: 12px; height: 12px"><use href="#i-link" /></svg>
                          {{ citationLabel(c) }}
                        </span>
                      </div>
                    </template>

                    <!-- 一条都没被采用（典型是「资料中未提及」）：只写一行，不列任何无关文档 -->
                    <div v-else class="muted" style="font-size: 12px">
                      本次未检索到可引用的资料
                    </div>
                  </div>

                  <!-- 无召回空态：检索本身没命中 -->
                  <div
                    v-else-if="m.role === 'assistant' && m.citationsSettled && !m.streaming"
                    class="muted"
                    style="margin-top: 8px; font-size: 12px"
                  >
                    本次检索未命中知识库资料
                  </div>

                  <!-- 复用冻结件的闭环动作区 -->
                  <div v-if="m.role === 'assistant' && !m.streaming" class="loop-actions">
                    <span class="mini-link" @click="citeToDraft(m)">引用到起草</span>
                    <span class="mini-link" @click="showToast('已记录核验标记（前端本地状态）')">
                      标记已核验
                    </span>
                  </div>
                </div>
              </div>
            </div>
          </template>
        </div>

        <!-- 提问错误提示 -->
        <div v-if="askError" class="notice" style="margin: 0 14px 10px">
          ｜{{ askError }}
          <span class="mini-link" style="margin-left: 8px" @click="askError = ''">知道了</span>
        </div>

        <!-- 输入区 -->
        <div class="qa-input-wrap">
          <!-- 附件待发区（真实上传 + 粘贴，解析结果随本轮提问发送） -->
          <div v-if="attachments.length" class="qa-attach-list">
            <div
              v-for="a in attachments"
              :key="a.key"
              class="qa-attach-chip"
              :class="{ failed: !!a.error }"
              :title="a.error || a.text.slice(0, 160)"
            >
              <span class="qa-attach-ico">{{ a.kind === 'image' ? '🖼' : '📄' }}</span>
              <span class="qa-attach-name">{{ a.name }}</span>
              <span class="qa-attach-meta">
                <template v-if="a.uploading">解析中…</template>
                <template v-else-if="a.error">失败</template>
                <template v-else>{{ a.text.length }} 字</template>
              </span>
              <span class="qa-attach-x" @click="removeAttachment(a.key)">×</span>
            </div>
          </div>
          <textarea
            v-model="input"
            class="qa-input"
            rows="3"
            :disabled="streaming"
            :placeholder="
              streaming ? '正在生成回答，可点击「停止生成」中断…' : '输入问题，基于真实知识库获取回答…'
            "
            @keydown="onKeydown"
            @paste="onPaste"
          ></textarea>
          <div class="qa-input-foot">
            <button class="qa-attach" title="上传附件（.txt/.md/.docx/.pdf）或图片" @click="pickFiles">
              ＋
            </button>
            <input ref="fileInput" type="file" :accept="ACCEPT" multiple hidden @change="onFiles" />
            <button class="qa-cite-toggle" title="引用已开启，回答会附带可回溯来源">🔗 引用已开启</button>
            <span class="qa-hint">Enter 发送 · Shift + Enter 换行 · 可直接粘贴截图</span>
            <!-- 流式期间显示「停止生成」 -->
            <button v-if="streaming" class="btn danger qa-send" @click="stopGeneration">
              停止生成
            </button>
            <button v-else class="btn qa-send" :disabled="!canSend" @click="send">发送</button>
          </div>
        </div>
      </div>
    </div>

    <!-- 引用原文弹层（A-06 文档详情） -->
    <div v-if="citeModal.open" class="modal-mask" @click.self="closeCitation">
      <div class="modal-box">
        <div class="modal-head">
          <div>
            <h3>{{ citeModal.detail?.name || citeModal.citation?.document_name }}</h3>
            <p>
              位置：{{ citeModal.detail?.locatorText || locatorText(citeModal.citation?.locator) || '未提供定位' }}
            </p>
          </div>
          <button class="x" title="关闭" @click="closeCitation">
            <svg><use href="#i-x" /></svg>
          </button>
        </div>

        <div class="modal-body">
          <div v-if="citeModal.loading" class="muted">正在加载文档详情…</div>

          <template v-else>
            <div v-if="citeModal.error" class="error-state" style="margin: 0">
              <span class="er-ico"><svg><use href="#i-x" /></svg></span>
              <h4>文档详情加载失败，以下为引用片段</h4>
              <div class="er-detail">{{ citeModal.error }}</div>
            </div>

            <div class="notice" style="margin-top: 4px">
              <b>引用片段：</b>{{ citeModal.detail?.snippet || citeModal.citation?.snippet }}
            </div>

            <div class="modal-tip">
              A-06 文档详情接口只返回文档元信息（不含正文），这里展示元信息与引用命中片段。
            </div>

            <div class="muted" style="font-size: 12px">
              资料 ID：{{ citeModal.citation?.document_id || '—' }} · 类型：{{
                citeModal.detail?.docType || '—'
              }}
              · 状态：{{ citeModal.detail?.status || '—' }}
              · 解析器：{{ citeModal.detail?.parser || '—' }}
              <template v-if="citeModal.detail">
                · 可检索片段 {{ citeModal.detail.chunkCount }} 条
                · 大小 {{ citeModal.detail.size }} 字节
              </template>
            </div>
          </template>
        </div>

        <div class="modal-foot">
          <button class="btn ghost" @click="closeCitation">关闭</button>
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
/* 问答附件待发区（产品要求 Page 3 图6）：仅新增样式，不动参考的 .qa-input 几何 */
.qa-attach-list {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  padding: 8px 10px 0;
}
.qa-attach-chip {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  max-width: 260px;
  padding: 3px 8px;
  border-radius: 6px;
  border: 1px solid var(--border2);
  background: var(--panel2);
  color: var(--text2);
  font-size: calc(11.5px + var(--fs, 0px));
}
.qa-attach-chip.failed {
  border-color: rgba(224, 107, 96, 0.45);
  color: #ef8b82;
}
.qa-attach-name {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.qa-attach-meta {
  color: var(--text3);
  font-family: var(--mono);
  font-size: calc(10.5px + var(--fs, 0px));
}
.qa-attach-x {
  cursor: pointer;
  color: var(--text3);
  padding: 0 2px;
}
.qa-attach-x:hover {
  color: var(--danger);
}
/* ==========================================================================
 * 对话气泡（本轮重构：用户在右 / 知港助手在左）
 *
 * 只在本页 scoped 里覆盖 .qa-msg 的「文档流」呈现（全局 layout.css 的
 * padding / border-bottom 仍在，这里用同选择器 + scoped 属性提高优先级压掉），
 * 不改任何全局样式，也不影响其它页面。
 * ========================================================================== */
.qa-msg {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  margin: 0 0 18px;
  padding: 0;
  border-bottom: none;
  font-size: calc(13px + var(--fs, 0px));
  line-height: 1.7;
}
/* 用户行翻转方向：头像落到气泡右侧 */
.qa-msg.is-user {
  flex-direction: row-reverse;
}

/* 头像 */
.msg-avatar {
  flex: 0 0 30px;
  width: 30px;
  height: 30px;
  margin-top: 20px;
  border-radius: 9px;
  display: grid;
  place-items: center;
  border: 1px solid var(--border2);
  background: var(--panel2);
  color: var(--accent2);
  font-size: calc(12px + var(--fs, 0px));
  font-weight: 600;
  user-select: none;
}
.qa-msg.is-user .msg-avatar {
  background: var(--accent-soft);
  border-color: rgba(31, 160, 106, 0.45);
  color: #06210f;
}

/* 气泡列：名称 + 气泡 + 引用/动作，整体跟随一侧 */
.msg-col {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  min-width: 0;
  max-width: 80%;
}
.qa-msg.is-user .msg-col {
  align-items: flex-end;
}

.msg-name {
  display: block;
  margin-bottom: 5px;
  color: var(--accent2);
  font-size: calc(12px + var(--fs, 0px));
  font-weight: 600;
}
.qa-msg.is-user .msg-name {
  color: var(--text2);
}

/* 气泡本体 */
.msg-bubble {
  max-width: 100%;
  padding: 10px 14px;
  border-radius: 14px;
  border: 1px solid var(--border2);
  background: rgba(24, 42, 32, 0.78);
  color: var(--text);
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  word-break: break-word;
  line-height: 1.75;
}
.qa-msg.is-ai .msg-bubble {
  border-bottom-left-radius: 4px;
}
.qa-msg.is-user .msg-bubble {
  background: linear-gradient(135deg, #1fa06a, #2ed095);
  border-color: transparent;
  color: #04240f;
  border-bottom-right-radius: 4px;
}

/* 附件气泡：每个附件单独一个气泡，占独立消息位；图片气泡内缩边距让缩略图贴边 */
.attach-bubble {
  padding: 6px;
  margin-bottom: 8px;
}
.attach-thumb {
  display: block;
  max-width: 260px;
  max-height: 200px;
  border-radius: 9px;
  object-fit: cover;
}
.attach-file {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 4px 6px;
  font-size: calc(12px + var(--fs, 0px));
}
.attach-ico {
  font-size: 18px;
  line-height: 1;
  flex: none;
}
.attach-name {
  max-width: 230px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-weight: 600;
}
.attach-meta {
  flex: none;
  opacity: 0.72;
}

/* 气泡下方区域：引用、动作、失败提示都限制在气泡同宽范围内 */
.msg-extra {
  max-width: 100%;
  min-width: 0;
}

/* 浅色主题：AI 气泡改浅底，保证对比度 */
body.light .qa-msg.is-ai .msg-bubble {
  background: #f4f8f6;
  border-color: #dfe9e2;
  color: #1c2a22;
}

/* 2026-12-10：不再对「未被引用」的片段做视觉弱化。
   用户明确要求所有片段保持同一亮度（此前用虚线与半透明区分，观感偏灰）。
   「哪几条被答案引用」只保留在悬浮提示里，不影响整体视觉。 */
</style>
