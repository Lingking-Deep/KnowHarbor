/**
 * 后端 A HTTP 客户端。
 *
 * 后端 A 负责：登录 / 知识空间 / 上传 / 检索 / 问答。
 * 线上经 Nginx 分流到 `/api`，因此 baseURL 默认取 `/api`；
 * 开发期由 Vite 的 server.proxy 把 `/api` 转发到 http://127.0.0.1:8080。
 *
 * 职责边界：
 *   - 注入 Authorization 头
 *   - 解包 ApiEnvelope.data
 *   - 把任意失败统一转成 ApiError
 *   - **401 自动续期**：用 refresh_token 换新 access_token 后重放原请求，
 *     续期失败才清凭据并广播全局未授权事件（由 auth store 跳登录页）
 * 不做任何模拟层拦截 —— 每次请求都真实发出。
 */
import axios, { AxiosError, type AxiosInstance, type AxiosRequestConfig, type InternalAxiosRequestConfig } from 'axios'
import type { LoginUser } from '@/types/contracts'

/** 本地 token 存储键，与 auth store 保持一致。 */
export const TOKEN_STORAGE_KEY = 'kh_token'

/** 本地 refresh_token 存储键（2026-12-09 新增：支撑 401 自动续期）。 */
export const REFRESH_TOKEN_STORAGE_KEY = 'kh_refresh_token'

/** 本地用户信息存储键 —— 契约没有 `/auth/me`，刷新后靠它恢复登录态。 */
export const USER_STORAGE_KEY = 'kh_user'

/** 全局未授权事件名：续期彻底失败时派发，auth store 监听后跳登录页。 */
export const UNAUTHORIZED_EVENT = 'kh:unauthorized'

/**
 * 统一的接口错误。
 * 页面层只需 `catch (e) { if (e instanceof ApiError) ... }` 即可拿到可展示信息。
 */
export class ApiError extends Error {
  /** HTTP 状态码；网络层失败时为 0 */
  public readonly status: number
  /** 后端业务码；无响应体时为 -1 */
  public readonly code: number
  /** 原始响应体，便于调试 */
  public readonly payload: unknown
  /** 是否已尝试过续期重放（避免无限重试） */
  public readonly retried: boolean

  constructor(
    message: string,
    status: number,
    code: number,
    payload: unknown = null,
    retried = false
  ) {
    super(message)
    this.name = 'ApiError'
    this.status = status
    this.code = code
    this.payload = payload
    this.retried = retried
  }
}

/** 安全读 localStorage（隐私模式下可能抛异常）。 */
function readStorage(key: string): string {
  try {
    return localStorage.getItem(key) ?? ''
  } catch {
    return ''
  }
}

/** 安全写 localStorage。 */
function writeStorage(key: string, value: string): void {
  try {
    localStorage.setItem(key, value)
  } catch {
    // 忽略存储失败，不影响内存态
  }
}

/** 安全删 localStorage。 */
function removeStorage(key: string): void {
  try {
    localStorage.removeItem(key)
  } catch {
    // 忽略
  }
}

/** 读取本地 token；无 token 返回空串。 */
export function getToken(): string {
  return readStorage(TOKEN_STORAGE_KEY)
}

/** 读取本地 refresh_token；无则返回空串。 */
export function getRefreshToken(): string {
  return readStorage(REFRESH_TOKEN_STORAGE_KEY)
}

/**
 * 写入 token；传空串等价于清除。可选同时持久化登录用户与 refresh_token。
 *
 * refresh_token 语义：
 *   - 传了字符串 → 覆盖写入
 *   - 传 undefined → 保留原值（access_token 续期时不必重传 refresh_token）
 *   - token 为空串（登出）→ 一并清除
 */
export function setToken(token: string, user?: LoginUser | null, refreshToken?: string): void {
  if (token) {
    writeStorage(TOKEN_STORAGE_KEY, token)
    if (user) {
      writeStorage(USER_STORAGE_KEY, JSON.stringify(user))
    }
    if (typeof refreshToken === 'string') {
      writeStorage(REFRESH_TOKEN_STORAGE_KEY, refreshToken)
    }
  } else {
    removeStorage(TOKEN_STORAGE_KEY)
    removeStorage(USER_STORAGE_KEY)
    removeStorage(REFRESH_TOKEN_STORAGE_KEY)
  }
}

