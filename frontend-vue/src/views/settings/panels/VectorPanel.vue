<script setup lang="ts">
import { t } from '@/i18n'
/**
 * 向量数据库引擎面板（SETTINGS_FULL_TASK §3.6）—— 三段参数全部可写。
 *
 *   连接参数：引擎类型 / 集合名 / 向量维度 / 相似度度量
 *   重排参数：开关 / 模型 / 召回条数 / 最终条数
 *   视觉解析：视觉模型 / 服务提供方 / 禁用模型族
 *
 * 联动：重排开启后问答会先召回 `recall_top_n` 条、再截到 `final_top_k`；
 * 向量维度同时用于上传时的 Embedding 请求（见后端 parse 链路）。
 */
import { onMounted, reactive, ref } from 'vue'
import {
  getRerank,
  getVector,
  getVision,
  updateRerank,
  updateVector,
  updateVision,
  type RerankPanel,
  type ValueOption,
  type VisionPanel,
  type VectorPanel
} from '@/api/settings'

const vector = ref<VectorPanel | null>(null)
const rerank = ref<RerankPanel | null>(null)
const vision = ref<VisionPanel | null>(null)

const vForm = reactive({ engine: 'postgresql', collection: 'chunks', dim: 1024, metric: 'cosine' })
const rForm = reactive({ enabled: false, model: '', recall_top_n: 10, final_top_k: 5 })
const sForm = reactive({ model: '', provider: '', forbidden: '' })

const err = ref('')
const notice = ref('')
const saving = reactive({ vector: false, rerank: false, vision: false })
/** 连接/重排/视觉三组参数放进抽屉：面板本体与设计源保持同构（engine-list + add-card + notice） */
const drawerOpen = ref(false)

function flash(message: string): void {
  notice.value = message
  window.setTimeout(() => {
    if (notice.value === message) notice.value = ''
  }, 2600)
}

function syncFromServer(): void {
  if (vector.value) {
    Object.assign(vForm, {
      engine: vector.value.values.engine,
      collection: vector.value.values.collection,
      dim: vector.value.values.dim,
      metric: vector.value.values.metric
    })
  }
  if (rerank.value) Object.assign(rForm, rerank.value.values)
  if (vision.value) {
    Object.assign(sForm, {
      model: vision.value.values.model,
      provider: vision.value.values.provider,
      forbidden: (vision.value.values.forbidden_families || []).join(', ')
    })
  }
}

async function load(): Promise<void> {
  err.value = ''
  try {
    const [v, r, s] = await Promise.all([getVector(), getRerank(), getVision()])
    vector.value = v
    rerank.value = r
    vision.value = s
    syncFromServer()
  } catch (e) {
    err.value = e instanceof Error ? e.message : '读取向量配置失败'
  }
}

async function saveVector(): Promise<void> {
  saving.vector = true
  err.value = ''
  try {
    vector.value = await updateVector({
      engine: vForm.engine,
      collection: vForm.collection.trim(),
      dim: Number(vForm.dim) || 1024,
      metric: vForm.metric
    })
    syncFromServer()
    flash('连接参数已保存')
  } catch (e) {
    err.value = e instanceof Error ? e.message : '保存失败'
  } finally {
    saving.vector = false
  }
}

async function saveRerank(): Promise<void> {
  saving.rerank = true
  err.value = ''
  try {
    rerank.value = await updateRerank({
      enabled: rForm.enabled,
      model: rForm.model,
      recall_top_n: Number(rForm.recall_top_n) || 10,
      final_top_k: Number(rForm.final_top_k) || 5
    })
    syncFromServer()
    flash('重排参数已保存（下次提问即生效）')
  } catch (e) {
    err.value = e instanceof Error ? e.message : '保存失败'
  } finally {
    saving.rerank = false
  }
}

async function saveVision(): Promise<void> {
  saving.vision = true
  err.value = ''
  try {
    vision.value = await updateVision({
      model: sForm.model,
      provider: sForm.provider,
      forbidden_families: sForm.forbidden
        .split(/[,，]/)
        .map((s) => s.trim())
        .filter(Boolean)
    })
    syncFromServer()
    flash('视觉解析参数已保存')
  } catch (e) {
    err.value = e instanceof Error ? e.message : '保存失败'
  } finally {
    saving.vision = false
  }
}

const rerankModels = (): ValueOption[] => rerank.value?.options.models ?? []
const visionModels = (): ValueOption[] => vision.value?.options.models ?? []
const providers = (): string[] => vision.value?.options.providers ?? []

