/**
 * 文档状态归一化（后端 A ↔ 前端展示的唯一口径）。
 *
 * 后端 A 的实际取值是 `pending / parsing / parsed / failed`（见 A-07 契约与 28 步自检），
 * 而前端早年按 `ready` 写了一堆判断（进度轮询、状态徽标、等待解析完成）。
 * 与其在十几个调用点各写一遍 `'parsed' || 'ready'`，不如在 **API 边界**统一映射：
 * `parsed → ready`，其余原样透传。这样页面里的 `status === 'ready'` 仍然成立，
 * 也不会把后端真实状态改坏（要展示原始值时看 `raw`）。
 */
import type { DocStatus } from '@/types/contracts'

/** 后端原始状态 → 前端展示状态。 */
export function toUiStatus(status: string | null | undefined): DocStatus {
  switch ((status || '').toLowerCase()) {
    case 'parsed':
      return 'ready'
    case 'ready':
      return 'ready'
    case 'parsing':
      return 'parsing'
    case 'pending':
      return 'pending'
    case 'failed':
      return 'failed'
    default:
      // 未知状态不猜测语义，交给调用方按 failed 处理（fail-closed 展示）
      return 'failed'
  }
}

/** 把 `{ status }` 形态的对象批量归一（返回新对象，不改原引用）。 */
export function withUiStatus<T extends { status?: string }>(row: T): T & { status: DocStatus } {
  return { ...row, status: toUiStatus(row.status) }
}
/** 任务状态（A-05/A-06 的 task.status）→ 前端判断用的终态词。 */
export function toUiTaskStatus(status: string | null | undefined): string {
  switch ((status || '').toLowerCase()) {
    case 'succeeded':
    case 'success':
      return 'ready'
    case 'failed':
      return 'failed'
    case 'running':
    case 'pending':
      return 'parsing'
    default:
      return (status || '').toLowerCase()
  }
}