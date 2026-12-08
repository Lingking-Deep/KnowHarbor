<script setup lang="ts">
import { t } from '@/i18n'
/**
 * 平台 API Key 面板（§3.9）——独立面板，形态对齐设计源 `data-panel="keys"`。
 *
 *   结构：h2(含 badge ?) + p.sub + .set-head-actions(创建) + .empty + .engine-list(.key-row)
 *   数据：GET/POST /v1/settings/api-keys、DELETE /v1/settings/api-keys/{id}
 *   铁律：明文只在创建响应里出现一次；列表只回 masked；库里只存 sha256。
 */
import { onMounted, ref } from 'vue'
import {
  createApiKey,
  listApiKeys,
  revokeApiKey,
  type ApiKeyCreated,
  type ApiKeyItem
} from '@/api/settings'

const keys = ref<ApiKeyItem[]>([])
const err = ref('')
const notice = ref('')
const creating = ref(false)

/* 创建抽屉（.modal-mask.drawer，宽度 430，与设计源一致） */
const drawerOpen = ref(false)
const form = ref({ name: '', scopes: ['read'] as string[], days: '30' })
const SCOPE_GROUPS: Array<{ label: string; hint: string; items: Array<{ value: string; label: string }> }> = [
  {
    label: '读取',
    hint: '可调用检索、文档与空间查询接口',
    items: [{ value: 'read', label: 'read · 只读' }]
  },
  {
    label: '写入',
    hint: '可上传文档、创建空间内容',
    items: [{ value: 'write', label: 'write · 写入' }]
  },
  {
    label: '管理',
    hint: '可管理成员、设置与其它 Key',
    items: [{ value: 'admin', label: 'admin · 管理' }]
  }
]

/* 明文一次性展示 */
const created = ref<ApiKeyCreated | null>(null)
const copied = ref('')
/** 注销的二次确认（就地状态，替代 window.confirm） */
const pendingRevoke = ref('')

function flash(message: string): void {
  notice.value = message
  window.setTimeout(() => {
    if (notice.value === message) notice.value = ''
  }, 2600)
}

async function load(): Promise<void> {
  err.value = ''
  try {
    const data = await listApiKeys()
    // 13.docx 第 7 条：已注销的 Key 不再占用列表位置
    keys.value = (data.items ?? []).filter((k) => !k.revoked)
  } catch (e) {
    err.value = e instanceof Error ? e.message : '读取 API Key 失败'
  }
}

function openDrawer(): void {
  form.value = { name: '', scopes: ['read'], days: '30' }
  drawerOpen.value = true
}

function toggleScope(value: string): void {
  const list = form.value.scopes
  const i = list.indexOf(value)
  if (i >= 0) list.splice(i, 1)
  else list.push(value)
}

function groupState(items: Array<{ value: string }>): { all: boolean; some: boolean } {
  const picked = items.filter((it) => form.value.scopes.includes(it.value)).length
  return { all: picked === items.length, some: picked > 0 && picked < items.length }
}

function toggleGroup(items: Array<{ value: string }>): void {
  const all = items.every((it) => form.value.scopes.includes(it.value))
  for (const it of items) {
    const i = form.value.scopes.indexOf(it.value)
    if (all && i >= 0) form.value.scopes.splice(i, 1)
    if (!all && i < 0) form.value.scopes.push(it.value)
  }
}

async function submit(): Promise<void> {
  err.value = ''
  if (!form.value.name.trim()) {
    err.value = '请填写 Key 名称'
    return
  }
  if (!form.value.scopes.length) {
    err.value = '至少选择一个能力范围'
    return
  }
  creating.value = true
  try {
    created.value = await createApiKey({
      name: form.value.name.trim(),
      scopes: [...form.value.scopes],
      days: form.value.days === '0' ? null : Number(form.value.days)
    })
    drawerOpen.value = false
    await load()
  } catch (e) {
    err.value = e instanceof Error ? e.message : '创建失败'
  } finally {
    creating.value = false
  }
}

/**
 * 注销 Key（原「吊销」）。
 *
 * 13.docx 第 7 条：① 统一更名为「注销」（吊销不适用该场景）；
 * ② 注销后对应条目必须**立即从列表移除**，不得继续占位显示「已注销 —」。
 */
