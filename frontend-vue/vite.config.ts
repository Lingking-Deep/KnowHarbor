import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
import { fileURLToPath, URL } from 'node:url'

// 后端 A（登录/空间/上传/检索/问答）经 Nginx 分流到 /api
// 后端 B（合同/文书/案件/总览）是独立服务，端口 8001，不并进 backend-python/app/
//
// 本地联调：VITE_NGINX_PORT=8080 时按端点级分流走真实 Nginx；
// 缺省时直连后端 A 8010（仅本机应急，不改变前端代码）。
const ngxPort = process.env.VITE_NGINX_PORT
const aTarget = ngxPort
  ? `http://127.0.0.1:${ngxPort}`
  : 'http://127.0.0.1:8010'

export default defineConfig({
  plugins: [vue()],
  resolve: {
    alias: { '@': fileURLToPath(new URL('./src', import.meta.url)) }
  },
  server: {
    port: 5173,
    // 13.docx 第 2 条的真实成因：审计/对账脚本把无头浏览器的 user-data-dir 建在项目内，
    // Vite 的 fs watcher 会去 watch 那些被 Chromium 独占锁住的文件 → EBUSY → 整个
    // dev server 崩溃退出。崩溃发生后，多文件上传只有前一个请求成功，其余全报
    // 「无法连接服务」。因此这里显式排除浏览器 profile 与临时产物。
    watch: {
      ignored: [
        '**/.profile*/**',
        '**/tools/**/.profile*/**',
        '**/*.tmp',
        '**/VariationsSafeSeed*/**',
        '**/node_modules/**',
        '**/dist/**'
      ]
    },
    proxy: {
      '/api': {
        target: aTarget,
        changeOrigin: true
      }
    }
  }
})
