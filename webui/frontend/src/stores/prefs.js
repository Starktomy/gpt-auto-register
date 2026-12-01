import { defineStore } from 'pinia'
import { ref } from 'vue'
import http from '@/api/request'

export const usePrefsStore = defineStore('prefs', () => {
  const prefs = ref({})
  const loaded = ref(false)
  let _inflightLoad = null
  let _savingTimer = null
  let _pending = {}

  async function load(force = false) {
    if (loaded.value && !force) return prefs.value
    if (_inflightLoad) return _inflightLoad
    _inflightLoad = http.get('/api/settings/prefs')
      .then((data) => {
        prefs.value = data.prefs || {}
        loaded.value = true
        return prefs.value
      })
      .catch((e) => {
        loaded.value = true
        throw e
      })
      .finally(() => {
        _inflightLoad = null
      })
    return _inflightLoad
  }

  function _scheduleFlush(delay = 400) {
    if (_savingTimer) clearTimeout(_savingTimer)
    _savingTimer = setTimeout(async () => {
      _savingTimer = null
      const body = { ..._pending }
      if (!Object.keys(body).length) return
      _pending = {}
      try {
        await http.post('/api/settings/prefs', body)
      } catch (_e) {
        // 保留期间产生的新编辑，失败项放回底部并稍后重试
        _pending = { ...body, ..._pending }
        _scheduleFlush(3000)
      }
    }, delay)
  }

  function save(patch) {
    if (!patch || !Object.keys(patch).length) return
    Object.assign(prefs.value, patch)
    Object.assign(_pending, patch)
    _scheduleFlush(400)
  }

  function get(key, fallback = undefined) {
    const v = prefs.value?.[key]
    return v === undefined ? fallback : v
  }

  return { prefs, loaded, load, save, get }
})
