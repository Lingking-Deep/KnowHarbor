<script setup lang="ts">
/**
 * 应用外壳：细横幅 + 顶栏 + 侧栏 + 主内容区。
 *
 * 结构严格对齐冻结版 KnowHarbor_精简版.html 第 533–620 行：
 *   .strip / .topbar（.top-left + .top-right）/ .shell（.sidebar + .main）
 *
 * 与冻结版的差异（Vue 化）：
 *   - 导航由 data-page + JS 切页改为 router-link + 当前路由高亮；
 *   - 账户菜单展开态用 ref 管理，不再操作 hidden 属性；
 *   - 主题按钮接 ui.setTheme，图标随 resolvedTheme 切换 sun / moon。
 */
import { computed, ref, onMounted, onBeforeUnmount } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useUiStore, type SettingsPanel } from '@/stores/ui'
import { useAuthStore } from '@/stores/auth'
import { t } from '@/i18n'

const route = useRoute()
const router = useRouter()
const ui = useUiStore()
const auth = useAuthStore()

/** 侧栏导航项。path 与 router/index.ts 的路由表一一对应。 */
const navItems = [
  { path: '/home', label: '工作总览', icon: 'i-home' },
  { path: '/contract', label: '智能合同', icon: 'i-file' },
  { path: '/lawsearch', label: '法律检索', icon: 'i-scale' },
  { path: '/draft', label: '文书起草', icon: 'i-pen' },
  { path: '/cases', label: '案件管理', icon: 'i-briefcase' },
  { path: '/collect', label: '知识收集', icon: 'i-upload' },
  { path: '/spaces', label: '知识空间', icon: 'i-folder' },
  { path: '/qa', label: '智能问答', icon: 'i-chat' }
] as const

/** 面包屑文案：优先取路由 meta.title，兜底显示工作总览。 */
const currentTitle = computed<string>(() => {
  const title = route.meta.title
  return typeof title === 'string' && title ? String(t(title)) : t('工作总览')
})

/** 顶部搜索关键词。 */
const keyword = ref<string>('')

/** 头像菜单是否展开。 */
const menuOpen = ref<boolean>(false)

/** 主题按钮图标：浅色态显示 moon（点了回到深色），深色态显示 sun。 */
const themeIcon = computed<string>(() => (ui.resolvedTheme === 'light' ? 'i-moon' : 'i-sun'))

/** 当前用户展示名首字，用于纯 CSS 头像。 */
const avatarInitial = computed<string>(() => auth.avatarInitial)

/** 当前用户展示名。 */
const userName = computed<string>(() => auth.displayName)

/** 切换深色 / 浅色。当前为 system 时，按解析后的实际值取反。 */
function toggleTheme(): void {
  ui.setTheme(ui.resolvedTheme === 'light' ? 'dark' : 'light')
}

/** 顶部搜索回车：跳转法律检索并携带关键词。 */
function submitSearch(): void {
  const q = keyword.value.trim()
  if (!q) return
  void router.push({ path: '/lawsearch', query: { q } })
}

/** 展开 / 收起头像菜单。 */
function toggleMenu(event: MouseEvent): void {
  event.stopPropagation()
  menuOpen.value = !menuOpen.value
}

/** 打开设置面板并定位到指定面板（默认常规设置）。 */
function openSettings(panel: SettingsPanel = 'general'): void {
  menuOpen.value = false
  ui.openSettings(panel)
}

/** 退出登录：清登录态后回登录页。 */
async function handleLogout(): Promise<void> {
  menuOpen.value = false
  await auth.logout()
  void router.push('/login')
}

/**
 * 点击空白处关闭头像菜单。
 * 用 closest 判断是否点在菜单或账户按钮内 —— 两者都不算「空白」。
 */
function handleDocumentClick(event: MouseEvent): void {
  if (!menuOpen.value) return
  const target = event.target as HTMLElement | null
  if (!target) return
  if (target.closest('.avatar-menu') || target.closest('.account-btn')) return
  menuOpen.value = false
}

/** ⌘K / Ctrl+K 聚焦顶部搜索框。 */
function handleKeydown(event: KeyboardEvent): void {
  if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 'k') {
    event.preventDefault()
    const input = document.querySelector<HTMLInputElement>('#topSearch')
    input?.focus()
    input?.select()
  }
}

onMounted(() => {
  document.addEventListener('click', handleDocumentClick)
  window.addEventListener('keydown', handleKeydown)
})

onBeforeUnmount(() => {
  document.removeEventListener('click', handleDocumentClick)
  window.removeEventListener('keydown', handleKeydown)
})
</script>

<template>
  <!-- 顶部细横幅 -->
  <div class="strip">
    <span><b>KnowHarbor 企业版</b> · 知识让工作有据可循</span>
  </div>

  <!-- 顶栏 -->
  <header class="topbar">
    <div class="top-left">
      <div class="crumb">知港 / <em>{{ currentTitle }}</em></div>
      <div class="searchbar">
        <svg><use href="#i-search" /></svg>
        <input
          id="topSearch"
          v-model="keyword"
          :placeholder="t('搜索法规、案例或对话')"
          @keyup.enter="submitSearch"
        />
        <span class="kbd">⌘ K</span>
      </div>
    </div>
    <div class="top-right">
      <div class="workspace"><span class="dotmini"></span>WORKSPACE</div>
      <button
        class="iconbtn"
        :aria-label="ui.resolvedTheme === 'light' ? t('切换到深色主题') : t('切换到浅色主题')"
        @click="toggleTheme"
      >
        <svg><use :href="`#${themeIcon}`" /></svg>
      </button>
    </div>
  </header>

  <!-- 主体：侧栏 + 内容区 -->
  <div class="shell">
    <aside class="sidebar">
      <div class="brand">
        <div class="logo">知</div>
        <div>
          <b>知港 KnowHarbor</b>
          <small>让知识有据可循</small>
        </div>
      </div>

      <nav class="nav" id="mainNav">
        <div class="navlabel">{{ t('工作台') }}</div>
        <button
          v-for="item in navItems"
          :key="item.path"
          :data-page="item.path.replace('/', '')"
          :class="{ active: route.path === item.path }"
          @click="router.push(item.path)"
        >
          <svg><use :href="`#${item.icon}`" /></svg>
          <span class="navtxt">{{ t(item.label) }}</span>
        </button>
      </nav>

      <div class="side-bottom">
        <!-- 账户按钮：点击展开菜单 -->
        <button class="account-btn" :aria-label="t('账户菜单')" @click="toggleMenu">
          <span class="avatar-sm">{{ avatarInitial }}</span>
          <span class="ac-info"><b>{{ userName }}</b></span>
        </button>

        <!-- 头像下拉菜单 -->
        <div v-if="menuOpen" class="avatar-menu">
          <div class="am-head">
            <span class="avatar-sm">{{ avatarInitial }}</span>
            <div><b>{{ userName }}</b></div>
          </div>
          <button class="am-item" @click="openSettings('profile')">
            <svg><use href="#i-user" /></svg>个人资料
          </button>
          <button class="am-item" @click="openSettings('general')">
            <svg><use href="#i-gear" /></svg>{{ t('设置') }}
          </button>
          <div class="am-sep"></div>
          <button class="am-item danger" @click="handleLogout">
            <svg><use href="#i-logout" /></svg>{{ t('退出登录') }}
          </button>
        </div>
      </div>
    </aside>

    <main id="mainScroll" class="main">
      <slot />
    </main>
  </div>
</template>
