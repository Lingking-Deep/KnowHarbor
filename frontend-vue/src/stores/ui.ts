/**
 * UI 偏好 Store。
 *
 * 负责四类外观偏好，全部持久化到 localStorage，并在 App 挂载时通过 init() 恢复：
 *   1. 语言（zh-CN / en-US / system）—— 写入 `<html lang>`，影响排版回退与无障碍朗读；
 *   2. 主题模式（深色 / 浅色 / 跟随系统）—— 给 body 切 `.light` class；
 *   3. 界面字体族（系统默认 / 微软雅黑 / 苹方）—— 改写 `--font` 变量；
 *   4. 字号档位（小 / 正常 / 大）—— 改写 `--fs` 变量。
 *
 * 主题与字号沿用冻结版机制：
 *   - 浅色主题全部写在 `body.light` 选择器下（theme.css），只需切类名；
 *   - 所有字号写作 calc(14px + var(--fs,0px))，改一个变量即全局缩放。
 * 字体同理：body 用 `font: 14px/1.6 var(--font)`，改 `--font` 即全局换字体，
 * 不必逐条改样式。
 */
import { defineStore } from 'pinia'
import { setLocale } from '@/i18n'
import { refreshTranslations } from '@/i18n/runtime'

export type ThemeMode = 'dark' | 'light' | 'system'
export type FontSize = 'small' | 'normal' | 'large'
export type LanguageMode = 'zh-CN' | 'en-US' | 'system'
export type FontFamily = 'system' | 'microsoft-yahei' | 'pingfang'

const THEME_KEY = 'kh_theme'
const FS_KEY = 'kh_fontsize'
const LANG_KEY = 'kh_language'
const FONT_KEY = 'kh_fontfamily'

/** 字号档位到 --fs 变量的映射。 */
const FS_MAP: Record<FontSize, string> = {
  small: '-1px',
  normal: '0px',
  large: '2px'
}

/**
 * 字体族到 CSS font-family 栈的映射。
 * system 与 theme.css 的 `--font` 原始值逐字一致，保证「系统默认」不改变现状。
 */
export const FONT_STACK_MAP: Record<FontFamily, string> = {
  system: '"Segoe UI","PingFang SC","Microsoft YaHei",system-ui,-apple-system,sans-serif',
  'microsoft-yahei':
    '"Microsoft YaHei","微软雅黑","PingFang SC","Segoe UI",system-ui,-apple-system,sans-serif',
  pingfang: '"PingFang SC","苹方","Microsoft YaHei","Segoe UI",system-ui,-apple-system,sans-serif'
}

/** 系统深色模式媒体查询。 */
const LIGHT_MEDIA = '(prefers-color-scheme: light)'

/** 安全读 localStorage。 */
function readTheme(): ThemeMode {
  try {
    const raw = localStorage.getItem(THEME_KEY)
    if (raw === 'dark' || raw === 'light' || raw === 'system') return raw
  } catch {
    // 忽略：隐私模式降级为默认值
  }
  return 'dark'
}

function readFontSize(): FontSize {
  try {
    const raw = localStorage.getItem(FS_KEY)
    if (raw === 'small' || raw === 'normal' || raw === 'large') return raw
  } catch {
    // 忽略
  }
  return 'normal'
}

function readLanguage(): LanguageMode {
  try {
    const raw = localStorage.getItem(LANG_KEY)
    if (raw === 'zh-CN' || raw === 'en-US' || raw === 'system') return raw
  } catch {
    // 忽略
  }
  return 'zh-CN'
}

function readFontFamily(): FontFamily {
  try {
    const raw = localStorage.getItem(FONT_KEY)
    if (raw === 'system' || raw === 'microsoft-yahei' || raw === 'pingfang') return raw
  } catch {
    // 忽略
  }
  return 'system'
}

/** 系统主题监听句柄，用于避免重复注册。 */
let mediaQuery: MediaQueryList | null = null
let mediaListener: ((event: MediaQueryListEvent) => void) | null = null

/** 设置弹层面板标识，与冻结版 #setNav 的 data-panel 一一对应。 */
export type SettingsPanel =
  | 'general'
  | 'profile'
  | 'members'
  | 'defaults'
  | 'models'
  | 'catalog'
  | 'vector'
  | 'parsers'
  | 'storage'
  | 'system'
  | 'keys'

interface UiState {
  theme: ThemeMode
  fontSize: FontSize
  language: LanguageMode
  fontFamily: FontFamily
  /** 设置面板是否展开 */
  settingsOpen: boolean
  /** 当前选中的设置面板 */
  settingsPanel: SettingsPanel
}

