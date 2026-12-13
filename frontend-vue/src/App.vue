<script setup lang="ts">
/**
 * 应用根组件。
 *
 * 职责：
 *   1. 内联 SVG sprite（36 个 symbol），供全站 <use href="#i-xxx"/> 引用；
 *   2. 挂载时初始化主题/字体/字号/语言（ui.init()）；
 *   3. 登录态建立后从 A-13 同步一次外观偏好（服务端为唯一真源，
 *      避免「设置里是深色、登录后页面还是上次缓存的浅色」这种不一致）；
 *   4. 登录页不走 AppShell（无侧栏 / 顶栏），其余页面套 AppShell 布局。
 */
import { onMounted, onUnmounted, watch } from 'vue'
import { useRouter } from 'vue-router'
import AppShell from '@/components/AppShell.vue'
import SettingsDialog from '@/views/settings/SettingsDialog.vue'
import { useUiStore, type LanguageMode, type ThemeMode, type FontSize, type FontFamily } from '@/stores/ui'
import { useAuthStore } from '@/stores/auth'
import { getGeneralSettings } from '@/api/settings'
import { refreshTranslations } from '@/i18n/runtime'

const ui = useUiStore()
const auth = useAuthStore()
const router = useRouter()

onMounted(() => {
  ui.init()
  // 首屏挂载后再全量翻译一次（不依赖 MutationObserver 的时序）
  refreshTranslations()
  setTimeout(refreshTranslations, 300)
})

/**
 * 2026-12-09：监听全局未授权事件。
 * httpA / httpB 在「401 且 refresh_token 也续期失败」时会清本地凭据并派发该事件，
 * 这里统一把用户送回登录页 —— 避免页面停在「首页数据加载失败」的错误态里。
 */
let unbindUnauthorized: (() => void) | null = null

onMounted(() => {
  unbindUnauthorized = auth.bindUnauthorizedListener()
})

onUnmounted(() => {
  unbindUnauthorized?.()
  unbindUnauthorized = null
})

watch(
  () => auth.sessionExpired,
  (expired) => {
    if (!expired) return
    const current = router.currentRoute.value
    if (current.path === '/login') return
    void router.replace({ path: '/login', query: { redirect: current.fullPath, expired: '1' } })
  }
)

/** 每个会话只同步一次，避免重复请求。 */
let syncedFromServer = false

watch(
  () => auth.isAuthenticated,
  async (authed) => {
    if (!authed || syncedFromServer) return
    syncedFromServer = true
    try {
      const data = await getGeneralSettings()
      const values = (data as unknown as { values?: Record<string, string> }).values ?? {}

      /**
       * 服务端只用来**补齐本地没有的偏好**，不能覆盖用户在设置里的显式选择。
       *
       * 之前的写法是无条件 `ui.setLanguage(values.language)`：用户在设置里切到
       * English（本地已生效）后，只要会话同步一次服务端值（仍是 zh-CN），语言就被
       * 打回中文 —— 表现为「切了语言，一刷新/一进页面又变回来」，看起来像假功能。
       */
      const hasLocal = (key: string): boolean => {
        try {
          return localStorage.getItem(key) !== null
        } catch {
          return false
        }
      }
      if (values.theme && !hasLocal('kh_theme')) ui.setTheme(values.theme as ThemeMode)
      if (values.font_size && !hasLocal('kh_fontsize')) ui.setFontSize(values.font_size as FontSize)
      if (values.font_family && !hasLocal('kh_fontfamily')) {
        ui.setFontFamily(values.font_family as FontFamily)
      }
      if (values.language && !hasLocal('kh_language')) ui.setLanguage(values.language as LanguageMode)
    } catch {
      // 取不到就沿用本地偏好，不阻断界面
    }
  },
  { immediate: true }
)
</script>

<template>
  <!-- 图标库：与冻结版一致的 36 个 symbol，class 保持 .ico-sprite 使 CSS 生效 -->
