<script setup lang="ts">
import { t } from '@/i18n'
/**
 * 系统设置面板（§3.8）。
 *
 * 2026-12-07 产品要求（13.docx 第 6 条）：
 *   - 将「新空间默认存储配额（GB）」并入本模块；
 *   - 删除「空间默认值」页签；
 *   - 原「注册与访问」更名为「系统设置」（页签收敛为一个，不再分页）。
 *
 * 历史精简（12.docx）：已移除「用户管理」「运行与并发」「每用户最大空间数」
 * 「新空间默认存储配额（MB）」「应用到所有现有空间」「邀请已注册用户时自动加入」。
 *
 * 写入仍是「改动即落库」（无保存按钮），走 PUT /v1/settings/system。
 */
import { onMounted, reactive, ref } from 'vue'
import { getSystem, updateSystem, type SystemPanel } from '@/api/settings'

const panel = ref<SystemPanel | null>(null)
const err = ref('')
const notice = ref('')
const saving = ref(false)

const form = reactive({
  registration_mode: 'self_serve',
  complex_password_enabled: true,
  self_service_creation_enabled: true,
  space_strategy: 'create_personal',
  space_quota: 0,
  default_role: 'contributor'
})

/** 0 = 不限；>0 = 指定 GB 上限。 */
const quotaUnlimited = ref(true)

/** 注册默认空间策略可选项（与后端 SPACE_STRATEGIES 一一对应）。 */
const SPACE_STRATEGY_OPTIONS = [
  { value: 'create_personal', label: '自动创建个人空间' },
  { value: 'tenantless', label: '仅创建账户' },
  { value: 'none', label: '不创建空间' }
]

function flash(message: string): void {
  notice.value = message
  window.setTimeout(() => {
    if (notice.value === message) notice.value = ''
  }, 2400)
}

async function loadSystem(): Promise<void> {
  err.value = ''
  try {
    panel.value = await getSystem()
    Object.assign(form, panel.value.values)
    quotaUnlimited.value = Number(form.space_quota) <= 0
  } catch (e) {
    err.value = e instanceof Error ? e.message : '读取系统设置失败'
  }
}

/** 参考设计无「保存」按钮：改动即落库。 */
async function persist(patch: Partial<SystemPanel['values']>, message: string): Promise<void> {
  saving.value = true
  err.value = ''
  try {
    panel.value = await updateSystem(patch)
    Object.assign(form, panel.value.values)
    flash(message)
  } catch (e) {
    err.value = e instanceof Error ? e.message : '保存失败'
    if (panel.value) Object.assign(form, panel.value.values)
  } finally {
    saving.value = false
  }
}

const onRegistrationMode = (): void =>
  void persist({ registration_mode: form.registration_mode }, '注册模式已保存')
const onComplexPassword = (): void =>
  void persist({ complex_password_enabled: form.complex_password_enabled }, '密码复杂度已保存')
const onSelfService = (): void =>
  void persist({ self_service_creation_enabled: form.self_service_creation_enabled }, '自助建空间已保存')
const onQuota = (): void => void persist({ space_quota: Number(form.space_quota) || 0 }, '空间配额已保存')
/** 切到「不限」写 0；切到「指定上限」时若当前为 0 则给一个可编辑的初值。 */
const onQuotaUnlimited = (): void => {
  if (quotaUnlimited.value) {
    form.space_quota = 0
  } else if (Number(form.space_quota) <= 0) {
    form.space_quota = 100
  }
  onQuota()
}
const onSpaceStrategy = (): void =>
  void persist({ space_strategy: form.space_strategy } as never, '注册默认空间策略已保存')

onMounted(loadSystem)
defineExpose({ reload: loadSystem })
</script>

