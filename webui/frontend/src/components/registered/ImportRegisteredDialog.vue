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
const importing = ref(false)
const importResult = ref('')
const importErrors = ref([])

const IMPORT_PLACEHOLDER = [
  '每行一个账号，两种格式任选：',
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

async function doImportRegistered() {
  if (!importText.value.trim()) {
    ElMessage.warning('请输入要导入的账号')
    return
  }
  importing.value = true
  importResult.value = ''
  importErrors.value = []
  try {
    const r = await importRegisteredAccounts(importText.value.trim())
    importResult.value = `解析 ${r.parsed} 个，新增 ${r.inserted}，更新 ${r.updated}`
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
      title="这里导入的是已注册账号的凭证，不是邮箱号池"
      description="导入后即可在「注册结果」里生成支付链接、检查 Plus。至少需要 refresh_token（或 access_token）。"
    />
    <el-input
      v-model="importText" type="textarea" :rows="10" class="mono"
      :placeholder="IMPORT_PLACEHOLDER"
    />
    <div class="hint" style="margin-top: 8px; line-height: 1.7">
      <code>----</code> 格式按顺序填，后面缺的留空即可；JSON 支持 accessToken / refreshToken 这类驼峰字段和嵌套 tokens 对象。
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
