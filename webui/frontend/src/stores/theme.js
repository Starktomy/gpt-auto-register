import { defineStore } from 'pinia'
import { ref, watch } from 'vue'
import { usePrefsStore } from './prefs'

export const useThemeStore = defineStore('theme', () => {
  const prefs = usePrefsStore()
  const dark = ref(false)
  let _ready = false

  function apply() {
    document.documentElement.classList.toggle('dark', dark.value)
  }

  function toggle() {
    _ready = true
    dark.value = !dark.value
  }

  async function load() {
    try {
      await prefs.load()
      const v = prefs.prefs?.['ui.dark']
      if (v !== undefined && v !== null) {
        dark.value = !!v
      }
    } catch (_) {
      // 偏好拉不到时使用默认浅色主题
    } finally {
      _ready = true
      apply()
    }
  }

  watch(dark, (v) => {
    apply()
    if (!_ready) return
    prefs.save({ 'ui.dark': !!v })
  })

  return { dark, toggle, apply, load }
})
