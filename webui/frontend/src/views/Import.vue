<script setup>
import { computed, onActivated, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { importAccounts } from '@/api/accounts'
import { getMailProviders } from '@/api/settings'
import { getErrorMessage } from '@/api/request'
import { useStatsStore } from '@/stores/stats'
import { useRuntimeStore } from '@/stores/runtime'

const statsStore = useStatsStore()
const runtime = useRuntimeStore()

const providers = ref([])
const kind = ref('')
const text = ref('')
const loading = ref(false)
const result = ref('')
const errors = ref([])

const current = computed(
  () => providers.value.find((p) => p.kind === kind.value) || null,
)

const lineCount = computed(
  () => text.value.split('\n').filter((l) => l.trim() && !l.trim().startsWith('#')).length,
)

async function loadProviders() {
  try {
    const r = await getMailProviders(true)
    providers.value = r.providers || []
    if (!kind.value || !providers.value.some((p) => p.kind === kind.value)) {
      const cur = r.current
      kind.value = providers.value.some((p) => p.kind === cur)
        ? cur
        : (providers.value[0]?.kind || '')
    }
  } catch (e) {
    ElMessage.error(getErrorMessage(e))
  }
}

onActivated(loadProviders)

async function doImport() {
  if (!text.value.trim()) {
    ElMessage.warning('请输入要导入的号')
    return
  }
  if (!kind.value) {
    ElMessage.warning('请先选择邮箱来源')
    return
  }
  loading.value = true
  result.value = ''
  errors.value = []
  try {
    const r = await importAccounts(text.value.trim(), kind.value)
    result.value = `解析 ${r.parsed} 行，新增 ${r.inserted}，更新 ${r.updated}，跳过 ${r.skipped}`
    ElMessage.success('导入完成')
    text.value = ''
    statsStore.refresh()
    runtime.bumpData()
  } catch (e) {
    if (e.status === 422 && e.data?.errors?.length) {
      errors.value = e.data.errors
      result.value = `有 ${e.data.errors.length} 行不合法，已全部拒绝，一个都没导入`
      ElMessage.error('导入被拒绝，请修正后重试')
    } else {
      const msg = getErrorMessage(e)
      result.value = '导入失败: ' + msg
      ElMessage.error(msg)
    }
  } finally {
    loading.value = false
  }
}
</script>

<template>
  <div class="page">
    <el-card shadow="never">
      <template #header>
        <span class="section-title" style="margin: 0">导入邮箱</span>
      </template>

      <el-form label-position="top" style="margin-bottom: 4px">
        <el-form-item label="邮箱来源">
          <div style="display: flex; align-items: center; gap: 12px; flex-wrap: wrap">
            <el-select v-model="kind" style="width: 260px" placeholder="请选择">
              <el-option
                v-for="p in providers"
                :key="p.kind"
                :label="p.display_name"
                :value="p.kind"
              />
            </el-select>
            <span class="hint">
              必须选对 —— 不同邮箱都是 {{ current?.line_segments || 4 }} 段格式，光看内容分不出来
            </span>
          </div>
        </el-form-item>
      </el-form>

      <p v-if="current" class="hint">
        每行一个，{{ current.line_segments }} 段（用 <code>----</code> 分隔）：<br />
        <code>{{ current.import_hint || '' }}</code>
      </p>

      <el-input
        v-model="text"
        type="textarea"
        :rows="12"
        class="mono"
        :placeholder="current?.import_placeholder || ''"
      />

      <div style="margin-top: 12px; display: flex; align-items: center; gap: 12px; flex-wrap: wrap">
        <el-button type="primary" :loading="loading" @click="doImport">导入</el-button>
        <span v-if="lineCount" class="hint">待导入 {{ lineCount }} 行</span>
        <span class="hint">{{ result }}</span>
      </div>

      <el-alert
        v-if="errors.length"
        type="error"
        :closable="true"
        show-icon
        style="margin-top: 12px"
        title="以下行不合法，整批已拒绝（号池未被改动）"
        @close="errors = []"
      >
        <ul class="err-list">
          <li v-for="e in errors" :key="e.line">
            <b>第 {{ e.line }} 行</b>：{{ e.error }}
          </li>
        </ul>
      </el-alert>
    </el-card>
  </div>
</template>

<style scoped>
.err-list {
  margin: 6px 0 0;
  padding-left: 18px;
  max-height: 220px;
  overflow-y: auto;
  line-height: 1.7;
}
</style>
