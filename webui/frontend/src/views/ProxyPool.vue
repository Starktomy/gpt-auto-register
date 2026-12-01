<script setup>
import { computed, onActivated, ref } from 'vue'
import { storeToRefs } from 'pinia'
import { ElMessage, ElMessageBox } from 'element-plus'
import { useProxyStore, isValidProxy, proxyScheme } from '@/stores/proxy'
import {
  testProxies,
  listProxyProviders,
  generateProxies,
  probeProxyStability,
} from '@/api/proxy'
import { copyText, getErrorMessage } from '@/api/request'

const proxyStore = useProxyStore()
const { items, stats, count } = storeToRefs(proxyStore)

const draft = ref('')
const testResults = ref({})
const testingAll = ref(false)
const saving = ref(false)
const ipv6Testing = ref(false)
const probingProxy = ref('')

// ── proxykit 供应商按国家生成 ──
const providers = ref([])
const genLoading = ref(false)
const genForm = ref({
  provider: 'swiftproxy',
  country: 'US',
  ttl: 30,
  count: 5,
  sticky: true,
  template: '',
  mode: 'append',
})

const selectedProvider = computed(
  () => providers.value.find((p) => p.key === genForm.value.provider) || null,
)

const rows = computed(() =>
  items.value.map((it, i) => ({
    index: i + 1,
    ...it,
    valid: isValidProxy(it.proxy),
    result: testResults.value[it.proxy] || null,
    percent: it.max_uses ? Math.min(100, Math.round((it.used_count / it.max_uses) * 100)) : 0,
  })),
)
const invalidCount = computed(() => rows.value.filter((r) => !r.valid).length)

function statusOf(row) {
  if (!row.enabled) return { type: 'info', text: '已停用' }
  if (row.exhausted) return { type: 'warning', text: '已满' }
  return { type: 'success', text: '可用' }
}

function pruneTestResults() {
  const validSet = new Set(items.value.map((i) => i.proxy))
  for (const key of Object.keys(testResults.value)) {
    if (!validSet.has(key)) delete testResults.value[key]
  }
}

async function loadProviders() {
  try {
    const r = await listProxyProviders()
    providers.value = r.providers || []
    if (providers.value.length && !providers.value.some((p) => p.key === genForm.value.provider)) {
      genForm.value.provider = providers.value[0].key
    }
  } catch (_) {}
}

async function reload() {
  try {
    await proxyStore.load()
    pruneTestResults()
  } catch (e) {
    ElMessage.error('加载代理池失败: ' + getErrorMessage(e))
  }
}

onActivated(() => {
  reload()
  loadProviders()
})

async function doGenerate() {
  genLoading.value = true
  try {
    const data = await generateProxies({
      provider: genForm.value.provider,
      country: (genForm.value.country || 'US').trim().toUpperCase(),
      ttl: Number(genForm.value.ttl) || 30,
      count: Number(genForm.value.count) || 5,
      sticky: !!genForm.value.sticky,
      template: genForm.value.template.trim(),
      mode: genForm.value.mode,
    })
    await proxyStore.load()
    pruneTestResults()
    ElMessage.success(`已通过 proxykit 生成 ${data.generated} 条代理并写入池子`)
  } catch (e) {
    ElMessage.error(getErrorMessage(e))
  } finally {
    genLoading.value = false
  }
}

async function runTest(targets) {
  if (!targets.length) return
  for (const p of targets) testResults.value[p] = { status: 'testing' }
  try {
    const data = await testProxies(targets)
    const results = data?.results || {}
    for (const [proxy, res] of Object.entries(results)) {
      testResults.value[proxy] = { status: res.ok ? 'ok' : 'fail', ...res }
    }
  } catch (e) {
    const msg = getErrorMessage(e)
    for (const p of targets) testResults.value[p] = { status: 'fail', error: msg }
    ElMessage.error('测试失败: ' + msg)
  }
}

