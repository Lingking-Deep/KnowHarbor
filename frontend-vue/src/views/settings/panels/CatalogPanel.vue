<script setup lang="ts">
import { t } from '@/i18n'
/**
 * 模型目录面板 —— 独立面板，形态对齐设计源 `data-panel="catalog"`。
 *
 *   结构：h2(模型目录 + badge ?) + p.sub
 *         + .set-head-actions（＋ 添加模型 / 更多 ▾ → .menu-pop：刷新目录、导出目录、恢复默认）
 *         + .toolrow（.set-search 搜索 + 厂商 select + 类型 select + 只看已修改 checkbox + #catalogMeta）
 *         + .card.table-wrap 六列表格（模型 / 类型 / 上下文·输出 / 能力 / 来源 / 操作）
 *         + .empty#catalogNone（无结果）
 *         + 行内「编辑」→ 右侧抽屉（.form-grid，写回 /v1/models/{id}）
 *
 *   数据全部来自真实 `models` 表（GET /v1/models），没有任何 mock 行。
 *   「上下文 / 输出」「能力」由 parameters 推导；参数里没有的如实显示「—」。
 */
import { computed, reactive, ref, onMounted } from 'vue'
import { listModels, testModel, updateModel, type ModelItem, type ModelPayload } from '@/api/settings'

const models = ref<ModelItem[]>([])
const err = ref('')
const notice = ref('')
const loading = ref(false)
const menuOpen = ref(false)

const filters = reactive({ q: '', vendor: 'all', type: 'all', dirtyOnly: false })

/** 抽屉编辑状态 */
const drawer = ref<{ open: boolean; item: ModelItem | null }>({ open: false, item: null })
const draft = reactive<ModelPayload>({
  display_name: '',
  name: '',
  type: 'chat',
  provider: 'dashscope',
  base_url: '',
  dim: null
})
const saving = ref(false)
const testing = ref(false)
const testResult = ref('')

const TYPE_LABEL: Record<string, string> = {
  chat: '对话',
  embedding: 'Embedding',
  rerank: '重排',
  vision: '视觉',
  all: '全部类型'
}

/** 参数里读上下文 / 输出 / 能力（没有就返回空，界面显示 —） */
function paramsOf(item: ModelItem): Record<string, unknown> {
  const raw = (item as unknown as { parameters?: Record<string, unknown> }).parameters
  return raw && typeof raw === 'object' ? (raw as Record<string, unknown>) : {}
}

/** 厂商：DTO 把 provider 放在 parameters 里，顶层可能为空 —— 两处都读（与 ModelsPanel 同口径） */
function providerOf(item: ModelItem): string {
  const top = String(item.provider || '').trim()
  if (top) return top
  return String(paramsOf(item).provider || '').trim()
}

function num(item: ModelItem, key: string): number | null {
  const v = paramsOf(item)[key]
  return typeof v === 'number' ? v : null
}

function caps(item: ModelItem): string[] {
  const list = paramsOf(item).capabilities
  if (Array.isArray(list)) return list.map((x) => String(x))
  if (item.type === 'embedding') return ['向量']
  if (item.type === 'rerank') return ['重排']
  if (item.type === 'vision') return ['图像']
  return []
}

function fmtTokens(n: number | null): string {
  if (!n) return '—'
  if (n >= 1000000) return `${Math.round(n / 100000) / 10}M`
  if (n >= 1000) return `${Math.round(n / 100) / 10}K`
  return String(n)
}

const vendors = computed(() => {
  const set = new Set(models.value.map((m) => providerOf(m) || '未标注'))
  return ['all', ...Array.from(set)]
})

const rows = computed(() => {
  const q = filters.q.trim().toLowerCase()
  return models.value.filter((m) => {
    if (q && !`${m.name} ${m.display_name} ${m.id} ${providerOf(m)}`.toLowerCase().includes(q)) return false
    if (filters.vendor !== 'all' && (providerOf(m) || '未标注') !== filters.vendor) return false
    if (filters.type !== 'all' && m.type !== filters.type) return false
    if (filters.dirtyOnly && m.status !== 'dirty') return false
    return true
  })
})

const meta = computed(() => `${rows.value.length} 个模型 · 版本 0`)

function flash(message: string): void {
  notice.value = message
  window.setTimeout(() => {
    if (notice.value === message) notice.value = ''
  }, 2600)
}

