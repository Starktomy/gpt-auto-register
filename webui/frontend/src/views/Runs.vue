<script setup>
import { onActivated, onDeactivated, ref, watch } from 'vue'
import { storeToRefs } from 'pinia'
import { ElMessage } from 'element-plus'
import { listRuns, getRunLog } from '@/api/register'
import { copyText, fmtTime, getErrorMessage } from '@/api/request'
import { useRuntimeStore } from '@/stores/runtime'
import StatusDot from '@/components/StatusDot.vue'

const { dataVersion } = storeToRefs(useRuntimeStore())

const PAGE_SIZE = 30
const rows = ref([])
const total = ref(0)
const page = ref(1)
const statusFilter = ref('')
const search = ref('')
const loading = ref(false)
const active = ref(false)

// 日志查看弹窗
const logVisible = ref(false)
const logLoading = ref(false)
const logTitle = ref('')
const logLines = ref([])
const logTruncated = ref(false)
const activeRunId = ref('')

const STATUS_TYPE = { done: 'primary', failed: 'danger', running: 'warning' }

async function load(resetPage = false) {
  if (resetPage) page.value = 1
  loading.value = true
  try {
    const data = await listRuns({
      limit: PAGE_SIZE,
      offset: (page.value - 1) * PAGE_SIZE,
      status: statusFilter.value,
      search: search.value.trim(),
    })
    rows.value = data.items || []
    total.value = data.total ?? rows.value.length
  } catch (e) {
    ElMessage.error(getErrorMessage(e))
  } finally {
    loading.value = false
  }
}

async function openLog(row) {
  activeRunId.value = row.run_id
  logTitle.value = `${row.run_id} · ${row.email || ''}`
  logVisible.value = true
  await fetchLog(row.run_id)
}

async function fetchLog(runId) {
  if (!runId) return
  logLoading.value = true
  try {
    const data = await getRunLog(runId, 800)
    logLines.value = data.lines || []
    logTruncated.value = !!data.truncated
  } catch (e) {
    ElMessage.error('读取日志失败: ' + getErrorMessage(e))
  } finally {
    logLoading.value = false
  }
}

watch(page, () => load(false))
watch(dataVersion, () => { if (active.value) load(false) })
onActivated(() => { active.value = true; load(false) })
onDeactivated(() => { active.value = false })
</script>

<template>
  <div class="page">
    <el-card shadow="never">
      <template #header>
        <div class="page-toolbar">
          <span class="section-title" style="margin: 0">运行记录</span>
          <el-space wrap>
            <el-input
              v-model="search"
              size="small"
              clearable
              placeholder="搜索邮箱 / run_id"
              style="width: 200px"
              @keyup.enter="load(true)"
              @clear="load(true)"
            />
            <el-select v-model="statusFilter" size="small" style="width: 110px" @change="load(true)">
              <el-option label="全部状态" value="" />
              <el-option label="running" value="running" />
              <el-option label="done" value="done" />
              <el-option label="failed" value="failed" />
            </el-select>
            <el-button size="small" @click="load(false)"><el-icon><Refresh /></el-icon>刷新</el-button>
          </el-space>
        </div>
      </template>

      <el-skeleton v-if="loading && !rows.length" :rows="6" animated style="padding: 8px 0" />
      <el-table v-else v-loading="loading" :data="rows" size="small" stripe>
        <el-table-column prop="run_id" label="run_id" width="150">
          <template #default="{ row }"><span class="mono">{{ row.run_id }}</span></template>
        </el-table-column>
        <el-table-column prop="email" label="邮箱" min-width="200" show-overflow-tooltip />
        <el-table-column label="状态" width="100">
          <template #default="{ row }">
            <StatusDot :type="STATUS_TYPE[row.status] || 'info'" :text="row.status" />
          </template>
        </el-table-column>
        <el-table-column prop="error_category" label="分类" width="100">
          <template #default="{ row }">
            <el-tag v-if="row.error_category" size="small" type="info" effect="plain">
              {{ row.error_category }}
            </el-tag>
            <span v-else class="hint">—</span>
          </template>
        </el-table-column>
        <el-table-column label="开始时间" width="170">
          <template #default="{ row }">{{ fmtTime(row.started_at) }}</template>
        </el-table-column>
        <el-table-column prop="error" label="错误" min-width="200" show-overflow-tooltip />
        <el-table-column label="操作" width="90" fixed="right">
          <template #default="{ row }">
            <el-button size="small" text type="primary" @click="openLog(row)">日志</el-button>
          </template>
        </el-table-column>
        <template #empty>
          <el-empty description="暂无运行记录" :image-size="70" />
        </template>
      </el-table>

      <div style="display: flex; justify-content: center; margin-top: 14px">
        <el-pagination
          v-model:current-page="page" :page-size="PAGE_SIZE" :total="total"
          layout="prev, pager, next, total" background
        />
      </div>
    </el-card>

    <el-dialog v-model="logVisible" :title="`运行日志 · ${logTitle}`" width="820px" top="6vh">
      <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 10px">
        <span class="hint">
          {{ logTruncated ? '仅展示末尾 800 行' : `共 ${logLines.length} 行` }}
        </span>
        <div style="display: flex; gap: 8px">
          <el-button size="small" @click="copyText(logLines.join('\n'))" :disabled="!logLines.length">
            复制日志
          </el-button>
          <el-button size="small" :loading="logLoading" @click="fetchLog(activeRunId)">刷新</el-button>
        </div>
      </div>
      <el-skeleton v-if="logLoading && !logLines.length" :rows="6" animated />
      <div v-else class="log-box" style="height: 460px">
        <div v-for="(line, idx) in logLines" :key="idx" class="line">{{ line }}</div>
        <div v-if="!logLines.length" class="line" style="color: #8a94a6">该记录暂无日志文件</div>
      </div>
    </el-dialog>
  </div>
</template>
