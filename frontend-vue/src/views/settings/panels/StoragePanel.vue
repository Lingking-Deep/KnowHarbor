<script setup lang="ts">
import { t } from '@/i18n'
/**
 * 存储引擎面板（§3.7 存储部分）——独立面板，形态对齐设计源 `data-panel="storage"`。
 *
 *   结构：h2 + p.sub + .set-section-title + .engine-list(.engine-card.is-default + .add-card) + .notice
 *   数据：GET/PUT /v1/settings/storage（单实例配置：provider / root / status）
 *   说明：本部署只支持**一个**本地存储实例；`.add-card` 打开的是"编辑当前实例"，
 *        不是假装能加多实例 —— 界面文案如实写「当前部署单实例」。
 */
import { onMounted, reactive, ref } from 'vue'
import { getStorage, updateStorage, type StorageItem } from '@/api/settings'

const panel = ref<{ values: StorageItem | null; instances: StorageItem[] } | null>(null)
const form = reactive({ provider: 'local', root: '', status: 'running' })
const err = ref('')
const notice = ref('')
const saving = ref(false)
const drawerOpen = ref(false)

const PROVIDERS = [
  { value: 'local', label: 'LOCAL · 本地磁盘' },
  { value: 's3', label: 'S3 · 对象存储（未实现）' },
  { value: 'oss', label: 'OSS · 阿里云对象存储（未实现）' }
]

function flash(message: string): void {
  notice.value = message
  window.setTimeout(() => {
    if (notice.value === message) notice.value = ''
  }, 2600)
}

function current(): StorageItem | null {
  return panel.value?.values || panel.value?.instances?.[0] || null
}

async function load(): Promise<void> {
  err.value = ''
  try {
    const data = await getStorage()
    panel.value = { values: data.values, instances: data.instances || [] }
    const cur = data.values || data.instances?.[0]
    if (cur) {
      form.provider = cur.provider || 'local'
      form.root = cur.root || ''
      form.status = cur.status === 'disabled' ? 'disabled' : 'running'
    }
  } catch (e) {
    err.value = e instanceof Error ? e.message : '读取存储配置失败'
  }
}

function openDrawer(): void {
  const cur = current()
  if (cur) {
    form.provider = cur.provider || 'local'
    form.root = cur.root || ''
    form.status = cur.status === 'disabled' ? 'disabled' : 'running'
  }
  drawerOpen.value = true
}

async function save(): Promise<void> {
  saving.value = true
  err.value = ''
  try {
    const data = await updateStorage({
      status: form.status,
      provider: form.provider,
      root: form.root.trim()
    })
    panel.value = { values: data.values, instances: data.instances || [] }
    drawerOpen.value = false
    flash('存储配置已保存')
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
  <h2>{{ t("存储引擎") }}</h2>
  <p class="sub">管理文件与图片使用的存储实例：同一类型可以配置多个实例。</p>

  <div v-if="notice" class="save-hint">{{ notice }}</div>
  <p v-if="err" class="pwd-msg err">{{ err }}</p>

  <div class="set-section-title">存储引擎</div>
  <div class="engine-list" id="storageList">
    <div class="engine-card is-default" @click="openDrawer">
      <div class="el"><svg class="ico"><use href="#i-drive" /></svg></div>
      <div>
        <div class="en">
          {{ current()?.name || 'System LOCAL' }} <span class="badge">默认</span>
        </div>
        <div class="ed">
          {{ (current()?.provider || 'local').toUpperCase() }} · {{ current()?.root || '未设置根目录' }}
        </div>
      </div>
      <div class="es" :class="{ off: current()?.status === 'disabled' }">
        <span class="dot"></span>{{ current()?.status === 'disabled' ? '已停用' : '运行正常' }}
      </div>
    </div>
    <button class="add-card" @click="openDrawer">
      <svg class="ico"><use href="#i-plus" /></svg>添加存储实例
    </button>
  </div>

  <!-- 编辑抽屉：参考 .modal-mask.drawer（430 全高） -->
  <div v-if="drawerOpen" class="modal-mask drawer" @click.self="drawerOpen = false">
    <div class="modal-box" role="dialog" aria-modal="true" aria-label="存储实例">
      <div class="modal-head">
        <div>
          <h3>存储实例</h3>
          <p>本部署为单实例配置：保存后立即影响新的上传</p>
        </div>
        <button class="x" aria-label="关闭" @click="drawerOpen = false">
          <svg class="ico"><use href="#i-x" /></svg>
        </button>
      </div>
      <div class="modal-body">
        <div class="form-grid">
          <div>
            <label for="st-provider">类型</label>
            <select id="st-provider" v-model="form.provider" class="input">
              <option v-for="p in PROVIDERS" :key="p.value" :value="p.value">{{ p.label }}</option>
            </select>
            <div class="hint">除 LOCAL 外的类型尚未实现，选择后保存会如实报错</div>
          </div>
          <div>
            <label for="st-root">根目录</label>
            <input id="st-root" v-model="form.root" class="input" type="text" placeholder="D:\知港系统\backend-python" />
            <div class="hint">解析后原文与分片的落盘根路径；停用后上传会被明确拒绝</div>
          </div>
          <div>
            <label for="st-status">状态</label>
            <select id="st-status" v-model="form.status" class="input">
              <option value="running">running（可用）</option>
              <option value="disabled">disabled（停用）</option>
            </select>
          </div>
        </div>
      </div>
      <div class="modal-foot">
        <button class="btn ghost" @click="drawerOpen = false">取消</button>
        <button class="btn" :disabled="saving" @click="save">{{ saving ? '保存中…' : '保存' }}</button>
      </div>
    </div>
  </div>
</template>