<script setup>
import { computed, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { updateRegisteredProxy } from '@/api/register'
import { getErrorMessage } from '@/api/request'

const props = defineProps({
  modelValue: { type: Boolean, default: false },
  row: { type: Object, default: null },
  proxyList: { type: Array, default: () => [] },
})
const emit = defineEmits(['update:modelValue', 'saved'])

const visible = computed({
  get: () => props.modelValue,
  set: (v) => emit('update:modelValue', v),
})

const saving = ref(false)
const email = ref('')
const proxyValue = ref('')

watch(
  () => [props.modelValue, props.row],
  ([open, row]) => {
    if (!open || !row) return
    email.value = row.email || ''
    proxyValue.value = row.proxy || ''
  },
)

async function saveProxy() {
  saving.value = true
  try {
    const val = String(proxyValue.value ?? '').trim()
    await updateRegisteredProxy({ email: email.value, proxy: val })
    ElMessage.success(val ? '代理已更新' : '已改为直连')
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
  <el-dialog v-model="visible" title="设置代理" width="560px" top="12vh">
    <el-form label-width="80px">
      <el-form-item label="账号">
        <span class="mono" style="font-size: 13px">{{ email }}</span>
      </el-form-item>
      <el-form-item label="代理">
        <el-select
          v-model="proxyValue" filterable clearable allow-create default-first-option
          :reserve-keyword="false" placeholder="从代理池选择或直接输入，留空=直连"
          style="width: 100%"
        >
          <el-option v-for="p in proxyList" :key="p" :label="p" :value="p" />
        </el-select>
        <div class="hint" style="margin-top: 6px">
          后续「检查 Plus」和「生成支付链接」在未显式指定代理时会用这个 IP。
        </div>
      </el-form-item>
    </el-form>
    <template #footer>
      <el-button @click="visible = false">取消</el-button>
      <el-button type="primary" :loading="saving" @click="saveProxy">保存</el-button>
    </template>
  </el-dialog>
</template>
