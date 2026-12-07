<script setup>
import { computed, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import {
  listPaymentProfiles, createPaymentLink, preparePaymentToken, getPaymentAccount,
  payWithCard, getCardPayStatus,
} from '@/api/payment'
import { listCards, payFromCardPool } from '@/api/cards'
import { copyText, getErrorMessage } from '@/api/request'

const props = defineProps({
  modelValue: { type: Boolean, default: false },
  email: { type: String, default: '' },
})
const emit = defineEmits(['update:modelValue'])

const visible = computed({
  get: () => props.modelValue,
  set: (v) => emit('update:modelValue', v),
})

// mode: link（生成链接：支持托管长链 / 站内短链） | card（协议级卡直付）
const mode = ref('link')
// linkType: long（hosted cs_live_ 长链） | short（custom oaics_ 短链，Team 1 席自动降席）
const linkType = ref('long')

const plan = ref('plus')
const seats = ref(2)
const interval = ref('month')
const workspaceName = ref('')
const promoCode = ref('')
const promoCampaign = ref('')

// ── 94 国区域与 jinmo 实时价格参考 ──
const countries = ref([])
const exitCountry = ref('')
const proxyProviders = ref([])
const priceSource = ref('')
const rateDate = ref('')
const checkoutCountry = ref('US')
const countryTouched = ref(false)
const account = ref(null)

const loading = ref(false)
const preparing = ref(false)
const needsCodexToken = ref(false)
const result = ref(null)

// ── 卡直付状态（仅组件内存）──
// cardSource: pool（从卡库选卡/自动轮选） | manual（手动输入卡号）
const cardSource = ref('pool')
const poolCards = ref([])
const poolStats = ref({ total: 0, available: 0 })
const selectedCardId = ref(null)
const maxCardRetries = ref(2)
const autoMarkDead = ref(true)

const card = ref({ number: '', exp_month: '', exp_year: '', cvc: '' })
const billing = ref({
  name: '', email: '', line1: '', line2: '', city: '', state: '', postal_code: '',
  country: '',
})
const paying = ref(false)
const cardResult = ref(null)
const checkingStatus = ref(false)
const autoProxy = ref(true)
const retryCheckoutId = ref('')

const PLANS = [
  { key: 'go', label: 'Go', personal: true, defaultCountry: 'PH' },
  { key: 'plus', label: 'Plus', personal: true, defaultCountry: 'PH' },
  { key: 'pro_lite', label: 'Pro 100', personal: true, defaultCountry: 'EG' },
  { key: 'pro', label: 'Pro 200', personal: true, defaultCountry: 'PH' },
  { key: 'pro_max', label: 'Pro 500', personal: true, defaultCountry: 'EG' },
  { key: 'team', label: 'Team', personal: false, defaultCountry: 'EG' },
]

const FREE_TRIAL_UNSUPPORTED = new Set(['KR', 'JP', 'DE'])

const ZERO_DECIMAL_CURRENCIES = new Set([
  'BIF', 'CLP', 'DJF', 'GNF', 'JPY', 'KMF', 'KRW', 'MGA',
  'PYG', 'RWF', 'UGX', 'VND', 'VUV', 'XAF', 'XOF', 'XPF',
])

function formatMinorAmount(amount, currency) {
  const num = Number(amount)
  const cur = String(currency || 'USD').toUpperCase()
  if (!Number.isFinite(num)) return ''
  const divisor = ZERO_DECIMAL_CURRENCIES.has(cur) ? 1 : 100
  const val = num / divisor
  return `${cur} ${divisor === 1 ? Math.round(val) : val.toFixed(2)}`
}

function countryLabel(c) {
  const name = c.name && c.name !== c.country ? `${c.name}（${c.country}）` : c.country
  const parts = [`${name} · ${c.currency}`]
  if (c.unit_amount != null) {
    parts.push(`${c.unit_amount} ${c.currency}/月`)
  }
  if (c.unit_usd != null) {
    parts.push(`≈$${Number(c.unit_usd).toFixed(2)}`)
  }
  if (c.unit_cny != null) {
    parts.push(`¥${Number(c.unit_cny).toFixed(0)}`)
  }
  if (c.tax_inclusive) parts.push('含税')
  return parts.join(' · ')
}

const isTeam = computed(() => plan.value === 'team')
const checkoutCountryRow = computed(
  () => countries.value.find((c) => c.country === checkoutCountry.value) || null,
)
const checkoutCurrency = computed(
  () => checkoutCountryRow.value?.currency || 'USD',
)
const countryMismatch = computed(
  () => !autoProxy.value && !!exitCountry.value && !!checkoutCountry.value && checkoutCountry.value !== exitCountry.value,
)
const freeTrialUnsupported = computed(
  () => Boolean(promoCampaign.value.trim()) && FREE_TRIAL_UNSUPPORTED.has(checkoutCountry.value),
)

const linkRows = computed(() => {
  const u = result.value?.urls || {}
  const rows = []
  if (u.short || result.value?.link_type === 'short') {
    rows.push({
      key: 'short',
      label: '站内短链 (custom oaics_)',
      hint: 'chatgpt.com/checkout · 1 席降席短链，可一键转下方卡直付',
      url: u.short || u.internal || '',
    })
  }
  rows.push(
    { key: 'openai', label: 'OpenAI 托管长链', hint: 'pay.openai.com · 独立浏览器可开', url: u.openai || '' },
    { key: 'stripe', label: 'Stripe 镜像', hint: 'checkout.stripe.com · 同一 host 的镜像', url: u.stripe || '' },
    { key: 'internal', label: 'ChatGPT 内部链接', hint: 'chatgpt.com/checkout · 需该账号自己登录', url: u.internal || '' },
  )
  // 去重（short 与 internal 相同时只显示一次）
  const seen = new Set()
  return rows.filter((r) => {
    if (!r.url) return result.value?.link_type !== 'short' || r.key === 'short'
    if (seen.has(r.url)) return false
    seen.add(r.url)
    return true
  })
})

const cardStatusMeta = computed(() => {
  const status = cardResult.value?.status || ''
  if (status === 'succeeded') return { type: 'success', label: '支付成功' }
  if (status === 'requires_action') return { type: 'warning', label: '需要 3DS 验证' }
  if (status === 'failed') return { type: 'error', label: '支付失败' }
  return { type: 'info', label: status || '处理中' }
})

const hasProxyProvider = computed(() =>
  (proxyProviders.value || []).some((p) => p.configured),
)
const proxyProviderNames = computed(() =>
  (proxyProviders.value || []).filter((p) => p.configured).map((p) => p.name).join('、'),
)
const proxySourceLabel = computed(() => {
  const src = cardResult.value?.proxy?.source || ''
  if (src === 'account') return '账号注册代理'
  if (src === 'generated') return `proxykit 生成（${cardResult.value.proxy.provider}）`
  return src || ''
})

watch(
  () => props.modelValue,
  (open) => {
    if (!open) return
    result.value = null
    loading.value = false
    needsCodexToken.value = false
    account.value = null
    promoCode.value = ''
    promoCampaign.value = ''
    cardResult.value = null
    countryTouched.value = false
    card.value = { number: '', exp_month: '', exp_year: '', cvc: '' }
    billing.value = {
      name: '', email: '', line1: '', line2: '', city: '', state: '', postal_code: '',
      country: '',
    }
    retryCheckoutId.value = ''
    loadProfiles(true)
    loadAccount()
    loadPoolCards()
  },
)

async function loadPoolCards() {
  try {
    const data = await listCards({ status: 'available', limit: 200 })
    poolCards.value = data.items || []
    poolStats.value = data.stats || { total: 0, available: 0 }
    if (!poolCards.value.length) cardSource.value = 'manual'
    else cardSource.value = 'pool'
  } catch (_) {
    poolCards.value = []
  }
}

watch(plan, () => {
  if (!props.modelValue) return
  if (plan.value === 'team' && (mode.value === 'card' || linkType.value === 'short')) {
    seats.value = 1
  } else if (plan.value === 'team' && seats.value < 2 && linkType.value === 'long' && mode.value === 'link') {
    seats.value = 2
  }
  loadProfiles(false)
})

watch([mode, linkType], ([m, lt]) => {
  if (plan.value !== 'team') return
  if (m === 'card' || lt === 'short') {
    seats.value = 1
    interval.value = 'month'
  } else if (seats.value < 2) {
    seats.value = 2
  }
})

watch(seats, (s) => {
  if (plan.value === 'team' && Number(s) === 1) {
    interval.value = 'month'
    if (mode.value === 'link' && linkType.value === 'long') {
      linkType.value = 'short'
    }
  }
})

async function loadProfiles(initDefault = false) {
  try {
    const data = await listPaymentProfiles({ plan: plan.value, seats: isTeam.value ? seats.value : 1 })
    exitCountry.value = data.exit_country || ''
    proxyProviders.value = data.proxy_providers || []
    countries.value = data.countries || []
    priceSource.value = data.price_source || ''
    rateDate.value = data.rate_date || ''

    if (initDefault || !countryTouched.value) {
      const hasCode = (code) => countries.value.some((c) => c.country === code)
      if (!autoProxy.value && exitCountry.value && hasCode(exitCountry.value)) {
        checkoutCountry.value = exitCountry.value
      } else {
        const planMeta = PLANS.find((p) => p.key === plan.value)
        const preferred = promoCampaign.value.trim() ? 'US' : (planMeta?.defaultCountry || 'US')
        checkoutCountry.value = hasCode(preferred)
          ? preferred
          : (hasCode(exitCountry.value) ? exitCountry.value : (countries.value[0]?.country || 'US'))
      }
    }
  } catch (e) {
    ElMessage.error('读取支付区域失败: ' + getErrorMessage(e))
  }
}

async function loadAccount() {
  if (!props.email) return
  try {
    account.value = await getPaymentAccount(props.email)
  } catch (_e) {
    account.value = null
  }
}

function useAccountCampaign() {
  if (account.value?.promo_campaign_id) {
    promoCampaign.value = account.value.promo_campaign_id
    if (FREE_TRIAL_UNSUPPORTED.has(checkoutCountry.value)) {
      checkoutCountry.value = 'US'
    }
    ElMessage.success('已填入账号可用的试用活动')
  } else {
    ElMessage.info('该账号没有可读取的试用活动')
  }
}

function payWithGeneratedSession() {
  const sid = result.value?.checkout_session_id || ''
  if (!sid) return
  retryCheckoutId.value = sid
  mode.value = 'card'
  ElMessage.success(`已带入会话 ${sid.slice(0, 18)}…，填卡即可直付`)
}

async function generate() {
  if (!props.email) { ElMessage.warning('没有选中账号'); return }
  loading.value = true
  result.value = null
  try {
    const { data } = await createPaymentLink({
      email: props.email,
      plan: plan.value,
      link_type: linkType.value,
      country: checkoutCountry.value,
      currency: checkoutCurrency.value,
      seats: isTeam.value ? seats.value : 1,
      interval: isTeam.value ? interval.value : 'month',
      workspace_name: isTeam.value ? (workspaceName.value || 'MyTeam') : '',
      promo_code: promoCode.value,
      promo_campaign_id: promoCampaign.value,
      auto_proxy: autoProxy.value,
      auto_relogin: true,
    })
    result.value = data
    ElMessage.success(linkType.value === 'short' ? '站内短链已生成' : '托管长链已生成')
  } catch (e) {
    needsCodexToken.value = e.code === 'codex_token_missing'
      || e.code === 'codex_token_refresh_failed'
      || e.code === 'checkout_unauthorized'
    ElMessage.error('生成失败: ' + getErrorMessage(e))
  } finally {
    loading.value = false
  }
}

async function prepareCodexToken() {
  if (!props.email) return
  preparing.value = true
  try {
    await preparePaymentToken({ email: props.email })
    needsCodexToken.value = false
    ElMessage.success('已拿到 Codex token')
    if (mode.value === 'link') await generate()
  } catch (e) {
    ElMessage.error('重登失败: ' + getErrorMessage(e))
  } finally {
    preparing.value = false
  }
}

function validateCardForm() {
  const c = card.value
  const digits = (c.number || '').replace(/\D/g, '')
  if (digits.length < 12 || digits.length > 19) {
    ElMessage.warning('卡号位数不对')
    return false
  }
  const month = parseInt(c.exp_month, 10)
  if (!Number.isInteger(month) || month < 1 || month > 12) {
    ElMessage.warning('有效期月份需在 1-12')
    return false
  }
  if (!/^\d{2,4}$/.test(c.exp_year || '')) {
    ElMessage.warning('有效期年份格式不对')
    return false
  }
  if (!/^\d{3,4}$/.test(c.cvc || '')) {
    ElMessage.warning('CVC 需 3-4 位')
    return false
  }
  const b = billing.value
  if (!b.name || !b.line1 || !b.city || !b.postal_code) {
    ElMessage.warning('账单姓名 / 地址 / 城市 / 邮编都要填')
    return false
  }
  return true
}

async function pay() {
  if (!props.email) { ElMessage.warning('没有选中账号'); return }
  if (cardSource.value === 'manual' && !validateCardForm()) return
  if (cardSource.value === 'pool' && !selectedCardId.value && !poolCards.value.length) {
    ElMessage.warning('卡库中没有可用卡片，请先去「卡库支付」页导入或切到手动输入')
    return
  }
  paying.value = true
  cardResult.value = null
  try {
    let data
    if (cardSource.value === 'pool') {
      const res = await payFromCardPool({
        email: props.email,
        card_id: selectedCardId.value || null,
        plan: plan.value,
        country: checkoutCountry.value,
        currency: checkoutCurrency.value,
        workspace_name: isTeam.value ? (workspaceName.value || 'MyTeam') : 'MyTeam',
        interval: isTeam.value ? interval.value : 'month',
        seats: isTeam.value ? seats.value : 1,
        promo_code: promoCode.value,
        promo_campaign_id: promoCampaign.value,
        auto_proxy: autoProxy.value,
        checkout_id: retryCheckoutId.value.trim(),
        max_card_retries: maxCardRetries.value,
        auto_mark_dead: autoMarkDead.value,
      })
      data = res.data
      loadPoolCards()
    } else {
      const res = await payWithCard({
        email: props.email,
        card: {
          number: card.value.number.replace(/\s/g, ''),
          exp_month: parseInt(card.value.exp_month, 10),
          exp_year: card.value.exp_year,
          cvc: card.value.cvc,
        },
        billing: {
          ...billing.value,
          email: billing.value.email || props.email,
          country: billing.value.country || '',
        },
        plan: plan.value,
        country: checkoutCountry.value,
        currency: checkoutCurrency.value,
        workspace_name: isTeam.value ? (workspaceName.value || 'MyTeam') : 'MyTeam',
        interval: isTeam.value ? interval.value : 'month',
        seats: isTeam.value ? seats.value : 1,
        promo_code: promoCode.value,
        promo_campaign_id: promoCampaign.value,
        auto_proxy: autoProxy.value,
        auto_relogin: true,
        checkout_id: retryCheckoutId.value.trim(),
      })
      data = res.data
    }
    cardResult.value = data
    if (data.status === 'succeeded') ElMessage.success('支付成功')
    else if (data.status === 'requires_action') ElMessage.warning('需要 3DS 验证，请在打开的页面完成')
    else ElMessage.error('支付未完成：' + (data.status || '未知状态'))
  } catch (e) {
    needsCodexToken.value = e.code === 'codex_token_missing'
      || e.code === 'codex_token_refresh_failed'
      || e.code === 'checkout_unauthorized'
    ElMessage.error('卡支付失败: ' + getErrorMessage(e))
    if (cardSource.value === 'pool') loadPoolCards()
  } finally {
    paying.value = false
  }
}

async function refreshCardStatus() {
  if (!cardResult.value?.checkout_id) return
  checkingStatus.value = true
  try {
    const { data } = await getCardPayStatus({
      email: props.email,
      checkout_id: cardResult.value.checkout_id,
      processor_entity: cardResult.value.processor_entity || '',
    })
    if (data.ok) {
      cardResult.value = { ...cardResult.value, status: 'succeeded' }
      ElMessage.success('支付已完成')
    } else {
      cardResult.value = { ...cardResult.value, status: data.status }
      ElMessage.info('当前状态：' + (data.status || '处理中'))
    }
  } catch (e) {
    ElMessage.error('查询失败: ' + getErrorMessage(e))
  } finally {
    checkingStatus.value = false
  }
}

function openUrl(url) {
  if (!url) return
  window.open(url, '_blank', 'noopener,noreferrer')
}
</script>

<template>
  <el-dialog v-model="visible" width="780px" top="4vh" destroy-on-close>
    <template #header>
      <div class="dialog-head">
        <span class="dialog-title">{{ mode === 'link' ? '生成支付链接（长链 / 短链）' : '协议卡直付' }}</span>
        <el-tag size="small" type="info">{{ email || '未选择账号' }}</el-tag>
        <el-tag v-if="priceSource === 'jinmo_live'" size="small" type="success" effect="plain">
          jinmo 实时价
        </el-tag>
      </div>
    </template>

    <el-form label-width="96px" size="default">
      <el-form-item label="模式">
        <el-radio-group v-model="mode">
          <el-radio-button value="link">生成支付链接</el-radio-button>
          <el-radio-button value="card">卡直付</el-radio-button>
        </el-radio-group>
        <div v-if="mode === 'card'" class="hint" style="margin-top: 4px; width: 100%">
          同时支持 custom <code>oaics_</code>（含 Team 2→1 降席）与 hosted <code>cs_live_</code>（payment_pages 直付腿）；卡数据仅内存使用不落库。
        </div>
      </el-form-item>

      <el-form-item label="套餐">
        <el-radio-group v-model="plan" size="small">
          <el-radio-button v-for="p in PLANS" :key="p.key" :value="p.key">
            {{ p.label }}
          </el-radio-button>
        </el-radio-group>
      </el-form-item>

      <el-form-item v-if="mode === 'link'" label="链接类型">
        <el-radio-group v-model="linkType" size="small">
          <el-radio-button value="long" :disabled="isTeam && seats === 1">
            托管长链 (cs_live_)
          </el-radio-button>
          <el-radio-button value="short">
            站内短链 (oaics_ / 1席)
          </el-radio-button>
        </el-radio-group>
        <div class="hint" style="margin-top: 4px; width: 100%">
          <template v-if="linkType === 'short'">
            走 custom checkout（Team 选 1 席自动跑 2 席建单 → min_seats=1 → 降 1 席），生成后可直接点「转卡直付」。
          </template>
          <template v-else>
            走 hosted checkout，返回 pay.openai.com 长链与 Stripe 镜像（独立浏览器可开；Team 长链需 ≥2 席）。
          </template>
        </div>
      </el-form-item>

      <el-form-item label="支付区域">
        <el-select
          v-model="checkoutCountry"
          filterable
          style="width: 100%"
          placeholder="搜索国家名称 / 国家码 / 币种（按 jinmo 美元折算价从低到高排序）"
          @change="countryTouched = true"
        >
          <el-option
            v-for="c in countries"
            :key="c.country"
            :value="c.country"
            :label="countryLabel(c)"
          />
        </el-select>
        <div class="hint" style="margin-top: 4px; width: 100%">
          共 {{ countries.length }} 个结账地区（币种跟随国家 {{ checkoutCountry }}/{{ checkoutCurrency }}）
          <span v-if="rateDate"> · 汇率 {{ rateDate }}</span>
        </div>
      </el-form-item>

      <template v-if="isTeam">
        <el-form-item label="工作区名">
          <el-input v-model="workspaceName" placeholder="MyTeam" style="max-width: 280px" />
        </el-form-item>
        <el-form-item label="周期/席位">
          <div class="inline-row">
            <el-radio-group v-model="interval" size="small">
              <el-radio-button value="month">按月</el-radio-button>
              <el-radio-button value="year" :disabled="seats === 1">按年</el-radio-button>
            </el-radio-group>
            <el-input-number v-model="seats" :min="1" :max="200" size="small" />
            <span class="hint">席位（1 席自动走短链降席舞步）</span>
          </div>
        </el-form-item>
      </template>

      <el-form-item label="优惠码/链接">
        <el-input
          v-model="promoCode"
          placeholder="手输优惠码，或粘贴 https://chatgpt.com/p/xxx 优惠链接"
          style="max-width: 420px"
          clearable
        />
      </el-form-item>

      <el-form-item label="试用活动">
        <div class="inline-row">
          <el-input v-model="promoCampaign" placeholder="如 plus-1-month-free，可留空" style="max-width: 280px" clearable />
          <el-button size="small" @click="useAccountCampaign">读取账号</el-button>
        </div>
        <div class="hint" style="margin-top: 4px; width: 100%">
          账号可用活动：{{ account?.promo_campaign_id || '无' }}；账号代理：{{ account?.proxy || '直连' }}
        </div>
      </el-form-item>

      <el-form-item label="出口代理">
        <div class="inline-row">
          <el-switch v-model="autoProxy" />
          <span class="hint">proxykit 按结账国家（{{ checkoutCountry }}）自动匹配 sticky 出口代理</span>
        </div>
        <div class="hint" style="margin-top: 4px; width: 100%">
          <template v-if="hasProxyProvider">
            已配置 proxykit 供应商：{{ proxyProviderNames }}（账号代理先验活，不符再生成）
          </template>
          <template v-else-if="autoProxy">
            未配置 proxykit 供应商（~/.config/proxykit/config.json），若账号代理国家不符请关闭自动匹配或先配凭据
          </template>
          <template v-else>
            当前关闭自动匹配：直接使用账号绑定代理或本机出口（当前出口 {{ exitCountry || '未知' }}）
          </template>
        </div>
      </el-form-item>

      <!-- ── 卡直付专属表单 ── -->
      <template v-if="mode === 'card'">
        <el-form-item label="卡片来源">
          <el-radio-group v-model="cardSource" size="small">
            <el-radio-button value="pool">从卡库选卡 ({{ poolStats.available }} 可用)</el-radio-button>
            <el-radio-button value="manual">手动输入卡号</el-radio-button>
          </el-radio-group>
        </el-form-item>

        <el-form-item label="同会话重试">
          <el-input
            v-model="retryCheckoutId" placeholder="留空 = 新建会话；填 oaics_/cs_live_ 跳过建单直接付"
            style="max-width: 420px" autocomplete="off" clearable
          />
        </el-form-item>

        <template v-if="cardSource === 'pool'">
          <el-form-item label="卡库卡片">
            <el-select
              v-model="selectedCardId" clearable filterable style="width: 100%"
              placeholder="留空 = 自动轮选可用卡（拒卡可自动换卡）"
            >
              <el-option
                v-for="c in poolCards"
                :key="c.id"
                :value="c.id"
                :label="`#${c.id} ${(c.brand || 'card').toUpperCase()} ${c.masked_pan} (${c.exp_month}/${c.exp_year}) · ${c.billing_country || '自动免税州'} · 用${c.used_count}/${c.max_uses || '∞'}`"
              />
            </el-select>
          </el-form-item>
          <el-form-item label="换卡策略">
            <div class="inline-row">
              <span v-if="!selectedCardId" class="hint">
                拒卡最多换卡 <el-input-number v-model="maxCardRetries" :min="1" :max="5" size="small" style="width: 92px; margin: 0 4px" /> 次
              </span>
              <el-switch v-model="autoMarkDead" />
              <span class="hint">永久拒卡自动标死</span>
            </div>
          </el-form-item>
        </template>

        <template v-else>
          <el-divider content-position="left">卡信息（仅内存使用，不落库）</el-divider>
          <el-form-item label="卡号">
            <el-input
              v-model="card.number" placeholder="4242 4242 4242 4242"
              style="max-width: 340px" autocomplete="off"
            />
          </el-form-item>
          <el-form-item label="有效期/CVC">
            <div class="inline-row">
              <el-input v-model="card.exp_month" placeholder="月 (1-12)" style="width: 100px" autocomplete="off" />
              <el-input v-model="card.exp_year" placeholder="年 (26/2026)" style="width: 120px" autocomplete="off" />
              <el-input v-model="card.cvc" placeholder="CVC" style="width: 96px" autocomplete="off" />
            </div>
          </el-form-item>

          <el-divider content-position="left">账单地址</el-divider>
          <el-form-item label="姓名/邮箱">
            <div class="inline-row" style="width: 100%">
              <el-input v-model="billing.name" placeholder="持卡人姓名" style="flex: 1; min-width: 160px" autocomplete="off" />
              <el-input v-model="billing.email" :placeholder="email || '账单邮箱'" style="flex: 1; min-width: 180px" autocomplete="off" />
            </div>
          </el-form-item>
          <el-form-item label="街道地址">
            <div class="inline-row" style="width: 100%">
              <el-input v-model="billing.line1" placeholder="街道地址" style="flex: 2; min-width: 200px" autocomplete="off" />
              <el-input v-model="billing.line2" placeholder="门牌/单元（可空）" style="flex: 1; min-width: 140px" autocomplete="off" />
            </div>
          </el-form-item>
          <el-form-item label="城市/州">
            <div class="inline-row" style="width: 100%">
              <el-input v-model="billing.city" placeholder="城市" style="flex: 1; min-width: 140px" autocomplete="off" />
              <el-input v-model="billing.state" placeholder="州/省（可空）" style="flex: 1; min-width: 140px" autocomplete="off" />
            </div>
          </el-form-item>
          <el-form-item label="国家/邮编">
            <div class="inline-row" style="width: 100%">
              <el-input v-model="billing.country" placeholder="留空跟随结账国家" style="flex: 1; min-width: 140px" autocomplete="off" />
              <el-input v-model="billing.postal_code" placeholder="邮政编码" style="flex: 1; min-width: 140px" autocomplete="off" />
            </div>
            <div class="hint" style="margin-top: 4px; width: 100%">
              卡账单国家对应发卡行 AVS 校验，可与结账国家不同；留空时默认跟随 {{ checkoutCountry }}。
            </div>
          </el-form-item>
        </template>
      </template>
    </el-form>

    <el-alert
      v-if="needsCodexToken" type="warning" :closable="false" show-icon
      title="该号缺少 Codex refresh_token"
      description="支付接口只接受 Codex 客户端签发的 access token。点下方按钮重登补跑一次 Codex OAuth 后即可支付。"
      style="margin-bottom: 12px"
    >
      <template #default>
        <el-button
          size="small" type="primary" :loading="preparing" style="margin-top: 8px"
          @click="prepareCodexToken"
        >
          <el-icon><Refresh /></el-icon>重登换 Codex token
        </el-button>
      </template>
    </el-alert>

    <el-alert
      v-if="freeTrialUnsupported" type="warning" :closable="false" show-icon
      :title="`${checkoutCountry} 暂不支持首月免费试用活动`"
      description="jinmo 实测 KR / JP / DE 不支持首月免费，建议切到 US / CA / GB 等支持地区。"
      style="margin-bottom: 12px"
    />

    <el-alert
      v-if="countryMismatch" type="warning" :closable="false" show-icon
      title="账单国家必须与出口 IP 的国家一致"
      :description="`当前出口 IP 在 ${exitCountry}，所选地区是 ${checkoutCountry}。建议开启上方「出口代理自动匹配」，或把支付区域切换为 ${exitCountry}。`"
      style="margin-bottom: 12px"
    />

    <el-alert
      v-if="mode === 'link' && result?.warnings?.length" type="warning" :closable="false" show-icon
      :title="'部分步骤降级：' + result.warnings.join('、')"
      style="margin-bottom: 12px"
    />

    <!-- ── 链接结果 ── -->
    <div v-if="mode === 'link' && result" class="pay-links">
      <div class="inline-row" style="margin-bottom: 4px">
        <el-tag size="small" :type="result.link_type === 'short' ? 'warning' : 'success'">
          {{ result.link_type === 'short' ? '站内短链' : '托管长链' }}
        </el-tag>
        <el-tag v-if="result.checkout_session_id" size="small" type="info" class="mono">
          {{ result.checkout_session_id }}
        </el-tag>
        <el-tag v-if="result.amount_due != null" size="small" type="primary" effect="plain">
          应付 {{ formatMinorAmount(result.amount_due, result.currency) }}
        </el-tag>
        <el-button
          v-if="result.checkout_session_id"
          size="small" type="primary" plain
          @click="payWithGeneratedSession"
        >转卡直付此会话</el-button>
      </div>
      <div v-for="row in linkRows" :key="row.key" class="pay-link">
        <div class="pay-link-head">
          <span class="pay-link-label">{{ row.label }}</span>
          <span class="hint">{{ row.hint }}</span>
        </div>
        <div v-if="row.url" class="pay-link-url mono">{{ row.url }}</div>
        <div v-else class="hint">—（本次没有生成）</div>
        <div v-if="row.url" style="margin-top: 6px">
          <el-button size="small" text type="primary" @click="copyText(row.url)">
            <el-icon><CopyDocument /></el-icon>复制
          </el-button>
          <el-button size="small" text @click="openUrl(row.url)">打开</el-button>
        </div>
      </div>
    </div>

    <!-- ── 卡直付结果 ── -->
    <div v-if="mode === 'card' && cardResult" class="card-result">
      <el-alert :type="cardStatusMeta.type" :closable="false" show-icon :title="cardStatusMeta.label">
        <template #default>
          <div class="hint" style="margin-top: 4px">
            {{ cardResult.card?.brand }} ****{{ cardResult.card?.last4 }}
            · {{ formatMinorAmount(cardResult.amount || 0, cardResult.currency) }}
            <span v-if="cardResult.promo_code"> · 优惠码 {{ cardResult.promo_code }}</span>
          </div>
          <div v-if="cardResult.proxy" class="hint" style="margin-top: 2px">
            出口：{{ cardResult.proxy.exit_ip }}（{{ cardResult.proxy.exit_country }}） ·
            {{ proxySourceLabel }} · {{ cardResult.proxy.masked }}
            <span v-if="cardResult.proxy.sticky"> · sticky {{ cardResult.proxy.ttl || '' }}m</span>
          </div>
          <div v-if="cardResult.status === 'succeeded'" style="margin-top: 10px">
            <div v-if="cardResult.activation_url" class="hint">
              已扣款 —— 请打开一次 ChatGPT 完成订阅/工作区激活：
            </div>
            <div v-if="cardResult.activation_url" class="pay-link-url mono" style="margin-top: 4px">
              {{ cardResult.activation_url }}
            </div>
            <div class="inline-row" style="margin-top: 8px">
              <el-button
                v-if="cardResult.activation_url" size="small" type="primary"
                @click="openUrl(cardResult.activation_url)"
              >打开 ChatGPT 完成激活</el-button>
              <el-button
                v-if="cardResult.checkout_id" size="small"
                @click="copyText(cardResult.checkout_id)"
              >复制 checkout_id</el-button>
            </div>
          </div>
          <div v-else-if="cardResult.status === 'requires_action'" style="margin-top: 10px">
            <div class="hint">
              银行要求 3DS 验证（无法绕过）。请在新窗口完成验证后点击「刷新状态」。
            </div>
            <div v-if="cardResult.next_action_url" class="pay-link-url mono" style="margin-top: 6px">
              {{ cardResult.next_action_url }}
            </div>
            <div class="inline-row" style="margin-top: 8px">
              <el-button
                v-if="cardResult.next_action_url" size="small" type="primary"
                @click="openUrl(cardResult.next_action_url)"
              >打开 3DS 验证页</el-button>
              <el-button size="small" :loading="checkingStatus" @click="refreshCardStatus">
                <el-icon><Refresh /></el-icon>刷新状态
              </el-button>
            </div>
          </div>
          <div v-else style="margin-top: 8px" class="inline-row">
            <el-button size="small" :loading="checkingStatus" @click="refreshCardStatus">
              <el-icon><Refresh /></el-icon>刷新状态
            </el-button>
            <el-button
              v-if="cardResult.checkout_id" size="small"
              @click="retryCheckoutId = cardResult.checkout_id; ElMessage.info('已填入同会话重试 ID')"
            >用此会话换卡重试</el-button>
          </div>
        </template>
      </el-alert>
    </div>

    <template #footer>
      <el-button @click="visible = false">关闭</el-button>
      <el-button
        v-if="mode === 'link'"
        type="primary"
        :loading="loading"
        @click="generate"
      >{{ linkType === 'short' ? '生成站内短链' : '生成托管长链' }}</el-button>
      <el-button
        v-else
        type="primary"
        :loading="paying"
        @click="pay"
      >立即卡直付</el-button>
    </template>
  </el-dialog>
</template>

<style scoped>
.dialog-head {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}
.dialog-title {
  font-weight: 600;
}
.inline-row {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.pay-links {
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.pay-link {
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 8px;
  padding: 10px 12px;
}
.pay-link-head {
  display: flex;
  align-items: baseline;
  gap: 10px;
  flex-wrap: wrap;
}
.pay-link-label {
  font-weight: 600;
  font-size: 13px;
}
.pay-link-url {
  margin-top: 6px;
  font-size: 12px;
  line-height: 1.5;
  word-break: break-all;
  max-height: 64px;
  overflow-y: auto;
}
.card-result {
  margin-top: 4px;
}
</style>
