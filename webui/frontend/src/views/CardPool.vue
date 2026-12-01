<script setup>
import { computed, onActivated, ref, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import {
  listCards, importCards, updateCard, resetCards,
  deleteCard, bulkDeleteCards, clearCards,
  payFromCardPool, batchPayFromCardPool,
} from '@/api/cards'
import { listRegistered } from '@/api/register'
import { listPaymentProfiles } from '@/api/payment'
import { copyText, fmtTime, getErrorMessage } from '@/api/request'

const cards = ref([])
const stats = ref({ total: 0, available: 0, exhausted: 0, dead: 0, disabled: 0 })
const loading = ref(false)
const statusFilter = ref('')
const search = ref('')
const selectedCards = ref([])

// ── 导入表单 ──
const draft = ref('')
const importMaxUses = ref(1)
const importNote = ref('')
const importing = ref(false)
const importErrors = ref([])

// ── 卡库纯协议支付工作台 ──
const accounts = ref([])
const accountsLoading = ref(false)
const selectedEmails = ref([])
const payCardId = ref(null) // null = 自动选卡
const plan = ref('team')
const seats = ref(1)
const interval = ref('month')
const workspaceName = ref('MyTeam')
const promoCode = ref('')
const promoCampaign = ref('')
const autoProxy = ref(true)
const maxCardRetries = ref(2)
const autoMarkDead = ref(true)
const checkoutCountry = ref('EG')
const countries = ref([])
const priceSource = ref('')
const paying = ref(false)
const payResults = ref([])

const PLANS = [
  { key: 'go', label: 'Go', defaultCountry: 'PH' },
  { key: 'plus', label: 'Plus', defaultCountry: 'PH' },
  { key: 'pro_lite', label: 'Pro 100', defaultCountry: 'EG' },
  { key: 'pro', label: 'Pro 200', defaultCountry: 'PH' },
  { key: 'pro_max', label: 'Pro 500', defaultCountry: 'EG' },
  { key: 'team', label: 'Team', defaultCountry: 'EG' },
]

const isTeam = computed(() => plan.value === 'team')
const checkoutCountryRow = computed(
  () => countries.value.find((c) => c.country === checkoutCountry.value) || null,
)
const checkoutCurrency = computed(() => checkoutCountryRow.value?.currency || 'USD')
const availableCards = computed(() =>
  cards.value.filter((c) => c.effective_status === 'available'),
)

function countryLabel(c) {
  const name = c.name && c.name !== c.country ? `${c.name}（${c.country}）` : c.country
  const parts = [`${name} · ${c.currency}`]
  if (c.unit_amount != null) parts.push(`${c.unit_amount} ${c.currency}/月`)
  if (c.unit_usd != null) parts.push(`≈$${Number(c.unit_usd).toFixed(2)}`)
  if (c.unit_cny != null) parts.push(`¥${Number(c.unit_cny).toFixed(0)}`)
  return parts.join(' · ')
}

function statusMeta(st) {
  return {
    available: { type: 'success', text: '可用' },
    exhausted: { type: 'warning', text: '已用满' },
    dead: { type: 'danger', text: '死卡' },
    disabled: { type: 'info', text: '已停用' },
  }[st] || { type: 'info', text: st || '-' }
}

async function loadCards() {
  loading.value = true
  try {
    const data = await listCards({
      status: statusFilter.value,
      search: search.value.trim(),
    })
    cards.value = data.items || []
    stats.value = data.stats || stats.value
  } catch (e) {
    ElMessage.error('加载卡库失败: ' + getErrorMessage(e))
  } finally {
    loading.value = false
  }
}

async function loadAccounts() {
  accountsLoading.value = true
  try {
    const { items } = await listRegistered({ limit: 200, offset: 0, filter: 'all' })
    accounts.value = items || []
  } catch (_) {}
  finally { accountsLoading.value = false }
}

async function loadCountries() {
  try {
    const data = await listPaymentProfiles({ plan: plan.value, seats: isTeam.value ? seats.value : 1 })
    countries.value = data.countries || []
    priceSource.value = data.price_source || ''
    if (!countries.value.some((c) => c.country === checkoutCountry.value)) {
      const def = PLANS.find((p) => p.key === plan.value)?.defaultCountry || 'US'
      checkoutCountry.value = countries.value.some((c) => c.country === def) ? def : (countries.value[0]?.country || 'US')
    }
  } catch (_) {}
}

watch(plan, () => {
  if (plan.value === 'team') {
    seats.value = 1
    interval.value = 'month'
  }
  loadCountries()
})

onActivated(() => {
  loadCards()
  loadAccounts()
  loadCountries()
})

async function doImport() {
  if (!draft.value.trim()) {
    ElMessage.warning('请粘贴卡片信息')
    return
  }
  importing.value = true
  importErrors.value = []
  try {
    const res = await importCards(draft.value.trim(), importMaxUses.value, importNote.value.trim())
    cards.value = res.items || cards.value
    stats.value = res.stats || stats.value
    draft.value = ''
    ElMessage.success(`导入完成：新增 ${res.inserted}，更新 ${res.updated}，跳过 ${res.skipped}`)
  } catch (e) {
    if (e.status === 422 && e.data?.errors?.length) {
      importErrors.value = e.data.errors
      ElMessage.error(`有 ${e.data.errors.length} 行格式非法，整批未导入`)
    } else {
      ElMessage.error('导入失败: ' + getErrorMessage(e))
    }
  } finally {
    importing.value = false
  }
}

async function toggleEnabled(row) {
  try {
    const res = await updateCard(row.id, { enabled: !row.enabled })
    cards.value = res.items || cards.value
    stats.value = res.stats || stats.value
  } catch (e) { ElMessage.error(getErrorMessage(e)) }
}

async function changeMaxUses(row, val) {
  try {
    const res = await updateCard(row.id, { max_uses: Math.max(0, Number(val) || 0) })
    cards.value = res.items || cards.value
    stats.value = res.stats || stats.value
  } catch (e) { ElMessage.error(getErrorMessage(e)) }
}

async function reviveCard(row) {
  try {
    const res = await updateCard(row.id, { status: 'available', enabled: true })
    cards.value = res.items || cards.value
    stats.value = res.stats || stats.value
    ElMessage.success(`卡片 #${row.id} 已恢复可用`)
  } catch (e) { ElMessage.error(getErrorMessage(e)) }
}

async function removeOne(row) {
  try {
    await ElMessageBox.confirm(`删除卡片 #${row.id}（${row.masked_pan}）？`, '确认', { type: 'warning' })
    const res = await deleteCard(row.id)
    cards.value = res.items || cards.value
    stats.value = res.stats || stats.value
    ElMessage.success('已删除')
  } catch (e) {
    if (e?.message) ElMessage.error(getErrorMessage(e))
  }
}

async function removeSelected() {
  const ids = selectedCards.value.map((r) => r.id)
  if (!ids.length) return
  try {
    await ElMessageBox.confirm(`删除选中的 ${ids.length} 张卡？`, '确认', { type: 'warning' })
    const res = await bulkDeleteCards(ids)
    cards.value = res.items || cards.value
    stats.value = res.stats || stats.value
    selectedCards.value = []
    ElMessage.success(`已删除 ${res.deleted} 张`)
  } catch (e) {
    if (e?.message) ElMessage.error(getErrorMessage(e))
  }
}

async function resetAllCounts() {
  try {
    await ElMessageBox.confirm('把卡库所有卡片的用量/失败次数清零并恢复为可用？', '确认', { type: 'warning' })
    const res = await resetCards()
    cards.value = res.items || cards.value
    stats.value = res.stats || stats.value
    ElMessage.success(`已重置 ${res.reset} 张卡`)
  } catch (e) {
    if (e?.message) ElMessage.error(getErrorMessage(e))
  }
}

async function clearAll() {
  try {
    await ElMessageBox.confirm('确定清空整个卡库？此操作不可恢复。', '确认', { type: 'warning' })
    const res = await clearCards()
    cards.value = []
    stats.value = res.stats || stats.value
    ElMessage.success('已清空卡库')
  } catch (e) {
    if (e?.message) ElMessage.error(getErrorMessage(e))
  }
}

async function runPoolPay() {
  if (!selectedEmails.value.length) {
    ElMessage.warning('请先选择至少一个已注册账号')
    return
  }
  if (!stats.value.available && !payCardId.value) {
    ElMessage.warning('卡库中没有可用卡片，请先导入')
    return
  }
  paying.value = true
  payResults.value = []
  try {
    const common = {
      card_id: payCardId.value || null,
      plan: plan.value,
      country: checkoutCountry.value,
      currency: checkoutCurrency.value,
      workspace_name: isTeam.value ? (workspaceName.value || 'MyTeam') : 'MyTeam',
      interval: isTeam.value ? interval.value : 'month',
      seats: isTeam.value ? seats.value : 1,
      promo_code: promoCode.value.trim(),
      promo_campaign_id: promoCampaign.value.trim(),
      auto_proxy: autoProxy.value,
      poll: true,
      max_card_retries: maxCardRetries.value,
      auto_mark_dead: autoMarkDead.value,
    }
    if (selectedEmails.value.length === 1) {
      const email = selectedEmails.value[0]
      try {
        const res = await payFromCardPool({ email, ...common })
        payResults.value = [{
          email,
          ok: res.data?.status === 'succeeded',
          status: res.data?.status || 'unknown',
          data: res.data,
        }]
        if (res.data?.status === 'succeeded') ElMessage.success(`${email} 支付成功`)
        else if (res.data?.status === 'requires_action') ElMessage.warning(`${email} 需要 3DS 验证`)
        else ElMessage.warning(`${email} 状态：${res.data?.status}`)
      } catch (e) {
        payResults.value = [{
          email,
          ok: false,
          status: 'failed',
          code: e.code || '',
          error: getErrorMessage(e),
        }]
        ElMessage.error(`${email} 支付失败: ${getErrorMessage(e)}`)
      }
    } else {
      const res = await batchPayFromCardPool({ emails: selectedEmails.value, ...common })
      payResults.value = res.results || []
      const s = res.summary || {}
      ElMessage.success(`批量完成：成功 ${s.succeeded || 0} / 3DS ${s.requires_action || 0} / 失败 ${s.failed || 0}`)
    }
    await loadCards()
  } catch (e) {
    ElMessage.error('支付异常: ' + getErrorMessage(e))
  } finally {
    paying.value = false
  }
}

function openUrl(url) {
  if (url) window.open(url, '_blank', 'noopener,noreferrer')
}
</script>

<template>
  <div class="page">
    <!-- ── 上半部：纯协议卡库支付工作台 ── -->
    <el-card shadow="never">
      <template #header>
        <div class="page-toolbar">
          <div style="display: flex; align-items: center; gap: 8px; flex-wrap: wrap">
            <span class="section-title" style="margin: 0">卡库纯协议支付</span>
            <el-tag size="small" type="success" effect="light">可用卡 {{ stats.available }}</el-tag>
            <el-tag v-if="priceSource === 'jinmo_live'" size="small" type="primary" effect="plain">jinmo 实时价</el-tag>
          </div>
          <el-button size="small" @click="loadAccounts"><el-icon><Refresh /></el-icon>刷新账号</el-button>
        </div>
      </template>

      <el-form label-width="96px" size="small">
        <el-row :gutter="16">
          <el-col :md="12" :xs="24">
            <el-form-item label="目标账号">
              <el-select
                v-model="selectedEmails"
                multiple filterable clearable collapse-tags collapse-tags-tooltip
                :loading="accountsLoading"
                placeholder="选择一个或多个已注册账号"
                style="width: 100%"
              >
                <el-option
                  v-for="a in accounts"
                  :key="a.email"
                  :value="a.email"
                  :label="`${a.email}${a.rt_len > 0 ? ' [RT]' : ''}${a.plus_check?.plan_label ? ` · ${a.plus_check.plan_label}` : ''}`"
                />
              </el-select>
            </el-form-item>
          </el-col>
          <el-col :md="12" :xs="24">
            <el-form-item label="选用卡片">
              <el-select v-model="payCardId" clearable filterable placeholder="留空 = 自动从卡库轮选可用卡" style="width: 100%">
                <el-option
                  v-for="c in availableCards"
                  :key="c.id"
                  :value="c.id"
                  :label="`#${c.id} ${c.brand.toUpperCase()} ${c.masked_pan} (${c.exp_month}/${c.exp_year}) · ${c.billing_country || '无国别'} · 用${c.used_count}/${c.max_uses || '∞'}`"
                />
              </el-select>
            </el-form-item>
          </el-col>
        </el-row>

        <el-row :gutter="16">
          <el-col :md="12" :xs="24">
            <el-form-item label="套餐">
              <el-radio-group v-model="plan">
                <el-radio-button v-for="p in PLANS" :key="p.key" :value="p.key">{{ p.label }}</el-radio-button>
              </el-radio-group>
            </el-form-item>
          </el-col>
          <el-col :md="12" :xs="24">
            <el-form-item label="结账区域">
              <el-select v-model="checkoutCountry" filterable style="width: 100%" placeholder="选择 94 国结账区域">
                <el-option v-for="c in countries" :key="c.country" :value="c.country" :label="countryLabel(c)" />
              </el-select>
            </el-form-item>
          </el-col>
        </el-row>

        <el-row :gutter="16">
          <el-col v-if="isTeam" :md="12" :xs="24">
            <el-form-item label="Team 席位">
              <div style="display: flex; align-items: center; gap: 8px; flex-wrap: wrap">
                <el-input v-model="workspaceName" placeholder="MyTeam" style="width: 150px" />
                <el-radio-group v-model="interval">
                  <el-radio-button value="month">按月</el-radio-button>
                  <el-radio-button value="year" :disabled="seats === 1">按年</el-radio-button>
                </el-radio-group>
                <el-input-number v-model="seats" :min="1" :max="200" />
              </div>
            </el-form-item>
          </el-col>
          <el-col :md="12" :xs="24">
            <el-form-item label="优惠码/活动">
              <div style="display: flex; gap: 8px; flex-wrap: wrap; width: 100%">
                <el-input v-model="promoCode" placeholder="优惠码或 chatgpt.com/p/xxx" style="flex: 1; min-width: 160px" clearable />
                <el-input v-model="promoCampaign" placeholder="试用活动 ID（可选）" style="width: 180px" clearable />
              </div>
            </el-form-item>
          </el-col>
        </el-row>

        <el-form-item label="执行策略">
          <div style="display: flex; align-items: center; gap: 16px; flex-wrap: wrap">
            <span><el-switch v-model="autoProxy" /> proxykit 自动匹配 {{ checkoutCountry }} 出口</span>
            <span><el-switch v-model="autoMarkDead" /> 永久拒卡自动标死</span>
            <span v-if="!payCardId">
              拒卡换卡重试 <el-input-number v-model="maxCardRetries" :min="1" :max="5" style="width: 96px; margin-left: 4px" /> 次
            </span>
            <el-button type="primary" :loading="paying" @click="runPoolPay">
              <el-icon><CreditCard /></el-icon>发起纯协议支付 ({{ selectedEmails.length || 0 }})
            </el-button>
          </div>
        </el-form-item>
      </el-form>

      <!-- 执行结果明细 -->
      <el-table v-if="payResults.length" :data="payResults" size="small" stripe style="margin-top: 10px">
        <el-table-column prop="email" label="账号" min-width="200" show-overflow-tooltip />
        <el-table-column label="状态" width="120">
          <template #default="{ row }">
            <el-tag
              size="small"
              :type="row.status === 'succeeded' ? 'success' : (row.status === 'requires_action' ? 'warning' : 'danger')"
            >{{ row.status }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column label="卡片" width="150">
          <template #default="{ row }">
            <span v-if="row.data?.card" class="mono">
              #{{ row.data.card_id }} {{ row.data.card.brand }} ****{{ row.data.card.last4 }}
            </span>
            <span v-else class="hint">—</span>
          </template>
        </el-table-column>
        <el-table-column label="详情 / 激活 / 3DS" min-width="260">
          <template #default="{ row }">
            <template v-if="row.data?.activation_url && row.status === 'succeeded'">
              <el-button size="small" type="primary" text @click="openUrl(row.data.activation_url)">打开激活页</el-button>
              <el-button size="small" text @click="copyText(row.data.activation_url)">复制激活链</el-button>
            </template>
            <template v-else-if="row.data?.next_action_url && row.status === 'requires_action'">
              <el-button size="small" type="warning" text @click="openUrl(row.data.next_action_url)">打开 3DS 验证</el-button>
            </template>
            <span v-else class="hint">{{ row.error || row.data?.checkout_id || '—' }}</span>
          </template>
        </el-table-column>
      </el-table>
    </el-card>

    <!-- ── 下半部：卡库导入与管理 ── -->
    <el-row :gutter="16">
      <el-col :md="9" style="margin-bottom: 16px">
        <el-card shadow="never">
          <template #header><span class="section-title" style="margin: 0">导入卡库</span></template>
          <p class="hint">
            每行一张，支持以下格式（自动识别）：<br />
            1) <span class="mono">卡号|月|年|CVC</span>（无账单时自动补免税州地址）<br />
            2) <span class="mono">卡号|月|年|CVC|姓名|街道|城市|州|邮编|国家[|电话|邮箱]</span><br />
            3) JSON 行（含 <span class="mono">card</span> / <span class="mono">billing</span>）<br />
            完整卡号与 CVC 仅存本地库，接口永不回传明文。
          </p>
          <el-input
            v-model="draft" type="textarea" :rows="8" class="mono"
            placeholder="4242424242424242|12|2030|123|John Doe|1201 N Market St|Wilmington|DE|19801|US"
          />
          <div style="margin-top: 10px; display: flex; gap: 8px; flex-wrap: wrap; align-items: center">
            <span class="hint">单卡上限</span>
            <el-input-number v-model="importMaxUses" :min="0" :max="999" size="small" style="width: 96px" />
            <el-input v-model="importNote" size="small" placeholder="备注（可选）" style="width: 140px" />
            <el-button type="primary" size="small" :loading="importing" @click="doImport">导入卡库</el-button>
          </div>
          <el-alert
            v-if="importErrors.length"
            type="error" show-icon style="margin-top: 10px"
            title="存在非法行，整批未导入"
            @close="importErrors = []"
          >
            <ul style="margin: 4px 0 0; padding-left: 16px">
              <li v-for="e in importErrors" :key="e.line">第 {{ e.line }} 行：{{ e.error }}</li>
            </ul>
          </el-alert>
        </el-card>
      </el-col>

      <el-col :md="15" style="margin-bottom: 16px">
        <el-card shadow="never">
          <template #header>
            <div class="page-toolbar">
              <span class="section-title" style="margin: 0">卡库列表（{{ stats.total }}）</span>
              <div style="display: flex; gap: 6px; flex-wrap: wrap">
                <el-input
                  v-model="search" size="small" clearable placeholder="搜索尾号/BIN/姓名/国家"
                  style="width: 180px" @keyup.enter="loadCards" @clear="loadCards"
                />
                <el-select v-model="statusFilter" size="small" style="width: 104px" @change="loadCards">
                  <el-option label="全部" value="" />
                  <el-option label="可用" value="available" />
                  <el-option label="已用满" value="exhausted" />
                  <el-option label="死卡" value="dead" />
                  <el-option label="已停用" value="disabled" />
                </el-select>
                <el-button size="small" @click="loadCards"><el-icon><Refresh /></el-icon></el-button>
                <el-button size="small" :disabled="!stats.total" @click="resetAllCounts">全部重置</el-button>
                <el-button size="small" type="danger" plain :disabled="!selectedCards.length" @click="removeSelected">
                  删除选中 ({{ selectedCards.length }})
                </el-button>
                <el-button size="small" type="danger" plain :disabled="!stats.total" @click="clearAll">清空</el-button>
              </div>
            </div>
          </template>

          <div style="display: flex; gap: 8px; margin-bottom: 10px; flex-wrap: wrap">
            <el-tag type="success" size="small" effect="light">可用 {{ stats.available }}</el-tag>
            <el-tag type="warning" size="small" effect="light">已用满 {{ stats.exhausted }}</el-tag>
            <el-tag type="danger" size="small" effect="light">死卡 {{ stats.dead }}</el-tag>
            <el-tag type="info" size="small" effect="light">停用 {{ stats.disabled }}</el-tag>
          </div>

          <el-table
            v-loading="loading" :data="cards" size="small" stripe max-height="480"
            @selection-change="(v) => (selectedCards = v)"
          >
            <el-table-column type="selection" width="40" />
            <el-table-column prop="id" label="#" width="52" />
            <el-table-column label="卡号（掩码）" min-width="180">
              <template #default="{ row }">
                <el-tag size="small" effect="plain" style="margin-right: 6px">{{ (row.brand || 'card').toUpperCase() }}</el-tag>
                <span class="mono">{{ row.masked_pan }}</span>
              </template>
            </el-table-column>
            <el-table-column label="有效期" width="84">
              <template #default="{ row }">
                <span class="mono">{{ String(row.exp_month).padStart(2, '0') }}/{{ row.exp_year }}</span>
              </template>
            </el-table-column>
            <el-table-column label="账单信息" min-width="150" show-overflow-tooltip>
              <template #default="{ row }">
                <span v-if="row.has_billing">
                  {{ row.billing_name }} · {{ row.billing_country || 'US' }} {{ row.billing_state }}
                </span>
                <span v-else class="hint">自动免税州</span>
              </template>
            </el-table-column>
            <el-table-column label="状态" width="76">
              <template #default="{ row }">
                <el-tag :type="statusMeta(row.effective_status).type" size="small" effect="light">
                  {{ statusMeta(row.effective_status).text }}
                </el-tag>
              </template>
            </el-table-column>
            <el-table-column label="成功/失败" width="90" align="center">
              <template #default="{ row }">
                <span class="mono">{{ row.used_count }} / {{ row.failed_count }}</span>
              </template>
            </el-table-column>
            <el-table-column label="上限" width="96">
              <template #default="{ row }">
                <el-input-number
                  :model-value="row.max_uses" :min="0" :max="999" size="small"
                  controls-position="right" @change="(v) => changeMaxUses(row, v)"
                />
              </template>
            </el-table-column>
            <el-table-column label="启用" width="58" align="center">
              <template #default="{ row }">
                <el-switch :model-value="row.enabled" @change="toggleEnabled(row)" />
              </template>
            </el-table-column>
            <el-table-column prop="last_error" label="最近记录" min-width="150" show-overflow-tooltip>
              <template #default="{ row }">
                <span v-if="row.last_error" class="hint" style="color: var(--el-color-danger)">{{ row.last_error }}</span>
                <span v-else-if="row.last_email" class="hint">{{ row.last_email }} · {{ fmtTime(row.last_used_at) }}</span>
                <span v-else class="hint">—</span>
              </template>
            </el-table-column>
            <el-table-column label="操作" width="120" fixed="right">
              <template #default="{ row }">
                <el-button v-if="row.status === 'dead'" size="small" text type="success" @click="reviveCard(row)">恢复</el-button>
                <el-button size="small" text type="danger" @click="removeOne(row)">删除</el-button>
              </template>
            </el-table-column>
            <template #empty>卡库为空，请在左侧粘贴导入</template>
          </el-table>
        </el-card>
      </el-col>
    </el-row>
  </div>
</template>
