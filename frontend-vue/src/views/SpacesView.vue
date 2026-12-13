<script setup lang="ts">
/**
 * 知识空间。
 *
 * 结构照抄冻结件 KnowHarbor_精简版.html L807-816：
 *   .pagehead + .grid.three（.feature 卡）+ .notice
 *
 * 接口（合并冻结总契约 A 侧，全部真实接口）：
 *   A-02 GET /v1/spaces                     → 空间列表（space_id 是整数）
 *   A-03 GET /v1/spaces/{space_id}          → 空间详情（含 documents 文档行）
 *   A-04 GET /v1/spaces/{space_id}/members  → 空间成员
 *
 * 契约适配说明：
 *   1. 契约**没有** `POST /spaces`（新建空间），因此本页不再提供新建入口；
 *   2. 契约**没有** `GET /spaces/{id}/documents`，文档行从 A-03 的 `.documents` 取；
 *   3. SpaceSummary 有 doc_count / parsed_count / failed_count / purpose / role，
 *      卡片按这些真实字段渲染，不再硬编码「正常」状态。
 */
import { t } from '@/i18n'
import { computed, onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { createSpace, deleteSpace, getSpace, listSpaceMembers, listSpaces, renameSpace } from '@/api/spaces'
import ConfirmDialog from '@/components/ConfirmDialog.vue'
import type {
  DocStatus,
  DocumentModel,
  SpaceDetailData,
  SpaceMember,
  SpaceSummary
} from '@/types/contracts'

/* ------------------------------ 列表 ------------------------------ */

const spaces = ref<SpaceSummary[]>([])
const loading = ref<boolean>(false)
const errorMessage = ref<string>('')

/** 加载空间列表（A-02）。 */
async function loadSpaces(): Promise<void> {
  loading.value = true
  errorMessage.value = ''
  try {
    const res = await listSpaces()
    spaces.value = res.items ?? []
  } catch (err) {
    spaces.value = []
    errorMessage.value = err instanceof Error ? err.message : String(err)
  } finally {
    loading.value = false
  }
}

onMounted(loadSpaces)

/**
 * 空间图标字符。
 *
 * 冻结稿按空间名硬编码（⚖ / ▤ / ▣）。真实 SpaceSummary 无 icon 字段，
 * 这里按名称 / 用途关键词做映射，匹配不到用 ▦ 兜底。
 */
function spaceIcon(name: string, purpose?: string): string {
  const text = `${name} ${purpose || ''}`
  if (text.includes('法律') || text.includes('法规') || text.includes('法条')) return '⚖'
  if (text.includes('案例') || text.includes('判例') || text.includes('裁判')) return '▤'
  if (text.includes('合同') || text.includes('文书') || text.includes('起草')) return '▣'
  return '▦'
}

/** 空间角色 → 中文文案。 */
function roleLabel(role: SpaceSummary['role']): string {
  switch (role) {
    case 'owner':
      return '所有者'
    case 'manager':
      return '可管理'
    case 'editor':
      return '可编辑'
    case 'viewer':
      return '只读'
    default:
      return '成员'
  }
}

/** 卡片状态徽标：按 parsed/failed/doc 真实计数推导。 */
function cardBadge(space: SpaceSummary): { cls: string; text: string } {
  if (space.failed_count > 0) return { cls: 'red', text: `${space.failed_count} 份解析失败` }
  if (space.doc_count > 0 && space.parsed_count === space.doc_count) {
    return { cls: 'ok', text: '全部可检索' }
  }
  if (space.doc_count > 0) {
    return { cls: 'warn', text: `${space.parsed_count}/${space.doc_count} 可检索` }
  }
  return { cls: '', text: '暂无资料' }
}

/* ------------------------------ 空间详情 ------------------------------ */

/** 当前打开详情的空间；null 表示面板关闭。 */
const activeSpace = ref<SpaceSummary | null>(null)
const router = useRouter()
const route = useRoute()

/**
 * 挑选模式（反馈要求）：从「文书起草 → 关联案件」跳过来，只能选案件库空间。
 * 选中空间后再进空间详情挑具体文档。
 */
const pickMode = computed<boolean>(() => String(route.query.pick || '') === 'case')

/** 挑选模式下只展示案件库（case）作用域的空间。 */
const visibleSpaces = computed(() => {
  const items = spaces.value ?? []
  return pickMode.value
    ? items.filter((sp) => (sp.source_scope || '').toLowerCase() === 'case')
    : items
})
/** A-03 空间详情（含 documents 与 member_count）。 */
const detail = ref<SpaceDetailData | null>(null)
/** 详情里的文档行（来自 A-03 的 documents）。 */
const docs = ref<DocumentModel[]>([])
/** 空间成员（A-04）。 */
const members = ref<SpaceMember[]>([])
const docsLoading = ref<boolean>(false)
const docsError = ref<string>('')
const membersError = ref<string>('')

/** 打开空间详情：并发拉 A-03 详情 + A-04 成员。 */
async function openSpace(space: SpaceSummary): Promise<void> {
  // 用户要求：进入空间 = 进入独立主界面（可上传/查阅/删除），不再弹小窗
  // 挑选模式：把 pick 透传下去，让详情页显示「选择此文档」
  await router.push({
    path: `/spaces/${space.space_id}`,
    query: pickMode.value ? { pick: 'case', return: '/draft' } : {}
  })
}

/** A-03 + A-04：加载空间详情与成员。 */
async function loadDetail(spaceId: number): Promise<void> {
  docsLoading.value = true
  docsError.value = ''
  membersError.value = ''
  try {
    const res = await getSpace(spaceId)
    detail.value = res
    docs.value = res.documents ?? []
    // 详情里的空间对象可能比列表更新，同步回卡片
    if (activeSpace.value && activeSpace.value.space_id === spaceId) {
      activeSpace.value = res.space
      const index = spaces.value.findIndex((s) => s.space_id === spaceId)
      if (index >= 0) spaces.value[index] = res.space
    }
  } catch (err) {
    docs.value = []
    docsError.value = err instanceof Error ? err.message : String(err)
  } finally {
    docsLoading.value = false
  }

  try {
    const res = await listSpaceMembers(spaceId)
    members.value = res.items ?? []
  } catch (err) {
    members.value = []
    membersError.value = err instanceof Error ? err.message : String(err)
  }
}

/** 关闭详情面板。 */
function closeSpace(): void {
  activeSpace.value = null
  detail.value = null
  docs.value = []
  members.value = []
  docsError.value = ''
  membersError.value = ''
}

/** 详情内刷新（pending/parsing 行转 ready 后可手动刷新）。 */
async function refreshDocs(): Promise<void> {
  const space = activeSpace.value
  if (!space) return
  await loadDetail(space.space_id)
}

/** 详情内文档状态 → 徽标文案。pending 是归档后的临时态。 */
function docStatusLabel(status: DocStatus): string {
  switch (status) {
    case 'ready':
      return '可检索'
    case 'parsing':
      return '解析中'
    case 'failed':
      return '解析失败'
    case 'pending':
      return '索引构建中'
    default:
      return '未知'
  }
}

/** 详情内文档状态 → .pill 配色类。 */
function docStatusPill(status: DocStatus): string {
  switch (status) {
    case 'ready':
      return 'ok'
    case 'parsing':
      return 'warn'
    case 'failed':
      return 'red'
    case 'pending':
      return 'warn'
    default:
      return ''
  }
}

/** 详情内待建索引的行数（pending + parsing）。 */
const pendingDocCount = computed<number>(
  () => docs.value.filter((d) => d.status === 'pending' || d.status === 'parsing').length
)

/** 详情内的可检索片段总数。 */
const totalChunks = computed<number>(() =>
  docs.value.reduce((sum, d) => sum + (d.chunk_count || 0), 0)
)
/* ==========================================================================
 * A-21 ~ A-23：新建 / 改名 / 归档（editor 及以上；viewer 置灰 + tooltip）
 * ========================================================================== */
const canWrite = computed<boolean>(() => spaces.value.some((s) => s.role !== 'viewer'))
const writeTip = computed<string>(() =>
  canWrite.value ? '' : '当前账号在所有空间都只有查看权限（viewer），新建空间需要编辑权限'
)
/** 2026-12-12 H5-2：改名 / 删除需要空间 manager（工作空间 owner 显示为 owner），与后端 A-22 / A-23 门禁对齐 */
function canManage(s: SpaceSummary): boolean {
  return s.role === 'owner' || s.role === 'manager'
}
const createOpen = ref<boolean>(false)
const createName = ref<string>('')
const createDesc = ref<string>('')
const mutating = ref<boolean>(false)
const mutateError = ref<string>('')

function openCreate(): void {
  createName.value = ''
  createDesc.value = ''
  mutateError.value = ''
  createOpen.value = true
}

async function submitCreate(): Promise<void> {
  const name = createName.value.trim()
  if (!name) {
    mutateError.value = '空间名称不能为空'
    return
  }
  mutating.value = true
  mutateError.value = ''
  try {
    await createSpace(name, createDesc.value.trim() || undefined)
    createOpen.value = false
    await loadSpaces()
  } catch (err) {
    mutateError.value = err instanceof Error ? err.message : String(err)
  } finally {
    mutating.value = false
  }
}

async function rename(s: SpaceSummary): Promise<void> {
  if (!canManage(s)) return
  const next = window.prompt('新的空间名称', s.name)
  if (!next || !next.trim() || next.trim() === s.name) return
  try {
    await renameSpace(s.space_id, { name: next.trim() })
    await loadSpaces()
  } catch (err) {
    errorMessage.value = err instanceof Error ? err.message : String(err)
  }
}

/** 待确认删除的空间；非空时弹出居中确认框。 */
const confirmSpace = ref<SpaceSummary | null>(null)

function archive(s: SpaceSummary): void {
  if (!canManage(s)) return
  // 2026-12-10：改为项目内的居中确认弹窗（原生 confirm 会画在页面顶部、颜色不受主题控制）。
  // 这个动作在实现上是「软删空间 + 物理删除其下全部文档与分片」，后端也没有还原接口，
  // 所以必须如实告知不可恢复，不能再说成「归档后可调用还原接口恢复」。
  confirmSpace.value = s
}

async function doArchive(): Promise<void> {
  const s = confirmSpace.value
  if (!s) return
  confirmSpace.value = null
  try {
    await deleteSpace(s.space_id, { mode: 'archive' })
    await loadSpaces()
  } catch (err) {
    errorMessage.value = err instanceof Error ? err.message : String(err)
  }
}
</script>

<template>
  <section class="page" id="spaces">
    <div class="pagehead">
      <div>
        <h1>{{ t("知识空间") }}</h1>
        <div class="sub">{{ t("按法律领域、业务类型和项目组织知识资料，控制使用范围") }}</div>
      <div v-if="pickMode" class="pick-banner">
        正在为「文书起草 · 关联案件」挑选案件文档：先选一个案件库空间，再选具体文档。
        <button class="btn ghost sm" @click="router.push('/draft')">取消并返回</button>
      </div>
      </div>
      <button
        class="btn"
        :disabled="!canWrite"
        :title="writeTip" 
        @click="openCreate"
      >
        ＋ 新建空间
      </button>
    </div>

    <!-- 加载失败 -->
    <div v-if="errorMessage" class="error-state">
      <span class="er-ico"><svg><use href="#i-x" /></svg></span>
      <h4>知识空间加载失败，请重试</h4>
      <p>无法从 A-02 获取空间列表。</p>
      <div class="er-detail">{{ errorMessage }}</div>
      <div class="er-act">
        <button class="btn" :disabled="loading" @click="loadSpaces">
          {{ loading ? '重试中…' : '重新加载' }}
        </button>
      </div>
    </div>

    <!-- 加载中 -->
    <div v-else-if="loading && spaces.length === 0" class="empty-state">
      <span class="es-ico"><svg><use href="#i-folder" /></svg></span>
      <h4>加载中…</h4>
      <p>正在获取知识空间列表。</p>
    </div>

    <!-- 空态（契约无新建空间接口，只能提示联系管理员） -->
    <div v-else-if="spaces.length === 0" class="empty-state">
      <span class="es-ico"><svg><use href="#i-folder" /></svg></span>
      <h4>暂无知识空间</h4>
      <p>当前账号暂无可访问的知识空间，空间由管理员统一开通与授权。</p>
    </div>

    <!-- 空间卡片 -->
    <div v-else class="grid three">
      <div v-for="s in visibleSpaces" :key="s.space_id" class="feature">
        <div class="fi">{{ spaceIcon(s.name, s.purpose) }}</div>
        <h4>{{ s.name }}</h4>
        <p>{{ s.description || s.purpose || '暂无用途说明' }}</p>
        <!-- 与设计源同构：.row 里只有「份资料 + 状态 pill」，下面就一个「进入空间」。
             改名 / 删除 收进同一行的 mini-link，避免把卡片撑高（参考卡高 263px）。 -->
        <div class="row">
          <b>{{ s.doc_count }} 份资料</b>
          <span style="display: flex; align-items: center; gap: 10px">
            <span
              v-if="canManage(s)"
              class="mini-link"
              :title="`角色：${roleLabel(s.role)} · 创建于 ${s.created_at}`"
              @click.stop="rename(s)"
            >改名</span>
            <span
              v-if="canManage(s)"
              class="mini-link"
              title="永久删除该空间及其中全部资料，不可恢复"
              @click.stop="archive(s)"
            >删除</span>
            <span class="pill" :class="cardBadge(s).cls">{{ cardBadge(s).text }}</span>
          </span>
        </div>
        <button class="btn light" @click="openSpace(s)">进入空间</button>
      </div>
    </div>

    <!-- A-21 新建空间弹层 -->
    <div v-if="createOpen" class="modal-mask" @click.self="createOpen = false">
      <div class="modal-box" style="max-width: 460px">
        <div class="modal-head">
          <div>
            <h3>新建知识空间</h3>
            <p>名称必填；同租户内名称唯一（重复会返回 409）</p>
          </div>
          <span class="x" @click="createOpen = false"><svg><use href="#i-x" /></svg></span>
        </div>
        <div class="modal-body">
          <label class="sub">空间名称</label>
          <input v-model="createName" class="input" maxlength="100" placeholder="例如：合同审查专区" />
          <label class="sub" style="margin-top: 12px; display: block">用途说明（可选）</label>
          <input v-model="createDesc" class="input" maxlength="200" placeholder="例如：集中存放采购与销售合同" />
          <div v-if="mutateError" class="er-detail" style="margin-top: 10px">{{ mutateError }}</div>
          <div class="row" style="border-bottom: 0; padding: 12px 0 0">
            <span class="sub">{{ mutating ? '正在创建…' : '' }}</span>
            <span style="display: flex; gap: 8px">
              <button class="btn ghost sm" :disabled="mutating" @click="createOpen = false">取消</button>
              <button class="btn sm" :disabled="mutating" @click="submitCreate">创建</button>
            </span>
          </div>
        </div>
      </div>
    </div>

    <div class="notice">
      空间访问范围由成员授权决定；角色权限与具体空间授权分别控制。无权访问的资料不得通过检索、问答、引用或下载间接获取。
    </div>

    <!-- ============ 空间详情面板 ============ -->
    <div v-if="activeSpace" class="modal-mask" @click.self="closeSpace">
      <div class="modal-box">
        <div class="modal-head">
          <div>
            <h3>{{ activeSpace.name }}</h3>
            <p>{{ activeSpace.description || activeSpace.purpose || '暂无用途说明' }}</p>
          </div>
          <span class="x" @click="closeSpace"><svg><use href="#i-x" /></svg></span>
        </div>

        <div class="modal-body">
          <div class="row" style="border-bottom: 0; padding: 0">
            <span class="sub">
              共 {{ activeSpace.doc_count }} 份资料 · {{ activeSpace.parsed_count }} 份可检索
              · 可检索片段 {{ totalChunks }} 条
              <template v-if="pendingDocCount > 0"> · {{ pendingDocCount }} 份索引构建中</template>
              <template v-if="activeSpace.failed_count > 0">
                · {{ activeSpace.failed_count }} 份解析失败
              </template>
              <template v-if="detail"> · 成员 {{ detail.member_count }} 人</template>
            </span>
            <button class="btn ghost sm" :disabled="docsLoading" @click="refreshDocs">
              {{ docsLoading ? '刷新中…' : '刷新' }}
            </button>
          </div>

          <!-- 成员（A-04） -->
          <div class="section-title" style="margin-top: 14px">
            <h3>空间成员</h3>
          </div>
          <div v-if="membersError" class="er-detail">成员加载失败：{{ membersError }}</div>
          <div v-else-if="members.length === 0" class="muted" style="font-size: 12.5px">
            暂无成员信息
          </div>
          <div v-else>
            <div v-for="m in members" :key="m.user_id" class="row">
              <div>
                <b>{{ m.name }}</b>
                <div class="muted">{{ m.email }}</div>
              </div>
              <span class="pill">{{ roleLabel(m.role) }}</span>
            </div>
          </div>

          <!-- 文档（A-03 的 documents） -->
          <div class="section-title" style="margin-top: 14px">
            <h3>空间内文档</h3>
          </div>

          <div v-if="docsError" class="error-state">
            <span class="er-ico"><svg><use href="#i-x" /></svg></span>
            <h4>空间文档加载失败</h4>
            <div class="er-detail">{{ docsError }}</div>
            <div class="er-act">
              <button class="btn" :disabled="docsLoading" @click="refreshDocs">重新加载</button>
            </div>
          </div>

          <div v-else-if="docsLoading && docs.length === 0" class="empty-state">
            <span class="es-ico"><svg><use href="#i-layers" /></svg></span>
            <h4>加载中…</h4>
            <p>正在获取空间内文档。</p>
          </div>

          <div v-else-if="docs.length === 0" class="empty-state">
            <span class="es-ico"><svg><use href="#i-layers" /></svg></span>
            <h4>空间内暂无文档</h4>
            <p>前往「知识收集」上传资料，或从文书起草归档到此空间。</p>
          </div>

          <div v-else>
            <div v-for="d in docs" :key="d.document_id" class="row">
              <div style="min-width: 0">
                <b style="display: block; word-break: break-all">{{ d.name }}</b>
                <div class="muted">
                  {{ d.ext ? d.ext.toUpperCase() : '未知格式' }} · {{ d.doc_type || '未分类' }}
                  · 片段 {{ d.chunk_count }} · 解析器 {{ d.parser || '—' }}
                  · 尝试 {{ d.attempt }}/{{ d.max_attempts }} · {{ d.created_at }}
                </div>
              </div>
              <span class="pill" :class="docStatusPill(d.status)">
                {{ docStatusLabel(d.status) }}
              </span>
            </div>
          </div>
        </div>

        <div class="modal-foot">
          <button class="btn ghost" @click="closeSpace">关闭</button>
        </div>
      </div>
    </div>

    <!-- 删除空间：居中确认弹窗，配色跟随主题（深色墨绿 / 浅色白） -->
    <ConfirmDialog
      :open="confirmSpace !== null"
      title="删除空间"
      :message="`即将删除空间「${confirmSpace?.name || ''}」。\n\n该空间及其中的全部资料（文档与检索分片）会被永久删除，删除后无法恢复。`"
      confirm-text="确认删除"
      danger
      @confirm="doArchive"
      @cancel="confirmSpace = null"
    />
  </section>
</template>

<style scoped>
.pick-banner {
  display: flex;
  align-items: center;
  gap: 10px;
  margin: 10px 0 0;
  padding: 9px 12px;
  border: 1px solid rgba(31, 160, 106, 0.35);
  background: rgba(31, 160, 106, 0.08);
  border-radius: 8px;
  font-size: calc(12.5px + var(--fs, 0px));
  color: var(--text2);
}
</style>

