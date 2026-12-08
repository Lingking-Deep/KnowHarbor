<script setup lang="ts">
import { t } from '@/i18n'
/**
 * 设置弹层（SETTINGS_FULL_TASK §3）。
 *
 * 结构严格保留冻结版的 `.settings-overlay > .settings-win > (.set-side + .set-main)`
 * 与 8 个 `data-panel`，只把「只读展示」替换成同名区域的可写控件：
 *   general 常规（4 项）      profile 用户信息（改名/头像/改密）
 *   members 成员（邀请/改角色/移除）
 *   defaults 默认配置         models 模型配置（四类 CRUD + 测试）
 *   vector 向量引擎（三段）   parsers 解析引擎（CRUD + 存储）
 *   system 系统设置（含平台 API Key）
 *
 * 5 个重面板拆到 `panels/` 子组件，各自独立拉取并回写，互不阻塞。
 */
import { computed, reactive, ref, watch } from 'vue'
import {
  FONT_STACK_MAP,
  useUiStore,
  type SettingsPanel,
  type ThemeMode,
  type FontSize,
  type LanguageMode,
  type FontFamily
} from '@/stores/ui'
import { useAuthStore } from '@/stores/auth'
import {
  getGeneralSettings,
  getProfile,
  inviteMember,
  createMember,
  listMembers,
  patchProfile,
  listAuditEvents,
  appendAuditEvent,
  removeMember,
  updateGeneralSettings,
  updateMemberRole,
  type MemberItem,
  type MembersPanel,
  type ProfilePanel
} from '@/api/settings'
import type {
  GeneralFontFamily,
  GeneralFontSize,
  GeneralLanguage,
  GeneralOption,
  GeneralSettingsValues,
  GeneralTheme
} from '@/types/contracts'
import DefaultsPanel from './panels/DefaultsPanel.vue'
import ModelsPanel from './panels/ModelsPanel.vue'
import CatalogPanel from './panels/CatalogPanel.vue'
import VectorPanel from './panels/VectorPanel.vue'
import ParsersPanel from './panels/ParsersPanel.vue'
import StoragePanel from './panels/StoragePanel.vue'
import SystemPanel from './panels/SystemPanel.vue'
import KeysPanel from './panels/KeysPanel.vue'

const ui = useUiStore()
const auth = useAuthStore()

/** 保存反馈（短暂显示，避免引入全局 toast）。 */
const savedHint = ref('')
let savedTimer: ReturnType<typeof setTimeout> | null = null
function flashSaved(message: string): void {
  savedHint.value = message
  if (savedTimer) clearTimeout(savedTimer)
  savedTimer = setTimeout(() => {
    savedHint.value = ''
  }, 2600)
}

const settingsState = ref<'idle' | 'loading' | 'ready' | 'error'>('idle')
const settingsError = ref('')

/* ===================================================================== 3.1 */
const generalValues = ref<Partial<GeneralSettingsValues>>({})
const generalOptions = ref<Partial<Record<keyof GeneralSettingsValues, GeneralOption[]>>>({})

/** A-13 未返回时的兜底选项，与后端 GENERAL_OPTIONS 完全一致（不是自造值）。 */
const FALLBACK_OPTIONS: Record<keyof GeneralSettingsValues, GeneralOption[]> = {
  language: [
    { value: 'zh-CN', label: '简体中文' },
    { value: 'en-US', label: 'English' },
    { value: 'system', label: '跟随系统' }
  ],
  theme: [
    { value: 'light', label: '浅色' },
    { value: 'dark', label: '深色' },
    { value: 'system', label: '跟随系统' }
  ],
  font_family: [
    { value: 'system', label: '系统默认' },
    { value: 'microsoft-yahei', label: '微软雅黑' },
    { value: 'pingfang', label: '苹方' }
  ],
  font_size: [
    { value: 'small', label: '小' },
    { value: 'normal', label: '正常' },
    { value: 'large', label: '大' }
  ]
}

function optionsOf(key: keyof GeneralSettingsValues): GeneralOption[] {
  const fromServer = generalOptions.value[key]
  return fromServer && fromServer.length ? fromServer : FALLBACK_OPTIONS[key]
}

const fontPreviewStack = computed<string>(() => FONT_STACK_MAP[ui.fontFamily])

const fontSizeOptions: Array<{ value: FontSize; label: string }> = [
  { value: 'small', label: '小' },
  { value: 'normal', label: '正常' },
  { value: 'large', label: '大' }
]

function onLanguageChange(event: Event): void {
  const mode = (event.target as HTMLSelectElement).value as LanguageMode
  ui.setLanguage(mode)
  void persistGeneral({ language: mode as GeneralLanguage })
}

function onThemeChange(event: Event): void {
  const mode = (event.target as HTMLSelectElement).value as ThemeMode
  ui.setTheme(mode)
  void persistGeneral({ theme: mode as GeneralTheme })
}

function onFontFamilyChange(event: Event): void {
  const family = (event.target as HTMLSelectElement).value as FontFamily
  ui.setFontFamily(family)
  void persistGeneral({ font_family: family as GeneralFontFamily })
}

function onFontSizeChange(value: FontSize): void {
  ui.setFontSize(value)
  void persistGeneral({ font_size: value as GeneralFontSize })
}

