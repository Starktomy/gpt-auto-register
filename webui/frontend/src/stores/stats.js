import { defineStore } from 'pinia'
import { ref } from 'vue'
import { getStats } from '@/api/accounts'

export const useStatsStore = defineStore('stats', () => {
  const stats = ref({ total: 0, available: 0, in_use: 0, done: 0, failed: 0 })
  let timer = null
  let running = false
  let pollInterval = 5000
  let inflight = false

  async function refresh() {
    if (inflight) return
    inflight = true
    try {
      const { stats: s } = await getStats()
      if (s) stats.value = s
    } catch (e) {
      console.error('stats refresh:', e)
    } finally {
      inflight = false
    }
  }

  function _schedule() {
    if (!running) return
    if (timer) clearTimeout(timer)
    timer = setTimeout(async () => {
      if (!running) return
      if (document.visibilityState !== 'hidden') {
        await refresh()
      }
      _schedule()
    }, pollInterval)
  }

  function _onVisibilityChange() {
    if (running && document.visibilityState === 'visible') {
      refresh()
    }
  }

  function startPolling(interval = 5000) {
    pollInterval = interval
    if (running) return
    running = true
    document.addEventListener('visibilitychange', _onVisibilityChange)
    refresh().finally(() => _schedule())
  }

  function stopPolling() {
    running = false
    document.removeEventListener('visibilitychange', _onVisibilityChange)
    if (timer) clearTimeout(timer)
    timer = null
  }

  return { stats, refresh, startPolling, stopPolling }
})
