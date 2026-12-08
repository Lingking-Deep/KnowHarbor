<script setup lang="ts">
import { t } from '@/i18n'
/**
 * 解析引擎面板（SETTINGS_FULL_TASK §3.7）—— 形态对齐设计源 `data-panel="parsers"`：
 * `.engine-grid` 内一排 `.engine-card`（`.el` 字标 / `.en` 名称 + 默认徽标 / `.ed` 描述 / `.es` 可用状态）。
 *
 * 引擎不是装饰：上传时会用「默认引擎」真实解析文件（docx/pdf/txt/md），
 * 因此 `simple` 与 `markitdown` 出来的分片内容是不一样的。
 *
 * 数据来源：GET/POST/PATCH/DELETE /v1/settings/parsers（真实 CRUD）。
 * 卡片目录固定 7 张，与设计源一一对应；其中后端真正实现的 3 个
 * （simple / markitdown / python-docx）显示「可用」，其余显示「不可用」——
 * 不假装实现了 DocReader / OpenDataLoader / anydoc / MinerU。
 */
import { onMounted, reactive, ref, computed } from 'vue'
import {
  createParser,
  deleteParser,
  getParsers,
  updateParser,
  type ParsersPanel,
  type ParserItem
} from '@/api/settings'

interface Draft {
  label: string
  description: string
  priority: number
}

/**
 * 卡片目录：**只保留本部署真实可用的引擎**（用户要求「不可用的直接删除掉，禁止占位」）。
 *
 * 2026-12-07 产品要求（12.docx 润色版 Page 3 图7）：在界面上明确标注每种引擎**支持的文档类型**。
 * `formats` 与后端 `parse_service.parse_to_blocks` 的真实分支一一对应，不夸口。
 */
const CARD_ORDER: Array<{
  impl: string
  letter: string
  name: string
  desc: string
  formats: string[]
}> = [
  {
    impl: 'simple',
    letter: 'S',
    name: 'Simple',
    desc: '简单格式 & 图片解析（无需外部服务）',
    formats: ['.txt', '.md', '.docx', '.pdf']
  },
  {
    impl: 'markitdown',
    letter: 'M',
    name: 'MarkItDown',
    desc: 'Microsoft MarkItDown 文档转换工具（PDF/Office/HTML 等）',
    formats: ['.docx', '.pdf', '.txt', '.md']
  },
  {
    impl: 'python-docx',
    letter: 'P',
    name: 'Python-Docx',
    desc: '进程内 docx 段落解析（保留段落结构）',
    formats: ['.docx']
  }
]

/** 设计源没列、但本部署真实现了的引擎——注册后才追加 */
const EXTRA_LABEL: Record<string, { letter: string; name: string; desc: string }> = {}

const panel = ref<ParsersPanel | null>(null)
const drafts = reactive<Record<string, Draft>>({})
const err = ref('')
const notice = ref('')
const busy = reactive<Record<string, boolean>>({})

const manageOpen = ref(false)
const createOpen = ref(false)
const savingParser = ref(false)
const formError = ref('')
const newForm = reactive({ id: '', label: '', description: '', priority: 30 })

function flash(message: string): void {
  notice.value = message
  window.setTimeout(() => {
    if (notice.value === message) notice.value = ''
  }, 2600)
}

function rowOf(impl: string): ParserItem | null {
  return (panel.value?.options ?? []).find((i) => i.id === impl) || null
}

/** 后端真实实现的 impl 列表（GET /settings/parsers 的 impls） */
function implemented(impl: string): boolean {
  return (panel.value?.impls ?? []).includes(impl)
}

const cards = computed(() => {
  const base = CARD_ORDER.map((c) => {
    const row = rowOf(c.impl)
    return {
      ...c,
      available: implemented(c.impl),
      row,
      isDefault: !!row?.is_default,
      enabled: row ? row.enabled : false
    }
  })
  // 设计源没有、但本部署已注册的引擎（如 python-docx）追加在末尾，保证功能不丢
  const extras = (panel.value?.options ?? [])
    .filter((o) => !CARD_ORDER.some((c) => c.impl === o.id))
    .map((o) => {
      const meta = EXTRA_LABEL[o.id] || {
        letter: (o.label || o.id).slice(0, 1).toUpperCase(),
        name: o.label || o.id,
        desc: o.description || '',
        formats: [] as string[]
      }
      return {
        impl: o.id,
        ...meta,
        formats: (meta as { formats?: string[] }).formats ?? [],
        available: implemented(o.id),
        row: o,
        isDefault: !!o.is_default,
        enabled: o.enabled
      }
    })
  return [...base, ...extras]
})

function syncDrafts(): void {
  for (const item of panel.value?.options ?? []) {
    drafts[item.id] = {
      label: item.label,
      description: item.description,
      priority: item.priority
    }
  }
}

