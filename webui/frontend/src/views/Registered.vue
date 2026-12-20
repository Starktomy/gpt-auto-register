<script setup>
import { computed, defineAsyncComponent, onActivated, onDeactivated, ref, watch } from 'vue'
import { storeToRefs } from 'pinia'
import { ElMessage, ElMessageBox } from 'element-plus'
import {
  listRegistered, getRegistered, deleteRegistered,
  bulkDeleteRegistered, bulkDeleteAccounts, checkPlus,
  listExportFormats, exportRegistered, markAbnormal,
  bindTotp, rotateTotp, disableTotp, getTotpCode,
  reloginRegistered, exportToPanel,
} from '@/api/register'
import { copyText, fmtTime, getErrorMessage } from '@/api/request'
import { useFormStore, proxyText } from '@/stores/form'
import { useProxyStore } from '@/stores/proxy'
import { useRuntimeStore } from '@/stores/runtime'
import StatusDot from '@/components/StatusDot.vue'

const PaymentLinkDialog = defineAsyncComponent(() => import('@/components/PaymentLinkDialog.vue'))
const EditCredDialog = defineAsyncComponent(() => import('@/components/registered/EditCredDialog.vue'))
const ImportRegisteredDialog = defineAsyncComponent(() => import('@/components/registered/ImportRegisteredDialog.vue'))
const EditProxyDialog = defineAsyncComponent(() => import('@/components/registered/EditProxyDialog.vue'))
const ChangePasswordDialog = defineAsyncComponent(() => import('@/components/registered/ChangePasswordDialog.vue'))

const formStore = useFormStore()
const { form } = storeToRefs(formStore)
const proxyStore = useProxyStore()
const { list: proxyList } = storeToRefs(proxyStore)
const runtime = useRuntimeStore()
const { dataVersion } = storeToRefs(runtime)

const PAGE_SIZE = 20
const tableRef = ref(null)
const rows = ref([])
const total = ref(0)
const page = ref(1)
const filter = ref('all')
const search = ref('')
const selected = ref([])
const loading = ref(false)
const active = ref(false)
const checking = ref(false)
const autoReloginOn401 = ref(true)
const checkResult = ref('')
const relogging = ref(false)
const reloggingEmail = ref('')
const binding2fa = ref('')
const rotating2fa = ref('')
const disabling2fa = ref('')
const pushingPanel = ref('')
let _controller = null

const CHECK_ERROR_STATUSES = new Set(['token_invalid', 'no_at', 'error', 'banned'])
function isCheckError(check) { return CHECK_ERROR_STATUSES.has(check?.status) }
// 套餐 → 点色（旧 Plus状态列的点风格保留，按套餐分色）
const PLAN_DOT = {
  free: 'info',
  plus: 'primary',
  pro: 'danger',
  team: 'success',
  business: 'success',
  enterprise: 'warning',
  go: 'warning',
  pro_200: 'danger',
}
function planDotType(check) {
  if (isCheckError(check)) return 'danger'
  return PLAN_DOT[String(check?.current_plan_type || 'free').toLowerCase()] || 'info'
}
// 错误状态给主人看真实原因:死代理/超时/风控/重登失败详情(悬停套餐列)
function errorDetailOf(row) {
  const c = plusOf(row)
  if (!c || !isCheckError(c)) return ''
  const parts = []
  if (c.label) parts.push(c.label)
  if (c.error_code) parts.push(`code: ${c.error_code}`)
  if (c.relogin_error) parts.push(`重登: ${String(c.relogin_error).slice(0, 80)}`)
  return parts.join(' · ')
}
function planText(check) {
  if (!check) return ''
  if (isCheckError(check)) return check.label || check.status
  return check.plan_label || 'Free'
}
function offersOf(row) {
  const c = plusOf(row)
  if (!c || isCheckError(c)) return []
  const out = []
  // 后端新数据把活动富标签（如「Plus 优惠: 你已获得…」）放进了 offers；
  // 这两条兜底只服务旧存量数据，且防重复。
  if (c.plus_trial_eligible && !(c.offers || []).some(o => String(o).includes('Plus'))) out.push('可领 Plus 试用')
  if (c.team_trial_eligible && !(c.offers || []).some(o => String(o).includes('Team'))) out.push('可领 Team 试用')
  for (const o of c.offers || []) if (!out.includes(o)) out.push(o)
  return out
}
function plusOf(row) { return row.plus_check || null }

