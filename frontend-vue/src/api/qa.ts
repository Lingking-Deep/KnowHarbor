/**
 * 后端 A —— 问答域（A-10 / A-11）
 *
 *   A-10 POST /api/v1/qa/ask                          提问（SSE 流式）
 *   A-11 GET  /api/v1/qa/{conversation_id}/citations   会话引用
 *
 * ⚠️ 合并稿里问答只有这两条：没有 /qa/conversations 的列表 / 新建 / 删除 /
 *    消息历史接口。会话是「提问时带 conversation_id 就续接、不带就新建」的隐式模型，
 *    conversation_id 由 A-10 的 start 事件返回，前端自己记住即可。
 *
 * A-10 语义是「提问」，需 POST 带 body，因此不能用 EventSource（只支持 GET），
 * 改用 fetch + ReadableStream 手工解析 SSE 帧。
 */
import { getToken, ApiError, requestA, refreshTokenOnce, handleUnauthorized } from './httpA'
import type { AskRequest, CitationData, CitationItem, QaStreamEvent } from '@/types/contracts'

/**
 * A-11 GET /api/v1/qa/{conversation_id}/citations —— 会话引用
 *
 * @param conversationId A-10 start 事件返回的会话 ID
 * @param messageId      可选，只看某一条回答的引用
 */
export function getCitations(
  conversationId: string,
  messageId?: string
): Promise<CitationData> {
  return requestA<CitationData>({
    url: `/v1/qa/${encodeURIComponent(conversationId)}/citations`,
    method: 'GET',
    params: messageId ? { message_id: messageId } : {}
  })
}

/** 拼接后端 A 的绝对地址（fetch 不经过 axios 实例的 baseURL）。 */
function buildApiAUrl(path: string): string {
  const base = import.meta.env.VITE_API_A_BASE || '/api'
  const normalizedBase = base.endsWith('/') ? base.slice(0, -1) : base
  const normalizedPath = path.startsWith('/') ? path : `/${path}`
  return `${normalizedBase}${normalizedPath}`
}

/** 解析单个 SSE 帧为 QaStreamEvent；无法识别的帧返回 null。 */
export function parseSseFrame(rawFrame: string): QaStreamEvent | null {
  // 后端帧是标准双行结构（event: xxx / data: {json}，空行分隔），两行都要读
  let eventName = ''
  const dataLines: string[] = []
  for (const line of rawFrame.split('\n')) {
    if (line.startsWith('event:')) {
      eventName = line.slice(6).trim()
      continue
    }
    const trimmed = line.trimStart()
    if (!trimmed.startsWith('data:')) continue
    dataLines.push(trimmed.slice(5).trimStart())
  }
  if (dataLines.length === 0) return null
  const payloadText = dataLines.join('\n')
  if (!payloadText || payloadText === '[DONE]') return null

  let parsed: unknown
  try {
    parsed = JSON.parse(payloadText)
  } catch {
    // 非 JSON 帧（如心跳注释）直接忽略
    return null
  }

  const obj = parsed as { [key: string]: unknown }
  if (!obj || typeof obj !== 'object') return null

  // 事件名以 `event:` 行为准；后端不使用 data 里的 type 字段
  switch (eventName) {
    case 'meta':
      return {
        event: 'meta',
        data: {
          conversation_id: String(obj.conversation_id ?? ''),
          message_id: String(obj.message_id ?? ''),
          retrieved: Number(obj.retrieved ?? 0),
          citations_enabled: Boolean(obj.citations_enabled)
        }
      }
    case 'delta':
      return { event: 'delta', data: { text: String(obj.text ?? '') } }
    case 'citations':
      return {
        event: 'citations',
        data: {
          conversation_id: String(obj.conversation_id ?? ''),
          message_id: String(obj.message_id ?? ''),
          count: Number(obj.count ?? 0),
          items: (obj.items as CitationItem[]) ?? []
        }
      }
    case 'done':
      return {
        event: 'done',
        data: {
          conversation_id: String(obj.conversation_id ?? ''),
          message_id: String(obj.message_id ?? ''),
          finish_reason: String(obj.finish_reason ?? 'stop')
        }
      }
    case 'error':
      return {
        event: 'error',
        data: {
          code: typeof obj.code === 'number' ? obj.code : -1,
          message: String(obj.message ?? '问答流返回错误')
        }
      }
    default:
      return null
  }
}


/** 问答附件解析结果（后端 /qa/attach）。 */
export interface QaAttachment {
  kind: 'text' | 'image'
  name: string
  size: number
  text: string
  truncated?: boolean
  model?: string
  chars?: number
}

