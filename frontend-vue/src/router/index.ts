import { createRouter, createWebHistory } from 'vue-router'
import { useAuthStore } from '@/stores/auth'

import { refreshTranslations } from '@/i18n/runtime'

const router = createRouter({
  history: createWebHistory(),
  routes: [
    { path: '/login', name: 'login', component: () => import('@/views/LoginView.vue'), meta: { requiresAuth: false } },
    { path: '/', redirect: '/home' },
    { path: '/home', name: 'home', component: () => import('@/views/HomeView.vue'), meta: { requiresAuth: true, title: '工作总览' } },
    { path: '/contract', name: 'contract', component: () => import('@/views/ContractView.vue'), meta: { requiresAuth: true, title: '智能合同' } },
    { path: '/lawsearch', name: 'lawsearch', component: () => import('@/views/LawsearchView.vue'), meta: { requiresAuth: true, title: '法律检索' } },
    { path: '/draft', name: 'draft', component: () => import('@/views/DraftView.vue'), meta: { requiresAuth: true, title: '文书起草' } },
    { path: '/cases', name: 'cases', component: () => import('@/views/CasesView.vue'), meta: { requiresAuth: true, title: '案件管理' } },
    { path: '/collect', name: 'collect', component: () => import('@/views/CollectView.vue'), meta: { requiresAuth: true, title: '知识收集' } },
    { path: '/spaces', name: 'spaces', component: () => import('@/views/SpacesView.vue'), meta: { requiresAuth: true, title: '知识空间' } },
    { path: '/spaces/:id', name: 'space-detail', component: () => import('@/views/SpaceDetailView.vue'), meta: { requiresAuth: true, title: '空间详情' } },
    { path: '/qa', name: 'qa', component: () => import('@/views/QaView.vue'), meta: { requiresAuth: true, title: '智能问答' } }
  ]
})

// 登录守卫 + 刷新不掉线：bootstrap() 用本地 token 静默校验 A03
router.beforeEach(async (to) => {
  const auth = useAuthStore()   // 必须在回调内调用，Pinia 在 app.use 之后才可用
  if (!auth.bootstrapped) {
    await auth.bootstrap()
  }
  if (to.meta.requiresAuth && !auth.isAuthenticated) {
    return { path: '/login', query: { redirect: to.fullPath } }
  }
  if (to.path === '/login' && auth.isAuthenticated) {
    return { path: '/home' }
  }
  return true
})

router.afterEach((to) => {
  const title = to.meta.title as string | undefined
  document.title = title ? `${title} · 知港 KnowHarbor` : '知港 KnowHarbor'
})

/** 每次切页后刷新翻译：新页面 DOM 刚渲染完，直接翻一遍最稳。 */
router.afterEach(() => {
  setTimeout(refreshTranslations, 0)
  setTimeout(refreshTranslations, 260)
})

export default router
