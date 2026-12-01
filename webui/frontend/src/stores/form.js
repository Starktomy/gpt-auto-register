import { defineStore } from 'pinia'
import { nextTick, reactive, watch } from 'vue'
import { usePrefsStore } from './prefs'

const defaults = {
  proxy: '',
  otpTimeout: 180,
  autoConcurrency: 1,
  autoCoolDown: 3,
  autoTargetCount: 0,
  want2fa: true,
  autoWant2fa: true,
  wantRefreshToken: false,
  autoWantRefreshToken: false,
}

export function proxyText(form) {
  return String(form?.proxy ?? '').trim()
}

export const useFormStore = defineStore('form', () => {
  const prefs = usePrefsStore()
  const form = reactive({ ...defaults })
  const dirty = new Set()
  let _applying = 0

  async function load(force = false) {
    try {
      await prefs.load(force)
    } catch (_) {
      return
    }
    _applying += 1
    try {
      for (const key of Object.keys(defaults)) {
        if (dirty.has(key)) continue
        const v = prefs.prefs?.[key]
        if (v !== undefined && v !== null) form[key] = v
      }
      await nextTick()
    } finally {
      _applying -= 1
    }
  }

  watch(() => form.proxy, (v) => {
    if (v === undefined || v === null) form.proxy = ''
  })

  // 逐字段监听：只把用户真正改动的字段标脏并落库，且在 _applying > 0 时不反写后端
  for (const key of Object.keys(defaults)) {
    watch(() => form[key], (val) => {
      if (!_applying) dirty.add(key)
      if (_applying) return
      prefs.save({ [key]: val })
    })
  }

  return { form, load }
})