async function load(): Promise<void> {
  err.value = ''
  try {
    panel.value = await getParsers()
    syncDrafts()
  } catch (e) {
    err.value = e instanceof Error ? e.message : '读取解析引擎失败'
  }
}

/** 点卡片 = 设为默认（与设计源 pickParser 行为一致） */
async function pick(impl: string): Promise<void> {
  if (!implemented(impl)) {
    flash(`${impl} 未实现：需先部署对应服务，界面只展示状态`)
    return
  }
  const row = rowOf(impl)
  if (!row) {
    flash(`${impl} 尚未注册，先点右上「新增引擎」把它加进来`)
    return
  }
  if (row.is_default) {
    flash(`${impl} 已是默认引擎`)
    return
  }
  busy[impl] = true
  try {
    panel.value = await updateParser(impl, { is_default: true })
    syncDrafts()
    flash(`默认解析引擎已切换为 ${impl}`)
  } catch (e) {
    err.value = e instanceof Error ? e.message : '设置默认失败'
  } finally {
    busy[impl] = false
  }
}

function openCreate(): void {
  formError.value = ''
  const used = new Set((panel.value?.options ?? []).map((i) => i.id))
  const first = (panel.value?.impls ?? []).filter((i) => !used.has(i))[0] || ''
  Object.assign(newForm, {
    id: first,
    label: first === 'python-docx' ? 'Python-Docx 段落引擎' : first,
    description: '',
    priority: 30
  })
  createOpen.value = true
}

async function createOne(): Promise<void> {
  formError.value = ''
  if (!newForm.id) {
    formError.value = '请选择一个引擎实现'
    return
  }
  savingParser.value = true
  try {
    panel.value = await createParser({
      id: newForm.id,
      label: newForm.label || newForm.id,
      description: newForm.description,
      priority: Number(newForm.priority) || 30
    })
    syncDrafts()
    createOpen.value = false
    flash('解析引擎已新增')
  } catch (e) {
    formError.value = e instanceof Error ? e.message : '新增失败'
  } finally {
    savingParser.value = false
  }
}

async function toggleEnabled(row: ParserItem): Promise<void> {
  busy[row.id] = true
  err.value = ''
  try {
    panel.value = await updateParser(row.id, { enabled: !row.enabled })
    syncDrafts()
  } catch (e) {
    err.value = e instanceof Error ? e.message : '切换失败'
  } finally {
    busy[row.id] = false
  }
}

async function setDefault(row: ParserItem): Promise<void> {
  busy[row.id] = true
  try {
    panel.value = await updateParser(row.id, { is_default: true })
    syncDrafts()
    flash(`默认解析引擎已切换为 ${row.id}`)
  } catch (e) {
    err.value = e instanceof Error ? e.message : '设置默认失败'
  } finally {
    busy[row.id] = false
  }
}

async function removeOne(id: string): Promise<void> {
  if (!window.confirm(`确认删除解析引擎「${id}」？删除后默认引擎会自动回落到其它可用引擎。`)) return
  busy[id] = true
  try {
    panel.value = await deleteParser(id)
    delete drafts[id]
    syncDrafts()
    flash('引擎已删除')
  } catch (e) {
    err.value = e instanceof Error ? e.message : '删除失败'
  } finally {
    busy[id] = false
  }
}

async function saveRow(id: string): Promise<void> {
  const draft = drafts[id]
  if (!draft) return
  busy[id] = true
  try {
    panel.value = await updateParser(id, {
      label: draft.label,
      description: draft.description,
      priority: Number(draft.priority) || 100
    })
    syncDrafts()
    flash('引擎参数已保存')
  } catch (e) {
    err.value = e instanceof Error ? e.message : '保存失败'
  } finally {
    busy[id] = false
  }
}

onMounted(load)
defineExpose({ reload: load })
</script>

