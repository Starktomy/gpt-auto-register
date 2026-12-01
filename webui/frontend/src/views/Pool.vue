<script setup>
import { computed, onActivated, onDeactivated, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { storeToRefs } from 'pinia'
import { ElMessage, ElMessageBox } from 'element-plus'
import {
  listAccounts, deleteAccount, bulkDeleteAccounts, resetFailed,
  resetAccount, bulkResetAccounts, releaseStale,
} from '@/api/accounts'
import { getPoolMailboxMessages } from '@/api/mail'
import { getMailProviders } from '@/api/settings'
import { copyText, getErrorMessage } from '@/api/request'
import { useStatsStore } from '@/stores/stats'
import { useRuntimeStore } from '@/stores/runtime'
import StatusDot from '@/components/StatusDot.vue'

const router = useRouter()
const statsStore = useStatsStore()
const runtime = useRuntimeStore()
const { dataVersion } = storeToRefs(runtime)

const PAGE_SIZE = 20
const tableRef = ref(null)
const rows = ref([])
const total = ref(0)
const page = ref(1)
const statusFilter = ref('')
const kindFilter = ref('')
const search = ref('')
const bulkStatus = ref('')
const selected = ref([])
const loading = ref(false)
const active = ref(false)
const providers = ref([])
const byKind = ref({})
let _controller = null

// mailkit 实时收件箱弹窗
const inboxVisible = ref(false)
const inboxLoading = ref(false)
const inboxEmail = ref('')
const inboxItems = ref([])
const inboxCodes = ref([])

async function openInbox(row) {
  inboxEmail.value = row.email
  inboxVisible.value = true
  await loadInbox(row.email)
}

async function loadInbox(email) {
  if (!email) return
  inboxLoading.value = true
  inboxItems.value = []
  inboxCodes.value = []
  try {
    const data = await getPoolMailboxMessages(email, { limit: 15 })
    inboxItems.value = data.items || []
    inboxCodes.value = data.codes || []
  } catch (e) {
    ElMessage.error('读信失败: ' + getErrorMessage(e))
  } finally {
    inboxLoading.value = false
  }
}

const STATUS_TYPE = { available: 'success', in_use: 'warning', done: 'primary', failed: 'danger' }

const kindOptions = computed(() =>
  providers.value.filter((p) => p.pooled).map((p) => ({
    kind: p.kind,
    label: p.display_name,
    count: byKind.value[p.kind]?.total || 0,
  })),
)

function kindLabel(k) {
  return providers.value.find((p) => p.kind === k)?.display_name || k || 'outlook'
}

async function loadProviders() {
  try {
    providers.value = (await getMailProviders()).providers || []
  } catch (_) {}
}

async function load(resetPage = false) {
  if (resetPage) page.value = 1
  if (_controller) _controller.abort()
  _controller = new AbortController()
  loading.value = true
  try {
    const { items, total: t, by_kind } = await listAccounts({
      status: statusFilter.value,
      kind: kindFilter.value,
      search: search.value.trim(),
      limit: PAGE_SIZE,
      offset: (page.value - 1) * PAGE_SIZE,
    }, { signal: _controller.signal })
    rows.value = items || []
    total.value = t || 0
    byKind.value = by_kind || {}
    const maxPage = Math.max(1, Math.ceil(total.value / PAGE_SIZE))
    if (page.value > maxPage) {
      page.value = maxPage
    }
  } catch (e) {
    if (!e?.canceled) ElMessage.error(getErrorMessage(e))
  } finally {
    loading.value = false
  }
}

function afterMutate() {
  selected.value = []
  tableRef.value?.clearSelection?.()
  load(false)
  statsStore.refresh()
}

async function confirm(msg, title = '确认') {
  try {
    await ElMessageBox.confirm(msg, title, {
      type: 'warning', confirmButtonText: '确定', cancelButtonText: '取消',
    })
    return true
  } catch (_) {
    return false
  }
}

async function resetFailedAll() {
  if (!(await confirm('把所有 failed 号重置为 available？'))) return
  try { const r = await resetFailed(); ElMessage.success(`重置 ${r.reset} 个`); afterMutate() }
  catch (e) { ElMessage.error(getErrorMessage(e)) }
}

async function releaseStaleAll() {
  try { const r = await releaseStale(); ElMessage.success(`释放 ${r.released} 个卡死号`); afterMutate() }
  catch (e) { ElMessage.error(getErrorMessage(e)) }
}

async function resetSelected() {
  const emails = selected.value.map((r) => r.email)
  if (!emails.length) return
  if (!(await confirm(`重置选中的 ${emails.length} 个号为 available？（已保存凭证不变）`))) return
  try { const r = await bulkResetAccounts(emails); ElMessage.success(`已重置 ${r.reset} 个`); afterMutate() }
  catch (e) { ElMessage.error(getErrorMessage(e)) }
}

async function deleteSelected() {
  const emails = selected.value.map((r) => r.email)
  if (!emails.length) return
  if (!(await confirm(`确定删除选中的 ${emails.length} 个号？(不可恢复)`))) return
  try { const r = await bulkDeleteAccounts({ emails }); ElMessage.success(`已删除 ${r.deleted} 个`); afterMutate() }
  catch (e) { ElMessage.error(getErrorMessage(e)) }
}

async function bulkDeleteByStatus() {
  if (!bulkStatus.value) { ElMessage.warning('请先选择要删除的状态'); return }
  const tip = bulkStatus.value === 'all'
    ? '这会删除邮箱列表里所有号（含未注册的），确定？'
    : `确定删除全部 ${bulkStatus.value} 状态的号？`
  if (!(await confirm(tip))) return
  try {
    const r = await bulkDeleteAccounts({ status: bulkStatus.value })
    ElMessage.success(`已删除 ${r.deleted} 个 ${bulkStatus.value} 号`)
    bulkStatus.value = ''
    afterMutate()
  } catch (e) { ElMessage.error(getErrorMessage(e)) }
}

function useAccount(email) {
  router.push({ path: '/register', query: { email } })
}

async function resetOne(email) {
  if (!(await confirm(`重置 ${email} 为 available？`))) return
  try { await resetAccount(email); ElMessage.success('已重置'); afterMutate() }
  catch (e) { ElMessage.error(getErrorMessage(e)) }
}

async function deleteOne(email) {
  if (!(await confirm(`删除 ${email}？`))) return
  try { await deleteAccount(email); ElMessage.success('已删除'); afterMutate() }
  catch (e) { ElMessage.error(getErrorMessage(e)) }
}

watch(page, () => load(false))
watch(dataVersion, () => { if (active.value) load(false) })
onActivated(() => {
  active.value = true
  loadProviders()
  load(false)
})
onDeactivated(() => {
  active.value = false
  if (_controller) _controller.abort()
})
</script>

<template>
  <div class="page">
    <el-card shadow="never">
      <template #header>
        <div class="page-toolbar">
          <span class="section-title" style="margin: 0">邮箱列表</span>
          <el-input
            v-model="search"
            size="small"
            clearable
            placeholder="搜索邮箱…"
            style="width: 220px"
            @keyup.enter="load(true)"
            @clear="load(true)"
          />
        </div>
      </template>

      <el-space wrap style="margin-bottom: 12px">
        <el-select v-model="statusFilter" placeholder="全部" style="width: 130px" @change="load(true)">
          <el-option label="全部" value="" />
          <el-option label="available" value="available" />
          <el-option label="in_use" value="in_use" />
          <el-option label="done" value="done" />
          <el-option label="failed" value="failed" />
        </el-select>
        <el-select
          v-if="kindOptions.length > 1"
          v-model="kindFilter" placeholder="全部来源" style="width: 190px" @change="load(true)"
        >
          <el-option label="全部来源" value="" />
          <el-option
            v-for="o in kindOptions" :key="o.kind"
            :label="`${o.label} (${o.count})`" :value="o.kind"
          />
        </el-select>
        <el-button @click="load(false)"><el-icon><Refresh /></el-icon>刷新</el-button>
        <el-button @click="resetFailedAll">重试 failed</el-button>
        <el-button @click="releaseStaleAll">释放卡死号</el-button>
      </el-space>

      <el-space wrap style="margin-bottom: 12px">
        <el-button type="primary" plain :disabled="!selected.length" @click="resetSelected">
          重置选中 ({{ selected.length }})
        </el-button>
        <el-button type="danger" plain :disabled="!selected.length" @click="deleteSelected">
          删除选中 ({{ selected.length }})
        </el-button>
        <el-select v-model="bulkStatus" placeholder="— 按状态批量删 —" style="width: 180px">
          <el-option label="删全部 failed" value="failed" />
          <el-option label="删全部 done" value="done" />
          <el-option label="删全部 available" value="available" />
          <el-option label="删全部 in_use" value="in_use" />
          <el-option label="删全部（危险）" value="all" />
        </el-select>
        <el-button @click="bulkDeleteByStatus">执行</el-button>
      </el-space>

      <el-skeleton v-if="loading && !rows.length" :rows="6" animated style="padding: 8px 0" />
      <el-table
        v-else
        ref="tableRef"
        v-loading="loading" :data="rows" size="small" stripe
        @selection-change="(v) => (selected = v)"
      >
        <el-table-column type="selection" width="44" />
        <el-table-column prop="email" label="邮箱" min-width="220" show-overflow-tooltip />
        <el-table-column v-if="kindOptions.length > 1" label="来源" width="130">
          <template #default="{ row }">
            <el-tag size="small" type="info">{{ kindLabel(row.kind) }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column label="状态" width="110">
          <template #default="{ row }">
            <StatusDot :type="STATUS_TYPE[row.status] || 'info'" :text="row.status" />
          </template>
        </el-table-column>
        <el-table-column prop="fail_reason" label="失败原因" min-width="180" show-overflow-tooltip />
        <el-table-column label="操作" width="250" fixed="right">
          <template #default="{ row }">
            <el-button size="small" text @click="useAccount(row.email)">使用</el-button>
            <el-button
              v-if="row.kind === 'outlook' || row.kind === 'imap' || !row.kind"
              size="small" text type="success" @click="openInbox(row)"
            >收件箱</el-button>
            <el-button
              v-if="row.status === 'done' || row.status === 'failed'"
              size="small" text type="primary" @click="resetOne(row.email)"
            >重置</el-button>
            <el-button size="small" text type="danger" @click="deleteOne(row.email)">删除</el-button>
          </template>
        </el-table-column>
        <template #empty>
          <el-empty description="暂无数据，去「导入邮箱」添加接码号" :image-size="70" />
        </template>
      </el-table>

      <div style="display: flex; justify-content: center; margin-top: 14px">
        <el-pagination
          v-model:current-page="page" :page-size="PAGE_SIZE" :total="total"
          layout="prev, pager, next, total" background
        />
      </div>
    </el-card>

    <el-dialog v-model="inboxVisible" :title="`mailkit 收件箱 · ${inboxEmail}`" width="760px" top="7vh">
      <div class="page-toolbar" style="margin-bottom: 10px">
        <div style="display: flex; gap: 6px; flex-wrap: wrap">
          <el-tag
            v-for="c in inboxCodes.slice(0, 5)"
            :key="`${c.message_id}-${c.code}`"
            type="success"
            effect="light"
            style="cursor: pointer"
            @click="copyText(c.code)"
          >
            验证码 {{ c.code }}
          </el-tag>
          <span v-if="!inboxCodes.length && !inboxLoading" class="hint">近期邮件未识别到验证码</span>
        </div>
        <el-button size="small" :loading="inboxLoading" @click="loadInbox(inboxEmail)">重新拉取</el-button>
      </div>
      <el-skeleton v-if="inboxLoading" :rows="4" animated />
      <el-table v-else :data="inboxItems" size="small" stripe max-height="440">
        <el-table-column label="验证码" width="110">
          <template #default="{ row }">
            <el-button
              v-if="row.verificationCode" size="small" text type="primary" class="mono"
              style="font-weight: 600; font-size: 14px"
              @click="copyText(row.verificationCode)"
            >{{ row.verificationCode }}</el-button>
            <span v-else class="hint">—</span>
          </template>
        </el-table-column>
        <el-table-column prop="subject" label="主题" min-width="180" show-overflow-tooltip />
        <el-table-column prop="sender" label="发件人" min-width="150" show-overflow-tooltip />
        <el-table-column prop="date" label="时间" width="150" show-overflow-tooltip />
        <el-table-column prop="snippet" label="摘要" min-width="180" show-overflow-tooltip />
        <template #empty>暂无邮件</template>
      </el-table>
    </el-dialog>
  </div>
</template>
