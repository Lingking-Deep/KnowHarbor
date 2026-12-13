/**
 * 后端 A —— 认证域（A-01）
 *
 * 合并稿里 A 侧只有 `POST /api/v1/auth/login` 一条认证接口：
 * 契约**没有** `/auth/logout` 与 `/auth/me`。
 * 登出因此是纯前端行为（清本地 token），刷新时用本地保存的登录结果恢复态，
 * 不靠 `/auth/me` 静默校验。
 */
import { requestA, setToken, clearToken, getStoredUser } from './httpA'
import type { LoginData, LoginRequest, LoginUser } from '@/types/contracts'

/** A-01 POST /api/v1/auth/login —— 登录，返回 token + user + 可见空间 */
export function login(payload: LoginRequest): Promise<LoginData> {
  return requestA<LoginData>({
    url: '/v1/auth/login',
    method: 'POST',
    data: payload
  })
}

/** 登录并持久化 token 与用户信息，供页面直接调用。 */
export async function loginAndStore(payload: LoginRequest): Promise<LoginData> {
  const data = await login(payload)
  // 2026-12-09：同时落 refresh_token，支撑 httpA/httpB 的 401 自动续期。
  // 缺了它，令牌一过期（默认 24h）首页就会反复弹「数据加载失败」。
  setToken(data.access_token, data.user, data.refresh_token)
  return data
}

/**
 * 登出（纯前端）。
 *
 * 契约无 logout 接口，这里只清本地凭据；调用方负责跳回登录页。
 * 返回 Promise 是为了让调用点保持 `await logout()` 的写法不变。
 */
export async function logout(): Promise<void> {
  clearToken()
}

/**
 * 刷新时恢复当前用户。
 *
 * 契约无 `/auth/me`，只能从本地保存的登录结果取；
 * 取不到说明未登录或凭据已被清理，交由路由守卫跳登录页。
 */
export function fetchMe(): LoginUser | null {
  return getStoredUser()
}