export const useUiStore = defineStore('ui', {
  state: (): UiState => ({
    theme: readTheme(),
    fontSize: readFontSize(),
    language: readLanguage(),
    fontFamily: readFontFamily(),
    settingsOpen: false,
    settingsPanel: 'general'
  }),

  getters: {
    /** 解析后的实际主题（system 会被展开成 dark / light）。 */
    resolvedTheme: (state): 'dark' | 'light' => {
      if (state.theme === 'system') {
        if (typeof window !== 'undefined' && typeof window.matchMedia === 'function') {
          return window.matchMedia(LIGHT_MEDIA).matches ? 'light' : 'dark'
        }
        return 'dark'
      }
      return state.theme
    },

    /** 解析后的实际界面语言（system 按浏览器首选语言落到 zh-CN / en-US）。 */
    resolvedLanguage: (state): 'zh-CN' | 'en-US' => {
      if (state.language !== 'system') return state.language
      if (typeof navigator === 'undefined') return 'zh-CN'
      return String(navigator.language || '').toLowerCase().startsWith('zh') ? 'zh-CN' : 'en-US'
    }
  },

  actions: {
    /** 把当前主题应用到 body。 */
    applyTheme(): void {
      if (typeof document === 'undefined') return
      const resolved = this.resolvedTheme
      document.body.classList.toggle('light', resolved === 'light')
    },

    /** 切换主题并持久化。 */
    setTheme(mode: ThemeMode): void {
      this.theme = mode
      try {
        localStorage.setItem(THEME_KEY, mode)
      } catch {
        // 忽略存储失败
      }
      this.applyTheme()
      this.syncSystemListener()
    },

    /** 把当前字号应用到 --fs 变量。 */
    applyFontSize(): void {
      if (typeof document === 'undefined') return
      document.documentElement.style.setProperty('--fs', FS_MAP[this.fontSize])
    },

    /** 切换字号并持久化。 */
    setFontSize(size: FontSize): void {
      this.fontSize = size
      try {
        localStorage.setItem(FS_KEY, size)
      } catch {
        // 忽略存储失败
      }
      this.applyFontSize()
    },

    /** 把当前字体族应用到 --font 变量（全局换字体）。 */
    applyFontFamily(): void {
      if (typeof document === 'undefined') return
      document.documentElement.style.setProperty('--font', FONT_STACK_MAP[this.fontFamily])
    },

    /** 切换界面字体并持久化。 */
    setFontFamily(family: FontFamily): void {
      this.fontFamily = family
      try {
        localStorage.setItem(FONT_KEY, family)
      } catch {
        // 忽略存储失败
      }
      this.applyFontFamily()
    },

    /**
     * 把当前语言应用到 `<html lang>`。
     * 这里只做「语言声明」这一层真实生效的事（影响字体回退、断词、朗读器）；
     * 英文词条目前在设置模块内逐步迁移，未迁移部分回退简体中文。
     */
    applyLanguage(): void {
      if (typeof document === 'undefined') return
      document.documentElement.lang = this.resolvedLanguage
      // 之前只写了 <html lang>，界面文案一个字都没换 —— 那是死功能。
      // 这里把语言同步给 i18n 词条层，所有用到 t() 的组件会立即重渲染。
      setLocale(this.resolvedLanguage)
      // 已渲染的 DOM 也要立刻换语言（运行时翻译层）
      // 用原生微任务，不依赖 Pinia 实例上的 $nextTick
      void Promise.resolve().then(() => refreshTranslations())
    },

    /** 切换语言并持久化。 */
    setLanguage(language: LanguageMode): void {
      this.language = language
      try {
        localStorage.setItem(LANG_KEY, language)
      } catch {
        // 忽略存储失败
      }
      this.applyLanguage()
    },

    /**
     * 同步系统主题监听：
     * 仅在 theme === 'system' 时挂载，避免无谓回调；
     * 切换离开 system 时卸载，防止内存泄漏。
     */
    syncSystemListener(): void {
      if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return

      if (this.theme !== 'system') {
        // 非 system 模式：卸载监听
        if (mediaQuery && mediaListener) {
          mediaQuery.removeEventListener('change', mediaListener)
        }
        mediaQuery = null
        mediaListener = null
        return
      }

      // 已是 system 且已挂载：不重复注册
      if (mediaQuery && mediaListener) return

      mediaQuery = window.matchMedia(LIGHT_MEDIA)
      mediaListener = (): void => {
        // 系统主题变化时重新应用
        this.applyTheme()
      }
      mediaQuery.addEventListener('change', mediaListener)
    },

    /** App 挂载时调用：恢复语言、字体、主题与字号。 */
    init(): void {
      this.applyTheme()
      this.applyFontSize()
      this.applyFontFamily()
      this.applyLanguage()
      this.syncSystemListener()
    },

    /** 打开设置面板；可指定初始定位到哪个面板。 */
    openSettings(panel: SettingsPanel = 'general'): void {
      this.settingsPanel = panel
      this.settingsOpen = true
    },

    /** 切换到指定设置面板（弹层已展开时用）。 */
    setSettingsPanel(panel: SettingsPanel): void {
      this.settingsPanel = panel
    },

    /** 关闭设置面板。 */
    closeSettings(): void {
      this.settingsOpen = false
    }
  }
})

export default useUiStore