async function persistGeneral(patch: {
  language?: GeneralLanguage
  theme?: GeneralTheme
  font_family?: GeneralFontFamily
  font_size?: GeneralFontSize
}): Promise<void> {
  try {
    const data = await updateGeneralSettings(patch)
    const d = data as unknown as { values?: Partial<GeneralSettingsValues> }
    if (d.values) generalValues.value = { ...generalValues.value, ...d.values }
    settingsError.value = ''
    flashSaved('已保存到服务器')
  } catch {
    settingsError.value = '常规设置保存失败（A-14），仅本地生效'
    flashSaved('仅本地生效（A-14 保存失败）')
  }
}

/* ===================================================================== 3.2 */
/* 产品要求（13.docx 第 5 条）：删除「显示名」「头像」两个组件，用户信息只保留只读凭据字段。 */
const profile = ref<ProfilePanel | null>(null)
const profileMsg = ref('')
const profileErr = ref('')

const registrationTime = computed<string>(() => formatTime(profile.value?.user?.created_at))

async function loadProfile(): Promise<void> {
  profile.value = await getProfile()
}

/* -------------------------------------------------------- 修改密码弹窗 */
const pwdOpen = ref(false)
const pwdSubmitting = ref(false)
const pwdError = ref('')
const pwdInfo = ref('')
const pwdDraft = reactive({ current: '', next: '', confirm: '' })
const pwdShow = reactive({ current: false, next: false, confirm: false })

const PWD_FIELDS: Array<{
  key: 'current' | 'next' | 'confirm'
  label: string
  placeholder: string
}> = [
  { key: 'current', label: '当前密码', placeholder: '请输入当前密码' },
  { key: 'next', label: '新密码', placeholder: '请输入新密码（至少 8 位）' },
  { key: 'confirm', label: '确认新密码', placeholder: '再次输入新密码' }
]

function openPwdDialog(): void {
  pwdError.value = ''
  pwdInfo.value = ''
  pwdDraft.current = ''
  pwdDraft.next = ''
  pwdDraft.confirm = ''
  pwdShow.current = false
  pwdShow.next = false
  pwdShow.confirm = false
  pwdOpen.value = true
}

function closePwdDialog(): void {
  pwdOpen.value = false
  pwdSubmitting.value = false
}

/** 校验后走 PATCH /settings/profile（带 old_password + new_password），服务端验旧密码并写新哈希。 */
async function submitPwd(): Promise<void> {
  pwdError.value = ''
  pwdInfo.value = ''
  if (!pwdDraft.current) {
    pwdError.value = '请输入当前密码'
    return
  }
  if (!pwdDraft.next) {
    pwdError.value = '请输入新密码'
    return
  }
  if (pwdDraft.next.length < 8) {
    pwdError.value = '新密码至少 8 位'
    return
  }
  if (pwdDraft.next !== pwdDraft.confirm) {
    pwdError.value = '两次输入的新密码不一致'
    return
  }
  if (pwdDraft.next === pwdDraft.current) {
    pwdError.value = '新密码不能与当前密码相同'
    return
  }
  pwdSubmitting.value = true
  try {
    await patchProfile({ old_password: pwdDraft.current, new_password: pwdDraft.next })
    pwdInfo.value = '密码已更新，请用新密码重新登录（本页登录态在令牌过期前仍有效）。'
    pwdDraft.current = ''
    pwdDraft.next = ''
    pwdDraft.confirm = ''
  } catch (e) {
    pwdError.value = e instanceof Error ? e.message : '修改失败'
  } finally {
    pwdSubmitting.value = false
  }
}

/* ===================================================================== 3.3 */
const members = ref<MembersPanel | null>(null)
const memberTab = ref<'members' | 'invites'>('members')
const memberQuery = ref('')
const memberErr = ref('')
const roleBusy = reactive<Record<string, boolean>>({})

interface MemberRow {
  key: string
  space_name: string
  user_id: string
  name: string
  email: string
  role: string
  status: string
  joined_at: string | null
}

const memberRows = computed<MemberRow[]>(() => {
  const rows: MemberRow[] = []
  for (const group of members.value?.spaces ?? []) {
    for (const m of group.members) {
      rows.push({
        key: `${group.space_id}-${m.user_id}`,
        space_name: group.space_name,
        user_id: m.user_id,
        name: m.name || '—',
        email: m.email || '—',
        role: m.role,
        status: m.status,
        joined_at: m.joined_at
      })
    }
  }
  return rows
})

const filteredRows = computed<MemberRow[]>(() => {
  const q = memberQuery.value.trim().toLowerCase()
  if (!q) return memberRows.value
  return memberRows.value.filter(
    (r) =>
      r.name.toLowerCase().includes(q) ||
      r.email.toLowerCase().includes(q) ||
      r.role.toLowerCase().includes(q) ||
      r.space_name.toLowerCase().includes(q)
  )
})

const roleOptions = computed(() => members.value?.roles ?? [])

function roleLabel(value: string): string {
  const found = roleOptions.value.find((r) => r.value === value)
  if (found) return found.label
  if (value === 'owner') return 'Owner'
  return value
}

async function loadMembers(): Promise<void> {
  memberErr.value = ''
  members.value = await listMembers()
}

