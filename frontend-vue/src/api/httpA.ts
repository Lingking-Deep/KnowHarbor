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
 * 不做任何模拟层拦截 —— 每次请求都真实发出。
 */
import axios, { AxiosError, type AxiosInstance, type AxiosRequestConfig } from 'axios'
import type { LoginUser } from '@/types/contracts'

/** 本地 token 存储键，与 auth store 保持一致。 */
export const TOKEN_STORAGE_KEY = 'kh_token'

/** 本地用户信息存储键 —— 契约没有 `/auth/me`，刷新后靠它恢复登录态。 */
export const USER_STORAGE_KEY = 'kh_user'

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

  constructor(message: string, status: number, code: number, payload: unknown = null) {
    super(message)
    this.name = 'ApiError'
    this.status = status
    this.code = code
    this.payload = payload
  }
}

/** 读取本地 token；无 token 返回空串。 */
export function getToken(): string {
  try {
    return localStorage.getItem(TOKEN_STORAGE_KEY) ?? ''
  } catch {
    // 隐私模式下 localStorage 可能抛异常，降级为未登录
    return ''
  }
}

/** 写入 token；传空串等价于清除。可选同时持久化登录用户（契约无 /auth/me）。 */
export function setToken(token: string, user?: LoginUser | null): void {
  try {
    if (token) {
      localStorage.setItem(TOKEN_STORAGE_KEY, token)
      if (user) {
        localStorage.setItem(USER_STORAGE_KEY, JSON.stringify(user))
      }
    } else {
      localStorage.removeItem(TOKEN_STORAGE_KEY)
      localStorage.removeItem(USER_STORAGE_KEY)
    }
  } catch {
    // 忽略存储失败，不影响内存态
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
    const raw = localStorage.getItem(USER_STORAGE_KEY)
    if (!raw) return null
    const parsed = JSON.parse(raw) as LoginUser
    if (!parsed || typeof parsed !== 'object' || !('user_id' in parsed)) return null
    return parsed
  } catch {
    return null
  }
}

/** 清除 token。 */
export function clearToken(): void {
  setToken('')
}

/**
 * 从未知错误对象中提取可展示文案。
 * 后端约定 message 字段；网络错误时给出中文兜底文案。
 */
function extractMessage(error: AxiosError): string {
  const data = error.response?.data as { message?: string } | undefined
  if (data && typeof data.message === 'string' && data.message) {
    return data.message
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
  (error: AxiosError) => {
    const status = error.response?.status ?? 0
    const payload = error.response?.data ?? null
    const body = payload as { code?: number } | null
    const code = body && typeof body.code === 'number' ? body.code : -1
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

export { httpA }
export default httpA
