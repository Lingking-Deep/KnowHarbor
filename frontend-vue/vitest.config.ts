import { defineConfig } from 'vitest/config'
import { fileURLToPath, URL } from 'node:url'

/**
 * 单测只覆盖**真实在用**的 api 层：v2 信封、SSE 帧解析、上传进度、状态归一。
 * 全部用例都针对真实后端的行为口径，不含任何本地桩实现。
 */
export default defineConfig({
  resolve: {
    alias: { '@': fileURLToPath(new URL('./src', import.meta.url)) }
  },
  test: {
    include: ['src/**/*.spec.ts'],
    exclude: ['node_modules', 'dist'],
    environment: 'node',
    passWithNoTests: true,
    // 缓存目录放仓库内：Windows + 中文路径下写 %TEMP% 会偶发 EPERM
    cacheDir: './.vitest-cache',
    pool: 'forks',
    poolOptions: { forks: { singleFork: true } }
  }
})