async function load(resetPage = false) {
  if (resetPage) page.value = 1
  if (_controller) _controller.abort()
  _controller = new AbortController()
  loading.value = true
  try {
    const { items, total: t } = await listRegistered({
      limit: PAGE_SIZE,
      offset: (page.value - 1) * PAGE_SIZE,
      filter: filter.value,
      search: search.value.trim(),
    }, { signal: _controller.signal })
    rows.value = items || []
    total.value = t || 0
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

function clearSelectionAndReload(resetPage = false) {
  selected.value = []
  tableRef.value?.clearSelection?.()
  load(resetPage)
}

function collectEmails(mode) {
  if (mode === 'selected') return selected.value.map((r) => r.email)
  if (mode === 'unchecked') return rows.value.filter((r) => !plusOf(r)).map((r) => r.email)
  return rows.value.map((r) => r.email)
}

async function doCheck(mode) {
  const emails = collectEmails(mode)
  if (!emails.length) { ElMessage.info('当前页没有可检测的号'); return }
  checking.value = true
  checkResult.value = `检查中... (${emails.length} 个)`
  try {
    const { results, note } = await checkPlus(emails, proxyText(form.value), autoReloginOn401.value)
    let plus = 0, free = 0, banned = 0, failed = 0, badToken = 0, relogged = 0
    for (const [email, info] of Object.entries(results || {})) {
      const row = rows.value.find((r) => r.email === email)
      if (row) row.plus_check = info
      if (info.relogged_in) relogged++
      if (info.status === 'plus_eligible' || info.status === 'plus_active') plus++
      else if (info.status === 'banned') banned++
      else if (info.status === 'free') free++
      else if (info.status === 'token_invalid') badToken++
      else if (info.status === 'error') failed++
    }
    const parts = [`完成: ${plus} 可用Plus, ${free} Free, ${banned} 封号`]
    if (relogged) parts.push(`${relogged} 个401已自动重登`)
    if (badToken) parts.push(`${badToken} 个凭证失效（AT 被吊销，多半已封）`)
    if (failed) parts.push(`${failed} 个没检测成`)
    if (note) parts.push(note)
    checkResult.value = parts.join(' · ')
    if (relogged) await load(false)
  } catch (e) {
    checkResult.value = ''
    ElMessage.error('检查失败: ' + getErrorMessage(e))
  } finally {
    checking.value = false
  }
}

async function doRelogin(emails, forceFull = false) {
  if (!emails.length) return
  relogging.value = true
  if (emails.length === 1) reloggingEmail.value = emails[0]
  try {
    const { results } = await reloginRegistered({
      emails,
      proxy: proxyText(form.value),
      force_full_login: forceFull,
      recheck_plus: true,
    })
    let okCount = 0
    const errs = []
    for (const [email, res] of Object.entries(results || {})) {
      if (res?.ok) okCount++
      else errs.push(`${email}: ${res?.error || '失败'}`)
    }
    if (okCount === emails.length) {
      ElMessage.success(`重登成功 ${okCount} 个账号`)
    } else if (okCount > 0) {
      ElMessage.warning(`重登成功 ${okCount}/${emails.length}：${errs[0] || ''}`)
    } else {
      ElMessage.error(`重登失败：${errs[0] || '未知错误'}`)
    }
    await load(false)
  } catch (e) {
    ElMessage.error('重登失败: ' + getErrorMessage(e))
  } finally {
    relogging.value = false
    reloggingEmail.value = ''
  }
}

function reloginSelectedOr401() {
  const emails = selected.value.length
    ? selected.value.map((r) => r.email)
    : rows.value.filter((r) => plusOf(r)?.status === 'token_invalid').map((r) => r.email)
  if (!emails.length) {
    ElMessage.info('请先勾选账号，或先检测出凭证失效(401)的账号')
    return
  }
  doRelogin(emails, false)
}

async function confirm(msg) {
  try {
    await ElMessageBox.confirm(msg, '确认', {
      type: 'warning',
      confirmButtonText: '确定',
      cancelButtonText: '取消',
      customClass: 'confirm-multiline',
    })
    return true
  } catch (_) {
    return false
  }
}

async function deleteOne(email) {
  if (!(await confirm(`删除 ${email} 的凭证？\n（该号占用的代理配额会自动还回代理池）`))) return
  try { await deleteRegistered(email); ElMessage.success('已删除'); clearSelectionAndReload() }
  catch (e) { ElMessage.error(getErrorMessage(e)) }
}

async function toggleAbnormal(row) {
  const next = !row.abnormal
  const msg = next
    ? `把 ${row.email} 标注为异常？\n（该号占用的代理配额会自动还回代理池）`
    : `取消 ${row.email} 的异常标注？`
  if (!(await confirm(msg))) return
  try {
    await markAbnormal({ emails: [row.email], abnormal: next })
    ElMessage.success(next ? '已标注异常，配额已释放' : '已取消标注')
    clearSelectionAndReload()
  } catch (e) { ElMessage.error(getErrorMessage(e)) }
}

async function markSelectedAbnormal() {
  const emails = selected.value.map((r) => r.email)
  if (!emails.length) { ElMessage.info('请先勾选账号'); return }
  if (!(await confirm(`把选中的 ${emails.length} 个账号标注为异常？\n（这些号占用的代理配额会自动还回代理池）`))) return
  try {
    const r = await markAbnormal({ emails, abnormal: true })
    ElMessage.success(`已标注 ${r.updated} 个账号，配额已释放`)
    clearSelectionAndReload()
  } catch (e) { ElMessage.error(getErrorMessage(e)) }
}

async function deleteSelected() {
  const emails = selected.value.map((r) => r.email)
  if (!emails.length) return
  if (!(await confirm(`确定删除选中的 ${emails.length} 条凭证？(不可恢复)`))) return
  try { const r = await bulkDeleteRegistered({ emails }); ElMessage.success(`已删除 ${r.deleted} 条`); clearSelectionAndReload() }
  catch (e) { ElMessage.error(getErrorMessage(e)) }
}

async function deleteAll() {
  if (!(await confirm('这会清空注册结果表里的所有凭证！邮箱列表不受影响，确定？'))) return
  if (!(await confirm('再次确认：真的要删除全部凭证吗？此操作不可恢复！'))) return
  try { const r = await bulkDeleteRegistered({ all: true }); ElMessage.success(`已清空 ${r.deleted} 条`); clearSelectionAndReload(true) }
  catch (e) { ElMessage.error(getErrorMessage(e)) }
}

// ──────────── 批量导出 ────────────
const exportFormats = ref([])
const exporting = ref(false)
const exportVisible = ref(false)
const exportText = ref('')
const exportCount = ref(0)
const exportFilename = ref('')
const exportLabel = ref('')
const exportedEmails = ref([])
const deletingExported = ref(false)

const exportBtnText = computed(() =>
  selected.value.length ? `导出选中 (${selected.value.length})` : '导出全部',
)

async function loadExportFormats() {
  if (exportFormats.value.length) return
  try {
    const { formats } = await listExportFormats()
    exportFormats.value = formats || []
  } catch (e) { ElMessage.error('加载导出格式失败: ' + getErrorMessage(e)) }
}

async function doExport(fmt) {
  const emails = selected.value.map((r) => r.email)
  const payload = emails.length ? { format: fmt.id, emails } : { format: fmt.id, all: true }
  exporting.value = true
  try {
    const r = await exportRegistered(payload)
    exportedEmails.value = (r.emails || []).filter(Boolean)
    if (r.mode === 'download') {
      saveBlob(b64ToBytes(r.b64), r.filename, r.mime)
      const skipped = r.skipped || []
      if (skipped.length) {
        ElMessage.warning(
          `已下载 ${r.filename}（${r.count} 个号），${skipped.length} 个跳过（Codex token 刷新失败）：` +
          skipped.map((s) => s.email).join('、')
        )
      } else {
        ElMessage.success(`已下载 ${r.filename}（${r.count} 个号）`)
      }
      return
    }
    exportText.value = r.text || ''
    exportCount.value = r.count || 0
    exportFilename.value = r.filename || 'export.txt'
    exportLabel.value = r.label || fmt.label
    exportVisible.value = true
  } catch (e) { ElMessage.error('导出失败: ' + getErrorMessage(e)) }
  finally { exporting.value = false }
}

async function exportOne(row, formatId) {
  if (!row?.email) return
  exporting.value = true
  try {
    const r = await exportRegistered({ format: formatId, emails: [row.email] })
    if (r.mode === 'download') {
      saveBlob(b64ToBytes(r.b64), r.filename, r.mime)
      const skipped = r.skipped || []
      if (skipped.length) {
        ElMessage.error(`${row.email} 导出失败：${skipped[0]?.reason || 'Codex token 刷新失败'}`)
        return
      }
      ElMessage.success(`已导出 ${r.filename}`)
      return
    }
    saveBlob(r.text || '', r.filename || 'export.txt', 'text/plain;charset=utf-8')
    ElMessage.success(`已导出 ${r.filename || 'export.txt'}`)
  } catch (e) {
    ElMessage.error('导出失败: ' + getErrorMessage(e))
  } finally {
    exporting.value = false
  }
}

function b64ToBytes(b64) {
  const bin = atob(b64 || '')
  const bytes = new Uint8Array(bin.length)
  for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i)
  return bytes
}

function saveBlob(data, filename, mime) {
  const blob = data instanceof Blob ? data : new Blob([data], { type: mime || 'application/octet-stream' })
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = filename
  document.body.appendChild(a)
  a.click()
  document.body.removeChild(a)
  URL.revokeObjectURL(url)
}

function downloadExport() {
  saveBlob(exportText.value, exportFilename.value, 'text/plain;charset=utf-8')
}

async function downloadAndDelete() {
  downloadExport()
  const emails = exportedEmails.value
  if (!emails.length) {
    ElMessage.warning('这批导出没有拿到 email 列表，只下载不删除')
    return
  }
  const ok = await confirm(
    `已下载 ${exportFilename.value}。\n\n` +
    `现在删除这 ${emails.length} 个号：\n` +
    '  · 注册结果（凭证、2FA secret）\n' +
    '  · 邮箱列表（号池那一行，含取件链接）\n\n' +
    '删掉后只剩刚下载的 txt 这一份，不可恢复。确定？',
  )
  if (!ok) return

  deletingExported.value = true
  try {
    const r1 = await bulkDeleteRegistered({ emails })
    let poolDeleted = 0
    try {
      const r2 = await bulkDeleteAccounts({ emails })
      poolDeleted = r2.deleted || 0
    } catch (e) {
      ElMessage.warning('注册结果已删，但邮箱列表删除失败: ' + getErrorMessage(e))
    }
    ElMessage.success(`已删除：注册结果 ${r1.deleted} 条 / 邮箱列表 ${poolDeleted} 条`)
    exportVisible.value = false
    exportedEmails.value = []
    clearSelectionAndReload(true)
    runtime.bumpData()
  } catch (e) {
    ElMessage.error('删除失败: ' + getErrorMessage(e))
  } finally {
    deletingExported.value = false
  }
}

// ──────────── 凭证查看弹窗 ────────────
const credVisible = ref(false)
const credEmail = ref('')
const credData = ref(null)
const CRED_KEYS = [
  'totp_secret', 'totp_factor_id', 'access_token', 'session_token',
  'refresh_token', 'id_token', 'device_id', 'csrf_token',
  'cookie_header', 'password', 'session_json',
]
const credRows = computed(() => {
  if (!credData.value) return []
  return CRED_KEYS.filter((k) => credData.value[k]).map((k) => ({ key: k, val: credData.value[k] }))
})

async function viewCred(email) {
  try {
    const { data } = await getRegistered(email)
    credData.value = data
    credEmail.value = email
    credVisible.value = true
  } catch (e) { ElMessage.error('加载凭证失败: ' + getErrorMessage(e)) }
}

async function copyCell(email, field) {
  try {
    const { data } = await getRegistered(email)
    const val = data[field] || ''
    if (!val) { ElMessage.warning(`${field} 为空`); return }
    await copyText(val)
  } catch (e) { ElMessage.error('加载凭证失败: ' + getErrorMessage(e)) }
}

function copyAllJson() {
  if (credData.value) copyText(JSON.stringify(credData.value, null, 2))
}

async function copySessionJson() {
  const raw = credData.value?.session_json
  if (!raw) {
    ElMessage.warning('该账号没有保存 session JSON（注册时未拿到 session 接口响应）')
    return
  }
  await copyText(raw)
}

async function pushToPanel(row) {
  pushingPanel.value = row.email
  try {
    const res = await exportToPanel(row.email, ['cpa', 'sub2api'])
    const msgs = []
    if (res.cpa) msgs.push(`CPA: ${res.cpa.ok ? '成功' : (res.cpa.error || '失败')}`)
    if (res.sub2api) msgs.push(`SUB2API: ${res.sub2api.ok ? '成功' : (res.sub2api.error || '失败')}`)
    const anyOk = res.cpa?.ok || res.sub2api?.ok
    ElMessage[anyOk ? 'success' : 'warning'](msgs.join(' · ') || '已触发导出')
  } catch (e) {
    ElMessage.error('推送面板失败: ' + getErrorMessage(e))
  } finally {
    pushingPanel.value = ''
  }
}

async function bind2fa(row) {
  if (!(await confirm(`给 ${row.email} 绑定 TOTP 2FA？\n（会重走一次登录，可能收到邮件验证码，约 1~2 分钟）`))) return
  binding2fa.value = row.email
  try {
    const r = await bindTotp({ email: row.email })
    ElMessage.success(`已绑定 2FA${r.factor_id ? '：' + r.factor_id : ''}`)
    await load(false)
  } catch (e) {
    ElMessage.error('绑定失败: ' + getErrorMessage(e))
  } finally {
    binding2fa.value = ''
  }
}

async function rotate2fa(row) {
  if (!(await confirm(`更换 ${row.email} 的 TOTP 2FA？\n（会先卸载旧 2FA 再绑定新 secret，约 1~2 分钟）`))) return
  rotating2fa.value = row.email
  try {
    const r = await rotateTotp({ email: row.email })
    ElMessage.success(`已更换 2FA${r.factor_id ? '：' + r.factor_id : ''}`)
    await load(false)
  } catch (e) {
    ElMessage.error('更换 2FA 失败: ' + getErrorMessage(e))
  } finally {
    rotating2fa.value = ''
  }
}

async function disable2fa(row) {
  if (!(await confirm(`关闭 ${row.email} 的 TOTP 2FA？\n（会重登后在 OpenAI 侧关闭并清理本地 secret）`))) return
  disabling2fa.value = row.email
  try {
    await disableTotp({ email: row.email })
    ElMessage.success('已关闭 2FA')
    await load(false)
  } catch (e) {
    ElMessage.error('关闭 2FA 失败: ' + getErrorMessage(e))
  } finally {
    disabling2fa.value = ''
  }
}

async function copyTotpCode(row) {
  try {
    const res = await getTotpCode(row.email)
    await copyText(res.code)
    ElMessage.success(`验证码 ${res.code} 已复制（剩余 ${res.remaining}s）`)
  } catch (e) {
    ElMessage.error('获取验证码失败: ' + getErrorMessage(e))
  }
}

// ──────────── 子弹窗状态 ────────────
const editVisible = ref(false)
const editRow = ref(null)
const proxyVisible = ref(false)
const proxyRow = ref(null)
const importVisible = ref(false)
const payVisible = ref(false)
const payEmail = ref('')
const changePwVisible = ref(false)
const changePwEmails = ref([])

function openEdit(row) { editRow.value = row; editVisible.value = true }
function openProxyDialog(row) { proxyRow.value = row; proxyVisible.value = true }
function openImport() { importVisible.value = true }
function openChangePassword(row = null) {
  if (row?.email) {
    changePwEmails.value = [row.email]
    changePwVisible.value = true
    return
  }
  if (!selected.value.length) {
    ElMessage.info('请先在表格里勾选账号')
    return
  }
  changePwEmails.value = selected.value.map((r) => r.email)
  changePwVisible.value = true
}

function openPaymentLink(row = null) {
  if (row?.email) {
    payEmail.value = row.email
    payVisible.value = true
    return
  }
  if (!selected.value.length) {
    ElMessage.info('请先在表格里选中一个账号')
    return
  }
  if (selected.value.length > 1) {
    ElMessage.info('一次只能生成一个账号的支付链接，请只选一个')
    return
  }
  payEmail.value = selected.value[0].email
  payVisible.value = true
}

watch(page, () => load(false))
watch(dataVersion, () => { if (active.value) load(false) })
onActivated(() => {
  active.value = true
  load(false)
  proxyStore.load().catch(() => {})
  formStore.load().catch(() => {})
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
          <span class="section-title" style="margin: 0">注册结果</span>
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
        <el-button @click="load(false)"><el-icon><Refresh /></el-icon>刷新</el-button>
        <el-select v-model="filter" style="width: 150px" @change="load(true)">
          <el-option label="全部" value="all" />
          <el-option label="未检测" value="unchecked" />
          <el-option label="Plus 生效中" value="plus_active" />
          <el-option label="有Plus促销" value="plus_eligible" />
          <el-option label="有Team促销" value="team_trial" />
          <el-option label="Free" value="free" />
          <el-option label="凭证失效 (401)" value="token_invalid" />
          <el-option label="查询失败" value="error" />
          <el-option label="无 AT" value="no_at" />
          <el-option label="已封号" value="banned" />
          <el-option label="有 RT" value="has_rt" />
          <el-option label="无 RT" value="no_rt" />
        </el-select>
        <el-select
          v-model="form.proxy" filterable clearable allow-create default-first-option
          :reserve-keyword="false" placeholder="检测代理（留空按账号原代理）"
          style="width: 240px"
        >
          <el-option v-for="p in proxyList" :key="p" :label="p" :value="p" />
        </el-select>
        <el-button :loading="checking" @click="doCheck('unchecked')">检查本页未测</el-button>
        <el-button :loading="checking" @click="doCheck('all')">重检本页</el-button>
        <el-button :loading="checking" :disabled="!selected.length" @click="doCheck('selected')">
          检测选中 ({{ selected.length }})
        </el-button>
        <el-checkbox v-model="autoReloginOn401" style="margin: 0 4px">401自动重登</el-checkbox>
        <el-button :loading="relogging" @click="reloginSelectedOr401()">
          {{ selected.length ? `重登选中 (${selected.length})` : '重登401' }}
        </el-button>
        <el-button :disabled="!selected.length" @click="openChangePassword()">
          一键换密 ({{ selected.length }})
        </el-button>
        <el-button @click="openImport"><el-icon><Upload /></el-icon>导入账号</el-button>
        <el-button type="primary" plain @click="openPaymentLink()">
          <el-icon><Link /></el-icon>生成支付链接
        </el-button>
        <el-divider direction="vertical" />
        <el-dropdown trigger="click" @command="doExport" @visible-change="(v) => v && loadExportFormats()">
          <el-button :loading="exporting">
            <el-icon><Download /></el-icon>{{ exportBtnText }}
            <el-icon class="el-icon--right"><ArrowDown /></el-icon>
          </el-button>
          <template #dropdown>
            <el-dropdown-menu>
              <el-dropdown-item
                v-for="f in exportFormats" :key="f.id" :command="f"
                :divided="f.mode === 'download' && f.id === 'cpa_json'"
              >
                {{ f.label }}
                <span v-if="f.note" class="hint" style="margin-left: 6px">{{ f.note }}</span>
              </el-dropdown-item>
              <el-dropdown-item v-if="!exportFormats.length" disabled>加载中...</el-dropdown-item>
            </el-dropdown-menu>
          </template>
        </el-dropdown>
        <el-divider direction="vertical" />
        <el-button type="warning" plain :disabled="!selected.length" @click="markSelectedAbnormal">
          标异常 ({{ selected.length }})
        </el-button>
        <el-button type="danger" plain :disabled="!selected.length" @click="deleteSelected">
          删除选中 ({{ selected.length }})
        </el-button>
        <el-button type="danger" plain @click="deleteAll">清空全部</el-button>
        <span v-if="checkResult" class="hint">{{ checkResult }}</span>
      </el-space>

      <el-skeleton v-if="loading && !rows.length" :rows="6" animated style="padding: 8px 0" />
      <el-table
        v-else
        ref="tableRef"
        v-loading="loading" :data="rows" size="small" stripe
        @selection-change="(v) => (selected = v)"
      >
        <el-table-column type="selection" width="42" />
        <el-table-column prop="email" label="邮箱" min-width="200" show-overflow-tooltip />
        <el-table-column label="密码" min-width="165">
          <template #default="{ row }">
            <el-button
              v-if="row.password" size="small" text type="primary"
              class="cell-copy mono" @click="copyText(row.password)"
            >
              {{ row.password }}<el-icon class="ico"><CopyDocument /></el-icon>
            </el-button>
            <span v-else class="hint">—</span>
          </template>
        </el-table-column>
        <el-table-column label="2FA" min-width="290">
          <template #default="{ row }">
            <div v-if="row.totp_secret" style="display: flex; align-items: center; gap: 4px">
              <el-button
                size="small" text type="warning"
                class="cell-copy mono" @click="copyText(row.totp_secret)"
              >
                {{ row.totp_secret }}<el-icon class="ico"><CopyDocument /></el-icon>
              </el-button>
              <el-button size="small" text type="primary" @click="copyTotpCode(row)">验证码</el-button>
            </div>
            <span v-else class="hint">—</span>
          </template>
        </el-table-column>
        <el-table-column label="套餐" width="130">
          <template #default="{ row }">
            <el-tooltip
              v-if="plusOf(row) && errorDetailOf(row)"
              :content="errorDetailOf(row)" placement="top"
            >
              <StatusDot :type="planDotType(plusOf(row))" :text="planText(plusOf(row))" />
            </el-tooltip>
            <StatusDot v-else-if="plusOf(row)" :type="planDotType(plusOf(row))" :text="planText(plusOf(row))" />
            <span v-else class="hint">未检测</span>
          </template>
        </el-table-column>
        <el-table-column label="优惠" width="200">
          <template #default="{ row }">
            <template v-if="offersOf(row).length">
              <el-tooltip :content="offersOf(row).join('、')" placement="top">
                <el-tag size="small" type="warning" effect="plain">
                  {{ offersOf(row)[0] }}{{ offersOf(row).length > 1 ? ` +${offersOf(row).length - 1}` : '' }}
                </el-tag>
              </el-tooltip>
            </template>
            <span v-else class="hint">—</span>
          </template>
        </el-table-column>
        <el-table-column label="access" width="92" align="center">
          <template #default="{ row }">
            <el-button v-if="row.at_len > 0" size="small" text type="primary" @click="copyCell(row.email, 'access_token')">
              <el-icon><CopyDocument /></el-icon>{{ row.at_len }}
            </el-button>
            <span v-else class="hint">—</span>
          </template>
        </el-table-column>
        <el-table-column label="session" width="92" align="center">
          <template #default="{ row }">
            <el-button v-if="row.st_len > 0" size="small" text type="primary" @click="copyCell(row.email, 'session_token')">
              <el-icon><CopyDocument /></el-icon>{{ row.st_len }}
            </el-button>
            <span v-else class="hint">—</span>
          </template>
        </el-table-column>
        <el-table-column label="refresh" width="92" align="center">
          <template #default="{ row }">
            <el-button v-if="row.rt_len > 0" size="small" text type="primary" @click="copyCell(row.email, 'refresh_token')">
              <el-icon><CopyDocument /></el-icon>{{ row.rt_len }}
            </el-button>
            <span v-else class="hint">—</span>
          </template>
        </el-table-column>
        <el-table-column label="代理" min-width="150" show-overflow-tooltip>
          <template #default="{ row }">
            <el-button
              size="small" text type="primary" class="mono" style="font-size: 12px"
              @click="openProxyDialog(row)"
            >{{ row.proxy || '直连' }}</el-button>
          </template>
        </el-table-column>
        <el-table-column label="状态" width="84">
          <template #default="{ row }">
            <el-tag v-if="row.abnormal" type="danger" size="small" effect="light">已标异常</el-tag>
            <el-tag v-else type="success" size="small" effect="light">正常</el-tag>
          </template>
        </el-table-column>
        <el-table-column label="时间" width="155">
          <template #default="{ row }">{{ fmtTime(row.created_at) }}</template>
        </el-table-column>
        <el-table-column label="操作" width="245" fixed="right">
          <template #default="{ row }">
            <el-button size="small" text type="primary" @click="viewCred(row.email)">凭证</el-button>
            <el-button size="small" text type="primary" @click="openPaymentLink(row)">支付</el-button>
            <el-button size="small" text type="warning" @click="openEdit(row)">编辑</el-button>
            <el-dropdown trigger="click" style="margin-left: 4px">
              <el-button size="small" text>
                更多<el-icon class="el-icon--right"><ArrowDown /></el-icon>
              </el-button>
              <template #dropdown>
                <el-dropdown-menu>
                  <el-dropdown-item :disabled="reloggingEmail === row.email" @click="doRelogin([row.email], true)">
                    重新登录（刷新凭证）
                  </el-dropdown-item>
                  <el-dropdown-item @click="openChangePassword(row)">
                    一键换密码
                  </el-dropdown-item>
                  <el-dropdown-item v-if="!row.totp_secret" divided :disabled="binding2fa === row.email" @click="bind2fa(row)">
                    绑定 2FA
                  </el-dropdown-item>
                  <el-dropdown-item v-if="row.totp_secret" divided :disabled="rotating2fa === row.email" @click="rotate2fa(row)">
                    更换 2FA
                  </el-dropdown-item>
                  <el-dropdown-item v-if="row.totp_secret" :disabled="disabling2fa === row.email" @click="disable2fa(row)">
                    关闭 2FA
                  </el-dropdown-item>
                  <el-dropdown-item divided @click="exportOne(row, 'cpa_json')">
                    导出 CPA JSON
                  </el-dropdown-item>
                  <el-dropdown-item @click="exportOne(row, 'sub2api_json')">
                    导出 Sub2API JSON
                  </el-dropdown-item>
                  <el-dropdown-item :disabled="pushingPanel === row.email" @click="pushToPanel(row)">
                    推送到 CPA / SUB2API
                  </el-dropdown-item>
                  <el-dropdown-item @click="toggleAbnormal(row)">
                    {{ row.abnormal ? '取消异常' : '标注异常' }}
                  </el-dropdown-item>
                  <el-dropdown-item divided style="color: var(--el-color-danger)" @click="deleteOne(row.email)">
                    删除凭证
                  </el-dropdown-item>
                </el-dropdown-menu>
              </template>
            </el-dropdown>
          </template>
        </el-table-column>
        <template #empty>
          <el-empty description="暂无注册结果，去「单次注册」或「全自动批量」跑号" :image-size="70" />
        </template>
      </el-table>

      <div style="display: flex; justify-content: center; margin-top: 14px">
        <el-pagination
          v-model:current-page="page" :page-size="PAGE_SIZE" :total="total"
          layout="prev, pager, next, total" background
        />
      </div>

      <!-- 导出预览弹窗 -->
      <el-dialog v-model="exportVisible" width="720px" top="8vh">
        <template #header>
          <div style="display: flex; align-items: center; gap: 12px">
            <span style="font-weight: 600">导出 · {{ exportLabel }}</span>
            <el-tag size="small" type="info">共 {{ exportCount }} 行</el-tag>
          </div>
        </template>
        <el-input
          :model-value="exportText" type="textarea" :rows="14" readonly
          class="mono export-area"
        />
        <template #footer>
          <el-button @click="copyText(exportText)">
            <el-icon><CopyDocument /></el-icon>复制全部
          </el-button>
          <el-button type="primary" @click="downloadExport">
            <el-icon><Download /></el-icon>下载 {{ exportFilename }}
          </el-button>
          <el-button
            type="danger" plain
            :loading="deletingExported"
            :disabled="!exportedEmails.length"
            @click="downloadAndDelete"
          >
            <el-icon><Delete /></el-icon>下载并删除这 {{ exportedEmails.length }} 个号
          </el-button>
        </template>
      </el-dialog>

      <!-- 查看凭证弹窗 -->
      <el-dialog v-model="credVisible" :title="credEmail" width="760px" top="6vh">
        <template #header>
          <div style="display: flex; align-items: center; gap: 10px; flex-wrap: wrap">
            <span class="mono" style="font-weight: 600">{{ credEmail }}</span>
            <el-button size="small" @click="copyAllJson">复制全部 JSON</el-button>
            <el-button
              size="small"
              :disabled="!credData?.session_json"
              @click="copySessionJson"
            >
              复制原始 session_json
            </el-button>
          </div>
        </template>
        <div v-for="r in credRows" :key="r.key" style="margin-bottom: 12px">
          <div style="display: flex; align-items: center; gap: 10px; margin-bottom: 4px">
            <span class="mono cred-key">{{ r.key }}</span>
            <el-tag size="small" type="info">len={{ r.val.length }}</el-tag>
            <el-button size="small" @click="copyText(r.val)">复制</el-button>
          </div>
          <el-input :model-value="r.val" type="textarea" :rows="2" readonly class="mono" />
        </div>
        <el-empty v-if="!credRows.length" description="无凭证字段" />
      </el-dialog>

      <EditCredDialog v-model="editVisible" :row="editRow" @saved="load(false)" />
      <ImportRegisteredDialog v-model="importVisible" @imported="load(true)" />
      <EditProxyDialog v-model="proxyVisible" :row="proxyRow" :proxy-list="proxyList" @saved="load(false)" />
      <ChangePasswordDialog v-model="changePwVisible" :emails="changePwEmails" :proxy="proxyText(form)" @done="load(false)" />
      <PaymentLinkDialog v-model="payVisible" :email="payEmail" />
    </el-card>
  </div>
</template>

<style scoped>
.cred-key {
  font-weight: 600;
  color: var(--brand);
}
:deep(.el-button.cell-copy.el-button--small) {
  padding: 0 6px 0 0;
  height: 20px;
  font-size: 12px;
}
:deep(.cell-copy .ico) {
  margin-left: 5px;
  opacity: 0;
  transition: opacity 0.12s;
}
:deep(.cell-copy:hover .ico) {
  opacity: 0.65;
}
</style>