/**
 * 读取本地保存的登录用户。
 *
 * 契约里没有 `/auth/me`，刷新页面时用这里存的用户信息恢复登录态；
 * token 与用户信息一并写入，一并清除，避免出现「有 token 没用户」的半登录态。
 */
export function getStoredUser(): LoginUser | null {
  try {
    const raw = readStorage(USER_STORAGE_KEY)
    if (!raw) return null
    const parsed = JSON.parse(raw) as LoginUser
    if (!parsed || typeof parsed !== 'object' || !('user_id' in parsed)) return null
    return parsed
  } catch {
    return null
  }
}

/** 清除全部本地凭据（access_token / refresh_token / user）。 */
export function clearToken(): void {
  setToken('')
}

/**
 * 从未知错误对象中提取可展示文案。
 * 后端约定 message 字段；网络错误时给出中文兜底文案。
 */
function extractMessage(error: AxiosError): string {
  const data = error.response?.data as
    | { message?: string; error?: { message?: string } | string }
    | undefined
  if (data) {
    if (typeof data.message === 'string' && data.message) return data.message
    // AuthGate 对 auth 路径返回裸 `{"error": "..."}`，对业务路径返回统一信封
    if (typeof data.error === 'string' && data.error) return data.error
    if (data.error && typeof data.error === 'object' && typeof data.error.message === 'string') {
      return data.error.message
    }
  }
  if (error.code === 'ECONNABORTED') {
    return '请求超时，请稍后重试'
  }
  if (error.code === 'ERR_NETWORK') {
    return '无法连接服务，请检查网络或后端是否已启动'
  }
  return error.message || '请求失败'
}

/** 创建后端 A 的 axios 实例。 */
const httpA: AxiosInstance = axios.create({
  baseURL: import.meta.env.VITE_API_A_BASE || '/api',
  timeout: 30_000,
  headers: { 'Content-Type': 'application/json' }
})

/**
 * 续期专用实例：**不挂任何拦截器**，避免续期请求自己触发 401 重放造成死循环。
 * 仅供本模块内部与单元测试替换 adapter 使用，业务代码不要直接用它发请求。
 */
export const refreshClient: AxiosInstance = axios.create({
  baseURL: import.meta.env.VITE_API_A_BASE || '/api',
  timeout: 15_000,
  headers: { 'Content-Type': 'application/json' }
})

/** 标记「已重放过一次」的自定义字段。 */
type RetriableConfig = InternalAxiosRequestConfig & { __khRetried?: boolean }

/** 续期中的 Promise 槽：并发 401 只发一次续期请求，其余复用同一个结果。 */
let refreshPromise: Promise<string | null> | null = null

/** 广播全局未授权事件（续期彻底失败时调用）。 */
function emitUnauthorized(): void {
  try {
    window.dispatchEvent(new CustomEvent(UNAUTHORIZED_EVENT))
  } catch {
    // 非浏览器环境（SSR / 单测）忽略
  }
}

/**
 * 用 refresh_token 换新的 access_token。
 * 成功返回新 access_token 并落盘；失败返回 null（调用方负责清凭据 + 广播）。
 */
async function refreshAccessToken(): Promise<string | null> {
  const refreshToken = getRefreshToken()
  if (!refreshToken) return null

  try {
    const response = await refreshClient.post('/v1/auth/refresh', { refreshToken })
    const body = response.data as {
      success?: boolean
      code?: number
      data?: { access_token?: string; refresh_token?: string }
      access_token?: string
      refresh_token?: string
    }
    // 后端 A 的 refresh 返回 `{success, message, access_token, refresh_token}`（无 data 包裹），
    // 这里两种形态都兼容。
    const inner = body?.data ?? body
    const newAccess = inner?.access_token
    const newRefresh = inner?.refresh_token
    if (!newAccess) return null
    setToken(newAccess, undefined, typeof newRefresh === 'string' ? newRefresh : undefined)
    return newAccess
  } catch {
    return null
  }
}

