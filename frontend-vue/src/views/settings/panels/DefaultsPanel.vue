<script setup lang="ts">
import { t } from '@/i18n'
/**
 * 默认配置面板（SETTINGS_FULL_TASK §3.4）—— 五个默认项全部改成下拉可写。
 *
 * 选项来自真实数据：
 *   模型  ← `GET /v1/models`（后端按 type 分组下发）
 *   引擎  ← `settings_parsers` 表里已启用的引擎
 * 保存后：`models.is_default` 同步更新，且问答会真实使用「默认对话模型」。
 */
import { onMounted, reactive, ref } from 'vue'
import { getDefaults, updateDefaults, type DefaultsPanel, type ValueOption } from '@/api/settings'

const panel = ref<DefaultsPanel | null>(null)
const form = reactive<{ chat: string; embedding: string; rerank: string; vision: string; parser: string }>({
  chat: '',
  embedding: '',
  rerank: '',
  vision: '',
  parser: ''
})
const err = ref('')
const notice = ref('')
const saving = ref(false)

const ROWS: Array<{ key: 'chat' | 'embedding' | 'rerank' | 'vision' | 'parser'; label: string; hint: string }> = [
  { key: 'chat', label: '默认对话模型', hint: '问答生成使用它；改完下一次提问即生效' },
  { key: 'embedding', label: '默认 Embedding', hint: '上传解析时用于把分片向量化' },
  { key: 'rerank', label: '默认重排', hint: '重排开关打开时用于候选二次排序' },
  { key: 'vision', label: '默认视觉模型', hint: '图片 / 扫描件解析使用' },
  { key: 'parser', label: '默认解析引擎', hint: '上传时用哪个引擎把文件转成段落' }
]

function flash(message: string): void {
  notice.value = message
  window.setTimeout(() => {
    if (notice.value === message) notice.value = ''
  }, 2600)
}

function modelOptions(key: string): ValueOption[] {
  return panel.value?.options.models?.[key] ?? []
}

function sync(): void {
  if (!panel.value) return
  const v = panel.value.values || {}
  form.chat = (v.chat as string) || ''
  form.embedding = (v.embedding as string) || ''
  form.rerank = (v.rerank as string) || ''
  form.vision = (v.vision as string) || ''
  form.parser = (v.parser as string) || ''
}

async function load(): Promise<void> {
  err.value = ''
  try {
    panel.value = await getDefaults()
    sync()
  } catch (e) {
    err.value = e instanceof Error ? e.message : '读取默认配置失败'
  }
}

async function save(): Promise<void> {
  saving.value = true
  err.value = ''
  try {
    panel.value = await updateDefaults({
      chat: form.chat || null,
      embedding: form.embedding || null,
      rerank: form.rerank || null,
      vision: form.vision || null,
      parser: form.parser || null
    })
    sync()
    flash('默认配置已保存')
  } catch (e) {
    err.value = e instanceof Error ? e.message : '保存失败'
  } finally {
    saving.value = false
  }
}

onMounted(load)
defineExpose({ reload: load })
</script>

<template>
  <h2>{{ t("默认配置") }}</h2>
  <p class="sub">
    五个默认项全部从模型库 / 引擎库实时取值，保存后落库并在问答、上传链路真实生效。
  </p>

  <div v-if="notice" class="save-hint">{{ notice }}</div>
  <p v-if="err" class="pwd-msg err">{{ err }}</p>

  <div class="set-list">
    <div v-for="row in ROWS" :key="row.key" class="set-row">
      <div>
        <div class="lt">{{ row.label }}</div>
        <div class="ld">{{ row.hint }}</div>
      </div>
      <div class="ctl">
        <select v-if="row.key !== 'parser'" v-model="form[row.key]">
          <option value="">（未设置）</option>
          <option v-for="opt in modelOptions(row.key)" :key="opt.value" :value="opt.value">
            {{ opt.label }}
          </option>
        </select>
        <select v-else v-model="form.parser">
          <option value="">（未设置）</option>
          <option
            v-for="opt in panel?.options.parsers ?? []"
            :key="opt.value"
            :value="opt.value"
            :disabled="opt.enabled === false"
          >
            {{ opt.label }}{{ opt.enabled === false ? '（已停用）' : '' }}
          </option>
        </select>
      </div>
    </div>
    <div class="set-row">
      <div>
        <div class="lt">保存默认配置</div>
        <div class="ld">写入 <code>settings.defaults</code>，并同步各类型模型的默认标记</div>
      </div>
      <div class="ctl">
        <button class="btn" :disabled="saving" @click="save">{{ saving ? '保存中…' : '保存' }}</button>
      </div>
    </div>
  </div>

</template>
