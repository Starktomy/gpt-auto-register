<script setup>
/**
 * 支付弹窗：两种模式共用一个入口。
 *
 *  - 链接模式：后端建 hosted checkout session → 返回三条链接（与原行为一致）
 *  - 卡直付：jinmo 逆出来的 custom oaics_ 全链路 —— 降席舞步 + Stripe
 *    ConfirmationToken + ChatGPT confirm + Stripe PI confirm。3DS 不绕过，
 *    返回 next_action_url 由持卡人在浏览器完成，然后轮询终态。
 *
 * 卡数据只在组件内存里存活，dialog 是 destroy-on-close，关闭即丢弃；
 * 后端同样不落库、日志只记 brand/last4 掩码。
 */
import { computed, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import {
  listPaymentProfiles, createPaymentLink, preparePaymentToken, getPaymentAccount,
  payWithCard, getCardPayStatus,
} from '@/api/payment'
import { copyText } from '@/api/request'

const props = defineProps({
  modelValue: { type: Boolean, default: false },
  email: { type: String, default: '' },
})
const emit = defineEmits(['update:modelValue'])

const visible = computed({
  get: () => props.modelValue,
  set: (v) => emit('update:modelValue', v),
})

const mode = ref('link')
const profiles = ref([])
const exitCountry = ref('')
const proxyProviders = ref([])
const countries = ref([])
const plan = ref('plus')
const profileId = ref('paypal_de')
const seats = ref(2)
const interval = ref('month')
const workspaceName = ref('')
const promoCode = ref('')
const promoCampaign = ref('')
const account = ref(null)
const loading = ref(false)
const preparing = ref(false)
const needsCodexToken = ref(false)
const result = ref(null)

// ── 卡直付状态（仅组件内存）──
const card = ref({ number: '', exp_month: '', exp_year: '', cvc: '' })
const billing = ref({
  name: '', email: '', line1: '', line2: '', city: '', state: '', postal_code: '',
  country: '',
})
const paying = ref(false)
const cardResult = ref(null)
const checkingStatus = ref(false)
const autoProxy = ref(true)
// 结账国家（billing_details.country）：卡模式用上游 94 国矩阵，不限于精选预设
const checkoutCountry = ref('US')
// 拒卡后同会话换卡重试：填上一次返回的 checkout_id
const retryCheckoutId = ref('')

const LINKS = [
  { key: 'openai', label: 'OpenAI 长链', hint: 'pay.openai.com · 独立浏览器可开' },
  { key: 'stripe', label: 'Stripe 镜像', hint: 'checkout.stripe.com · 同一 host 的镜像' },
  { key: 'internal', label: 'ChatGPT 内部链接', hint: 'chatgpt.com/checkout · 需该账号自己登录' },
]
// OpenAI 校验 billing_details.country 必须等于出口 IP 的国家，
// 选错区域会直接被拒（"Billing country must match request country"）。
const currentProfile = computed(
  () => profiles.value.find((p) => p.id === profileId.value) || null,
)
const countryMismatch = computed(
  () => !!exitCountry.value && !!currentProfile.value && currentProfile.value.country !== exitCountry.value,
)

const linkRows = computed(() =>
  LINKS.map((item) => ({ ...item, url: result.value?.urls?.[item.key] || '' })),
)

const cardStatusMeta = computed(() => {
  const status = cardResult.value?.status || ''
  if (status === 'succeeded') return { type: 'success', label: '支付成功' }
  if (status === 'requires_action') return { type: 'warning', label: '需要 3DS 验证' }
  if (status === 'failed') return { type: 'error', label: '支付失败' }
  return { type: 'info', label: status || '处理中' }
})

// 结账国家行：矩阵里的国家码 + 币种 + 每席月价
const checkoutCountryRow = computed(
  () => countries.value.find((c) => c.country === checkoutCountry.value) || null,
)
const checkoutCurrency = computed(
  () => checkoutCountryRow.value?.currency || 'USD',
)
// proxykit 供应商是否配置（决定自动匹配能不能生成代理）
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
    card.value = { number: '', exp_month: '', exp_year: '', cvc: '' }
    billing.value = {
      name: '', email: '', line1: '', line2: '', city: '', state: '', postal_code: '',
      country: '',
    }
    retryCheckoutId.value = ''
    loadProfiles()
    loadAccount()
  },
)

watch(mode, (m) => {
  // 卡直付的默认场景是 1 席 Team（降席舞步就是这个号的价值所在）
  if (m === 'card' && plan.value === 'team') seats.value = 1
})