<svg class="ico-sprite" xmlns="http://www.w3.org/2000/svg" aria-hidden="true"><defs>
<symbol id="i-home" viewBox="0 0 24 24"><path d="m3 10 9-7 9 7v10a1 1 0 0 1-1 1h-5v-7H9v7H4a1 1 0 0 1-1-1z"/></symbol>
<symbol id="i-chat" viewBox="0 0 24 24"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/></symbol>
<symbol id="i-file" viewBox="0 0 24 24"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><path d="M14 2v6h6"/><path d="M16 13H8M16 17H8"/></symbol>
<symbol id="i-scale" viewBox="0 0 24 24"><path d="M12 3v18M5 21h14M3 8h18M6 8 3 15h6zM18 8l-3 7h6z"/></symbol>
<symbol id="i-folder" viewBox="0 0 24 24"><path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"/></symbol>
<symbol id="i-upload" viewBox="0 0 24 24"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><path d="m17 8-5-5-5 5M12 3v12"/></symbol>
<symbol id="i-search" viewBox="0 0 24 24"><circle cx="11" cy="11" r="7"/><path d="m21 21-4.3-4.3"/></symbol>
<symbol id="i-layers" viewBox="0 0 24 24"><path d="M12 2 2 7l10 5 10-5-10-5zM2 17l10 5 10-5M2 12l10 5 10-5"/></symbol>
<symbol id="i-pen" viewBox="0 0 24 24"><path d="M17 3a2.85 2.85 0 1 1 4 4L7.5 20.5 2 22l1.5-5.5z"/></symbol>
<symbol id="i-globe" viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3c2.5 2.6 4 5.7 4 9s-1.5 6.4-4 9c-2.5-2.6-4-5.7-4-9s1.5-6.4 4-9z"/></symbol>
<symbol id="i-briefcase" viewBox="0 0 24 24"><rect x="2" y="7" width="20" height="14" rx="2"/><path d="M8 7V5a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2M2 13h20"/></symbol>
<symbol id="i-user" viewBox="0 0 24 24"><path d="M20 21v-2a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v2"/><circle cx="12" cy="7" r="4"/></symbol>
<symbol id="i-users" viewBox="0 0 24 24"><path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M22 21v-2a4 4 0 0 0-3-3.87M16 3.13a4 4 0 0 1 0 7.75"/></symbol>
<symbol id="i-sliders" viewBox="0 0 24 24"><path d="M4 6h16M4 12h16M4 18h16"/><circle cx="9" cy="6" r="2" fill="currentColor" stroke="none"/><circle cx="15" cy="12" r="2" fill="currentColor" stroke="none"/><circle cx="8" cy="18" r="2" fill="currentColor" stroke="none"/></symbol>
<symbol id="i-box" viewBox="0 0 24 24"><path d="M21 16V8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16z"/><path d="m3.27 6.96 8.73 5.05 8.73-5.05M12 22.08V12"/></symbol>
<symbol id="i-database" viewBox="0 0 24 24"><ellipse cx="12" cy="5" rx="9" ry="3"/><path d="M3 5v14a9 3 0 0 0 18 0V5M3 12a9 3 0 0 0 18 0"/></symbol>
<symbol id="i-drive" viewBox="0 0 24 24"><path d="M22 12 2 12M5.45 5.11 2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.45-6.89A2 2 0 0 0 16.76 4H7.24a2 2 0 0 0-1.79 1.11z"/></symbol>
<symbol id="i-key" viewBox="0 0 24 24"><circle cx="7.5" cy="15.5" r="5.5"/><path d="m21 2-9.6 9.6M15.5 7.5l3 3L22 7l-3-3"/></symbol>
<symbol id="i-x" viewBox="0 0 24 24"><path d="M18 6 6 18M6 6l12 12"/></symbol>
<symbol id="i-logout" viewBox="0 0 24 24"><path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4M16 17l5-5-5-5M21 12H9"/></symbol>
<symbol id="i-chev" viewBox="0 0 24 24"><path d="m9 18 6-6-6-6"/></symbol>
<symbol id="i-plus" viewBox="0 0 24 24"><path d="M12 5v14M5 12h14"/></symbol>
<symbol id="i-gear" viewBox="0 0 24 24"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06A1.65 1.65 0 0 0 9 4.6a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06A1.65 1.65 0 0 0 19.4 9v.09a1.65 1.65 0 0 0 1.51 1H21a2 2 0 1 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"/></symbol>
<symbol id="i-sun" viewBox="0 0 24 24"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/></symbol>
<symbol id="i-moon" viewBox="0 0 24 24"><path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z"/></symbol>
<symbol id="i-spark" viewBox="0 0 24 24"><path d="M12 3l1.9 5.1L19 10l-5.1 1.9L12 17l-1.9-5.1L5 10l5.1-1.9z"/></symbol>
<symbol id="i-pencil" viewBox="0 0 24 24"><path d="M17 3a2.85 2.85 0 1 1 4 4L7.5 20.5 2 22l1.5-5.5z"/></symbol>
<symbol id="i-activity" viewBox="0 0 24 24"><path d="M22 12h-4l-3 9L9 3l-3 9H2"/></symbol>
<symbol id="i-help" viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M9.5 9a2.5 2.5 0 1 1 4 2c-.9.7-1.5 1.2-1.5 2.5M12 17h.01"/></symbol>
<symbol id="i-eye" viewBox="0 0 24 24"><path d="M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7-10-7-10-7z"/><circle cx="12" cy="12" r="3"/></symbol>
<symbol id="i-eye-off" viewBox="0 0 24 24"><path d="M9.9 4.24A9.8 9.8 0 0 1 12 4c6.5 0 10 7 10 7a18.5 18.5 0 0 1-2.16 2.94"/><path d="M6.61 6.61A18.5 18.5 0 0 0 2 11s3.5 7 10 7a9.7 9.7 0 0 0 5.39-1.61"/><path d="M14.12 14.12A3 3 0 1 1 9.88 9.88"/><path d="m2 2 20 20"/></symbol>
<symbol id="i-copy" viewBox="0 0 24 24"><rect x="9" y="9" width="12" height="12" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></symbol>
<symbol id="i-link" viewBox="0 0 24 24"><path d="M10 13a5 5 0 0 0 7.54.54l3-3a5 5 0 0 0-7.07-7.07l-1.72 1.71"/><path d="M14 11a5 5 0 0 0-7.54-.54l-3 3a5 5 0 0 0 7.07 7.07l1.71-1.71"/></symbol>
<symbol id="i-history" viewBox="0 0 24 24"><path d="M3 3v5h5"/><path d="M3.05 13A9 9 0 1 0 6 5.3L3 8"/><path d="M12 7v5l4 2"/></symbol>
<symbol id="i-play" viewBox="0 0 24 24"><path d="m7 4 13 8-13 8z"/></symbol>
<symbol id="i-check-circle" viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="m8.5 12 2.5 2.5 4.5-5"/></symbol>
</defs></svg>

  <router-view v-slot="{ Component }">
    <!-- 登录页：独立全屏，不套侧栏顶栏 -->
    <template v-if="$route.path === '/login'">
      <component :is="Component" />
    </template>
    <!-- 其余页面：套 AppShell -->
    <AppShell v-else>
      <component :is="Component" />
    </AppShell>
  </router-view>

  <!-- 设置弹层：全局单例，由 ui.settingsOpen 控制显隐 -->
  <SettingsDialog />
</template>