async function changeRole(row: MemberRow, event: Event): Promise<void> {
  const role = (event.target as HTMLSelectElement).value
  if (role === row.role) return
  roleBusy[row.user_id] = true
  memberErr.value = ''
  try {
    members.value = await updateMemberRole(row.user_id, role)
    logAudit(`修改成员角色 ${row.email} → ${role}`)
    flashSaved('角色已更新')
  } catch (e) {
    memberErr.value = e instanceof Error ? e.message : '修改角色失败'
    // 失败时把下拉框恢复成服务端值
    ;(event.target as HTMLSelectElement).value = row.role
  } finally {
    roleBusy[row.user_id] = false
  }
}

async function removeRow(row: MemberRow): Promise<void> {
  if (!window.confirm(`确认把「${row.name}」移出当前空间？`)) return
  roleBusy[row.user_id] = true
  memberErr.value = ''
  try {
    members.value = await removeMember(row.user_id)
    logAudit(`移除成员 ${row.email}`)
    flashSaved('成员已移除')
  } catch (e) {
    memberErr.value = e instanceof Error ? e.message : '移除失败'
  } finally {
    roleBusy[row.user_id] = false
  }
}

/* ------------------------------------------------------------ 创建成员弹窗 */
/* 产品要求（12.docx 润色版 Page 2 图4）：新增「创建成员」，且仅 Owner 可见/可用（RBAC）。
   与「邀请成员」的区别：创建会设置初始密码，账号直接 active 可登录。 */
const createMemberOpen = ref(false)
const createMemberSubmitting = ref(false)
const createMemberError = ref('')
const createMemberDraft = reactive<{ email: string; name: string; role: string; password: string }>({
  email: '',
  name: '',
  role: 'contributor',
  password: ''
})

/** 当前登录者是否 Owner（后端仍会二次校验，这里只控制入口可见性）。 */
const isOwner = computed<boolean>(() => (profile.value?.user?.role || '').toLowerCase() === 'owner')

function openCreateMember(): void {
  if (!isOwner.value) return
  createMemberError.value = ''
  createMemberDraft.email = ''
  createMemberDraft.name = ''
  createMemberDraft.role = roleOptions.value[0]?.value ?? 'contributor'
  createMemberDraft.password = ''
  createMemberOpen.value = true
}

async function submitCreateMember(): Promise<void> {
  createMemberError.value = ''
  const email = createMemberDraft.email.trim().toLowerCase()
  if (!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email)) {
    createMemberError.value = '邮箱格式不正确'
    return
  }
  if (createMemberDraft.password.length < 8) {
    createMemberError.value = '初始密码至少 8 位'
    return
  }
  createMemberSubmitting.value = true
  try {
    members.value = await createMember({
      email,
      name: createMemberDraft.name.trim() || undefined,
      role: createMemberDraft.role,
      password: createMemberDraft.password
    })
    createMemberOpen.value = false
    logAudit(`创建成员 ${email}`)
    flashSaved(`已创建成员：${email}`)
  } catch (e) {
    createMemberError.value = e instanceof Error ? e.message : '创建失败'
  } finally {
    createMemberSubmitting.value = false
  }
}

/* ------------------------------------------------------------ 邀请成员弹窗 */
const inviteOpen = ref(false)
const inviteSubmitting = ref(false)
const inviteError = ref('')
const inviteDraft = reactive<{ email: string; role: string }>({ email: '', role: 'contributor' })

function openInvite(): void {
  inviteError.value = ''
  inviteDraft.email = ''
  inviteDraft.role = roleOptions.value[0]?.value ?? 'contributor'
  inviteOpen.value = true
}

async function submitInvite(): Promise<void> {
  inviteError.value = ''
  const email = inviteDraft.email.trim().toLowerCase()
  if (!email) {
    inviteError.value = '请输入邮箱地址'
    return
  }
  if (!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email)) {
    inviteError.value = '邮箱格式不正确'
    return
  }
  inviteSubmitting.value = true
  try {
    members.value = await inviteMember({ email, role: inviteDraft.role })
    logAudit(`邀请成员 ${email}`)
    inviteOpen.value = false
    flashSaved('邀请已创建（对方设置密码前无法登录）')
  } catch (e) {
    inviteError.value = e instanceof Error ? e.message : '邀请失败'
  } finally {
    inviteSubmitting.value = false
  }
}

/* ------------------------------------------------------------ 成员详情 */
const memberDetail = ref<MemberRow | null>(null)

/* ============================================================ 审计日志（本地） */
const AUDIT_KEY = 'kh_member_audit'
interface AuditEntry {
  time: string
  action: string
  operator: string
  demo: boolean
}
// 不再使用写死的种子记录：审计日志改为读写后端 overlay_audit_events 表，
// 空表就如实显示「暂无记录」，不摆假数据。
const auditEntries = ref<AuditEntry[]>([])
const auditOpen = ref(false)
const operatorName = computed<string>(() => String(auth.user?.name || auth.user?.email || 'admin'))

async function loadAudit(): Promise<void> {
  try {
    const data = await listAuditEvents()
    auditEntries.value = (data.items ?? []).map((e) => ({
      time: (e.created_at || '').replace('T', ' ').slice(0, 16),
      action: e.action,
      operator: e.actor || '—',
      demo: false
    }))
  } catch {
    auditEntries.value = []
  }
}

function logAudit(action: string): void {
  // 写后端真表（失败不阻断业务动作），成功后重读列表
  void appendAuditEvent({ action, target_type: 'member', target_id: operatorName.value })
    .then(() => loadAudit())
    .catch(() => {})
}

