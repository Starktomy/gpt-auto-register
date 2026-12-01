import { defineStore } from 'pinia'
import { computed, ref } from 'vue'
import {
  getProxyPool,
  importProxyPool,
  updateProxyItem,
  deleteProxyItem,
  clearProxyPool,
  resetProxyCounts,
  resetProxyCfBlocked,
  testProxyIpv6,
} from '@/api/proxy'

export const useProxyStore = defineStore('proxy', () => {
  const items = ref([])
  const stats = ref({ total: 0, available: 0, disabled: 0, exhausted: 0 })
  const loaded = ref(false)

  const list = computed(() => items.value.map((i) => i.proxy))
  const text = computed(() => list.value.join('\n'))
  const count = computed(() => items.value.length)

  function _apply(data) {
    if (Array.isArray(data?.items)) items.value = data.items
    if (data?.stats) stats.value = data.stats
    return data
  }

  async function load() {
    const data = await getProxyPool()
    _apply(data)
    loaded.value = true
    return data
  }

  async function save(textValue, mode = 'replace') {
    return _apply(await importProxyPool(textValue, mode))
  }

  async function update(proxy, patch) {
    return _apply(await updateProxyItem(proxy, patch))
  }

  async function remove(proxy) {
    return _apply(await deleteProxyItem(proxy))
  }

  async function clear() {
    return _apply(await clearProxyPool())
  }

  async function resetCounts(proxy) {
    return _apply(await resetProxyCounts(proxy))
  }

  async function resetCfBlocked(proxy) {
    return _apply(await resetProxyCfBlocked(proxy))
  }

  async function testIpv6(proxies, timeout = 10) {
    return _apply(await testProxyIpv6(proxies, timeout))
  }

  function find(proxy) {
    return items.value.find((i) => i.proxy === proxy) || null
  }

  function labelOf(proxy) {
    const it = find(proxy)
    if (!it) return proxy
    const used = `${it.used_count}/${it.max_uses || '∞'}`
    if (it.status === 'disabled') return `${proxy}（已停用）`
    if (it.status === 'exhausted') return `${proxy}（已满 ${used}）`
    return `${proxy}（已用 ${used}）`
  }

  return {
    items, stats, list, text, count, loaded,
    load, save, update, remove, clear, resetCounts, resetCfBlocked, testIpv6,
    find, labelOf,
  }
})

export function isValidProxy(p) {
  return /^((socks5h?|socks4|https?):\/\/)?\S+:\d+$/i.test(String(p || '').trim())
}

export function proxyScheme(p) {
  const m = /^(socks5h?|socks4|https?):\/\//i.exec(String(p || '').trim())
  return m ? m[1].toLowerCase() : 'http(默认)'
}