async function revoke(item: ApiKeyItem): Promise<void> {
  // 二次确认改用就地状态（不用 window.confirm：原生弹窗会阻塞渲染与自动化对账）
  if (pendingRevoke.value !== item.id) {
    pendingRevoke.value = item.id
    window.setTimeout(() => {
      if (pendingRevoke.value === item.id) pendingRevoke.value = ''
    }, 4000)
    return
  }
  pendingRevoke.value = ''
  try {
    const data = await revokeApiKey(item.id)
    // 只保留未被注销的条目：注销成功的这条立即从界面消失
    keys.value = (data.items ?? []).filter((k) => !k.revoked)
    flash('Key 已注销')
  } catch (e) {
    err.value = e instanceof Error ? e.message : '注销失败'
  }
}

async function copyPlain(): Promise<void> {
  const text = created.value?.plaintext || ''
  if (!text) return
  try {
    await navigator.clipboard.writeText(text)
    copied.value = '已复制到剪贴板'
  } catch {
    copied.value = '复制失败，请手动选中复制'
  }
}

function closeCreated(): void {
  created.value = null
  copied.value = ''
}

function fmt(raw: string | null): string {
  if (!raw) return '—'
  const d = new Date(raw)
  if (Number.isNaN(d.getTime())) return raw
  const p = (n: number): string => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`
}

onMounted(load)
defineExpose({ reload: load })
</script>

<template>
  <h2>平台 API Key <span class="badge">?</span></h2>
  <p class="sub">
    为跨空间自动化创建平台级凭据；调用空间接口时通过 X-Tenant-ID 指定目标空间。
  </p>

  <div class="set-head-actions">
    <button class="btn sm" @click="openDrawer">＋ 创建平台 API Key</button>
  </div>

  <div v-if="notice" class="save-hint">{{ notice }}</div>
  <p v-if="err" class="pwd-msg err">{{ err }}</p>

  <!-- 空态：与设计源 #keyEmpty 同构（.ei 图标 + h4 + p） -->
  <div v-if="!keys.length" class="empty" style="margin-top: 26px">
    <div class="ei"><svg><use href="#i-key" /></svg></div>
    <h4>暂无平台 API Key</h4>
    <p>创建平台级凭据后，即可用于跨空间的自动化调用。填写名称并勾选能力范围即可。</p>
  </div>

  <!-- 有 Key 时：.engine-list > .key-row -->
  <div v-else class="engine-list" id="keyList">
    <div v-for="item in keys" :key="item.id" class="key-row">
      <div>
        <div class="kn">{{ item.name }}</div>
        <div class="km">{{ item.masked }}</div>
        <div class="kc">
          <span v-for="scope in item.scopes" :key="scope" class="pill">{{ scope }}</span>
          <span class="pill">创建 {{ fmt(item.created_at) }}</span>
          <span class="pill">最后使用 {{ fmt(item.last_used_at) }}</span>
        </div>
      </div>
      <div class="es">
        <span class="pill ok">有效</span>
        <button
          class="btn ghost sm"
          :class="{ 'btn-danger': pendingRevoke === item.id }"
          @click="revoke(item)"
        >
          {{ pendingRevoke === item.id ? '确认注销' : '注销' }}
        </button>
      </div>
    </div>
  </div>

  <!-- 创建：右侧抽屉（参考 .modal-mask.drawer，430px 全高） -->
  <div v-if="drawerOpen" class="modal-mask drawer" @click.self="drawerOpen = false">
    <div class="modal-box" role="dialog" aria-modal="true" aria-label="创建平台 API Key">
      <div class="modal-head">
        <div>
          <h3>创建平台 API Key</h3>
          <p>明文只显示一次，关闭后无处再查</p>
        </div>
        <button class="x" aria-label="关闭" @click="drawerOpen = false">
          <svg class="ico"><use href="#i-x" /></svg>
        </button>
      </div>
      <div class="modal-body">
        <div class="modal-tip">
          平台 Key 跨空间生效；调用时用 X-Tenant-ID 指定目标空间。明文仅在创建成功后显示一次。
        </div>
        <div class="form-grid" style="margin-top: 12px">
          <div>
            <label for="ak-name">名称</label>
            <input id="ak-name" v-model="form.name" class="input" type="text" placeholder="例如：数据同步脚本" />
            <div class="hint">用于识别用途</div>
          </div>
          <div>
            <label for="ak-days">有效期</label>
            <select id="ak-days" v-model="form.days" class="input">
              <option value="7">7 天</option>
              <option value="30">30 天</option>
              <option value="90">90 天</option>
              <option value="0">永久</option>
            </select>
          </div>
        </div>

        <div class="chk-group" v-for="group in SCOPE_GROUPS" :key="group.label" style="margin-top: 14px">
          <div class="g-head">
            <b>{{ group.label }}</b>
            <span @click="toggleGroup(group.items)">
              {{ groupState(group.items).all ? '取消全选' : '全选' }}
            </span>
          </div>
          <div class="chk-item" v-for="it in group.items" :key="it.value">
            <label>
              <input
                type="checkbox"
                :checked="form.scopes.includes(it.value)"
                @change="toggleScope(it.value)"
              />
              {{ it.label }}
            </label>
            <div class="hint">{{ group.hint }}</div>
          </div>
        </div>
      </div>
      <div class="modal-foot">
        <button class="btn ghost" @click="drawerOpen = false">取消</button>
        <button class="btn" :disabled="creating" @click="submit">
          {{ creating ? '创建中…' : '创建 API Key' }}
        </button>
      </div>
    </div>
  </div>

  <!-- 明文一次性展示 -->
  <div v-if="created" class="modal-mask" @click.self="closeCreated">
    <div class="modal-box" role="dialog" aria-modal="true" aria-label="API Key 已创建">
      <div class="modal-head">
        <div>
          <h3>API Key 已创建</h3>
          <p>明文只显示这一次，关闭后无处再查</p>
        </div>
        <button class="x" aria-label="关闭" @click="closeCreated">
          <svg class="ico"><use href="#i-x" /></svg>
        </button>
      </div>
      <div class="modal-body">
        <div class="code-block">{{ created.plaintext }}</div>
        <p class="pwd-msg">{{ created.notice }}</p>
        <p v-if="copied" class="pwd-msg ok">{{ copied }}</p>

        <!-- 13.docx 第 7 条：说明注册流程 / 自动化调用中 api_key 的使用方式 -->
        <div class="api-usage">
          <b>这个 Key 怎么用（注册流程与自动化调用）</b>
          <ol>
            <li>
              <b>调用前先注册拿到 Key</b>：平台账号在「设置 → 平台 API Key → ＋ 创建平台 API Key」
              里登记名称与能力范围（read / write / admin）。注册登记完成后，系统只在
              <b>创建成功的那一次</b>返回明文 <code>kh_…</code>，之后列表里只留掩码
              <code>kh_****JErU</code>；丢了只能注销重建。
            </li>
            <li>
              <b>请求头里带上它</b>：<code>Authorization: Bearer kh_…</code>。服务端按 Key 的
              <code>scopes</code> 判定能做什么，不再要求账号密码。
            </li>
            <li>
              <b>跨空间时指定目标空间</b>：再加一个 <code>X-Tenant-ID: &lt;空间号&gt;</code>，
              表示这次调用作用于哪个知识空间；不指定则用 Key 绑定账号的默认空间。
            </li>
            <li>
              <b>生命周期</b>：有效期到期即失效（可选永久）；不需要了在列表里点「注销」，
              注销后该条目立即从列表移除，旧 Key 立刻不可用。
            </li>
          </ol>
          <p class="api-usage-example">示例（创建后即可直接调用）：</p>
          <div class="code-block">curl -X POST https://&lt;host&gt;/api/v1/qa/ask \
  -H "Authorization: Bearer kh_…" \
  -H "X-Tenant-ID: 10000" \
  -H "Content-Type: application/json" \
  -d '{"question":"违约金过高可以调整吗？","top_k":5}'</div>
        </div>
      </div>
      <div class="modal-foot">
        <button class="btn ghost" @click="copyPlain">复制</button>
        <button class="btn" @click="closeCreated">我已保存</button>
      </div>
    </div>
  </div>
</template>
<style scoped>
/* 仅用于「确认注销」二次确认态着色，不改参考类的任何几何 */
.btn-danger {
  color: #ef8b82;
  border-color: rgba(224, 107, 96, 0.4);
}

/* api_key 使用说明（13.docx 第 7 条）：只在「已创建」卡片里出现，不占面板主界面 */
.api-usage {
  margin-top: 14px;
  padding: 12px 14px;
  border: 1px solid var(--border);
  border-radius: 8px;
  background: var(--panel2);
  font-size: calc(12.5px + var(--fs, 0px));
  line-height: 1.75;
  color: var(--text2);
}
.api-usage b {
  color: var(--text);
}
.api-usage ol {
  margin: 6px 0 0;
  padding-left: 18px;
}
.api-usage li {
  margin-bottom: 4px;
}
.api-usage-example {
  margin: 10px 0 4px;
  color: var(--text3);
}
</style>
