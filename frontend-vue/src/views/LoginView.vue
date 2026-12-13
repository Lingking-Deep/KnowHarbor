<script setup lang="ts">
/**
 * 登录页。
 *
 * 冻结件没有登录页（演示稿直接从工作总览进入），此页为 Vue 版本新增。
 * 视觉严格沿用冻结件的变量与圆角尺度，不新造任何色值。
 *
 * 登录成功后跳转：优先 route.query.redirect，其次 /home。
 */
import { ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useAuthStore } from '@/stores/auth'

const route = useRoute()
const router = useRouter()
const auth = useAuthStore()

/** 表单字段。 */
const username = ref<string>('')
const password = ref<string>('')
/** 错误提示。 */
const error = ref<string>('')

/** 提交中状态，防止重复点击。 */
const loading = ref<boolean>(false)

/**
 * 演示环境提示。
 *
 * 账号与口令不写死在源码里，由构建期环境变量注入：
 *   VITE_DEMO_HINT="演示环境：xxx / yyy"
 * 未配置则不显示该行（仓库内因此不含任何凭据）。
 */
const demoHint = import.meta.env.VITE_DEMO_HINT as string | undefined

/** 2026-12-09：令牌失效被送回登录页时，给出明确原因而不是让用户以为系统坏了。 */
const expiredNotice = route.query.expired === '1' ? '登录状态已失效，请重新登录' : ''

/** 提交登录。 */
async function handleSubmit(): Promise<void> {
  error.value = ''

  if (!username.value.trim()) {
    error.value = '请输入用户名'
    return
  }
  if (!password.value.trim()) {
    error.value = '请输入密码'
    return
  }

  loading.value = true
  try {
    await auth.login(username.value.trim(), password.value)
    // 登录成功：回到来源页，没有来源则进工作总览
    const redirect = route.query.redirect
    const target = typeof redirect === 'string' && redirect ? redirect : '/home'
    await router.replace(target)
  } catch (e) {
    const err = e as { message?: string }
    error.value = err.message || '登录失败，请检查用户名与密码'
  } finally {
    loading.value = false
  }
}
</script>

<template>
  <div class="login-wrap">
    <div class="login-card">
      <div class="brand">
        <div class="logo">知</div>
        <div>
          <b>知港 KnowHarbor</b>
          <small>让知识有据可循</small>
        </div>
      </div>

      <h2>登录工作台</h2>
      <p class="sub">使用您的账户访问知港 KnowHarbor</p>

      <form @submit.prevent="handleSubmit">
        <div class="lf">
          <label for="loginUser">用户名</label>
          <input
            id="loginUser"
            v-model="username"
            type="text"
            placeholder="请输入用户名"
            autocomplete="username"
          />
        </div>

        <div class="lf">
          <label for="loginPass">密码</label>
          <input
            id="loginPass"
            v-model="password"
            type="password"
            placeholder="请输入密码"
            autocomplete="current-password"
          />
        </div>

        <div v-if="expiredNotice && !error" class="login-err">{{ expiredNotice }}</div>
        <div v-if="error" class="login-err">{{ error }}</div>

        <button class="btn login-submit" type="submit" :disabled="loading">
          {{ loading ? '登录中…' : '登录' }}
        </button>
      </form>

      <div v-if="demoHint" class="notice">{{ demoHint }}</div>
    </div>
  </div>
</template>

<style scoped>
/* 全屏居中容器。颜色全部取自 theme.css 的变量，与冻结件同源 */
.login-wrap {
  display: flex;
  align-items: center;
  justify-content: center;
  min-height: 100vh;
  padding: 24px;
  background: var(--bg);
}

.login-card {
  width: 380px;
  max-width: 100%;
  padding: 32px;
  background: var(--panel);
  border: 1px solid var(--border);
  border-radius: 16px;
  box-shadow: var(--shadow);
}

/* 复用冻结件 .brand 的视觉，但在卡片内需要下边距 */
.login-card .brand {
  margin-bottom: 22px;
}

.login-card h2 {
  margin: 0 0 6px;
  font-size: calc(20px + var(--fs, 0px));
  color: var(--text);
}

.login-card > .sub {
  margin: 0 0 22px;
  font-size: calc(13px + var(--fs, 0px));
  color: var(--text3);
  line-height: 1.6;
}

/* 表单字段块 */
.lf {
  margin-bottom: 14px;
}

.lf label {
  display: block;
  margin-bottom: 6px;
  font-size: calc(12.5px + var(--fs, 0px));
  color: var(--text2);
}

.lf input {
  width: 100%;
}

.login-err {
  margin-bottom: 12px;
  padding: 8px 11px;
  font-size: calc(12.5px + var(--fs, 0px));
  color: #ef8b82;
  background: rgba(224, 107, 96, 0.1);
  border: 1px solid rgba(224, 107, 96, 0.3);
  border-radius: 8px;
}

.login-submit {
  width: 100%;
  justify-content: center;
  margin-top: 4px;
}

.login-submit:disabled {
  opacity: 0.6;
  cursor: not-allowed;
}

.login-card .notice {
  margin-top: 18px;
  margin-bottom: 0;
}

/* 浅色主题下的错误块，保证浅底可读 */
:global(body.light) .login-err {
  color: #b4453c;
  background: rgba(180, 69, 60, 0.07);
  border-color: #e0b4b0;
}
</style>