async function load(): Promise<void> {
  loading.value = true
  err.value = ''
  try {
    models.value = await listModels()
  } catch (e) {
    err.value = e instanceof Error ? e.message : '读取模型目录失败'
  } finally {
    loading.value = false
  }
}

function refresh(): void {
  menuOpen.value = false
  void load().then(() => flash('目录已刷新'))
}

/** 导出目录：真实导出当前筛选结果为 CSV（浏览器下载，不造假数据） */
function exportCsv(): void {
  menuOpen.value = false
  const head = ['模型', '类型', '厂商', '上下文', '输出', '能力', '来源']
  const lines = rows.value.map((m) => [
    m.name,
    TYPE_LABEL[m.type] || m.type,
    providerOf(m) || '未标注',
    num(m, 'context_window') ?? '',
    num(m, 'max_output_tokens') ?? '',
    caps(m).join(','),
    m.is_default ? '默认' : '内置'
  ])
  const csv = [head, ...lines].map((r) => r.map((c) => `"${String(c).replace(/"/g, '""')}"`).join(',')).join('\r\n')
  const blob = new Blob(['\ufeff' + csv], { type: 'text/csv;charset=utf-8' })
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = 'knowharbor-model-catalog.csv'
  a.click()
  URL.revokeObjectURL(url)
  flash(`已导出 ${rows.value.length} 行`)
}

/** 恢复默认：种子脚本是受保护的，界面如实说明，不假装成功 */
function resetDefaults(): void {
  menuOpen.value = false
  flash('恢复默认需运行 scripts/seed_models.py（受保护脚本，界面不代跑）')
}

function openDrawer(item: ModelItem): void {
  drawer.value = { open: true, item }
  draft.display_name = item.display_name
  draft.name = item.name
  draft.type = item.type as ModelPayload['type']
  draft.provider = providerOf(item)
  draft.base_url = item.base_url || ''
  draft.dim = item.dim
  testResult.value = ''
}

function closeDrawer(): void {
  drawer.value = { open: false, item: null }
  testResult.value = ''
}

async function save(): Promise<void> {
  const item = drawer.value.item
  if (!item) return
  saving.value = true
  err.value = ''
  try {
    await updateModel(item.id, {
      display_name: draft.display_name,
      name: draft.name,
      type: draft.type,
      provider: draft.provider,
      base_url: draft.base_url,
      dim: draft.dim
    })
    closeDrawer()
    await load()
    flash('目录参数已保存')
  } catch (e) {
    err.value = e instanceof Error ? e.message : '保存失败'
  } finally {
    saving.value = false
  }
}

async function runTest(): Promise<void> {
  const item = drawer.value.item
  if (!item) return
  testing.value = true
  testResult.value = ''
  try {
    const res = await testModel(item.id)
    testResult.value = res.ok ? `连通正常 · ${res.elapsed_ms}ms` : `失败：${res.reason}`
  } catch (e) {
    testResult.value = e instanceof Error ? e.message : '测试失败'
  } finally {
    testing.value = false
  }
}

onMounted(load)
defineExpose({ reload: load })
</script>