/* ============================================================ 加载编排 */
async function loadSettings(): Promise<void> {
  if (settingsState.value === 'loading') return
  settingsState.value = 'loading'
  settingsError.value = ''
  const failures: string[] = []

  await Promise.all([
    getGeneralSettings()
      .then((data) => {
        const d = data as unknown as {
          values?: Partial<GeneralSettingsValues>
          options?: Partial<Record<keyof GeneralSettingsValues, GeneralOption[]>>
        }
        generalValues.value = d.values ?? {}
        generalOptions.value = d.options ?? {}
        const v = d.values ?? {}
        if (v.theme) ui.setTheme(v.theme as ThemeMode)
        if (v.font_size) ui.setFontSize(v.font_size as FontSize)
        if (v.font_family) ui.setFontFamily(v.font_family as FontFamily)
        // 服务端只补齐「本地没有」的偏好，不能覆盖用户在设置里的显式选择。
        // 否则：切到 English 之后一打开设置面板就被打回 zh-CN（实测踩到过）。
        const hasLocal = (key: string): boolean => {
          try {
            return localStorage.getItem(key) !== null
          } catch {
            return false
          }
        }
        if (v.language && !hasLocal('kh_language')) ui.setLanguage(v.language as LanguageMode)
      })
      .catch(() => failures.push('常规设置')),
    loadProfile().catch(() => failures.push('用户信息')),
    loadMembers().catch(() => failures.push('成员管理'))
  ])

  if (failures.length) {
    settingsError.value = `未能加载：${failures.join('、')}`
    settingsState.value = 'error'
  } else {
    settingsState.value = 'ready'
  }
}

watch(
  () => ui.settingsOpen,
  (open) => {
    if (open && settingsState.value === 'idle') void loadSettings()
  },
  { immediate: true }
)

watch(
  () => ui.settingsPanel,
  (panel) => {
    if (panel !== 'general' && settingsState.value === 'error') void loadSettings()
  }
)

/** 侧栏导航分组。文案与冻结版一致。 */
const navGroups: Array<{
  group: string
  items: Array<{ panel: SettingsPanel; label: string; icon: string }>
}> = [
  {
    group: '账户',
    items: [
      { panel: 'general', label: '常规设置', icon: 'i-sliders' },
      { panel: 'profile', label: '用户信息', icon: 'i-user' }
    ]
  },
  {
    group: '空间',
    items: [
      { panel: 'members', label: '成员管理', icon: 'i-users' },
      { panel: 'defaults', label: '默认配置', icon: 'i-sliders' }
    ]
  },
  {
    group: '模型',
    items: [
      { panel: 'models', label: '模型管理', icon: 'i-box' },
      { panel: 'catalog', label: '模型目录', icon: 'i-layers' },
      { panel: 'vector', label: '向量数据库引擎', icon: 'i-database' },
      { panel: 'parsers', label: '解析引擎', icon: 'i-file' },
      { panel: 'storage', label: '存储引擎', icon: 'i-drive' }
    ]
  },
  {
    group: '系统管理',
    items: [
      { panel: 'system', label: '系统设置', icon: 'i-gear' },
      { panel: 'keys', label: '平台 API Key', icon: 'i-key' }
    ]
  }
]

function selectPanel(panel: SettingsPanel): void {
  ui.setSettingsPanel(panel)
}

function close(): void {
  ui.closeSettings()
}

