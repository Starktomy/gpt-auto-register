<script setup>
import { computed, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { changePassword } from '@/api/register'
import { copyText, getErrorMessage } from '@/api/request'

const props = defineProps({
  modelValue: { type: Boolean, default: false },
  emails: { type: Array, default: () => [] },
  proxy: { type: String, default: '' },
})
const emit = defineEmits(['update:modelValue', 'done'])

const visible = computed({
  get: () => props.modelValue,
  set: (v) => emit('update:modelValue', v),
})

const passwordMode = ref('random') // 'random' | 'custom'
const customPassword = ref('')
const changeMode = ref('auto') // 'auto' | 'reset' | 'reauth'
const alsoRotate2fa = ref(false)
const running = ref(false)
const results = ref([])

const targetEmails = computed(() =>
  (props.emails || []).map((e) => String(e || '').trim().toLowerCase()).filter(Boolean),
)

watch(
  () => props.modelValue,
  (open) => {
    if (!open) return
    passwordMode.value = 'random'
    customPassword.value = ''
    changeMode.value = 'auto'
    alsoRotate2fa.value = false
    results.value = []
  },
)

async function runChange() {
  if (!targetEmails.value.length) {
    ElMessage.warning('没有选中的账号')
    return
  }
  if (passwordMode.value === 'custom' && customPassword.value.length < 12) {
    ElMessage.warning('自定义新密码至少需要 12 位')
    return
  }
  running.value = true
  results.value = []
  let okCount = 0
  try {
    for (const email of targetEmails.value) {
      try {
        const res = await changePassword({
          email,
          new_password: passwordMode.value === 'custom' ? customPassword.value : '',
          mode: changeMode.value,
          proxy: props.proxy || '',
          also_rotate_2fa: alsoRotate2fa.value,
        })
        okCount++
        results.value.push({
          email,
          ok: true,
          mode: res.mode || changeMode.value,
          password: res.password || '',
          totp_secret: res.totp_secret || '',
          totp_error: res.totp_error || '',
          error: '',
        })
      } catch (e) {
        results.value.push({
          email,
          ok: false,
          mode: changeMode.value,
          password: '',
          totp_secret: '',
          totp_error: '',
          error: getErrorMessage(e),
        })
      }
    }
    if (okCount > 0) {
      ElMessage.success(`换密完成：成功 ${okCount} / ${targetEmails.value.length}`)
      emit('done')
    } else {
      ElMessage.error('换密未成功，请查看结果详情')
    }
  } finally {
    running.value = false
  }
}
</script>

<template>
  <el-dialog v-model="visible" title="一键更换 OpenAI 密码" width="760px" top="7vh">
    <el-alert
      type="info" :closable="false" show-icon style="margin-bottom: 14px"
      :title="`已选择 ${targetEmails.length} 个账号`"
      description="换密成功后会立即把新密码写入本地库，并尝试刷新凭证；若勾选「同时绑定/更换 2FA」，会在换密后接着更新 TOTP。"
    />
    <el-form label-width="110px" size="small">
      <el-form-item label="目标账号">
        <div class="mono" style="max-height: 76px; overflow-y: auto; line-height: 1.6">
          <el-tag v-for="e in targetEmails" :key="e" size="small" style="margin: 2px 4px 2px 0">
            {{ e }}
          </el-tag>
        </div>
      </el-form-item>
      <el-form-item label="新密码策略">
        <el-radio-group v-model="passwordMode">
          <el-radio value="random">自动生成 16 位强密码（推荐）</el-radio>
          <el-radio value="custom">自定义统一密码</el-radio>
        </el-radio-group>
      </el-form-item>
      <el-form-item v-if="passwordMode === 'custom'" label="自定义密码">
        <el-input
          v-model="customPassword"
          class="mono"
          placeholder="至少 12 位，含大小写字母、数字和符号"
          show-password
        />
      </el-form-item>
      <el-form-item label="执行模式">
        <el-select v-model="changeMode" style="width: 320px">
          <el-option label="自动（优先旧密码重认证，失败回落邮箱重置）" value="auto" />
          <el-option label="邮箱验证码重置（无需旧密码）" value="reset" />
          <el-option label="仅旧密码重认证（reauth）" value="reauth" />
        </el-select>
      </el-form-item>
      <el-form-item label="联动 2FA">
        <el-switch v-model="alsoRotate2fa" />
        <span class="hint" style="margin-left: 8px">换密后自动绑定或更换 TOTP 2FA</span>
      </el-form-item>
    </el-form>

    <el-table v-if="results.length" :data="results" size="small" style="margin-top: 10px" max-height="240">
      <el-table-column prop="email" label="邮箱" min-width="180" show-overflow-tooltip />
      <el-table-column label="结果" width="90">
        <template #default="{ row }">
          <el-tag :type="row.ok ? 'success' : 'danger'" size="small">
            {{ row.ok ? '成功' : '失败' }}
          </el-tag>
        </template>
      </el-table-column>
      <el-table-column label="新密码 / 原因" min-width="200">
        <template #default="{ row }">
          <el-button
            v-if="row.ok && row.password"
            size="small" text type="primary" class="mono"
            @click="copyText(row.password)"
          >
            {{ row.password }}
          </el-button>
          <span v-else class="hint" style="color: var(--el-color-danger)">{{ row.error }}</span>
        </template>
      </el-table-column>
      <el-table-column label="新 2FA" min-width="160">
        <template #default="{ row }">
          <el-button
            v-if="row.totp_secret"
            size="small" text type="warning" class="mono"
            @click="copyText(row.totp_secret)"
          >
            {{ row.totp_secret }}
          </el-button>
          <span v-else-if="row.totp_error" class="hint" style="color: var(--el-color-warning)">
            {{ row.totp_error }}
          </span>
          <span v-else class="hint">—</span>
        </template>
      </el-table-column>
    </el-table>

    <template #footer>
      <el-button @click="visible = false">关闭</el-button>
      <el-button type="primary" :loading="running" @click="runChange">
        开始换密 ({{ targetEmails.length }})
      </el-button>
    </template>
  </el-dialog>
</template>