<template>
  <h2>模型目录 <span class="badge">?</span></h2>
  <p class="sub">
    模型目录决定添加模型时可选的模型列表，以及上下文窗口、是否支持思考等默认参数。修改后所有空间立即生效。
  </p>

  <div class="set-head-actions">
    <button class="btn sm" @click="flash('新增模型请到「模型管理」面板，那里写的是真实 CRUD')">
      ＋ 添加模型
    </button>
    <span style="position: relative; display: inline-block">
      <button class="btn ghost sm" @click="menuOpen = !menuOpen">更多 ▾</button>
      <div v-if="menuOpen" class="menu-pop open">
        <button @click="refresh">刷新目录</button>
        <button @click="exportCsv">导出目录</button>
        <div class="sep"></div>
        <button @click="resetDefaults">恢复默认</button>
      </div>
    </span>
  </div>

  <div v-if="notice" class="save-hint">{{ notice }}</div>
  <p v-if="err" class="pwd-msg err">{{ err }}</p>

  <div class="toolrow" style="margin-top: 24px">
    <div class="left">
      <div class="set-search">
        <svg><use href="#i-search" /></svg>
        <input v-model="filters.q" placeholder="搜索模型 ID 或名称" />
      </div>
      <select v-model="filters.vendor">
        <option value="all">全部厂商</option>
        <option v-for="v in vendors.filter((x) => x !== 'all')" :key="v" :value="v">{{ v }}</option>
      </select>
      <select v-model="filters.type">
        <option value="all">全部类型</option>
        <option value="chat">对话</option>
        <option value="embedding">Embedding</option>
        <option value="rerank">重排</option>
        <option value="vision">视觉</option>
      </select>
      <label style="display: flex; align-items: center; gap: 6px; font-size: 12px; color: var(--text2); margin: 0">
        <input v-model="filters.dirtyOnly" type="checkbox" />只看已修改
      </label>
    </div>
    <span class="muted" style="font-size: 12px" id="catalogMeta">{{ meta }}</span>
  </div>

  <div class="card table-wrap" style="padding: 0">
    <table>
      <thead>
        <tr>
          <th>模型</th>
          <th>类型</th>
          <th>上下文 / 输出</th>
          <th>能力</th>
          <th>来源</th>
          <th>操作</th>
        </tr>
      </thead>
      <tbody id="catalogBody">
        <tr v-for="item in rows" :key="item.id">
          <td>
            <b>{{ item.name }}</b>
            <div class="muted">{{ providerOf(item) || '未标注' }} · {{ item.display_name || item.name }}</div>
          </td>
          <td>{{ TYPE_LABEL[item.type] || item.type }}</td>
          <td>
            {{ fmtTokens(num(item, 'context_window')) }} / {{ fmtTokens(num(item, 'max_output_tokens')) }}
          </td>
          <td>
            <span v-for="cap in caps(item)" :key="cap" class="pill">{{ cap }}</span>
            <span v-if="!caps(item).length" class="muted">—</span>
          </td>
          <td>{{ item.is_default ? '默认' : '内置' }}</td>
          <td><span class="mini-link" @click="openDrawer(item)">编辑</span></td>
        </tr>
      </tbody>
    </table>
    <div v-if="!rows.length" class="empty" id="catalogNone" style="padding: 30px 10px">
      <h4>没有符合条件的模型</h4>
      <p>调整搜索关键词或筛选条件后再试。</p>
    </div>
  </div>

  <!-- 目录参数抽屉 -->
  <div v-if="drawer.open" class="modal-mask drawer" @click.self="closeDrawer">
    <div class="modal-box" role="dialog" aria-modal="true" aria-label="目录参数">
      <div class="modal-head">
        <div>
          <h3>目录参数 · {{ drawer.item?.name }}</h3>
          <p>留空即恢复内置默认值</p>
        </div>
        <button class="x" aria-label="关闭" @click="closeDrawer">
          <svg class="ico"><use href="#i-x" /></svg>
        </button>
      </div>
      <div class="modal-body">
        <div class="modal-tip">修改后各空间添加模型时的默认参数立即生效。</div>
        <div class="form-grid" style="margin-top: 12px">
          <div>
            <label for="cd-display">显示名称</label>
            <input id="cd-display" v-model="draft.display_name" class="input" type="text" />
          </div>
          <div>
            <label for="cd-name">上游模型 ID</label>
            <input id="cd-name" v-model="draft.name" class="input" type="text" />
            <div class="hint">调用上游时使用的 model 名</div>
          </div>
          <div>
            <label for="cd-type">类型</label>
            <input id="cd-type" class="input" type="text" :value="TYPE_LABEL[String(draft.type)] || draft.type" readonly />
          </div>
          <div>
            <label for="cd-provider">厂商</label>
            <input id="cd-provider" v-model="draft.provider" class="input" type="text" />
          </div>
          <div>
            <label for="cd-base">接口地址</label>
            <input id="cd-base" v-model="draft.base_url" class="input" type="text" />
            <div class="hint">OpenAI 兼容模式根地址</div>
          </div>
          <div v-if="draft.type === 'embedding'">
            <label for="cd-dim">向量维度</label>
            <input id="cd-dim" v-model.number="draft.dim" class="input" type="number" />
          </div>
        </div>
        <p v-if="testResult" class="pwd-msg" style="margin-top: 10px">{{ testResult }}</p>
      </div>
      <div class="modal-foot">
        <button class="btn ghost" :disabled="testing" @click="runTest">{{ testing ? '测试中…' : '测试连接' }}</button>
        <button class="btn" :disabled="saving" @click="save">{{ saving ? '保存中…' : '保存' }}</button>
      </div>
    </div>
  </div>
</template>
