<script setup>
import { computed, onActivated, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { getSmsConfig, saveSmsConfig, testSms, getSmsAllCountries } from '@/api/settings'
import { getErrorMessage } from '@/api/request'
import FooterToolbar from '@/components/FooterToolbar.vue'

const enabled = ref(false)
const provider = ref('smsbower')
const apiKey = ref('')
const hasSavedKey = ref(false)
const apiKeyPh = computed(() =>
  hasSavedKey.value ? '已设置（留空不修改）' : '粘贴接码平台 API Key',
)
const service = ref('dr')
const maxPrice = ref('')
const fixedPrice = ref('')
const phoneSuccessMax = ref('3')
const reusePhone = ref(false)
const autoMinStock = ref('20')
const allowed = ref([])
const maxPhoneAttempts = ref('')
const perPhoneTimeout = ref('80')
const api668Prefix = ref('')

const allCountries = ref([])
const countriesLoading = ref(false)
const saving = ref(false)
const testing = ref(false)
let _countrySeq = 0

// 记录本页手动改过的字段，避免异步 load() 覆盖用户尚未保存的改动
const touched = new Set()

function markTouched(key) {
  touched.add(key)
}

const countryOptions = computed(() =>
  allCountries.value.map((c) => ({
    value: c.id,
    label: `${c.id}·${c.name_cn}${c.price != null ? ` (${c.price}/${c.count})` : ''}`,
    safe: c.openai_sms_safe,
  })),
)

const providerLabel = computed(() => ({
  smsbower: 'SmsBower',
  herosms: 'HeroSMS',
  api668: 'API668',
}[provider.value] || provider.value))

const serviceLabel = computed(() =>
  provider.value === 'api668' ? '平台名称或 platform_id' : 'Service 代码（OpenAI = dr）',
)

const servicePlaceholder = computed(() =>
  provider.value === 'api668' ? 'OpenAI 或数字 platform_id' : 'dr',
)

async function loadCountries(p) {
  const seq = ++_countrySeq
  countriesLoading.value = true
  try {
    const r = await getSmsAllCountries(p || provider.value)
    if (seq === _countrySeq) {
      allCountries.value = r.countries || []
    }
  } catch (e) {
    console.error('加载国家列表失败:', e)
  } finally {
    if (seq === _countrySeq) countriesLoading.value = false
  }
}

async function load() {
  try {
    const { config } = await getSmsConfig()
    if (!touched.has('enabled')) enabled.value = config.sms_enabled === '1'
    if (!touched.has('reusePhone')) reusePhone.value = config.sms_reuse_phone === '1'
    if (!touched.has('provider')) provider.value = config.sms_provider || 'smsbower'
    hasSavedKey.value = config.sms_api_key === '***'
    if (!touched.has('apiKey')) apiKey.value = ''
    if (!touched.has('service')) {
      service.value = provider.value === 'api668'
        ? (config.sms_service && config.sms_service !== 'dr' ? config.sms_service : 'OpenAI')
        : (config.sms_service || 'dr')
    }
    if (!touched.has('maxPrice')) maxPrice.value = config.sms_max_price || ''
    if (!touched.has('fixedPrice')) fixedPrice.value = config.sms_fixed_price || ''
    if (!touched.has('phoneSuccessMax')) phoneSuccessMax.value = config.sms_phone_success_max || '3'
    if (!touched.has('autoMinStock')) autoMinStock.value = config.sms_auto_min_stock || '20'
    if (!touched.has('allowed')) {
      allowed.value = (config.sms_allowed_countries || '').split(',').map((s) => s.trim()).filter(Boolean)
    }
    if (!touched.has('maxPhoneAttempts')) maxPhoneAttempts.value = config.sms_max_phone_attempts || ''
    if (!touched.has('perPhoneTimeout')) perPhoneTimeout.value = config.sms_per_phone_timeout || '80'
    if (!touched.has('api668Prefix')) api668Prefix.value = config.sms668_prefix || ''
    await loadCountries(provider.value)
  } catch (e) {
    ElMessage.error(getErrorMessage(e))
  }
}

async function onProviderChange() {
  markTouched('provider')
  markTouched('allowed')
  allowed.value = []
  if (provider.value === 'api668' && service.value.trim() === 'dr') {
    service.value = 'OpenAI'
    markTouched('service')
  }
  if (provider.value !== 'api668' && service.value.trim() === 'OpenAI') {
    service.value = 'dr'
    markTouched('service')
  }
  await loadCountries(provider.value)
}

async function save() {
  saving.value = true
  try {
    const price = String(maxPrice.value ?? '').trim()
    const payload = {
      sms_enabled: enabled.value ? '1' : '0',
      sms_provider: provider.value,
      sms_service: provider.value === 'api668'
        ? (String(service.value ?? '').trim() || 'OpenAI')
        : (String(service.value ?? '').trim() || 'dr'),
      sms_max_price: price,
      sms_auto_max_price: price,
      sms_fixed_price: String(fixedPrice.value ?? '').trim(),
      sms_phone_success_max: String(phoneSuccessMax.value ?? '').trim() || '3',
      sms_reuse_phone: reusePhone.value ? '1' : '0',
      sms_auto_country: '1',
      sms_allowed_countries: allowed.value.join(','),
      sms_auto_min_stock: String(autoMinStock.value ?? '').trim() || '20',
      sms_max_phone_attempts: String(maxPhoneAttempts.value ?? '').trim(),
      sms_per_phone_timeout: String(perPhoneTimeout.value ?? '').trim() || '80',
      sms668_prefix: String(api668Prefix.value ?? '').trim(),
    }
    const key = apiKey.value.trim()
    if (key) {
      payload.sms_api_key = key
    } else if (hasSavedKey.value) {
      payload.sms_api_key = '***'
    }
    const { config } = await saveSmsConfig(payload)
    if (config) {
      hasSavedKey.value = config.sms_api_key === '***'
    } else if (key) {
      hasSavedKey.value = true
    }
    apiKey.value = ''
    touched.clear()
    ElMessage.success('保存成功')
  } catch (e) {
    ElMessage.error(getErrorMessage(e))
  } finally {
    saving.value = false
  }
}

async function test() {
  testing.value = true
  try {
    const r = await testSms()
    ElMessage.success(r.message || '连通正常')
  } catch (e) {
    ElMessage.error(getErrorMessage(e))
  } finally {
    testing.value = false
  }
}

onActivated(() => load())
</script>

<template>
  <div class="page">
    <el-card shadow="never" style="max-width: 820px">
      <template #header><span class="section-title" style="margin: 0">SMS 接码配置</span></template>

      <el-form label-position="top">
        <el-form-item>
          <el-checkbox v-model="enabled" @change="markTouched('enabled')">
            <b>启用 SMS 接码</b>（命中 add-phone 时自动租号，否则回退到环境变量路径）
          </el-checkbox>
        </el-form-item>

        <el-form-item label="接码平台">
          <el-radio-group v-model="provider" @change="onProviderChange">
            <el-radio value="smsbower">
              <span>SmsBower（立即取消就退款）</span>
              <a href="https://smsbower.app/cn?ref=499410" target="_blank" rel="noopener noreferrer" class="sms-reg-link" @click.stop>前往注册 ↗</a>
            </el-radio>
            <el-radio value="herosms">
              <span>HeroSMS（取消后 20 分钟自动退款）</span>
              <a href="https://hero-sms.com/?ref=738021" target="_blank" rel="noopener noreferrer" class="sms-reg-link" @click.stop>前往注册 ↗</a>
            </el-radio>
            <el-radio value="api668">
              <span>API668（订单式号码 Token）</span>
              <a href="https://api668.com" target="_blank" rel="noopener noreferrer" class="sms-reg-link" @click.stop>前往平台 ↗</a>
            </el-radio>
          </el-radio-group>
        </el-form-item>

        <el-row :gutter="16">
          <el-col :sm="16" :xs="24">
            <el-form-item label="API Key">
              <el-input
                v-model="apiKey" type="password" show-password :placeholder="apiKeyPh"
                @input="markTouched('apiKey')"
              />
            </el-form-item>
          </el-col>
          <el-col :sm="8" :xs="24">
            <el-form-item :label="serviceLabel">
              <el-input v-model="service" :placeholder="servicePlaceholder" @input="markTouched('service')" />
            </el-form-item>
          </el-col>
        </el-row>

        <el-divider content-position="left">选号策略（按价格 + 库存自动挑国家）</el-divider>
        <el-form-item label="允许使用的国家（多选，可搜索）">
          <el-select
            v-model="allowed" multiple filterable clearable collapse-tags collapse-tags-tooltip
            :loading="countriesLoading" placeholder="搜索国家名称或 ID…" style="width: 100%"
            @change="markTouched('allowed')"
          >
            <el-option v-for="o in countryOptions" :key="o.value" :label="o.label" :value="o.value">
              <span>{{ o.label }}</span>
              <el-tag v-if="o.safe" size="small" type="success" style="margin-left: 6px">安全</el-tag>
            </el-option>
          </el-select>
          <div class="hint" style="margin-top: 4px">
            已选 {{ allowed.length }} 个国家 · 留空 = 全平台自动挑最便宜的；只勾 1 个 = 锁死用这个国家
          </div>
        </el-form-item>
        <el-row :gutter="16">
          <el-col :sm="12" :xs="24">
            <el-form-item label="最低库存（低于这个数的国家不选）">
              <el-input v-model="autoMinStock" type="number" placeholder="20" @input="markTouched('autoMinStock')" />
            </el-form-item>
          </el-col>
        </el-row>

        <el-divider content-position="left">号码与费用</el-divider>
        <el-row :gutter="16">
          <el-col :sm="12" :xs="24">
            <el-form-item label="号码最高单价（空=不限，同时用于筛选国家）">
              <el-input v-model="maxPrice" placeholder="0.5" @input="markTouched('maxPrice')" />
            </el-form-item>
          </el-col>
          <el-col :sm="12" :xs="24">
            <el-form-item label="号码固定单价（空=不限，优先级高于最高单价）">
              <el-input v-model="fixedPrice" placeholder="0.3" @input="markTouched('fixedPrice')" />
            </el-form-item>
          </el-col>
        </el-row>
        <el-row :gutter="16">
          <el-col :sm="12" :xs="24">
            <el-form-item label="同号成功复用上限（默认 3）">
              <el-input v-model="phoneSuccessMax" type="number" @input="markTouched('phoneSuccessMax')" />
            </el-form-item>
          </el-col>
        </el-row>
        <el-form-item>
          <el-checkbox v-model="reusePhone" @change="markTouched('reusePhone')">
            <b>启用号码复用</b>（gpt风控，号码短时间无法复用）
          </el-checkbox>
        </el-form-item>
        <el-form-item v-if="provider === 'api668'" label="号码前缀（留空自动获取）">
          <el-input v-model="api668Prefix" placeholder="例如 66" @input="markTouched('api668Prefix')" />
        </el-form-item>

        <el-divider content-position="left">失败重试策略</el-divider>
        <el-row :gutter="16">
          <el-col :sm="12" :xs="24">
            <el-form-item label="最多换号次数（空=平台默认，一般 3）">
              <el-input v-model="maxPhoneAttempts" type="number" placeholder="留空使用平台默认" @input="markTouched('maxPhoneAttempts')" />
            </el-form-item>
          </el-col>
          <el-col :sm="12" :xs="24">
            <el-form-item label="单号等待秒数（默认 80）">
              <el-input v-model="perPhoneTimeout" type="number" placeholder="80" @input="markTouched('perPhoneTimeout')" />
            </el-form-item>
          </el-col>
        </el-row>
      </el-form>
    </el-card>

    <FooterToolbar>
      <template #left>
        接码平台：{{ providerLabel }}{{ allowed.length ? ` · 允许国家 ${allowed.length} 个` : ' · 全平台自动选号' }}
      </template>
      <el-button :loading="testing" @click="test">{{ provider === 'api668' ? '测试连接' : '测试余额' }}</el-button>
      <el-button type="primary" :loading="saving" @click="save">保存配置</el-button>
    </FooterToolbar>
  </div>
</template>

<style scoped>
.sms-reg-link {
  margin-left: 6px;
  color: var(--el-color-primary);
  text-decoration: none;
  font-size: 12px;
  white-space: nowrap;
  vertical-align: middle;
}
.sms-reg-link:hover {
  text-decoration: underline;
}
</style>
