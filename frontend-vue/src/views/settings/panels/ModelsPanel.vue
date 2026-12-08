<script setup lang="ts">
import { t } from '@/i18n'
/**
 * 模型配置面板（SETTINGS_FULL_TASK §3.5）—— 四类模型增删改查 + 连通性测试。
 *
 * 数据源：`GET /v1/models`（返回数组）。写操作走 POST/PATCH/DELETE `/v1/models`，
 * 测试走 `POST /v1/models/{id}/test`（后端保证失败也是 200 + ok:false）。
 *
 * 表单不含 API Key 输入框：密钥只走环境变量，界面绝不收集、不回显。
 */
import { computed, onMounted, reactive, ref } from 'vue'
import {
  createModel,
  deleteModel,
  listModels,
  testModel,
  updateModel,
  type ModelItem,
  type ModelPayload,
  type ModelType
} from '@/api/settings'
import { useUiStore } from '@/stores/ui'

const TABS: Array<{ value: 'all' | ModelType; label: string }> = [
  { value: 'all', label: '全部' },
  { value: 'chat', label: '对话' },
  { value: 'embedding', label: 'Embedding' },
  { value: 'rerank', label: 'Rerank' },
  { value: 'vision', label: '视觉' }
]
const TYPE_LABEL: Record<string, string> = {
  chat: '对话',
  embedding: 'Embedding',
  rerank: '重排',
  vision: '视觉'
}
const PROVIDER_HINT: Record<string, string> = {
  dashscope: 'https://dashscope.aliyuncs.com/compatible-mode/v1',
  siliconflow: 'https://api.siliconflow.cn/v1',
  openai: 'https://api.openai.com/v1'
}

const items = ref<ModelItem[]>([])
const loading = ref(false)
const err = ref('')
const notice = ref('')
const tab = ref<'all' | ModelType>('all')
const query = ref('')
const testing = ref<Record<string, boolean>>({})
/** ··· 更多操作的下拉（参考 .mini-actions 里第二个按钮） */
const menuFor = ref('')
/** 模型测试抽屉（参考 head-actions 的「模型测试」按钮） */
const testDrawer = ref(false)

const ui = useUiStore()

/** 参考 head-actions 的「模型目录」→ 切到 catalog 面板 */
function goCatalog(): void {
  ui.setSettingsPanel('catalog')
}

function toggleMenu(id: string): void {
  menuFor.value = menuFor.value === id ? '' : id
}
const testResult = reactive<Record<string, { ok: boolean; reason: string; elapsed_ms: number }>>({})

const modalOpen = ref(false)
const editingId = ref('')
const saving = ref(false)
const formError = ref('')
const form = reactive<ModelPayload>({
  name: '',
  display_name: '',
  type: 'chat',
  provider: 'dashscope',
  base_url: '',
  dim: 1024
})

const tabs = computed(() =>
  TABS.map((t) => ({
    ...t,
    count: items.value.filter((i) => t.value === 'all' || i.type === t.value).length
  }))
)

/**
 * `/v1/models` 的厂商与地址在 `parameters` 里（后端 `_to_response` 的 DTO 形状），
 * 不在顶层。面板早先直接读 `item.provider`，所以 5 条全部落到「未填厂商」——
 * 数据其实一直是有的（`{"provider":"dashscope","base_url":"..."}`）。
 *
 * 这里只做「读取路径兼容」：顶层有就用顶层，否则取 parameters，都没有才显示「未标注」。
 * 不改后端、不改 `/models` 契约、不改 models 表数据。
 */
interface ModelRaw extends ModelItem {
  parameters?: {
    provider?: string
    base_url?: string
    dim?: number
    embedding_parameters?: { dimensions?: number }
  }
}

function providerOf(item: ModelItem): string {
  const raw = item as ModelRaw
  return String(raw.provider || raw.parameters?.provider || '').trim()
}