async function testOne(proxy) { await runTest([proxy]) }

async function testAll() {
  if (!count.value) return
  testingAll.value = true
  try { await runTest(items.value.map((i) => i.proxy)) }
  finally { testingAll.value = false }
}

async function probeOne(row) {
  probingProxy.value = row.proxy
  try {
    const res = await probeProxyStability(row.proxy, 3, 15)
    ElMessage[res.stable ? 'success' : 'warning'](
      `${res.summary}（建议类型：${res.suggested_type === 'static' ? '静态' : '动态'}）`,
    )
    if (res.suggested_type && res.suggested_type !== row.proxy_type) {
      await proxyStore.update(row.proxy, { proxy_type: res.suggested_type })
    }
  } catch (e) {
    ElMessage.error('稳定性探测失败: ' + getErrorMessage(e))
  } finally {
    probingProxy.value = ''
  }
}

async function save(mode) {
  if (!draft.value.trim()) { ElMessage.warning('请先粘贴代理'); return }
  saving.value = true
  try {
    const data = await proxyStore.save(draft.value, mode)
    draft.value = ''
    pruneTestResults()
    ElMessage.success(`已保存 ${data.total} 个代理（现有 ${data.items.length} 个）`)
  } catch (e) {
    ElMessage.error('保存失败: ' + getErrorMessage(e))
  } finally {
    saving.value = false
  }
}

function editInDraft() {
  draft.value = proxyStore.text
  ElMessage.info('已把当前代理池载入编辑框，改完点「覆盖保存」')
}

async function clearAll() {
  if (!count.value) return
  try {
    await ElMessageBox.confirm(
      `确定清空全部 ${count.value} 个代理？用量记录也会一并清除。`,
      '确认', { type: 'warning', confirmButtonText: '确定', cancelButtonText: '取消' },
    )
    await proxyStore.clear()
    testResults.value = {}
    ElMessage.success('已清空')
  } catch (e) {
    if (e?.message) ElMessage.error('清空失败: ' + getErrorMessage(e))
  }
}

async function toggleEnabled(row) {
  try {
    await proxyStore.update(row.proxy, { enabled: !row.enabled })
    ElMessage.success(row.enabled ? `已停用 ${row.proxy}` : `已启用 ${row.proxy}`)
  } catch (e) { ElMessage.error('操作失败: ' + getErrorMessage(e)) }
}

async function changeLimit(row, value) {
  const n = Math.max(0, parseInt(value, 10) || 0)
  try {
    await proxyStore.update(row.proxy, { max_uses: n })
    ElMessage.success(`${row.proxy} 上限改为 ${n === 0 ? '不限' : n}`)
  } catch (e) { ElMessage.error('修改失败: ' + getErrorMessage(e)) }
}

async function changeType(row, value) {
  const t = value === 'dynamic' ? 'dynamic' : 'static'
  try {
    await proxyStore.update(row.proxy, { proxy_type: t })
    ElMessage.success(`${row.proxy} 已设为${t === 'dynamic' ? '动态（每次换IP）' : '静态（固定IP）'}`)
  } catch (e) { ElMessage.error('修改失败: ' + getErrorMessage(e)) }
}

async function resetCf(row) {
  try {
    await proxyStore.resetCfBlocked(row.proxy)
    ElMessage.success(`${row.proxy} 的 CF 拦截计数已清零`)
  } catch (e) { ElMessage.error('重置失败: ' + getErrorMessage(e)) }
}

async function testIpv6All() {
  const targets = rows.value.map((r) => r.proxy)
  if (!targets.length) return
  ipv6Testing.value = true
  try {
    const data = await proxyStore.testIpv6(targets, 10)
    const res = data.results || {}
    const okCount = Object.values(res).filter((r) => r.ipv6).length
    ElMessage.success(`IPv6 检测完成：${okCount} / ${targets.length} 个支持`)
  } catch (e) {
    ElMessage.error('IPv6 检测失败: ' + getErrorMessage(e))
  } finally {
    ipv6Testing.value = false
  }
}

