/**
 * 后端 B HTTP 客户端。
 *
 * 后端 B 为独立服务端口 8001，不并进 backend-python/app/；请求地址按 Nginx 分流后的端点走。
 * 因此线上环境应把 VITE_API_B_BASE 配成 Nginx 上对应的 location（如 /api-b），
 * 开发环境默认直连 http://127.0.0.1:8001。
 *
 * 后端 B 负责：合同 / 文书 / 案件 / 首页聚合。
 * 超时设为 60s —— 合同解析（markitdown / simple / fallback）与文书生成耗时较长。
 *
 * 与 httpA 的差异仅在 baseURL 与 timeout；拦截逻辑保持一致，
 * 共用 ApiError / ApiEnvelope 语义，避免两套错误处理分叉。
 */
import axios, { AxiosError, type AxiosInstance, type AxiosRequestConfig } from 'axios'
import { ApiError, getToken } from './httpA'

/**
 * 允许后端 B 自带业务码但 code 非 0 的响应体被正确识别。
 * （与 httpA 同构，故复用 ApiError。）
 */
function extractMessage(error: AxiosError): string {
  const data = error.response?.data as { message?: string } | undefined
  if (data && typeof data.message === 'string' && data.message) {
    return data.message
  }
  if (error.code === 'ECONNABORTED') {
    // 解析慢是已知情况，超时文案给出更具体的指引
    return '解析耗时较长，已超过 60 秒，请稍后在任务列表查看结果'
  }
  if (error.code === 'ERR_NETWORK') {
    return '无法连接后端 B（合同 / 文书 / 案件服务），请确认 8001 端口服务已启动'
  }
  return error.message || '请求失败'
}

/**
 * 创建后端 B 的 axios 实例。
 *
 * ⚠️ 后端 B 的路由挂载在 `/api/v1` 前缀下（`settings.api_prefix`），
 * 合并稿里 20 条 B 侧路径也都是 `/api/v1/contracts` 这种完整形态。
 * 因此 baseURL 必须带上前缀，各域函数只写 `/contracts`、`/drafts` 这样的相对路径。
 *
 * 线上由 Nginx 分流时（`location /api-b/ → 8001/api/v1/`），
 * 把 VITE_API_B_BASE 配成 `http://host/api-b/api/v1` 即可，域函数无需改动。
 */
const httpB: AxiosInstance = axios.create({
  baseURL: import.meta.env.VITE_API_B_BASE || 'http://127.0.0.1:8001/api/v1',
  timeout: 60_000,
  headers: { 'Content-Type': 'application/json' }
})

// 请求拦截：后端 B 与后端 A 共用同一套登录态
httpB.interceptors.request.use(
  (config) => {
    const token = getToken()
    if (token) {
      config.headers.set('Authorization', `Bearer ${token}`)
    }
    return config
  },
  (error) => Promise.reject(error)
)

// 响应拦截：解包 ApiEnvelope.data
httpB.interceptors.response.use(
  (response) => {
    const body = response.data as { code?: number; message?: string; data?: unknown } | undefined
    if (body === undefined || body === null || typeof body !== 'object' || !('code' in body)) {
      return response
    }
    if (body.code === 0) {
      response.data = body.data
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
 * 注意：HTTP 201（如 B06 归档合同、B11 归档到空间）由 axios 自动视为成功，
 * pending_space_document 字段在 response.data 内，调用方需自行读取。
 */
export async function requestB<T>(config: AxiosRequestConfig): Promise<T> {
  const response = await httpB.request<T>(config)
  return response.data as T
}

export { httpB }
export default httpB