/**
 * 上传并解析一个问答附件（文本类走 parse_service，图片走视觉模型）。
 *
 * 产品要求（12.docx 润色版 Page 3 图6）：「上传附件」「粘贴图片」必须是真交互。
 * 失败时抛 ApiError，带后端给出的明确原因（格式不支持 / 超过 8MB / 视觉调用失败）。
 */
export async function uploadAttachment(file: File): Promise<QaAttachment> {
  const token = getToken()
  const headers: Record<string, string> = { 'Content-Type': 'application/octet-stream' }
  if (token) headers.Authorization = `Bearer ${token}`
  const url = buildApiAUrl(`/v1/qa/attach?name=${encodeURIComponent(file.name)}`)
  let response: Response
  try {
    response = await fetch(url, { method: 'POST', headers, body: await file.arrayBuffer() })
    // 2026-12-09：附件上传同样走 fetch 旁路，401 需自行续期重放一次。
    if (response.status === 401) {
      const newToken = await refreshTokenOnce()
      if (newToken) {
        response = await fetch(url, {
          method: 'POST',
          headers: { ...headers, Authorization: `Bearer ${newToken}` },
          body: await file.arrayBuffer()
        })
      } else {
        handleUnauthorized()
      }
    }
  } catch (error) {
    throw new ApiError('附件上传失败：无法连接后端', 0, -1, error)
  }
  let body: unknown = null
  try {
    body = await response.json()
  } catch {
    body = null
  }
  if (!response.ok) {
    const message =
      (body as { error?: { message?: string }; message?: string } | null)?.error?.message ||
      (body as { message?: string } | null)?.message ||
      `附件解析失败（HTTP ${response.status}）`
    throw new ApiError(message, response.status, -1, body)
  }
  return ((body as { data?: QaAttachment } | null)?.data ?? {}) as QaAttachment
}

/**
 * A-10 POST /api/v1/qa/ask —— 提问（SSE 流式返回，含引用）
 *
 * 用 fetch + ReadableStream 读取，逐帧解析 `event:` + `data:`。
 * 事件形态见 QaStreamEvent：meta / delta / citations / done / error。
 *
 * @param req 提问参数（question / space_ids / conversation_id / citations_enabled / top_k）
 * @param onEvent 每解析出一个事件就回调一次
 * @param signal 可选 AbortSignal，用于「停止生成」
 * @returns 流正常结束时 resolve；出错时 reject ApiError
 */