<template>
  <h2>{{ t("系统设置") }}</h2>
  <p class="sub">管理注册方式、密码要求、用户创建空间的规则与新空间默认配额。</p>

  <div v-if="notice" class="save-hint">{{ notice }}</div>
  <p v-if="err" class="pwd-msg err">{{ err }}</p>

  <div class="set-list">
    <div class="set-row">
      <div>
        <div class="lt">注册模式 <span class="badge risk">高风险</span></div>
        <div class="ld">
          开放注册允许任何人创建账号；仅限邀请要求有效邀请链接；禁止注册不允许创建账号，但已有账号仍可接受邀请。保存后立即生效。
        </div>
      </div>
      <div class="ctl">
        <select v-model="form.registration_mode" :disabled="saving" @change="onRegistrationMode">
          <option v-for="opt in panel?.options.registration_mode ?? []" :key="opt.value" :value="opt.value">
            {{ opt.label }}
          </option>
        </select>
      </div>
    </div>
    <div class="set-row">
      <div>
        <div class="lt">启用复杂密码</div>
        <div class="ld">
          开启后密码必须包含大小写字母、数字和特殊字符。修改后立即生效，只影响新注册用户或新密码修改/重置。
        </div>
      </div>
      <div class="ctl">
        <button
          class="switch"
          :class="{ on: form.complex_password_enabled }"
          role="switch"
          :aria-checked="form.complex_password_enabled"
          aria-label="启用复杂密码"
          @click="form.complex_password_enabled = !form.complex_password_enabled; onComplexPassword()"
        ></button>
      </div>
    </div>
    <div class="set-row">
      <div>
        <div class="lt">注册默认空间策略</div>
        <div class="ld">
          公开注册后的空间初始化策略。create_personal 会自动创建个人空间并授予 Owner；tenantless 仅创建账户，用户需要接受邀请或主动创建空间；none 不创建任何空间。保存后立即落库，并在 /auth/config 下发。
        </div>
      </div>
      <div class="ctl">
        <select
          id="spaceStrategy"
          v-model="form.space_strategy"
          :disabled="saving"
          @change="onSpaceStrategy"
        >
          <option v-for="opt in SPACE_STRATEGY_OPTIONS" :key="opt.value" :value="opt.value">
            {{ opt.label }}
          </option>
        </select>
      </div>
    </div>
    <div class="set-row">
      <div>
        <div class="lt">允许用户自助创建空间</div>
        <div class="ld">
          是否允许非超管用户主动创建空间。关闭后，普通用户只能通过邀请加入已有空间；跨空间管理员仍可创建。修改后立即生效。
        </div>
      </div>
      <div class="ctl">
        <button
          class="switch"
          :class="{ on: form.self_service_creation_enabled }"
          role="switch"
          :aria-checked="form.self_service_creation_enabled"
          aria-label="允许用户自助创建空间"
          @click="form.self_service_creation_enabled = !form.self_service_creation_enabled; onSelfService()"
        ></button>
      </div>
    </div>
    <!-- 13.docx 第 6 条：新空间默认存储配额从「空间默认值」并入本模块 -->
    <div class="set-row">
      <div>
        <div class="lt">新空间默认存储配额</div>
        <div class="ld">
          新建空间时默认分配的存储容量上限，包含向量、原文、文本、索引等。默认「不限」，本部署不对空间施加容量上限；如需限制可改为指定 GB 数。仅在创建时读取，修改后只对之后新建的空间生效。
        </div>
      </div>
      <div class="ctl">
        <label class="quota-opt">
          <input v-model="quotaUnlimited" type="radio" :value="true" :disabled="saving" @change="onQuotaUnlimited" />
          不限
        </label>
        <label class="quota-opt">
          <input v-model="quotaUnlimited" type="radio" :value="false" :disabled="saving" @change="onQuotaUnlimited" />
          指定上限
        </label>
        <input
          v-if="!quotaUnlimited"
          v-model.number="form.space_quota"
          type="number"
          min="1"
          style="width: 120px"
          :disabled="saving"
          @change="onQuota"
        />
        <span v-if="!quotaUnlimited" class="quota-unit">GB</span>
      </div>
    </div>
  </div>

</template>

<style scoped>
/* 配额「不限 / 指定上限」单选：与 .ctl 的右对齐 flex 同排，保持一行不换行 */
.quota-opt {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  white-space: nowrap;
  cursor: pointer;
  font-size: calc(13px + var(--fs, 0px));
}
.quota-opt input[type='radio'] {
  margin: 0;
  cursor: pointer;
}
.quota-unit {
  font-size: calc(13px + var(--fs, 0px));
  opacity: 0.75;
}
</style>