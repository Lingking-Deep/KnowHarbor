<script setup lang="ts">
/**
 * 通用二次确认弹窗（2026-12-10）。
 *
 * 为什么不用 window.confirm：
 *   1. 原生确认框由浏览器绘制在页面顶部，样式不可控、与产品视觉割裂；
 *   2. 深色主题下浏览器默认样式会突然出现一块浅色，非常刺眼。
 *
 * 本组件居中弹出、颜色取自主题变量：
 *   - 深色主题：--panel = #122019（墨绿）
 *   - 浅色主题：body.light 把 --panel 覆盖为 #ffffff
 * 所以深浅切换无需额外判断，跟随主题自动变化。
 */
import { onMounted, onUnmounted, watch } from 'vue'

const props = withDefaults(
  defineProps<{
    open: boolean
    title: string
    message: string
    confirmText?: string
    cancelText?: string
    /** 危险操作：确认按钮用警示色 */
    danger?: boolean
  }>(),
  {
    confirmText: '确定',
    cancelText: '取消',
    danger: false
  }
)

const emit = defineEmits<{
  (e: 'confirm'): void
  (e: 'cancel'): void
}>()

function onKeydown(e: KeyboardEvent): void {
  if (!props.open) return
  if (e.key === 'Escape') emit('cancel')
}

watch(
  () => props.open,
  (open) => {
    // 弹窗打开时锁住页面滚动，避免背景跟着滑
    document.body.style.overflow = open ? 'hidden' : ''
  }
)

onMounted(() => window.addEventListener('keydown', onKeydown))
onUnmounted(() => {
  window.removeEventListener('keydown', onKeydown)
  document.body.style.overflow = ''
})
</script>

<template>
  <div v-if="open" class="cd-mask" @click.self="emit('cancel')">
    <div class="cd-box" role="alertdialog" aria-modal="true">
      <h3 class="cd-title">{{ title }}</h3>
      <p class="cd-msg">{{ message }}</p>
      <div class="cd-actions">
        <button class="cd-btn" @click="emit('cancel')">{{ cancelText }}</button>
        <button
          class="cd-btn"
          :class="danger ? 'cd-danger' : 'cd-primary'"
          @click="emit('confirm')"
        >
          {{ confirmText }}
        </button>
      </div>
    </div>
  </div>
</template>

<style scoped>
.cd-mask {
  position: fixed;
  inset: 0;
  z-index: 90;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 24px;
  background: rgba(0, 0, 0, 0.55);
  backdrop-filter: blur(2px);
}

.cd-box {
  width: min(420px, 92vw);
  padding: 22px 24px 18px;
  border: 1px solid var(--border);
  border-radius: 14px;
  /* 深色主题下是墨绿 #122019，浅色主题下被 body.light 覆盖为纯白 */
  background: var(--panel);
  color: var(--text);
  box-shadow: var(--shadow);
  animation: cd-in 0.16s ease-out;
}

@keyframes cd-in {
  from {
    opacity: 0;
    transform: translateY(6px) scale(0.98);
  }
  to {
    opacity: 1;
    transform: none;
  }
}

.cd-title {
  margin: 0 0 10px;
  font-size: calc(16px + var(--fs, 0px));
  font-weight: 600;
  /* 长文件名不撑破弹窗 */
  word-break: break-all;
}

.cd-msg {
  margin: 0 0 20px;
  font-size: calc(13px + var(--fs, 0px));
  line-height: 1.75;
  color: var(--text2);
  /* 保留调用方传入的换行（\n） */
  white-space: pre-line;
}

.cd-actions {
  display: flex;
  justify-content: flex-end;
  gap: 10px;
}

.cd-btn {
  padding: 9px 18px;
  border: 1px solid var(--border2);
  border-radius: 8px;
  background: transparent;
  color: var(--text);
  font-size: calc(13px + var(--fs, 0px));
  transition: background 0.15s ease, border-color 0.15s ease, opacity 0.15s ease;
}

.cd-btn:hover {
  background: var(--accent-soft);
}

.cd-primary {
  border-color: transparent;
  background: var(--accent);
  color: #fff;
}

.cd-primary:hover {
  background: var(--accent2);
}

.cd-danger {
  border-color: transparent;
  background: var(--danger);
  color: #fff;
}

.cd-danger:hover {
  background: var(--danger);
  opacity: 0.88;
}
</style>