function baseUrlOf(item: ModelItem): string {
  const raw = item as ModelRaw
  return String(raw.base_url || raw.parameters?.base_url || '').trim()
}

function dimOf(item: ModelItem): number | null {
  const raw = item as ModelRaw
  const dim = raw.dim ?? raw.parameters?.dim ?? raw.parameters?.embedding_parameters?.dimensions
  return typeof dim === 'number' && dim > 0 ? dim : null
}

const filtered = computed(() => {
  const q = query.value.trim().toLowerCase()
  return items.value.filter((item) => {
    const typeOk = tab.value === 'all' || item.type === tab.value
    const queryOk =
      !q ||
      item.name.toLowerCase().includes(q) ||
      item.display_name.toLowerCase().includes(q) ||
      providerOf(item).toLowerCase().includes(q)
    return typeOk && queryOk
  })
})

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
    items.value = await listModels()
  } catch (e) {
    err.value = e instanceof Error ? e.message : '模型列表读取失败'
  } finally {
    loading.value = false
  }
}

function openCreate(): void {
  editingId.value = ''
  formError.value = ''
  Object.assign(form, {
    name: '',
    display_name: '',
    type: 'chat',
    provider: 'dashscope',
    base_url: '',
    dim: 1024
  })
  modalOpen.value = true
}

function openEdit(item: ModelItem): void {
  editingId.value = item.id
  formError.value = ''
  Object.assign(form, {
    name: item.name,
    display_name: item.display_name,
    type: item.type as ModelType,
    provider: providerOf(item) || 'dashscope',
    base_url: baseUrlOf(item),
    dim: dimOf(item) ?? 1024
  })
  modalOpen.value = true
}

function closeModal(): void {
  modalOpen.value = false
  saving.value = false
}

async function save(): Promise<void> {
  formError.value = ''
  if (!form.name?.trim()) {
    formError.value = '请填写模型 ID'
    return
  }
  saving.value = true
  try {
    const payload: ModelPayload = {
      name: form.name.trim(),
      display_name: (form.display_name || form.name).trim(),
      provider: form.provider,
      base_url: form.base_url
    }
    if (editingId.value) {
      await updateModel(editingId.value, payload)
      if (form.type === 'embedding') {
        await updateModel(editingId.value, { dim: Number(form.dim) || 1024 })
      }
      flash('模型已更新')
    } else {
      payload.type = form.type
      if (form.type === 'embedding') payload.dim = Number(form.dim) || 1024
      await createModel(payload)
      flash('模型已新增')
    }
    closeModal()
    await load()
  } catch (e) {
    formError.value = e instanceof Error ? e.message : '保存失败'
  } finally {
    saving.value = false
  }
}

async function remove(item: ModelItem): Promise<void> {
  if (!window.confirm(`确认删除模型「${item.display_name || item.name}」？`)) return
  try {
    await deleteModel(item.id)
    delete testResult[item.id]
    flash('模型已删除')
    await load()
  } catch (e) {
    err.value = e instanceof Error ? e.message : '删除失败'
  }
}

async function runTest(item: ModelItem): Promise<void> {
  testing.value[item.id] = true
  try {
    const result = await testModel(item.id)
    testResult[item.id] = { ok: result.ok, reason: result.reason, elapsed_ms: result.elapsed_ms }
  } catch (e) {
    testResult[item.id] = {
      ok: false,
      reason: e instanceof Error ? e.message : '测试请求失败',
      elapsed_ms: 0
    }
  } finally {
    testing.value[item.id] = false
  }
}

function baseUrlHint(): string {
  return PROVIDER_HINT[String(form.provider || '')] || 'https://…/v1'
}

onMounted(load)
defineExpose({ reload: load })
</script>

