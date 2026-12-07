<script setup>
import { computed, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { importRegisteredAccounts } from '@/api/register'
import { getErrorMessage } from '@/api/request'

const props = defineProps({
  modelValue: { type: Boolean, default: false },
})
const emit = defineEmits(['update:modelValue', 'imported'])

const visible = computed({
  get: () => props.modelValue,
  set: (v) => emit('update:modelValue', v),
})

const importText = ref('')
const defaultProxy = ref('')
const importing = ref(false)
const importResult = ref('')
const importErrors = ref([])
const fileInputRef = ref(null)

const IMPORT_PLACEHOLDER = [
  '每行一个账号，或粘贴单个完整 /api/auth/session JSON / JSON 数组：',
  'email----password',
  'email----password----2FA',
  'email----password----2FA----取件url',
  'email----password----2FA----access_token----refresh_token----session_token----id_token',
  '{"email":"a@b.com","password":"...","totp_secret":"...","access_token":"...","refresh_token":"..."}',
].join('\n')

watch(
  () => props.modelValue,
  (open) => {
    if (!open) return
    importText.value = ''
    importResult.value = ''
    importErrors.value = []
  },
)

function triggerFilePick() {
  fileInputRef.value?.click?.()
}

function onFileChange(evt) {
  const file = evt?.target?.files?.[0]
  if (!file) return
  const reader = new FileReader()
  reader.onload = () => {
    importText.value = String(reader.result || '')
    ElMessage.success(`已读取 ${file.name}`)
  }
  reader.onerror = () => {
    ElMessage.error('读取文件失败')
  }
  reader.readAsText(file, 'utf-8')
  evt.target.value = ''
}

async function doImportRegistered() {
  if (!importText.value.trim()) {
    ElMessage.warning('请输入要导入的账号')
    return
  }
  importing.value = true
  importResult.value = ''
  importErrors.value = []
  try {
    const r = await importRegisteredAccounts(importText.value.trim(), defaultProxy.value.trim())
    const mailPart = r.mail_linked ? `，关联取件邮箱 ${r.mail_linked}` : ''
    importResult.value = `解析 ${r.parsed} 个，新增 ${r.inserted}，更新 ${r.updated}${mailPart}`
    ElMessage.success('导入完成')
    importText.value = ''
    emit('imported')
  } catch (e) {
    if (e.status === 422 && e.data?.errors?.length) {
      importErrors.value = e.data.errors
      importResult.value = `有 ${e.data.errors.length} 行不合法，整批未导入`
      ElMessage.error('导入被拒绝，请修正后重试')
    } else {
      const msg = getErrorMessage(e)
      importResult.value = '导入失败: ' + msg
      ElMessage.error(msg)
    }
  } finally {
    importing.value = false
  }
}
</script>

<template>
  <el-dialog v-model="visible" title="导入已注册账号" width="780px" top="7vh">
    <el-alert
      type="info" :closable="false" show-icon style="margin-bottom: 12px"
      title="支持密码号、2FA 号、中转取件号、Token 号与 /api/auth/session 原始 JSON"
      description="至少包含 password、access_token、refresh_token 或 session_token 之一即可。带取件链接或邮箱凭证时会自动关联，用于 401 重登/换密/绑 2FA。"
    />
    <div style="display: flex; gap: 10px; align-items: center; margin-bottom: 10px">
      <input
        ref="fileInputRef"
        type="file"
        accept=".txt,.json,.jsonl,.csv"
        style="display: none"
        @change="onFileChange"
      />
      <el-button size="small" @click="triggerFilePick">
        <el-icon><FolderOpened /></el-icon>从文件导入 (.txt / .json)
      </el-button>
      <el-input
        v-model="defaultProxy"
        size="small"
        clearable
        class="mono"
        placeholder="可选默认代理（如 http://127.0.0.1:7890），导入行未自带 proxy 时使用"
        style="flex: 1"
      />
    </div>
    <el-input
      v-model="importText" type="textarea" :rows="10" class="mono"
      :placeholder="IMPORT_PLACEHOLDER"
    />
    <div class="hint" style="margin-top: 8px; line-height: 1.7">
      支持 <code>email----password</code>、<code>email----password----2FA</code>、<code>email----password----2FA----取件url</code>、完整 7 段 <code>----</code>、JSONL/数组以及直接粘贴整段 <code>/api/auth/session</code> JSON。
      邮箱已存在时会合并更新，不会清空已有的密码和 2FA secret。
    </div>
    <div v-if="importResult" class="hint" style="margin-top: 10px; font-weight: 600">{{ importResult }}</div>
    <el-table v-if="importErrors.length" :data="importErrors" size="small" style="margin-top: 10px" max-height="200">
      <el-table-column prop="line" label="行号" width="80" />
      <el-table-column prop="error" label="原因" />
    </el-table>
    <template #footer>
      <el-button @click="visible = false">关闭</el-button>
      <el-button type="primary" :loading="importing" @click="doImportRegistered">导入</el-button>
    </template>
  </el-dialog>
</template>