async function resetOne(row) {
  try {
    await proxyStore.resetCounts(row.proxy)
    ElMessage.success(`${row.proxy} 用量已清零`)
  } catch (e) { ElMessage.error('重置失败: ' + getErrorMessage(e)) }
}

async function resetAll() {
  if (!count.value) return
  try {
    await ElMessageBox.confirm('确定把所有代理的用量计数清零？', '确认', { type: 'warning' })
    await proxyStore.resetCounts()
    ElMessage.success('已全部重置')
  } catch (e) {
    if (e?.message) ElMessage.error('重置失败: ' + getErrorMessage(e))
  }
}

async function removeOne(row) {
  try {
    await proxyStore.remove(row.proxy)
    delete testResults.value[row.proxy]
    ElMessage.success('已删除')
  } catch (e) { ElMessage.error('删除失败: ' + getErrorMessage(e)) }
}
</script>

<template>
  <div class="page">
    <el-row :gutter="16">
      <el-col :md="9" style="margin-bottom: 16px">
        <el-card shadow="never">
          <template #header>
            <div class="page-toolbar">
              <span class="section-title" style="margin: 0">proxykit 生成代理</span>
              <el-tag
                size="small"
                :type="selectedProvider?.configured ? 'success' : 'warning'"
                effect="light"
              >
                {{ selectedProvider?.configured ? '已配置凭据' : '需模板或 ~/.config/proxykit' }}
              </el-tag>
            </div>
          </template>
          <el-form label-position="top" size="small">
            <el-row :gutter="10">
              <el-col :span="12">
                <el-form-item label="供应商">
                  <el-select v-model="genForm.provider" style="width: 100%">
                    <el-option
                      v-for="p in providers"
                      :key="p.key"
                      :value="p.key"
                      :label="`${p.name}${p.configured ? ' (已配)' : ''}`"
                    />
                  </el-select>
                </el-form-item>
              </el-col>
              <el-col :span="12">
                <el-form-item label="国家 (ISO2 / GLOBAL)">
                  <el-input v-model="genForm.country" placeholder="US / JP / DE / GLOBAL" />
                </el-form-item>
              </el-col>
            </el-row>
            <el-row :gutter="10">
              <el-col :span="8">
                <el-form-item label="数量">
                  <el-input-number v-model="genForm.count" :min="1" :max="50" style="width: 100%" />
                </el-form-item>
              </el-col>
              <el-col :span="8">
                <el-form-item label="TTL (分钟)">
                  <el-input-number v-model="genForm.ttl" :min="1" :max="120" :disabled="!genForm.sticky" style="width: 100%" />
                </el-form-item>
              </el-col>
              <el-col :span="8">
                <el-form-item label="会话">
                  <el-switch v-model="genForm.sticky" active-text="Sticky" inactive-text="轮换" />
                </el-form-item>
              </el-col>
            </el-row>
            <el-form-item label="临时模板（可选，留空读取 proxykit 配置）">
              <el-input
                v-model="genForm.template"
                class="mono"
                placeholder="http://sub_custom_zone_US_sid_{sid}_time_10:pw@us.swiftproxy.net:7878"
              />
            </el-form-item>
            <div style="display: flex; align-items: center; gap: 8px; flex-wrap: wrap">
              <el-radio-group v-model="genForm.mode" size="small">
                <el-radio-button value="append">追加到池</el-radio-button>
                <el-radio-button value="replace">覆盖池</el-radio-button>
              </el-radio-group>
              <el-button type="primary" :loading="genLoading" @click="doGenerate">
                生成并导入
              </el-button>
            </div>
          </el-form>
        </el-card>

        <el-card shadow="never">
          <template #header><span class="section-title" style="margin: 0">手动批量导入</span></template>
          <p class="hint">
            每行一个：<span class="mono">[协议://][user:pass@]host:port</span> 或 <span class="mono">host:port:user:pass</span><br />
            由 proxykit 统一解析；不写协议默认按 <b>HTTP 代理</b>，SOCKS5 需写 <span class="mono">socks5://</span>。
          </p>
          <el-input
            v-model="draft" type="textarea" :rows="7" class="mono"
            placeholder="socks5://127.0.0.1:7890&#10;socks5://user:pass@1.2.3.4:1080&#10;http://5.6.7.8:8080"
          />
          <div style="margin-top: 12px; display: flex; gap: 8px; flex-wrap: wrap">
            <el-button type="primary" :loading="saving" @click="save('replace')">覆盖保存</el-button>
            <el-button :loading="saving" @click="save('append')">追加合并</el-button>
            <el-button @click="editInDraft">载入当前池</el-button>
          </div>
        </el-card>
      </el-col>

      <el-col :md="15" style="margin-bottom: 16px">
        <el-card shadow="never">
          <template #header>
            <div class="page-toolbar">
              <span class="section-title" style="margin: 0">
                当前代理池（{{ count }} 个
                <template v-if="invalidCount">，<span style="color: var(--el-color-danger)">{{ invalidCount }} 个格式异常</span></template>）
              </span>
              <div style="display: flex; gap: 8px; flex-wrap: wrap">
                <el-button size="small" type="primary" plain :loading="testingAll" :disabled="!count" @click="testAll">proxykit 验活</el-button>
                <el-button size="small" :loading="ipv6Testing" :disabled="!count" @click="testIpv6All">检测 IPv6</el-button>
                <el-button size="small" :disabled="!count" @click="resetAll">重置全部用量</el-button>
                <el-button size="small" :disabled="!count" @click="copyText(proxyStore.text)">复制全部</el-button>
                <el-button size="small" type="danger" plain :disabled="!count" @click="clearAll">清空</el-button>
              </div>
            </div>
          </template>

          <div style="display: flex; gap: 8px; margin-bottom: 10px; flex-wrap: wrap">
            <el-tag type="success" size="small" effect="light">可用 {{ stats.available }}</el-tag>
            <el-tag type="info" size="small" effect="light">已停用 {{ stats.disabled }}</el-tag>
            <el-tag type="warning" size="small" effect="light">已满 {{ stats.exhausted }}</el-tag>
          </div>

          <el-table :data="rows" size="small" stripe max-height="560">
            <el-table-column prop="index" label="#" width="42" />
            <el-table-column prop="proxy" label="代理地址" min-width="200" show-overflow-tooltip>
              <template #default="{ row }"><span class="mono">{{ row.proxy }}</span></template>
            </el-table-column>
            <el-table-column label="生效协议" width="90">
              <template #default="{ row }">
                <span class="mono" style="font-size: 12px">{{ proxyScheme(row.proxy) }}</span>
              </template>
            </el-table-column>
            <el-table-column label="类型" width="118">
              <template #default="{ row }">
                <el-select
                  :model-value="row.proxy_type" size="small" style="width: 100%"
                  @change="(v) => changeType(row, v)"
                >
                  <el-option label="静态（固定IP）" value="static" />
                  <el-option label="动态（每次换IP）" value="dynamic" />
                </el-select>
              </template>
            </el-table-column>
            <el-table-column label="CF拦截" width="84" align="center">
              <template #default="{ row }">
                <el-tooltip
                  :content="row.cf_blocked
                    ? `被 Cloudflare 403 拦了 ${row.cf_blocked} 次` +
                      (row.proxy_type === 'static'
                        ? '（静态代理：连续 2 次会自动停用）'
                        : '（动态代理：只记录，不停用）')
                    : '未被 CF 拦截'"
                  placement="top"
                >
                  <span>
                    <el-tag v-if="row.cf_blocked" type="danger" size="small">{{ row.cf_blocked }} 次</el-tag>
                    <span v-else class="hint" style="font-size: 12px">—</span>
                  </span>
                </el-tooltip>
              </template>
            </el-table-column>
            <el-table-column label="IPv6" width="76" align="center">
              <template #default="{ row }">
                <el-tag v-if="row.ipv6_status === 'ok'" type="success" size="small">支持</el-tag>
                <el-tag v-else-if="row.ipv6_status === 'fail'" type="info" size="small">不支持</el-tag>
                <span v-else class="hint" style="font-size: 12px">未测</span>
              </template>
            </el-table-column>
            <el-table-column label="启用" width="60" align="center">
              <template #default="{ row }">
                <el-switch :model-value="row.enabled" @change="toggleEnabled(row)" />
              </template>
            </el-table-column>
            <el-table-column label="已用 / 上限" min-width="145">
              <template #default="{ row }">
                <el-progress
                  :percentage="row.percent"
                  :status="row.exhausted ? 'exception' : (row.percent > 70 ? 'warning' : 'success')"
                  :stroke-width="10"
                >
                  <span class="mono" style="font-size: 12px">
                    {{ row.used_count }} / {{ row.max_uses || '不限' }}
                  </span>
                </el-progress>
              </template>
            </el-table-column>
            <el-table-column label="上限" width="106">
              <template #default="{ row }">
                <el-input-number
                  :model-value="row.max_uses"
                  :min="0" :max="99999" :step="10" size="small"
                  controls-position="right"
                  @change="(v) => changeLimit(row, v)"
                />
              </template>
            </el-table-column>
            <el-table-column label="状态" width="72">
              <template #default="{ row }">
                <el-tag :type="statusOf(row).type" size="small" effect="light">{{ statusOf(row).text }}</el-tag>
              </template>
            </el-table-column>
            <el-table-column label="出口 / 延迟" min-width="175">
              <template #default="{ row }">
                <template v-if="!row.result"><span class="hint">未测</span></template>
                <el-tag v-else-if="row.result.status === 'testing'" type="warning" size="small">测试中…</el-tag>
                <template v-else-if="row.result.status === 'ok'">
                  <el-tag type="success" size="small">{{ row.result.latency_ms }}ms</el-tag>
                  <el-tag v-if="row.result.country" size="small" type="info" effect="plain" style="margin-left: 4px">
                    {{ row.result.country }}
                  </el-tag>
                  <span v-if="row.result.ip" class="hint mono" style="margin-left: 4px">{{ row.result.ip }}</span>
                </template>
                <el-tooltip v-else :content="row.result.error || '连接失败'" placement="top">
                  <el-tag type="danger" size="small">失败</el-tag>
                </el-tooltip>
              </template>
            </el-table-column>
            <el-table-column label="操作" width="215" fixed="right">
              <template #default="{ row }">
                <el-button
                  size="small" text type="primary"
                  :loading="row.result && row.result.status === 'testing'"
                  @click="testOne(row.proxy)"
                >验活</el-button>
                <el-button
                  size="small" text
                  :loading="probingProxy === row.proxy"
                  @click="probeOne(row)"
                >稳定性</el-button>
                <el-button size="small" text @click="resetOne(row)">清零</el-button>
                <el-button size="small" text :disabled="!row.cf_blocked" @click="resetCf(row)">清CF</el-button>
                <el-button size="small" text type="danger" @click="removeOne(row)">删除</el-button>
              </template>
            </el-table-column>
            <template #empty>暂无代理，请在左侧通过 proxykit 生成或手动导入</template>
          </el-table>

          <el-alert
            type="info" :closable="false" show-icon style="margin-top: 12px"
            title="验活与稳定性探测由 /root/proxykit 提供：点击「稳定性」可识别代理是否为 sticky 固定出口，并自动更新类型。"
          />
        </el-card>
      </el-col>
    </el-row>
  </div>
</template>
