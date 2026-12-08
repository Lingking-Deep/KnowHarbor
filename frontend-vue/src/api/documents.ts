/**
 * 后端 A —— 资料域辅助（基于 A-03 / A-06 / A-07）
 *
 * ⚠️ 合并稿里**没有** `GET /api/v1/documents` 这样的全局文档列表接口。
 * 文档只能通过以下方式拿到：
 *   - A-03 `GET /spaces/{id}` 的 `documents` 字段（某个空间下的文档行）
 *   - A-06 `GET /documents/{id}`（单文档详情）
 *   - A-07 `GET /documents/{id}/parse-status`（解析状态）
 *
 * 因此本文件不再定义重复的 `getDocument`（已在 spaces.ts 中），
 * 只提供「跨空间汇总最近收集」的聚合帮手 —— 它内部遍历 A-03，
 * 不在前端发明契约里不存在的接口。
 */
import { getSpace, listSpaces } from './spaces'
import { withUiStatus } from './status'
import type { DocumentModel, SpaceSummary } from '@/types/contracts'

/** 带空间名与空间角色的文档行，供「知识收集」页展示。 */
export interface DocumentWithSpace extends DocumentModel {
  space_name: string
  /**
   * 该文档所属空间下当前用户的角色。
   *
   * 必须有：CollectView 的删除按钮要靠它判断置灰（viewer 不可删）。
   * 夜间终审修复 —— 原实现只透传 space_name，而 CollectView 用
   * `row.space_id` 去 spaces 里找角色；A-03 的文档行**不含** space_id，
   * 于是 roleOf() 永远走 `space?.role || 'viewer'` 兜底，
   * 连 owner/admin 看到的「删除」也是灰色不可点，删除功能实际不可用。
   */
  space_role: string
}

/**
 * 汇总所有可见空间的文档行，按 updated_at 倒序。
 *
 * 数据全部来自 A-02（空间列表）+ A-03（空间详情里的 documents），
 * 不调用契约里不存在的全局文档列表接口。
 */
export async function listAllDocuments(): Promise<DocumentWithSpace[]> {
  const { items: spaces } = await listSpaces()
  const details = await Promise.all(
    spaces.map((space: SpaceSummary) =>
      getSpace(space.space_id).catch(() => null)
    )
  )
  const rows: DocumentWithSpace[] = []
  details.forEach((detail, index) => {
    if (!detail) return
    const spaceName = spaces[index]?.name ?? ''
    const spaceRole = spaces[index]?.role ?? 'viewer'
    const spaceId = spaces[index]?.space_id
    for (const doc of detail.documents ?? []) {
      // A-03 返回 status=parsed，统一成 UI 的 ready（见 api/status.ts）
      rows.push({
        ...withUiStatus(doc),
        // A-03 文档行本身不带 space_id，这里从所属空间补回，供角色判定与跳转使用
        space_id: (doc as { space_id?: number }).space_id ?? spaceId,
        space_name: spaceName,
        space_role: spaceRole,
      } as DocumentWithSpace)
    }
  })
  // A-03 的文档行只有 created_at，没有 updated_at；按 created_at 倒序，缺失时排最后。
  const timestamp = (row: DocumentWithSpace): string =>
    (row.updated_at as string) || (row.created_at as string) || ''
  rows.sort((a, b) => {
    const left = timestamp(a)
    const right = timestamp(b)
    if (left === right) return 0
    return left < right ? 1 : -1
  })
  return rows
}
