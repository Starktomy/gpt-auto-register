<script setup>
import { computed, ref, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { updateCredentials } from '@/api/register'
import { getErrorMessage } from '@/api/request'

const props = defineProps({
  modelValue: { type: Boolean, default: false },
  row: { type: Object, default: null },
})
const emit = defineEmits(['update:modelValue', 'saved'])

const visible = computed({
  get: () => props.modelValue,
  set: (v) => emit('update:modelValue', v),
})

const saving = ref(false)
const email = ref('')
const password = ref('')
const secret = ref('')
const origPassword = ref('')
const origSecret = ref('')

watch(
  () => [props.modelValue, props.row],
  ([open, row]) => {
    if (!open || !row) return
    email.value = row.email || ''
    password.value = row.password || ''
    secret.value = row.totp_secret || ''
    origPassword.value = row.password || ''
    origSecret.value = row.totp_secret || ''
  },
)

async function saveEdit() {
  const pw = password.value
  const sec = secret.value.trim()
  const payload = { email: email.value }
  if (pw !== origPassword.value) payload.password = pw
  if (sec !== origSecret.value) payload.totp_secret = sec
  if (payload.password === undefined && payload.totp_secret === undefined) {
    ElMessage.info('没有改动')
    visible.value = false
    return
  }
  if (payload.totp_secret !== undefined && origSecret.value) {
    try {
      await ElMessageBox.confirm(
        `该账号已有 2FA secret：\n${origSecret.value}\n\n` +
        '覆盖后原 secret 将永久丢失，服务端取不回。\n' +
        '若原 secret 仍是账号上生效的那个，覆盖会导致该号 2FA 永远登不上。',
        '确认覆盖 2FA secret？',
        {
          type: 'warning',
          confirmButtonText: '确认覆盖',
          cancelButtonText: '取消',
          customClass: 'confirm-multiline',
        },
      )
    } catch { return }
  }
  saving.value = true
  try {
    const r = await updateCredentials(payload)
    ElMessage.success(`已保存：${(r.changed || []).join(' + ') || '无改动'}`)
    visible.value = false
    emit('saved')
  } catch (e) {
    ElMessage.error('保存失败: ' + getErrorMessage(e))
  } finally {
    saving.value = false
  }
}
</script>

<template>
  <el-dialog v-model="visible" title="编辑凭证" width="560px" top="10vh">
    <el-alert
      type="warning" :closable="false" show-icon style="margin-bottom: 16px"
      title="仅修改本地记录，不会同步到 OpenAI"
      description="这里改密码不等于改了账号密码。填入的值会被登录流程直接使用。"
    />
    <el-form label-position="top">
      <el-form-item label="邮箱">
        <el-input :model-value="email" class="mono" disabled />
      </el-form-item>
      <el-form-item label="密码">
        <el-input v-model="password" class="mono" placeholder="留空表示该号无密码" />
      </el-form-item>
      <el-form-item label="2FA Secret">
        <el-input
          v-model="secret" class="mono"
          placeholder="base32，支持带空格/小写/otpauth:// 链接，会自动规范化"
        />
        <div class="hint" style="margin-top: 6px; line-height: 1.6">
          服务端取不回此值，覆盖后原 secret 永久丢失。清空则该号按无 2FA 处理。
        </div>
      </el-form-item>
    </el-form>
    <template #footer>
      <el-button @click="visible = false">取消</el-button>
      <el-button type="primary" :loading="saving" @click="saveEdit">保存</el-button>
    </template>
  </el-dialog>
</template>
