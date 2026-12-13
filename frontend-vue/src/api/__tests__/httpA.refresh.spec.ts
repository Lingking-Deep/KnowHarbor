// @vitest-environment jsdom
/**
 * 401 自动续期回归测试（2026-12-09）。
 *
 * 覆盖的真实缺陷：首页反复弹「首页数据加载失败，请重试」。
 * 根因是 access_token 默认 24h 过期，而前端既不续期也不清凭据，
 * 于是过期后所有请求 401、首页 KPI 全部回落「—」。
 *
 * 这里用 axios adapter 拦截网络层，验证四件事：
 *   1. 401 → 用 refresh_token 换新令牌 → 自动重放原请求（业务代码无感）
 *   2. 续期失败 → 清空本地凭据 + 派发全局未授权事件（auth store 据此跳登录）
 *   3. 并发 401 只发一次续期请求（避免 refresh_token 一次性轮换被打爆）
 *   4. 登录/刷新端点自身 401 不触发续期（避免死循环）
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { AxiosAdapter, AxiosResponse, InternalAxiosRequestConfig } from 'axios'

/** 构造一个 axios 响应。 */
function ok<T>(config: InternalAxiosRequestConfig, data: T): AxiosResponse<T> {
  return { data, status: 200, statusText: 'OK', headers: {}, config }
}

/** 构造一个 axios 错误（带 response）。 */
function httpError(config: InternalAxiosRequestConfig, status: number, data: unknown) {
  const err = new Error(`Request failed with status code ${status}`) as Error & {
    config: InternalAxiosRequestConfig
    response: AxiosResponse
    isAxiosError: boolean
    code?: string
  }
  err.config = config
  err.response = { data, status, statusText: 'Error', headers: {}, config }
  err.isAxiosError = true
  return err
}

/** 记录所有发出的请求，便于断言。 */
interface Call {
  url: string
  auth: string
}

let calls: Call[] = []

/**
 * 装配模块：每个用例前重置 localStorage 与模块级续期槽位。
 * 用 vi.resetModules() 拿到全新的 httpA 实例，避免上一个用例的 refreshPromise 泄漏。
 */
async function loadHttpA(adapter: AxiosAdapter) {
  vi.resetModules()
  localStorage.clear()
  calls = []
  const mod = await import('@/api/httpA')
  // 两个实例（业务 + 续期）共用同一个 adapter，这样能统计到续期请求
  ;(mod.default as unknown as { defaults: { adapter: AxiosAdapter } }).defaults.adapter = adapter
  ;(mod.refreshClient as unknown as { defaults: { adapter: AxiosAdapter } }).defaults.adapter = adapter
  return mod
}