/** 统一的友好时间格式（失败原样返回）。 */
function formatTime(raw: string | null | undefined): string {
  if (!raw) return '—'
  const date = new Date(raw)
  if (Number.isNaN(date.getTime())) return String(raw)
  const pad = (n: number): string => String(n).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`
}

function memberStatusLabel(status: string): string {
  if (status === 'active') return '正常'
  if (status === 'invited') return '待接受'
  return status || '—'
}
</script>

<template>
  <div v-if="ui.settingsOpen" class="settings-overlay" @click.self="close">
    <div class="settings-win">
      <!-- 左：设置导航 -->
      <aside class="set-side">
        <div class="set-side-head">
          <span class="bd"></span>
          <h3>{{ t("设置") }}</h3>
        </div>

        <nav class="set-nav" id="setNav">
          <div v-for="group in navGroups" :key="group.group" class="set-group">
            <p>{{ t(group.group) }}</p>
            <button
              v-for="item in group.items"
              :key="item.panel"
              :data-panel="item.panel"
              :class="{ active: ui.settingsPanel === item.panel }"
              @click="selectPanel(item.panel)"
            >
              <svg class="ico"><use :href="`#${item.icon}`" /></svg>
              <span>{{ t(item.label) }}</span>
            </button>
          </div>
        </nav>

        <div class="set-side-foot">
          <span class="dot"></span>
          <span>KnowHarbor v1.0.0 · 原型演示</span>
        </div>
      </aside>

      <!-- 右：面板内容 -->
      <main class="set-main">
        <button class="iconbtn set-close" aria-label="关闭设置" @click="close">
          <svg class="ico"><use href="#i-x" /></svg>
        </button>

        <div class="set-scroll">
          <div v-if="savedHint" class="save-hint">{{ savedHint }}</div>
          <p v-if="settingsError" class="pwd-msg err">{{ settingsError }}</p>

          <!-- ============ 常规设置 ============ -->
          <section
            class="set-panel"
            :class="{ active: ui.settingsPanel === 'general' }"
            data-panel="general"
          >
            <h2>{{ t("常规设置") }}</h2>
            <p class="sub">{{ t("配置语言、外观等基础选项，四项均写入后端，切换后立即生效并落库。") }}</p>

            <div class="set-list">
              <div class="set-row">
                <div>
                  <div class="lt">{{ t("语言") }}</div>
                  <div class="ld">{{ t("选择界面显示语言") }}</div>
                </div>
                <div class="ctl">
                  <select :value="ui.language" @change="onLanguageChange">
                    <option v-for="opt in optionsOf('language')" :key="opt.value" :value="opt.value">
                      {{ t(opt.label) }}
                    </option>
                  </select>
                </div>
              </div>

              <div class="set-row">
                <div>
                  <div class="lt">{{ t("主题模式") }}</div>
                  <div class="ld">{{ t("选择界面主题，切换后整个界面（含本弹窗）立即生效") }}</div>
                </div>
                <div class="ctl">
                  <select :value="ui.theme" @change="onThemeChange">
                    <option v-for="opt in optionsOf('theme')" :key="opt.value" :value="opt.value">
                      {{ t(opt.label) }}
                    </option>
                  </select>
                </div>
              </div>

              <div class="set-row">
                <div>
                  <div class="lt">{{ t("界面字体") }}</div>
                  <div class="ld">{{ t("用于菜单、正文、按钮等界面文字") }}</div>
                </div>
                <div class="ctl col">
                  <select :value="ui.fontFamily" @change="onFontFamilyChange">
                    <option v-for="opt in optionsOf('font_family')" :key="opt.value" :value="opt.value">
                      {{ t(opt.label) }}
                    </option>
                  </select>
                  <div class="preview font-preview" :style="{ fontFamily: fontPreviewStack }">
                    示例 Sample 字体 — Aa Gg Oo 0123
                  </div>
                </div>
              </div>

              <div class="set-row">
                <div>
                  <div class="lt">{{ t("字体大小") }}</div>
                  <div class="ld">{{ t("整体缩放界面，切换后立即生效") }}</div>
                </div>
                <div class="ctl">
                  <div class="segmented">
                    <button
                      v-for="opt in fontSizeOptions"
                      :key="opt.value"
                      :class="{ active: ui.fontSize === opt.value }"
                      @click="onFontSizeChange(opt.value)"
                    >
                      {{ t(opt.label) }}
                    </button>
                  </div>
                </div>
              </div>
            </div>

          </section>

          <!-- ============ 用户信息 ============ -->
          <section
            class="set-panel"
            :class="{ active: ui.settingsPanel === 'profile' }"
            data-panel="profile"
          >
            <h2>{{ t("用户信息") }}</h2>
            <p class="sub">{{ t("修改显示名与头像，或用当前密码验证后修改登录密码。") }}</p>

            <p v-if="profileMsg" class="pwd-msg ok">{{ profileMsg }}</p>
            <p v-if="profileErr" class="pwd-msg err">{{ profileErr }}</p>

            <div class="set-list">
              <div class="set-row">
                <div>
                  <div class="lt">用户 ID</div>
                  <div class="ld">您的唯一用户标识（只读）</div>
                </div>
                <div class="ctl">
                  <span class="value">{{ profile?.user?.user_id || '—' }}</span>
                </div>
              </div>
              <!-- 产品要求（12.docx 润色版 Page 1 图2）：用户名是登录凭据，改为只读展示，屏蔽修改入口 -->
              <div class="set-row">
                <div>
                  <div class="lt">用户名</div>
                  <div class="ld">您的登录用户名（只读，不可修改）</div>
                </div>
                <div class="ctl">
                  <span class="value">{{ profile?.user?.name || '—' }}</span>
                </div>
              </div>
              <div class="set-row">
                <div>
                  <div class="lt">邮箱</div>
                  <div class="ld">登录邮箱（只读）</div>
                </div>
                <div class="ctl">
                  <span class="value">{{ profile?.user?.email || '—' }}</span>
                </div>
              </div>
              <div class="set-row">
                <div>
                  <div class="lt">注册时间</div>
                  <div class="ld">账户创建时间</div>
                </div>
                <div class="ctl">
                  <span class="value">{{ registrationTime }}</span>
                </div>
              </div>
              <div class="set-row">
                <div>
                  <div class="lt">修改密码</div>
                  <div class="ld">需验证当前密码；服务端写入 bcrypt 哈希，不存明文</div>
                </div>
                <div class="ctl">
                  <div class="pwd-cell">
                    <span class="pwd-dots">••••••••</span>
                    <button class="iconbtn" aria-label="修改密码" title="修改密码" @click="openPwdDialog">
                      <svg class="ico"><use href="#i-pencil" /></svg>
                    </button>
                  </div>
                </div>
              </div>
            </div>
          </section>

          <!-- ============ 成员管理 ============ -->
          <section
            class="set-panel"
            :class="{ active: ui.settingsPanel === 'members' }"
            data-panel="members"
          >
            <h2>{{ t("成员管理") }}</h2>
            <p class="sub">{{ t("邀请成员、调整角色、移除成员。仅 Owner / 管理员可操作。") }}</p>

            <div class="set-head-actions">
              <button class="btn ghost sm" @click="auditOpen = true; loadAudit()">{{ t("审计日志") }}</button>
              <button class="btn light sm" :disabled="!members?.can_manage" @click="openInvite">{{ t("邀请成员") }}</button>
              <!-- RBAC：仅 Owner 可见（后端 /members/create 亦只接受 owner，双重校验） -->
              <button v-if="isOwner" class="btn sm" @click="openCreateMember">{{ t("＋ 创建成员") }}</button>
            </div>

            <p v-if="memberErr" class="pwd-msg err">{{ memberErr }}</p>

            <div class="tabs member-tabs" style="margin-top: 22px">
              <button :class="{ active: memberTab === 'members' }" @click="memberTab = 'members'">
                空间成员 <span class="badge">{{ members?.total ?? 0 }}</span>
              </button>
              <button :class="{ active: memberTab === 'invites' }" @click="memberTab = 'invites'">
                待接受的邀请 <span class="badge">{{ members?.invitations?.length ?? 0 }}</span>
              </button>
            </div>

            <!-- 页签 1：空间成员 -->
            <div v-if="memberTab === 'members'" class="set-tabpane active">
              <div class="toolrow" style="margin: 14px 0 10px">
                <div class="left">
                  <div class="set-search">
                    <svg><use href="#i-search" /></svg>
                    <input v-model="memberQuery" placeholder="按姓名或邮箱搜索" />
                  </div>
                  <button v-if="memberQuery" class="btn ghost sm" @click="memberQuery = ''">清空</button>
                </div>
                <span class="muted" style="font-size: 12px">
                  共 {{ members?.total ?? 0 }} 位成员 / {{ members?.spaces?.length ?? 0 }} 个空间
                </span>
              </div>

              <div class="card table-wrap" style="padding: 0">
                <table>
                  <thead>
                    <tr>
                      <th>成员</th>
                      <th>空间</th>
                      <th style="width: 190px">角色</th>
                      <th style="width: 90px">状态</th>
                      <th style="width: 130px">操作</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr v-for="row in filteredRows" :key="row.key">
                      <td>
                        <b>{{ row.name }}</b>
                        <div class="muted">{{ row.email }}</div>
                      </td>
                      <td>{{ row.space_name }}</td>
                      <td>
                        <select
                          v-if="row.role !== 'owner'"
                          class="field mb-role"
                          :value="row.role"
                          :disabled="!members?.can_manage || !!roleBusy[row.user_id]"
                          @change="changeRole(row, $event)"
                        >
                          <option v-for="opt in roleOptions" :key="opt.value" :value="opt.value">
                            {{ t(opt.label) }}
                          </option>
                        </select>
                        <span v-else class="pill ok">owner</span>
                      </td>
                      <td>
                        <span :class="['pill', row.status === 'active' ? 'ok' : 'warn']">
                          {{ memberStatusLabel(row.status) }}
                        </span>
                      </td>
                      <td>
                        <div class="mb-actions">
                          <span class="mini-link" @click="memberDetail = row">查看</span>
                          <span
                            v-if="row.user_id !== members?.self_user_id"
                            class="mini-link mb-danger"
                            @click="removeRow(row)"
                            >移除</span
                          >
                          <span v-else class="muted">（自己）</span>
                        </div>
                      </td>
                    </tr>
                  </tbody>
                </table>
                <div v-if="!filteredRows.length" class="empty-state" style="border: 0; padding: 26px 10px">
                  <h4>没有匹配的成员</h4>
                  <p>换个关键词，或点「清空」看全部成员。</p>
                </div>
              </div>

            </div>

            <!-- 页签 2：待接受的邀请 -->
            <div v-else class="set-tabpane active">
              <div class="toolrow" style="margin: 14px 0 10px">
                <div class="left">
                  <button class="btn light sm" :disabled="!members?.can_manage" @click="openInvite">邀请成员</button>
                </div>
              </div>

              <div v-if="members?.invitations?.length" class="card table-wrap" style="padding: 0">
                <table>
                  <thead>
                    <tr>
                      <th>邮箱</th>
                      <th>角色</th>
                      <th>发出时间</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr v-for="inv in members.invitations" :key="inv.email">
                      <td>{{ inv.email }}</td>
                      <td>{{ roleLabel(inv.role) }}</td>
                      <td>{{ formatTime(inv.created_at) }}</td>
                    </tr>
                  </tbody>
                </table>
              </div>

              <div v-else class="empty-state">
                <div class="es-ico"><svg><use href="#i-user" /></svg></div>
                <h4>暂无待接受的邀请</h4>
                <p>邀请后账号以「待接受」状态进入成员列表，对方设置密码前无法登录。</p>
              </div>
            </div>
          </section>

          <!-- ============ 默认配置 ============ -->
          <section
            class="set-panel"
            :class="{ active: ui.settingsPanel === 'defaults' }"
            data-panel="defaults"
          >
            <DefaultsPanel />
          </section>

          <!-- ============ 模型管理 ============ -->
          <section
            class="set-panel"
            :class="{ active: ui.settingsPanel === 'models' }"
            data-panel="models"
          >
            <ModelsPanel />
          </section>

          <!-- ============ 模型目录 ============ -->
          <section
            class="set-panel"
            :class="{ active: ui.settingsPanel === 'catalog' }"
            data-panel="catalog"
          >
            <CatalogPanel />
          </section>

          <!-- ============ 向量数据库引擎 ============ -->
          <section
            class="set-panel"
            :class="{ active: ui.settingsPanel === 'vector' }"
            data-panel="vector"
          >
            <VectorPanel />
          </section>

          <!-- ============ 解析引擎 ============ -->
          <section
            class="set-panel"
            :class="{ active: ui.settingsPanel === 'parsers' }"
            data-panel="parsers"
          >
            <ParsersPanel />
          </section>

          <!-- ============ 存储引擎 ============ -->
          <section
            class="set-panel"
            :class="{ active: ui.settingsPanel === 'storage' }"
            data-panel="storage"
          >
            <StoragePanel />
          </section>

          <!-- ============ 系统设置 ============ -->
          <section
            class="set-panel"
            :class="{ active: ui.settingsPanel === 'system' }"
            data-panel="system"
          >
            <SystemPanel />
          </section>

          <!-- ============ 平台 API Key ============ -->
          <section
            class="set-panel"
            :class="{ active: ui.settingsPanel === 'keys' }"
            data-panel="keys"
          >
            <KeysPanel />
          </section>
        </div>
      </main>
    </div>
  </div>

  <!-- ============ 修改密码弹窗 ============ -->
  <div v-if="pwdOpen" class="modal-mask" @click.self="closePwdDialog">
    <div class="modal-box" role="dialog" aria-modal="true" aria-label="修改密码">
      <div class="modal-head">
        <div>
          <h3>修改密码</h3>
          <p>需验证当前密码；服务端只存 bcrypt 哈希</p>
        </div>
        <span class="x" @click="closePwdDialog">
          <svg class="ico"><use href="#i-x" /></svg>
        </span>
      </div>

      <div class="modal-body">
        <div v-for="item in PWD_FIELDS" :key="item.key" class="pwd-field">
          <label :for="`pwd-${item.key}`">{{ t(item.label) }} <span class="req">*</span></label>
          <div class="pwd-input">
            <input
              :id="`pwd-${item.key}`"
              v-model="pwdDraft[item.key]"
              :type="pwdShow[item.key] ? 'text' : 'password'"
              :placeholder="item.placeholder"
              autocomplete="new-password"
              @keyup.enter="submitPwd"
            />
            <button
              type="button"
              class="eye"
              :aria-label="pwdShow[item.key] ? '隐藏密码' : '显示密码'"
              @click="pwdShow[item.key] = !pwdShow[item.key]"
            >
              <svg class="ico"><use :href="pwdShow[item.key] ? '#i-eye-off' : '#i-eye'" /></svg>
            </button>
          </div>
        </div>

        <p v-if="pwdError" class="pwd-msg err">{{ pwdError }}</p>
        <p v-if="pwdInfo" class="pwd-msg ok">{{ pwdInfo }}</p>
      </div>

      <div class="modal-foot">
        <button class="btn ghost" @click="closePwdDialog">取消</button>
        <button class="btn" :disabled="pwdSubmitting" @click="submitPwd">
          {{ pwdSubmitting ? '提交中…' : '更新密码' }}
        </button>
      </div>
    </div>
  </div>

  <!-- ============ 成员审计日志 ============ -->
  <div v-if="auditOpen" class="modal-mask" @click.self="auditOpen = false">
    <div class="modal-box wide" role="dialog" aria-modal="true" aria-label="成员审计日志">
      <div class="modal-head">
        <div>
          <h3>成员审计日志</h3>
          <p>前 3 条为演示样例，其余为本次浏览器内真实操作</p>
        </div>
        <span class="x" @click="auditOpen = false"><svg class="ico"><use href="#i-x" /></svg></span>
      </div>
      <div class="modal-body">
        <div class="modal-tip">
          <span>ⓘ</span>
          <div>
            真实操作来自当前浏览器会话（邀请 / 改角色 / 移除等），存于本地；带「演示」标签的 3 条为原型样例。
          </div>
        </div>
        <div class="card table-wrap" style="padding: 0">
          <table>
            <thead>
              <tr>
                <th>时间</th>
                <th>操作</th>
                <th>操作人</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(entry, i) in auditEntries" :key="i">
                <td>{{ entry.time }}</td>
                <td>
                  {{ entry.action }}
                  <span v-if="entry.demo" class="badge">演示</span>
                </td>
                <td>{{ entry.operator }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
      <div class="modal-foot">
        <button class="btn ghost" @click="auditOpen = false">关闭</button>
      </div>
    </div>
  </div>

  <!-- ============ 创建成员（仅 Owner） ============ -->
  <div v-if="createMemberOpen" class="modal-mask" @click.self="createMemberOpen = false">
    <div class="modal-box" role="dialog" aria-modal="true" aria-label="创建成员">
      <div class="modal-head">
        <div>
          <h3>创建成员</h3>
          <p>设置初始密码后账号立即可用（状态：正常）</p>
        </div>
        <span class="x" @click="createMemberOpen = false"><svg class="ico"><use href="#i-x" /></svg></span>
      </div>
      <div class="modal-body">
        <div class="pwd-field">
          <label for="cm-email">邮箱地址 <span class="req">*</span></label>
          <input id="cm-email" v-model="createMemberDraft.email" class="field" type="text" placeholder="name@company.com" />
          <p class="pwd-msg">若该邮箱已存在账号，请改用「邀请成员」。</p>
        </div>
        <div class="pwd-field">
          <label for="cm-name">显示名</label>
          <input id="cm-name" v-model="createMemberDraft.name" class="field" type="text" placeholder="留空则取邮箱前缀" />
        </div>
        <div class="pwd-field">
          <label for="cm-role">角色</label>
          <select id="cm-role" v-model="createMemberDraft.role" class="field">
            <option v-for="opt in roleOptions" :key="opt.value" :value="opt.value">{{ t(opt.label) }}</option>
          </select>
        </div>
        <div class="pwd-field">
          <label for="cm-pwd">初始密码 <span class="req">*</span></label>
          <input id="cm-pwd" v-model="createMemberDraft.password" class="field" type="password" placeholder="至少 8 位" />
        </div>
        <p v-if="createMemberError" class="pwd-msg err">{{ createMemberError }}</p>
      </div>
      <div class="modal-foot">
        <button class="btn ghost" @click="createMemberOpen = false">取消</button>
        <button class="btn" :disabled="createMemberSubmitting" @click="submitCreateMember">
          {{ createMemberSubmitting ? '创建中…' : '创建成员' }}
        </button>
      </div>
    </div>
  </div>

  <!-- ============ 邀请成员 ============ -->
  <div v-if="inviteOpen" class="modal-mask" @click.self="inviteOpen = false">
    <div class="modal-box" role="dialog" aria-modal="true" aria-label="邀请成员">
      <div class="modal-head">
        <div>
          <h3>邀请成员</h3>
          <p>邀请后立即出现在成员列表（状态：待接受）</p>
        </div>
        <span class="x" @click="inviteOpen = false"><svg class="ico"><use href="#i-x" /></svg></span>
      </div>
      <div class="modal-body">
        <div class="pwd-field">
          <label for="invite-email">邮箱地址 <span class="req">*</span></label>
          <input
            id="invite-email"
            v-model="inviteDraft.email"
            class="field"
            type="text"
            placeholder="name@company.com"
          />
          <p class="pwd-msg">本部署未接邮件服务，邀请即建号；对方在设置密码前无法登录。</p>
        </div>

        <div class="pwd-field">
          <label for="invite-role">角色</label>
          <select id="invite-role" v-model="inviteDraft.role" class="field">
            <option v-for="opt in roleOptions" :key="opt.value" :value="opt.value">{{ t(opt.label) }}</option>
          </select>
        </div>

        <p v-if="inviteError" class="pwd-msg err">{{ inviteError }}</p>
      </div>
      <div class="modal-foot">
        <button class="btn ghost" @click="inviteOpen = false">取消</button>
        <button class="btn" :disabled="inviteSubmitting" @click="submitInvite">
          {{ inviteSubmitting ? '提交中…' : '发送邀请' }}
        </button>
      </div>
    </div>
  </div>

  <!-- ============ 成员详情 ============ -->
  <div v-if="memberDetail" class="modal-mask" @click.self="memberDetail = null">
    <div class="modal-box" role="dialog" aria-modal="true" aria-label="成员详情">
      <div class="modal-head">
        <div>
          <h3>成员详情</h3>
          <p>{{ memberDetail.space_name }}</p>
        </div>
        <span class="x" @click="memberDetail = null"><svg class="ico"><use href="#i-x" /></svg></span>
      </div>
      <div class="modal-body">
        <div class="set-list">
          <div class="set-row">
            <div><div class="lt">用户 ID</div></div>
            <div class="ctl"><span class="value">{{ memberDetail.user_id }}</span></div>
          </div>
          <div class="set-row">
            <div><div class="lt">姓名</div></div>
            <div class="ctl"><span class="value">{{ memberDetail.name }}</span></div>
          </div>
          <div class="set-row">
            <div><div class="lt">邮箱</div></div>
            <div class="ctl"><span class="value">{{ memberDetail.email }}</span></div>
          </div>
          <div class="set-row">
            <div><div class="lt">角色</div></div>
            <div class="ctl"><span class="value">{{ roleLabel(memberDetail.role) }}</span></div>
          </div>
          <div class="set-row">
            <div><div class="lt">状态</div></div>
            <div class="ctl"><span class="value">{{ memberStatusLabel(memberDetail.status) }}</span></div>
          </div>
          <div class="set-row">
            <div><div class="lt">加入时间</div></div>
            <div class="ctl"><span class="value">{{ formatTime(memberDetail.joined_at) }}</span></div>
          </div>
        </div>
      </div>
      <div class="modal-foot">
        <button class="btn ghost" @click="memberDetail = null">关闭</button>
      </div>
    </div>
  </div>
</template>

<style scoped>
.mb-role {
  width: 100%;
  padding: 5px 8px;
  font-size: calc(12.5px + var(--fs, 0px));
}
.mb-actions {
  display: flex;
  gap: 10px;
  align-items: center;
}
.mb-danger {
  color: var(--danger);
}
.pf-swatches {
  display: flex;
  gap: 6px;
  align-items: center;
  flex-wrap: wrap;
  margin-top: 6px;
}
.pf-swatch {
  width: 20px;
  height: 20px;
  border-radius: 50%;
  border: 2px solid transparent;
  box-shadow: 0 0 0 1px var(--border2);
}
.pf-swatch.active {
  border-color: var(--text);
}
</style>