/**
 * 并发安全的续期入口：同一时刻只有一个续期请求在飞。
 */
function refreshOnce(): Promise<string | null> {
  if (!refreshPromise) {
    refreshPromise = refreshAccessToken().finally(() => {
      refreshPromise = null
    })
  }
  return refreshPromise
}

// 请求拦截：注入 Bearer token
httpA.interceptors.request.use(
  (config) => {
    const token = getToken()
    if (token) {
      config.headers.set('Authorization', `Bearer ${token}`)
    }
    return config
  },
  (error) => Promise.reject(error)
)

// 响应拦截：解包 ApiEnvelope.data，失败统一抛 ApiError
httpA.interceptors.response.use(
  (response) => {
    const body = response.data as {
      code?: number
      success?: boolean
      message?: string
      data?: unknown
    } | undefined
    // 非信封响应（如 blob / 空体）原样放行
    // 2026-12-07 冒烟修复：后端 A 的 121 条端点统一返回 `{success, data}`，
    // 而 B 侧是 `{code, message, data}`。原实现只认 `code`，导致 A 的响应
    // 整个 body 被原样返回，调用方读 `data.xxx` 全部拿到 undefined
    // （表现为首页统计全是「—」、知识空间显示"暂无"）。
    if (
      body === undefined ||
      body === null ||
      typeof body !== 'object' ||
      (!('code' in body) && !('success' in body))
    ) {
      return response
    }
    if (body.code === 0 || body.success === true) {
      // 用 data 覆盖 response.data，调用方拿到的就是业务数据
      response.data = 'data' in body ? body.data : body
      return response
    }
    throw new ApiError(body.message || '业务处理失败', response.status, body.code ?? -1, body)
  },
  async (error: AxiosError) => {
    const status = error.response?.status ?? 0
    const payload = error.response?.data ?? null
    const body = payload as { code?: number } | null
    const code = body && typeof body.code === 'number' ? body.code : -1

    // ---- 401 自动续期（2026-12-09 修复「首页数据加载失败」反复出现）----
    // 根因：access_token 默认 24h 过期，前端此前既不续期也不清凭据，
    // 于是过期后所有请求 401，首页 KPI 全部回落「—」并弹出错误条。
    const config = error.config as RetriableConfig | undefined
    const url = config?.url ?? ''
    const isAuthEndpoint =
      url.includes('/auth/login') || url.includes('/auth/refresh') || url.includes('/auth/logout')

    if (status === 401 && config && !config.__khRetried && !isAuthEndpoint) {
      config.__khRetried = true
      const newToken = await refreshOnce()
      if (newToken) {
        // 续期成功：换新令牌重放原请求（只重放一次）
        config.headers.set('Authorization', `Bearer ${newToken}`)
        return httpA.request(config)
      }
      // 续期失败（refresh_token 也过期 / 被吊销 / 后端重启换了密钥）：
      // 清掉本地凭据并广播，让 auth store 跳登录页，而不是让页面停在错误态。
      clearToken()
      emitUnauthorized()
      return Promise.reject(
        new ApiError('登录状态已失效，请重新登录', 401, code, payload, true)
      )
    }

    return Promise.reject(new ApiError(extractMessage(error), status, code, payload))
  }
)

/**
 * 统一请求入口。返回值直接是 ApiEnvelope 里的 data。
 * 单独包一层，用于保持调用点的统一类型推导。
 */
export async function requestA<T>(config: AxiosRequestConfig): Promise<T> {
  const response = await httpA.request<T>(config)
  return response.data as T
}

/**
 * 供 httpB / qa.ts 等旁路调用方复用的 401 处理：
 * 拿到 401 时调用本函数续期，返回新 token（失败返回 null 并已清凭据 + 广播）。
 */
export function refreshTokenOnce(): Promise<string | null> {
  return refreshOnce()
}

/** 供旁路调用方在续期失败后统一收尾。 */
export function handleUnauthorized(): void {
  clearToken()
  emitUnauthorized()
}

export { httpA }
export default httpA