onMounted(load)
defineExpose({ reload: load })
</script>
<template>
  <h2>{{ t("向量数据库引擎") }}</h2>
  <p class="sub">注册和管理用于知识库搜索的向量数据库实例。</p>

  <div v-if="notice" class="save-hint">{{ notice }}</div>
  <p v-if="err" class="pwd-msg err">{{ err }}</p>

  <div class="set-section-title">向量数据库</div>
  <div class="engine-list" id="vectorList">
    <div class="engine-card is-default" @click="drawerOpen = true">
      <div class="el" style="background: rgba(80, 140, 230, 0.14); color: #79aaf0">Pg</div>
      <div>
        <div class="en">
          PostgreSQL (pgvector + ParadeDB) <span class="badge">默认</span>
        </div>
        <div class="ed">
          {{ vForm.engine }} · 本地部署 · 集合 {{ vForm.collection }} · {{ vForm.dim }} 维 · {{ vForm.metric }}
        </div>
      </div>
      <div class="es"><span class="dot"></span>运行正常</div>
    </div>
    <button class="add-card" @click="drawerOpen = true">
      <svg class="ico"><use href="#i-plus" /></svg>添加数据库
    </button>
  </div>

  <!-- 连接 / 重排 / 视觉：抽屉（面板本体与设计源同构，参数编辑在这里） -->
  <div v-if="drawerOpen" class="modal-mask drawer" @click.self="drawerOpen = false">
    <div class="modal-box" role="dialog" aria-modal="true" aria-label="向量数据库实例">
      <div class="modal-head">
        <div>
          <h3>向量数据库实例</h3>
          <p>连接、重排、视觉三段参数；保存即落库</p>
        </div>
        <button class="x" aria-label="关闭" @click="drawerOpen = false">
          <svg class="ico"><use href="#i-x" /></svg>
        </button>
      </div>
      <div class="modal-body">
        <div class="form-sec">连接参数</div>
        <div class="form-grid">
          <div>
            <label for="v-engine">引擎类型</label>
            <select id="v-engine" v-model="vForm.engine" class="input">
              <option v-for="e in vector?.options.engine ?? ['postgresql']" :key="e" :value="e">{{ e }}</option>
            </select>
            <div class="hint">当前部署内置 PostgreSQL（pgvector 兼容存储）</div>
          </div>
          <div>
            <label for="v-collection">集合名</label>
            <input id="v-collection" v-model="vForm.collection" class="input" type="text" placeholder="chunks" />
          </div>
          <div>
            <label for="v-dim">向量维度</label>
            <input id="v-dim" v-model.number="vForm.dim" class="input" type="number" min="1" max="8192" />
            <div class="hint">需与 Embedding 输出维度一致，只影响后续入库</div>
          </div>
          <div>
            <label for="v-metric">相似度度量</label>
            <select id="v-metric" v-model="vForm.metric" class="input">
              <option v-for="m in vector?.options.metric ?? ['cosine']" :key="m" :value="m">{{ m }}</option>
            </select>
          </div>
        </div>
        <div style="display: flex; justify-content: flex-end; margin-top: 10px">
          <button class="btn sm" :disabled="saving.vector" @click="saveVector">
            {{ saving.vector ? '保存中…' : '保存连接参数' }}
          </button>
        </div>

        <div class="form-sec" style="margin-top: 18px">重排参数</div>
        <div class="form-grid">
          <div>
            <label>重排开关</label>
            <button
              class="switch"
              :class="{ on: rForm.enabled }"
              role="switch"
              :aria-checked="rForm.enabled"
              aria-label="重排开关"
              @click="rForm.enabled = !rForm.enabled"
            ></button>
            <div class="hint">开启后先召回较多候选，再收敛到最终条数</div>
          </div>
          <div>
            <label for="r-model">重排模型</label>
            <select id="r-model" v-model="rForm.model" class="input">
              <option value="">（未选择）</option>
              <option v-for="m in rerankModels()" :key="m.value" :value="m.value">{{ m.label }}</option>
            </select>
          </div>
          <div>
            <label for="r-recall">召回条数</label>
            <input id="r-recall" v-model.number="rForm.recall_top_n" class="input" type="number" min="1" max="50" />
          </div>
          <div>
            <label for="r-final">最终条数</label>
            <input id="r-final" v-model.number="rForm.final_top_k" class="input" type="number" min="1" max="20" />
            <div class="hint">引用条数随之变化</div>
          </div>
        </div>
        <div style="display: flex; justify-content: flex-end; margin-top: 10px">
          <button class="btn sm" :disabled="saving.rerank" @click="saveRerank">
            {{ saving.rerank ? '保存中…' : '保存重排参数' }}
          </button>
        </div>

        <div class="form-sec" style="margin-top: 18px">视觉解析</div>
        <div class="form-grid">
          <div>
            <label for="s-model">视觉模型</label>
            <select id="s-model" v-model="sForm.model" class="input">
              <option value="">（未选择）</option>
              <option v-for="m in visionModels()" :key="m.value" :value="m.value">{{ m.label }}</option>
            </select>
          </div>
          <div>
            <label for="s-provider">服务提供方</label>
            <select id="s-provider" v-model="sForm.provider" class="input">
              <option value="">（未选择）</option>
              <option v-for="p in providers()" :key="p" :value="p">{{ p }}</option>
            </select>
          </div>
          <div class="full">
            <label for="s-forbidden">禁用模型族</label>
            <input id="s-forbidden" v-model="sForm.forbidden" class="input" type="text" placeholder="例如：doubao, gemini" />
            <div class="hint">逗号分隔；命中的模型族不参与视觉解析</div>
          </div>
        </div>
        <div style="display: flex; justify-content: flex-end; margin-top: 10px">
          <button class="btn sm" :disabled="saving.vision" @click="saveVision">
            {{ saving.vision ? '保存中…' : '保存视觉参数' }}
          </button>
        </div>

      </div>
      <div class="modal-foot">
        <button class="btn ghost" @click="drawerOpen = false">关闭</button>
        <button class="btn" @click="saveVector(); saveRerank(); saveVision()">全部保存</button>
      </div>
    </div>
  </div>
</template>