export async function askStream(
  req: AskRequest,
  onEvent: (event: QaStreamEvent) => void,
  signal?: AbortSignal
): Promise<void> {
  const token = getToken()
  const headers: Record<string, string> = {
    'Content-Type': 'application/json',
    Accept: 'text/event-stream'
  }
  if (token) {
    headers.Authorization = `Bearer ${token}`
  }

  /**
   * 2026-12-09：fetch 旁路不经过 axios 拦截器，401 需要自己处理。
   * 首次 401 时用 refresh_token 换新令牌重放一次；续期失败则清凭据并广播，
   * 让 auth store 把用户送回登录页（否则问答页会一直报「请求失败」）。
   */
  const send = async (authHeaders: Record<string, string>): Promise<Response> =>
    fetch(buildApiAUrl('/v1/qa/ask'), {
      method: 'POST',
      headers: authHeaders,
      body: JSON.stringify(req),
      signal
    })

  let response: Response
  try {
    response = await send(headers)
    if (response.status === 401) {
      const newToken = await refreshTokenOnce()
      if (newToken) {
        response = await send({ ...headers, Authorization: `Bearer ${newToken}` })
      } else {
        handleUnauthorized()
      }
    }
    /**
     * 2026-12-10：网关在后端重启的窗口期会返回 502/503/504
     * （502 Bad Gateway 表示 nginx 拿不到上游响应，典型就是后端进程还没起来）。
     * 这属于基础设施抖动、不是用户操作错误，按 1.5s / 3s 退避重试两次
     * （合计约 4.5 秒，覆盖本机后端 2-4 秒的启动时间），用户大概率无感；
     * 仍失败才走下面的错误提示。
     */
    let retry = 0
    while (!response.ok && [502, 503, 504].includes(response.status) && retry < 2) {
      retry += 1
      await new Promise((resolve) => setTimeout(resolve, retry * 1500))
      response = await send(headers)
    }
  } catch (error) {
    // AbortError 交由调用方区分处理（用户主动停止生成不算错误）
    if (error instanceof DOMException && error.name === 'AbortError') {
      throw error
    }
    throw new ApiError('无法建立问答流连接，请稍后重试', 0, -1, error)
  }

  if (!response.ok) {
    let payload: unknown = null
    try {
      payload = await response.json()
    } catch {
      payload = null
    }
    const message =
      (payload as { message?: string } | null)?.message || `问答接口返回 ${response.status}`
    throw new ApiError(message, response.status, -1, payload)
  }

  if (!response.body) {
    throw new ApiError('服务端未返回可读流', response.status, -1, null)
  }

  const reader = response.body.getReader()
  const decoder = new TextDecoder('utf-8')
  let buffer = ''

  try {
    // 逐块读取并按 SSE 帧（空行分隔）切分
    for (;;) {
      const { done, value } = await reader.read()
      if (done) break
      buffer += decoder.decode(value, { stream: true })

      let boundaryIndex = buffer.indexOf('\n\n')
      while (boundaryIndex !== -1) {
        const rawFrame = buffer.slice(0, boundaryIndex)
        buffer = buffer.slice(boundaryIndex + 2)
        const parsed = parseSseFrame(rawFrame)
        if (parsed) {
          onEvent(parsed)
          if (parsed.event === 'error') {
            throw new ApiError(parsed.data.message, response.status, parsed.data.code, parsed)
          }
        }
        boundaryIndex = buffer.indexOf('\n\n')
      }
    }

    // 处理流末尾可能残留的最后一帧（无结尾空行）
    const tail = buffer.trim()
    if (tail) {
      const parsed = parseSseFrame(tail)
      if (parsed) {
        onEvent(parsed)
        if (parsed.event === 'error') {
          throw new ApiError(parsed.data.message, response.status, parsed.data.code, parsed)
        }
      }
    }
  } finally {
    // 提前退出（Abort / error）时释放底层连接
    reader.releaseLock()
  }
}

/* ---------------------------------------------------------------- 历史消息 */

/** 后端 messages 行（只列回放要用的字段，其余忽略）。 */
export interface StoredMessage {
  id: string
  session_id: string
  role: 'user' | 'assistant' | string
  content: string | null
  knowledge_references?: CitationItem[] | null
  /**
   * 用户消息携带的附件元信息（后端 messages.attachments 列）。
   * 只有 name / kind / chars，不含解析正文与原图（原图不落盘），
   * 因此历史回放只能渲染文件卡片，无法还原缩略图。
   */
  attachments?: Array<{ name?: string; kind?: string; chars?: number }> | null
  created_at?: string | null
}

/**
 * 拉取某会话的全部历史消息（按「问 → 答」顺序）。
 *
 * 说明：契约里另有 `GET /v1/messages/{id}/load`，本页使用
 * `GET /v1/sessions/{id}/messages`（同一处理函数，语义更直白）。
 */
export async function listSessionMessages(sessionId: string): Promise<StoredMessage[]> {
  const rows = await requestA<StoredMessage[] | { items?: StoredMessage[] }>({
    url: `/v1/sessions/${encodeURIComponent(sessionId)}/messages`,
    method: 'GET'
  })
  if (Array.isArray(rows)) return rows
  const items = (rows as { items?: StoredMessage[] }).items
  return Array.isArray(items) ? items : []
}

/**
 * 删除一个历史会话（后端软删 + 级联软删消息）。
 *
 * 必须真的调后端：左栏此前只在 localStorage 里过滤条目，
 * 数据库记录仍在，刷新时 `syncConversationsFromServer()` 会把它补回来，
 * 表现为「删掉的对话刷新后又出现」。
 */
export async function deleteSession(sessionId: string): Promise<void> {
  await requestA<{ success?: boolean }>({
    url: `/v1/sessions/${encodeURIComponent(sessionId)}`,
    method: 'DELETE'
  })
}

/** 会话摘要（列表用）。 */
export interface StoredSession {
  id: string
  title: string
  created_at?: string | null
  updated_at?: string | null
}

/** 拉取当前用户的历史会话列表（数据库为准，用于恢复左栏）。 */
export async function listSessions(): Promise<StoredSession[]> {
  const rows = await requestA<StoredSession[] | { items?: StoredSession[] }>({
    url: '/v1/sessions',
    method: 'GET'
  })
  if (Array.isArray(rows)) return rows
  const items = (rows as { items?: StoredSession[] }).items
  return Array.isArray(items) ? items : []
}