async function loadProfiles() {
  try {
    const { items, exit_country, proxy_providers, countries: countryRows } = await listPaymentProfiles()
    profiles.value = items || []
    exitCountry.value = exit_country || ''
    proxyProviders.value = proxy_providers || []
    countries.value = countryRows || []
    // 卡模式默认出口国家（不在矩阵里就回落 US）
    const inMatrix = (countries.value || []).some((c) => c.country === exit_country)
    checkoutCountry.value = inMatrix ? exit_country : 'US'
    // 默认选出口 IP 所在国家 —— 选别的国家 OpenAI 会直接拒。
    const match = profiles.value.find((p) => p.country === exitCountry.value)
    if (match) profileId.value = match.id
    else if (!profiles.value.find((p) => p.id === profileId.value)) {
      profileId.value = profiles.value[0]?.id || ''
    }
  } catch (e) {
    ElMessage.error('读取支付区域失败: ' + e.message)
  }
}

async function loadAccount() {
  if (!props.email) return
  try {
    account.value = await getPaymentAccount(props.email)
  } catch (e) {
    // 元数据只是辅助信息，读不到不阻塞生成
    account.value = null
  }
}

function useAccountCampaign() {
  if (account.value?.promo_campaign_id) {
    promoCampaign.value = account.value.promo_campaign_id
    ElMessage.success('已填入账号可用的试用活动')
  } else {
    ElMessage.info('该账号没有可读取的试用活动')
  }
}

async function generate() {
  if (!props.email) { ElMessage.warning('没有选中账号'); return }
  loading.value = true
  result.value = null
  try {
    const { data } = await createPaymentLink({
      email: props.email,
      plan: plan.value,
      profile: profileId.value,
      seats: seats.value,
      interval: interval.value,
      workspace_name: workspaceName.value,
      promo_code: promoCode.value,
      promo_campaign_id: promoCampaign.value,
    })
    result.value = data
    ElMessage.success('支付链接已生成')
  } catch (e) {
    // 支付接口只认 Codex 签发的 AT；这类号需要补跑一次 Codex OAuth
    needsCodexToken.value = e.code === 'codex_token_missing'
      || e.code === 'codex_token_refresh_failed'
    ElMessage.error('生成失败: ' + (e.response?.data?.detail || e.message))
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
    ElMessage.success('已拿到 Codex token，正在重新生成…')
    await generate()
  } catch (e) {
    ElMessage.error('重登失败: ' + (e.response?.data?.detail || e.message))
  } finally {
    preparing.value = false
  }
}

function validateCardForm() {
  const c = card.value
  const digits = (c.number || '').replace(/\D/g, '')
  if (digits.length < 12 || digits.length > 19) {
    ElMessage.warning('卡号位数不对'); return false
  }
  const month = parseInt(c.exp_month, 10)
  if (!Number.isInteger(month) || month < 1 || month > 12) {
    ElMessage.warning('有效期月份需在 1-12'); return false
  }
  if (!/^\d{2,4}$/.test(c.exp_year || '')) {
    ElMessage.warning('有效期年份格式不对'); return false
  }
  if (!/^\d{3,4}$/.test(c.cvc || '')) {
    ElMessage.warning('CVC 需 3-4 位'); return false
  }
  const b = billing.value
  if (!b.name || !b.line1 || !b.city || !b.postal_code) {
    ElMessage.warning('账单姓名 / 地址 / 城市 / 邮编都要填'); return false
  }
  return true
}