<template>
  <h2>模型配置 <span class="badge">?</span></h2>
  <p class="sub">管理不同类型的 AI 模型，支持 Ollama 本地模型和远程 API</p>

  <div v-if="notice" class="save-hint">{{ notice }}</div>

  <div class="set-head-actions">
    <button class="btn ghost sm" @click="goCatalog">模型目录</button>
    <button class="btn ghost sm" @click="testDrawer = true">模型测试</button>
    <button class="btn sm" @click="openCreate">＋ 添加模型</button>
  </div>

  <div class="toolrow" style="margin-top: 24px">
    <div class="left">
      <div class="set-search">
        <svg><use href="#i-search" /></svg>
        <input v-model="query" placeholder="搜索" />
      </div>
    </div>
  </div>

  <div class="tabs model-tabs">
    <button
      v-for="item in tabs"
      :key="item.value"
      :class="{ active: tab === item.value }"
      @click="tab = item.value"
    >
      {{ item.label }} <span class="badge">{{ item.count }}</span>
    </button>
  </div>

  <p v-if="err" class="pwd-msg err">{{ err }}</p>

  <div class="model-list" id="modelList">
    <div v-for="item in filtered" :key="item.id" class="model-card">
      <div class="ml">
        <svg class="ico">
          <use
            :href="item.type === 'embedding' ? '#i-layers' : item.type === 'vision' ? '#i-eye' : '#i-spark'"
          />
        </svg>
      </div>
      <div style="flex: 1; min-width: 0">
        <div class="mn">
          {{ item.name }}
          <span v-if="item.is_default" class="badge">默认</span>
        </div>
        <div class="mm">
          {{ providerOf(item) || '未标注' }} ·
          <template v-if="item.type === 'embedding' && dimOf(item)">向量维度 {{ dimOf(item) }}</template>
          <template v-else>{{ TYPE_LABEL[item.type] || item.type }} · {{ item.display_name || item.name }}</template>
        </div>
        <div v-if="testResult[item.id]" class="mm mp-test" :class="{ ok: testResult[item.id].ok }">
          {{ testResult[item.id].ok ? '连通正常' : '连通失败' }} ·
          {{ testResult[item.id].reason }} · {{ testResult[item.id].elapsed_ms }}ms
        </div>
      </div>
      <div class="mini-actions">
        <button :aria-label="`编辑 ${item.name}`" @click="openEdit(item)">
          <svg><use href="#i-pencil" /></svg>
        </button>
        <button :aria-label="`更多操作 ${item.name}`" @click="toggleMenu(item.id)">···</button>
        <div v-if="menuFor === item.id" class="menu-pop open mp-menu">
          <button @click="menuFor = ''; runTest(item)">测试连通</button>
          <button @click="menuFor = ''; openEdit(item)">编辑配置</button>
          <div class="sep"></div>
          <button @click="menuFor = ''; remove(item)">删除模型</button>
        </div>
      </div>
    </div>

    <button class="add-card" @click="openCreate">
      <svg class="ico"><use href="#i-plus" /></svg>添加模型
    </button>
  </div>

  <div v-if="!filtered.length" class="empty" id="modelNone">
    <div class="ei"><svg><use href="#i-search" /></svg></div>
    <h4>{{ loading ? '正在读取模型…' : '没有匹配的模型' }}</h4>
    <p>换个关键词，或切换到其他模型类型试试。</p>
  </div>

  <!-- 模型测试抽屉：选一个模型跑连通性 -->
  <div v-if="testDrawer" class="modal-mask drawer" @click.self="testDrawer = false">
    <div class="modal-box" role="dialog" aria-modal="true" aria-label="模型测试">
      <div class="modal-head">
        <div>
          <h3>模型测试</h3>
          <p>逐个测试连通性，失败只返回原因不会 500</p>
        </div>
        <button class="x" aria-label="关闭" @click="testDrawer = false">
          <svg class="ico"><use href="#i-x" /></svg>
        </button>
      </div>
      <div class="modal-body">
        <div v-for="item in items" :key="`test-${item.id}`" class="key-row" style="margin-bottom: 10px">
          <div>
            <div class="kn">{{ item.name }}</div>
            <div class="km">
              {{ providerOf(item) || '未标注' }} · {{ item.base_url || '默认接口' }}
            </div>
            <div v-if="testResult[item.id]" class="km" :class="{ ok: testResult[item.id].ok }">
              {{ testResult[item.id].ok ? '✓ 连通正常' : '✗ ' + testResult[item.id].reason }}
            </div>
          </div>
          <div class="es">
            <button class="btn ghost sm" :disabled="!!testing[item.id]" @click="runTest(item)">
              {{ testing[item.id] ? '测试中…' : '测试' }}
            </button>
          </div>
        </div>
      </div>
      <div class="modal-foot">
        <button class="btn" @click="testDrawer = false">关闭</button>
      </div>
    </div>
  </div>

  <!-- 新增 / 编辑弹窗 -->
  <div v-if="modalOpen" class="modal-mask" @click.self="closeModal">
    <div class="modal-box" role="dialog" aria-modal="true" aria-label="模型配置">
      <div class="modal-head">
        <div>
          <h3>{{ editingId ? '编辑模型' : '新增模型' }}</h3>
          <p>API Key 不在此填写，仅从环境变量读取</p>
        </div>
        <span class="x" @click="closeModal"><svg class="ico"><use href="#i-x" /></svg></span>
      </div>
      <div class="modal-body">
        <div class="pwd-field">
          <label for="mp-name">名称 <span class="req">*</span></label>
          <input id="mp-name" v-model="form.display_name" class="field" type="text" placeholder="例如：通义千问 Plus" />
        </div>
        <div class="pwd-field">
          <label for="mp-type">类型 <span class="req">*</span></label>
          <select id="mp-type" v-model="form.type" class="field" :disabled="!!editingId">
            <option v-for="t in TABS.filter((x) => x.value !== 'all')" :key="t.value" :value="t.value">{{ t.label }}</option>
          </select>
          <p v-if="editingId" class="pwd-msg">类型创建后不可改（换了类型请新建一条）。</p>
        </div>
        <div class="pwd-field">
          <label for="mp-provider">厂商</label>
          <input id="mp-provider" v-model="form.provider" class="field" type="text" placeholder="dashscope / siliconflow / openai" />
        </div>
        <div class="pwd-field">
          <label for="mp-modelid">模型 ID <span class="req">*</span></label>
          <input id="mp-modelid" v-model="form.name" class="field" type="text" placeholder="例如：qwen-plus" />
        </div>
        <div class="pwd-field">
          <label for="mp-base">Base URL</label>
          <input id="mp-base" v-model="form.base_url" class="field" type="text" :placeholder="baseUrlHint()" />
          <p class="pwd-msg">留空则按厂商默认地址（{{ baseUrlHint() }}）。</p>
        </div>
        <div v-if="form.type === 'embedding'" class="pwd-field">
          <label for="mp-dim">向量维度</label>
          <input id="mp-dim" v-model.number="form.dim" class="field" type="number" min="1" max="8192" />
        </div>
        <p v-if="formError" class="pwd-msg err">{{ formError }}</p>
      </div>
      <div class="modal-foot">
        <button class="btn ghost" @click="closeModal">取消</button>
        <button class="btn" :disabled="saving" @click="save">{{ saving ? '保存中…' : '保存' }}</button>
      </div>
    </div>
  </div>
</template>

<style scoped>
/* 只补 ··· 菜单的定位，不动参考已有的 .model-card / .mini-actions 几何。
   .mini-actions 的 position:relative 放在 styles/parity.css（全局），这里只管浮层偏移。 */
.mp-menu {
  position: absolute;
  top: 31px;
  right: 0;
  z-index: 20;
  min-width: 132px;
}
.mp-test {
  margin-top: 4px;
  color: var(--danger);
}
.mp-test.ok {
  color: var(--accent2);
}
</style>
