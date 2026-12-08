/**
 * 认证 Store。
 *
 * 负责登录态的唯一来源：token、当前用户、以及「刷新不掉线」的恢复逻辑。
 *
 * 契约约束（合并冻结总契约 A 侧只有 A-01 一条认证接口）：
 *   - 登录体是 `{ email, password }`（不是 username），返回 `LoginData`
 *     = `{ access_token, token_type, expires_in, user, spaces }`；
 *   - 契约**没有** `/auth/logout` 与 `/auth/me`：
 *     登出是纯前端清凭据，刷新时用本地保存的登录用户恢复态。
 *
 * 设计要点：
 *   1. token 与 user 同时写 localStorage（见 api/httpA 的 setToken），刷新后可恢复；
 *   2. bootstrap() 是刷新时恢复登录态的唯一入口，必须做并发去重
 *      （路由守卫、App 挂载、组件初始化可能同时触发）；
 *   3. 任何情况下 bootstrap 都要把 bootstrapped 置 true，否则守卫会死循环等待；
 *   4. 「有 token 有 user」即视为已登录 —— 刷新不掉线。
 */
import { defineStore } from 'pinia'
import { login as apiLogin, logout as apiLogout, fetchMe } from '@/api/auth'
import {
  clearToken as clearPersistedToken,
  getStoredUser,
  setToken as persistToken,
  TOKEN_STORAGE_KEY
} from '@/api/httpA'
import type { LoginData, LoginUser } from '@/types/contracts'

/**
 * 并发去重用的 Promise 槽。
 * 模块级而非 state：它不该被 Pinia 序列化，也不该触发响应式更新。
 */
let bootPromise: Promise<void> | null = null

/** 安全读 localStorage：隐私模式下可能抛异常。 */
function readToken(): string {
  try {
    return localStorage.getItem(TOKEN_STORAGE_KEY) || ''
  } catch {
    return ''
  }
}

interface AuthState {
  token: string
  user: LoginUser | null
  /** 是否已完成一次启动恢复（无论成功或失败） */
  bootstrapped: boolean
  /** 登录请求进行中 */
  loading: boolean
}

export const useAuthStore = defineStore('auth', {
  state: (): AuthState => ({
    token: readToken(),
    user: null,
    bootstrapped: false,
    loading: false
  }),

  getters: {
    /** 是否已登录（token 与 user 都在才算，避免半登录态）。 */
    isAuthenticated: (state): boolean => !!state.token && !!state.user,
    /** 展示名：登录用户只有 name 字段。 */
    displayName: (state): string => state.user?.name || '未登录',
    /** 头像文字：取展示名首字，供纯 CSS 头像使用。 */
    avatarInitial: (state): string => {
      const name = state.user?.name || ''
      return name ? name.charAt(0) : '?'
    },
    /** 当前用户邮箱（登录凭据口径，替代旧 username）。 */
    userEmail: (state): string => state.user?.email || ''
  },

  actions: {
    /**
     * 写入登录态（token + user 一并落 localStorage）。
     * 传空 token 等价于清除，token 与 user 同时清掉，避免半登录态。
     */
    setToken(token: string, user?: LoginUser | null): void {
      this.token = token
      this.user = token ? user ?? null : null
      persistToken(token, token ? user ?? null : null)
    },

    /** 写入当前用户。 */
    setUser(user: LoginUser | null): void {
      this.user = user
    },

    /**
     * 登录（A-01 `POST /v1/auth/login`，body `{ email, password }`）。
     * 成功后立即写入 token 与 user，并把 bootstrapped 置 true
     * （已经拿到用户信息，无需再走一次 bootstrap）。
     */
    async login(email: string, password: string): Promise<LoginData> {
      this.loading = true
      try {
        const res = await apiLogin({ email, password })
        this.setToken(res.access_token, res.user)
        this.bootstrapped = true
        // 登录后允许下一次 bootstrap 重新恢复（例如换号登录）
        bootPromise = null
        return res
      } finally {
        this.loading = false
      }
    },

    /**
     * 登出（纯前端）。
     * 契约无 logout 接口，先清本地再调用 api/auth 的 logout（同样只清本地）。
     */
    async logout(): Promise<void> {
      clearPersistedToken()
      this.token = ''
      this.user = null
      this.bootstrapped = true
      bootPromise = null
      try {
        await apiLogout()
      } catch {
        // 本地已清干净，登出流程不因异常中断
      }
    },

    /**
     * 启动恢复：刷新页面后静默恢复登录态。
     *
     * 契约没有 `/auth/me`，只能读本地保存的登录用户（A-01 的返回结果）。
     * 并发去重：多个守卫/组件同时调用时复用同一个 Promise。
     * 无论结果如何，最终都把 bootstrapped 置 true —— 否则路由守卫会无限等待。
     */
    async bootstrap(): Promise<void> {
      if (this.bootstrapped) return
      if (bootPromise) return bootPromise

      bootPromise = (async (): Promise<void> => {
        // 无 token：直接放行，交给路由守卫跳登录页
        if (!this.token) {
          this.user = null
          this.bootstrapped = true
          return
        }
        try {
          // 契约无 /auth/me：从本地恢复登录用户
          this.user = fetchMe() ?? getStoredUser()
          // 有 token 但本地没有用户信息：清掉 token，避免假登录态
          if (!this.user) {
            this.setToken('')
          }
        } catch {
          this.setToken('')
        } finally {
          this.bootstrapped = true
        }
      })()

      try {
        await bootPromise
      } finally {
        // 释放槽位：允许后续（如重新登录后）再次发起恢复
        bootPromise = null
      }
    }
  }
})

export default useAuthStore