async function pay() {
  if (!props.email) { ElMessage.warning('没有选中账号'); return }
  if (!validateCardForm()) return
  paying.value = true
  cardResult.value = null
  try {
    const { data } = await payWithCard({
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
        // 卡账单国家可自定（留空则后端缺省跟随支付区域）
        country: billing.value.country || '',
      },
      plan: plan.value,
      // 卡直付的结账国家走上游 94 国矩阵（币种跟随），不限于精选预设
      country: mode.value === 'card'
        ? checkoutCountry.value
        : (currentProfile.value?.country || 'US'),
      currency: mode.value === 'card'
        ? checkoutCurrency.value
        : (currentProfile.value?.currency || 'USD'),
      workspace_name: plan.value === 'team' ? (workspaceName.value || 'MyTeam') : 'MyTeam',
      interval: interval.value,
      seats: seats.value,
      promo_code: promoCode.value,
      promo_campaign_id: promoCampaign.value,
      auto_proxy: autoProxy.value,
      checkout_id: retryCheckoutId.value.trim(),
    })
    cardResult.value = data
    if (data.status === 'succeeded') ElMessage.success('支付成功')
    else if (data.status === 'requires_action') ElMessage.warning('需要 3DS 验证，请在打开的页面完成')
    else ElMessage.error('支付未完成：' + (data.status || '未知状态'))
  } catch (e) {
    needsCodexToken.value = e.code === 'codex_token_missing'
      || e.code === 'codex_token_refresh_failed'
    ElMessage.error('卡支付失败: ' + (e.response?.data?.detail || e.message))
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
    ElMessage.error('查询失败: ' + (e.response?.data?.detail || e.message))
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
  <el-dialog v-model="visible" width="760px" top="6vh" destroy-on-close>
    <template #header>
      <div style="display: flex; align-items: center; gap: 12px">
        <span style="font-weight: 600">{{ mode === 'link' ? '生成支付链接' : '卡直付' }}</span>
        <el-tag size="small" type="info">{{ email || '未选择账号' }}</el-tag>
      </div>
    </template>

    <el-form label-width="96px" size="default">
      <el-form-item label="模式">
        <el-radio-group v-model="mode">
          <el-radio-button value="link">生成支付链接</el-radio-button>
          <el-radio-button value="card">卡直付</el-radio-button>
        </el-radio-group>
        <div v-if="mode === 'card'" class="hint" style="margin-top: 4px">
          走 custom checkout 全链路（含 Team 降席到 1 席 + Stripe 直确认）；卡数据不落库，3DS 需持卡人完成。
        </div>
      </el-form-item>

      <el-form-item label="套餐">
        <el-radio-group v-model="plan">
          <el-radio-button value="plus">Plus</el-radio-button>
          <el-radio-button value="team">Team</el-radio-button>
        </el-radio-group>
      </el-form-item>

      <el-form-item label="支付区域">
        <!-- 链接模式：精选预设（PayPal 等可用支付方式跟着走） -->
        <el-select
          v-if="mode === 'link'" v-model="profileId"
          style="width: 100%" placeholder="选择国家/币种"
        >
          <el-option
            v-for="p in profiles" :key="p.id" :value="p.id"
            :label="`${p.label} · ${p.country}/${p.currency}`"
          >
            <div class="hint" style="line-height: 1.4">
              {{ p.label }} · {{ p.country }}/{{ p.currency }}
              <span v-if="p.note" style="margin-left: 6px">{{ p.note }}</span>
            </div>
          </el-option>
        </el-select>
        <!-- 卡直付：上游 94 国矩阵，币种跟随国家 -->
        <el-select
          v-else v-model="checkoutCountry" filterable
          style="width: 100%" placeholder="选择结账国家"
        >
          <el-option
            v-for="c in countries" :key="c.country" :value="c.country"
            :label="`${c.country} · ${c.currency}${c.unit_amount ? ` · $${(c.unit_amount / 100).toFixed(2)}/席月` : ''}`"
          />
        </el-select>
        <div class="hint" style="margin-top: 4px">
          <template v-if="mode === 'link'">
            country/currency 决定支付页的币种、界面语言和可用支付方式；试用资格只看请求出口 IP。
          </template>
          <template v-else>
            上游接受的 94 个结账国家（2026-12 实测矩阵）；币种跟随国家，
            大量亚非拉国家按 USD 计价。卡账单国家（AVS）在下面单独填。
          </template>
        </div>
      </el-form-item>

      <template v-if="plan === 'team'">
        <el-form-item label="工作区名">
          <el-input v-model="workspaceName" placeholder="我的工作区" style="width: 260px" />
        </el-form-item>
        <el-form-item label="周期/席位">
          <el-radio-group v-model="interval" size="small">
            <el-radio-button value="month">按月</el-radio-button>
            <el-radio-button value="year">按年</el-radio-button>
          </el-radio-group>
          <el-input-number v-model="seats" :min="1" :max="100" size="small" style="margin-left: 12px" />
          <span class="hint" style="margin-left: 6px">席位</span>
          <div v-if="mode === 'card' && plan === 'team'" class="hint" style="margin-top: 4px">
            卡直付选 1 席会走降席舞步（先 2 席建单 → min_seats=1 → 降回 1 席）。
          </div>
        </el-form-item>
      </template>

      <el-form-item label="优惠码">
        <el-input v-model="promoCode" placeholder="手输自定义优惠码，可留空" style="width: 260px" />
      </el-form-item>

      <el-form-item label="试用活动">
        <el-input v-model="promoCampaign" placeholder="如 plus-1-month-free，可留空" style="width: 260px" />
        <el-button size="small" style="margin-left: 8px" @click="useAccountCampaign">
          读取账号
        </el-button>
        <div class="hint" style="margin-top: 4px">
          账号可用活动：{{ account?.promo_campaign_id || '无' }}；出口代理：{{ account?.proxy || '直连' }}
        </div>
      </el-form-item>

      <!-- ── 卡直付表单 ── -->
      <template v-if="mode === 'card'">
        <el-divider content-position="left">出口代理（OpenAI 校验出口国家必须等于账单国家）</el-divider>
        <el-form-item label="自动匹配">
          <el-switch v-model="autoProxy" />
          <span class="hint" style="margin-left: 10px">
            账号注册代理先检测，出口国家不符时用 proxykit 按国家生成 sticky 代理并逐条验活
          </span>
          <div class="hint" style="margin-top: 4px">
            整条支付链（含 3DS 后回查）共用同一出口，sticky 会话 30 分钟；
            <template v-if="hasProxyProvider">
              已配置供应商：{{ proxyProviderNames }}（目标国家
              {{ currentProfile?.country || 'US' }}）
            </template>
            <template v-else-if="autoProxy">
              ⚠️ 未配置任何 proxykit 供应商 —— 账号代理出口不符时将无法自动换国家，
              请在 ~/.config/proxykit/config.json 配置凭据
            </template>
          </div>
        </el-form-item>

        <el-form-item label="同会话重试">
          <el-input
            v-model="retryCheckoutId" placeholder="留空 = 新建会话"
            style="width: 300px" autocomplete="off"
          />
          <div class="hint" style="margin-top: 4px">
            拒卡后想换卡再试同一个订单时，填上一次返回的 checkout_id ——
            跳过建单直接支付（站点「重新选择支付方式」的直连等价物）。
          </div>
        </el-form-item>

        <el-divider content-position="left">卡信息（只在内存里走一遍，不落库）</el-divider>
        <el-form-item label="卡号">
          <el-input
            v-model="card.number" placeholder="4242 4242 4242 4242"
            style="width: 300px" autocomplete="off"
          />
        </el-form-item>
        <el-form-item label="有效期">
          <el-input v-model="card.exp_month" placeholder="月 (1-12)" style="width: 90px" autocomplete="off" />
          <el-input
            v-model="card.exp_year" placeholder="年 (26 或 2026)"
            style="width: 120px; margin-left: 8px" autocomplete="off"
          />
          <el-input
            v-model="card.cvc" placeholder="CVC"
            style="width: 90px; margin-left: 8px" autocomplete="off"
          />
        </el-form-item>

        <el-divider content-position="left">账单地址（须与支付区域一致）</el-divider>
        <el-form-item label="姓名">
          <el-input v-model="billing.name" placeholder="持卡人姓名" style="width: 260px" autocomplete="off" />
        </el-form-item>
        <el-form-item label="邮箱">
          <el-input
            v-model="billing.email" :placeholder="email || '账单邮箱'"
            style="width: 260px" autocomplete="off"
          />
        </el-form-item>
        <el-form-item label="地址">
          <el-input v-model="billing.line1" placeholder="街道地址" style="width: 340px" autocomplete="off" />
          <el-input
            v-model="billing.line2" placeholder="门牌/单元（可空）"
            style="width: 180px; margin-left: 8px" autocomplete="off"
          />
        </el-form-item>
        <el-form-item label="城市/州">
          <el-input v-model="billing.city" placeholder="城市" style="width: 140px" autocomplete="off" />
          <el-input
            v-model="billing.state" placeholder="州/省（可空）"
            style="width: 140px; margin-left: 8px" autocomplete="off"
          />
        </el-form-item>
        <el-form-item label="国家/邮编">
          <el-input
            v-model="billing.country" placeholder="留空跟随支付区域"
            style="width: 150px" autocomplete="off"
          />
          <el-input
            v-model="billing.postal_code" placeholder="邮政编码"
            style="width: 150px; margin-left: 8px" autocomplete="off"
          />
          <div class="hint" style="margin-top: 4px">
            卡账单国家对应发卡行的 AVS 校验，可与支付区域不同；
            留空时跟随支付区域（{{ currentProfile?.country || 'US' }}）。
          </div>
        </el-form-item>
      </template>
    </el-form>

    <el-alert
      v-if="needsCodexToken" type="warning" :closable="false" show-icon
      title="该号缺少 Codex refresh_token"
      description="支付接口只接受 Codex 客户端签发的 access token。需要给这个号补跑一次 Codex OAuth（会重新登录，可能触发邮箱验证码和短信验证），之后就能正常支付。"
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
      v-if="mode === 'link' && countryMismatch" type="warning" :closable="false" show-icon
      :title="`账单国家必须与出口 IP 的国家一致`"
      :description="`当前出口 IP 在 ${exitCountry}，而所选区域是 ${currentProfile?.country}。OpenAI 会拒绝该请求，请改成 ${exitCountry} 对应的区域，或先让该号走对应地区的代理。`"
      style="margin-bottom: 12px"
    />

    <el-alert
      v-if="mode === 'link' && result?.warnings?.length" type="warning" :closable="false" show-icon
      :title="'部分步骤降级：' + result.warnings.join('、')"
      style="margin-bottom: 12px"
    />

    <!-- ── 链接结果 ── -->
    <div v-if="mode === 'link' && result" class="pay-links">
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
            · {{ cardResult.currency }} {{ (cardResult.amount / 100).toFixed(2) }}
            <span v-if="cardResult.promo_code"> · 优惠码 {{ cardResult.promo_code }}</span>
          </div>
          <div v-if="cardResult.proxy" class="hint" style="margin-top: 2px">
            出口：{{ cardResult.proxy.exit_ip }}（{{ cardResult.proxy.exit_country }}） ·
            {{ proxySourceLabel }} · {{ cardResult.proxy.masked }}
            <span v-if="cardResult.proxy.sticky"> · sticky {{ cardResult.proxy.ttl || '' }}m</span>
          </div>
          <div v-if="cardResult.status === 'succeeded'" style="margin-top: 10px">
            <div v-if="cardResult.activation_url" class="hint">
              ⚠️ 已扣款 —— 还需打开一次 ChatGPT 激活订阅/工作区，不打开可能不生效：
            </div>
            <div v-if="cardResult.activation_url" class="pay-link-url mono" style="margin-top: 4px">
              {{ cardResult.activation_url }}
            </div>
            <div style="margin-top: 8px; display: flex; gap: 8px">
              <el-button
                v-if="cardResult.activation_url" size="small" type="primary"
                @click="openUrl(cardResult.activation_url)"
              >打开 ChatGPT 完成激活</el-button>
              <el-button
                v-if="cardResult.checkout_id" size="small"
                @click="copyText(cardResult.checkout_id)"
              >复制 checkout_id（换卡重试用）</el-button>
            </div>
          </div>
          <div v-else-if="cardResult.status === 'requires_action'" style="margin-top: 10px">
            <div class="hint">
              银行要求 3DS 验证（这是正常风控，无法绕过）。点开下方链接在浏览器完成验证，
              完成后回来点「刷新状态」。
            </div>
            <div v-if="cardResult.next_action_url" class="pay-link-url mono" style="margin-top: 6px">
              {{ cardResult.next_action_url }}
            </div>
            <div style="margin-top: 8px; display: flex; gap: 8px">
              <el-button
                v-if="cardResult.next_action_url" size="small" type="primary"
                @click="openUrl(cardResult.next_action_url)"
              >打开 3DS 验证页</el-button>
              <el-button size="small" :loading="checkingStatus" @click="refreshCardStatus">
                <el-icon><Refresh /></el-icon>刷新状态
              </el-button>
            </div>
          </div>
          <div v-else-if="cardResult.status !== 'succeeded'" style="margin-top: 8px">
            <el-button size="small" :loading="checkingStatus" @click="refreshCardStatus">
              <el-icon><Refresh /></el-icon>刷新状态
            </el-button>
          </div>
        </template>
      </el-alert>
    </div>
  </el-dialog>
</template>

<style scoped>
.pay-links { display: flex; flex-direction: column; gap: 10px; }
.pay-link {
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 6px;
  padding: 10px 12px;
}
.pay-link-head { display: flex; align-items: baseline; gap: 10px; }
.pay-link-label { font-weight: 600; font-size: 13px; }
/* 链接很长，min-width:0 + break-all 才不会把弹窗撑破 */
.pay-link-url {
  margin-top: 6px;
  font-size: 12px;
  line-height: 1.5;
  word-break: break-all;
  max-height: 64px;
  overflow: hidden;
}
.card-result { margin-top: 4px; }
</style>