<template>
  <h2>{{ t("解析引擎") }}</h2>
  <p class="sub">
    仅展示本地与自部署解析引擎。此处设置优先于服务端环境变量，留空则使用环境变量默认值。
  </p>

  <div v-if="notice" class="save-hint">{{ notice }}</div>
  <p v-if="err" class="pwd-msg err">{{ err }}</p>

  <div class="set-head-actions">
    <button class="btn ghost sm" @click="manageOpen = true">管理启停</button>
    <button class="btn sm" @click="openCreate">＋ 新增引擎</button>
  </div>

  <div class="engine-grid" id="parserGrid">
    <div
      v-for="card in cards"
      :key="card.impl"
      class="engine-card"
      :class="{ 'is-default': card.isDefault }"
      :data-engine="card.name"
      :data-available="card.available"
      @click="pick(card.impl)"
    >
      <div
        class="el"
        :style="card.available ? undefined : 'background:rgba(120,140,160,.14);color:#9fb3c4'"
      >
        {{ card.letter }}
      </div>
      <div>
        <div class="en">
          {{ card.name }}
          <span v-if="card.isDefault" class="badge">默认</span>
        </div>
        <div class="ed">{{ card.row?.description || card.desc }}</div>
        <!-- 产品要求（Page 3 图7）：明确标注该引擎真实支持的文档类型 -->
        <div class="ed fmt-line">
          支持格式：
          <span v-for="f in card.formats" :key="f" class="fmt-chip">{{ f }}</span>
        </div>
      </div>
      <div class="es" :class="{ off: !card.available }">
        <span class="dot"></span>{{ card.available ? (card.row && !card.enabled ? '已停用' : '可用') : '不可用' }}
      </div>
    </div>
  </div>

  <!-- 管理启停：抽屉 -->
  <div v-if="manageOpen" class="modal-mask drawer" @click.self="manageOpen = false">
    <div class="modal-box" role="dialog" aria-modal="true" aria-label="解析引擎管理">
      <div class="modal-head">
        <div>
          <h3>解析引擎管理</h3>
          <p>已注册的引擎：启停、设默认、删除</p>
        </div>
        <button class="x" aria-label="关闭" @click="manageOpen = false">
          <svg class="ico"><use href="#i-x" /></svg>
        </button>
      </div>
      <div class="modal-body">
        <div v-for="row in panel?.options ?? []" :key="row.id" class="key-row" style="margin-bottom: 10px">
          <div>
            <div class="kn">
              {{ row.label || row.id }}
              <span v-if="row.is_default" class="badge">默认</span>
            </div>
            <div class="km">{{ row.id }} · 优先级 {{ row.priority }}</div>
          </div>
          <div class="es">
            <button
              class="switch"
              :class="{ on: row.enabled }"
              role="switch"
              :aria-checked="row.enabled"
              :aria-label="`启用 ${row.id}`"
              @click="toggleEnabled(row)"
            ></button>
            <button class="btn ghost sm" :disabled="row.is_default" @click="setDefault(row)">设默认</button>
            <button class="btn ghost sm" @click="removeOne(row.id)">删除</button>
          </div>
        </div>
        <p v-if="!(panel?.options ?? []).length" class="muted">还没有注册任何引擎。</p>
      </div>
      <div class="modal-foot">
        <button class="btn ghost" @click="manageOpen = false">关闭</button>
        <button class="btn" :disabled="savingParser" @click="openCreate(); manageOpen = false">＋ 新增引擎</button>
      </div>
    </div>
  </div>

  <!-- 新增引擎：抽屉 -->
  <div v-if="createOpen" class="modal-mask drawer" @click.self="createOpen = false">
    <div class="modal-box" role="dialog" aria-modal="true" aria-label="新增解析引擎">
      <div class="modal-head">
        <div>
          <h3>新增解析引擎</h3>
          <p>只接受后端真实实现的 impl</p>
        </div>
        <button class="x" aria-label="关闭" @click="createOpen = false">
          <svg class="ico"><use href="#i-x" /></svg>
        </button>
      </div>
      <div class="modal-body">
        <div class="form-grid">
          <div>
            <label for="pe-impl">引擎实现</label>
            <select id="pe-impl" v-model="newForm.id" class="input">
              <option value="">请选择</option>
              <option v-for="impl in panel?.impls ?? []" :key="impl" :value="impl">{{ impl }}</option>
            </select>
            <div class="hint">后端只允许 simple / markitdown / python-docx</div>
          </div>
          <div>
            <label for="pe-label">显示名</label>
            <input id="pe-label" v-model="newForm.label" class="input" type="text" />
          </div>
          <div>
            <label for="pe-desc">描述</label>
            <input id="pe-desc" v-model="newForm.description" class="input" type="text" />
          </div>
          <div>
            <label for="pe-pri">优先级</label>
            <input id="pe-pri" v-model.number="newForm.priority" class="input" type="number" min="1" max="999" />
          </div>
        </div>
        <p v-if="formError" class="pwd-msg err" style="margin-top: 10px">{{ formError }}</p>
      </div>
      <div class="modal-foot">
        <button class="btn ghost" @click="createOpen = false">取消</button>
        <button class="btn" :disabled="savingParser" @click="createOne">
          {{ savingParser ? '新增中…' : '新增' }}
        </button>
      </div>
    </div>
  </div>
</template>
<style scoped>
/* 引擎支持格式标签（产品要求 Page 3 图7）；仅新增样式，不动参考的 .engine-card 几何 */
.fmt-line {
  display: flex;
  align-items: center;
  gap: 5px;
  flex-wrap: wrap;
  margin-top: 4px;
}
.fmt-chip {
  display: inline-block;
  padding: 0 5px;
  border-radius: 4px;
  border: 1px solid var(--border2);
  background: var(--panel3);
  color: var(--text2);
  font-size: calc(10.5px + var(--fs, 0px));
  line-height: 17px;
  font-family: var(--mono);
}
</style>