describe('httpA 401 自动续期', () => {
  beforeEach(() => {
    localStorage.clear()
    vi.restoreAllMocks()
  })

  it('401 时用 refresh_token 续期并重放原请求', async () => {
    let refreshCount = 0
    const adapter: AxiosAdapter = async (config) => {
      const url = String(config.url ?? '')
      calls.push({ url, auth: String(config.headers?.Authorization ?? '') })

      if (url.includes('/auth/refresh')) {
        refreshCount += 1
        return ok(config, {
          success: true,
          access_token: 'NEW_ACCESS',
          refresh_token: 'NEW_REFRESH',
          token_type: 'Bearer',
          expires_in: 86400
        })
      }

      // 首次带旧令牌 → 401；带新令牌 → 200
      if (String(config.headers?.Authorization ?? '') === 'Bearer NEW_ACCESS') {
        return ok(config, { success: true, data: { totals: { spaces: 17 } } })
      }
      throw httpError(config, 401, { error: { code: 1001, message: 'Unauthorized' } })
    }

    const httpA = await loadHttpA(adapter)
    httpA.setToken('OLD_ACCESS', { user_id: 1, email: 'a@b.c', name: 'a', role: 'owner', tenant_id: 1 }, 'OLD_REFRESH')

    const result = await httpA.requestA<{ totals: { spaces: number } }>({
      url: '/v1/overview',
      method: 'GET'
    })

    expect(result.totals.spaces).toBe(17)
    expect(refreshCount).toBe(1)
    // 业务代码无感：拿到的是重放后的 200 结果
    expect(httpA.getToken()).toBe('NEW_ACCESS')
    expect(httpA.getRefreshToken()).toBe('NEW_REFRESH')
    // 确认原请求确实被重放过一次
    expect(calls.filter((c) => c.url.includes('/v1/overview')).length).toBe(2)
  })

  it('续期失败时清空凭据并派发未授权事件', async () => {
    const adapter: AxiosAdapter = async (config) => {
      const url = String(config.url ?? '')
      if (url.includes('/auth/refresh')) {
        throw httpError(config, 401, { error: { code: 1001, message: 'Token refresh failed' } })
      }
      throw httpError(config, 401, { error: { code: 1001, message: 'Unauthorized' } })
    }

    const httpA = await loadHttpA(adapter)
    httpA.setToken('OLD_ACCESS', { user_id: 1, email: 'a@b.c', name: 'a', role: 'owner', tenant_id: 1 }, 'DEAD_REFRESH')

    const events: Event[] = []
    const listener = (e: Event): void => {
      events.push(e)
    }
    window.addEventListener(httpA.UNAUTHORIZED_EVENT, listener)

    await expect(
      httpA.requestA({ url: '/v1/overview', method: 'GET' })
    ).rejects.toThrow(/登录状态已失效/)

    window.removeEventListener(httpA.UNAUTHORIZED_EVENT, listener)

    // 凭据必须清干净，否则刷新页面会带着死令牌进首页
    expect(httpA.getToken()).toBe('')
    expect(httpA.getRefreshToken()).toBe('')
    expect(httpA.getStoredUser()).toBeNull()
    // 必须广播，让 auth store 跳登录页而不是停在错误态
    expect(events.length).toBe(1)
  })

  it('并发 401 只发一次续期请求', async () => {
    let refreshCount = 0
    const adapter: AxiosAdapter = async (config) => {
      const url = String(config.url ?? '')
      if (url.includes('/auth/refresh')) {
        refreshCount += 1
        // 模拟真实网络延迟，让并发请求确实重叠
        await new Promise((r) => setTimeout(r, 30))
        return ok(config, { success: true, access_token: 'NEW_ACCESS', refresh_token: 'NEW_REFRESH' })
      }
      if (String(config.headers?.Authorization ?? '') === 'Bearer NEW_ACCESS') {
        return ok(config, { success: true, data: { ok: true } })
      }
      throw httpError(config, 401, { error: { code: 1001, message: 'Unauthorized' } })
    }

    const httpA = await loadHttpA(adapter)
    httpA.setToken('OLD_ACCESS', { user_id: 1, email: 'a@b.c', name: 'a', role: 'owner', tenant_id: 1 }, 'OLD_REFRESH')

    await Promise.all([
      httpA.requestA({ url: '/v1/overview', method: 'GET' }),
      httpA.requestA({ url: '/v1/spaces', method: 'GET' }),
      httpA.requestA({ url: '/v1/settings/general', method: 'GET' })
    ])

    // refresh_token 是一次性轮换的，并发续期会互相打爆，必须去重
    expect(refreshCount).toBe(1)
  })

  it('登录端点自身 401 不触发续期（避免死循环）', async () => {
    let refreshCount = 0
    const adapter: AxiosAdapter = async (config) => {
      const url = String(config.url ?? '')
      if (url.includes('/auth/refresh')) {
        refreshCount += 1
        return ok(config, { success: true, access_token: 'X', refresh_token: 'Y' })
      }
      // 密码错误 → 401
      throw httpError(config, 401, { success: false, message: 'Invalid email or password' })
    }

    const httpA = await loadHttpA(adapter)
    httpA.setToken('OLD_ACCESS', { user_id: 1, email: 'a@b.c', name: 'a', role: 'owner', tenant_id: 1 }, 'OLD_REFRESH')

    await expect(
      httpA.requestA({ url: '/v1/auth/login', method: 'POST', data: { email: 'a', password: 'b' } })
    ).rejects.toThrow()

    // 登录失败不能去续期，否则会把「密码错了」变成「登录状态失效」
    expect(refreshCount).toBe(0)
  })

  it('没有 refresh_token 时直接清凭据并广播', async () => {
    const adapter: AxiosAdapter = async (config) => {
      throw httpError(config, 401, { error: { code: 1001, message: 'Unauthorized' } })
    }

    const httpA = await loadHttpA(adapter)
    // 只有 access_token（老版本登录留下的），没有 refresh_token
    httpA.setToken('OLD_ACCESS', { user_id: 1, email: 'a@b.c', name: 'a', role: 'owner', tenant_id: 1 })

    const events: Event[] = []
    const listener = (e: Event): void => {
      events.push(e)
    }
    window.addEventListener(httpA.UNAUTHORIZED_EVENT, listener)

    await expect(httpA.requestA({ url: '/v1/overview', method: 'GET' })).rejects.toThrow()

    window.removeEventListener(httpA.UNAUTHORIZED_EVENT, listener)

    expect(httpA.getToken()).toBe('')
    expect(events.length).toBe(1)
  })
})
