import { defineStore } from 'pinia'
import { ref } from 'vue'
import { createSSE } from '@/api/request'
import { useStatsStore } from './stats'

let _logId = 0
const MAX_LOGS = 2000

function classify(line) {
  const l = (line || '').toLowerCase()
  if (l.includes('error') || l.includes('失败') || l.includes('拒绝')) return 'err'
  if (l.includes('warning') || l.includes('warn')) return 'warn'
  if (l.includes('成功') || l.includes('完成') || l.includes('命中') || l.includes('ok')) return 'ok'
  return ''
}

export const useRuntimeStore = defineStore('runtime', () => {
  const logs = ref([]) // { id, text, kind }
  const logSeq = ref(0) // 单调递增，避免满 2000 条后 length 不变导致滚底失效
  const autoStatus = ref({ state: 'stopped', registered_ok: 0, registered_fail: 0 })
  const banner = ref('')
  const lastRunResult = ref(null)
  const dataVersion = ref(0)
  const runningSingle = ref(false)
  const sseState = ref('connecting') // connecting | connected | reconnecting

  const activeRunStreams = new Map() // runId -> EventSource
  let singleRunId = ''
  let autoEs = null
  let reconnectTimer = null
  let autoRetryDelay = 2000

  function addLog(text, kind) {
    logs.value.push({ id: ++_logId, text, kind: kind ?? classify(text) })
    if (logs.value.length > MAX_LOGS) {
      logs.value.splice(0, logs.value.length - MAX_LOGS)
    }
    logSeq.value += 1
  }

  function clearLogs() {
    logs.value = []
    logSeq.value += 1
  }

  function bumpData() {
    dataVersion.value += 1
  }

  function dismissBanner() {
    banner.value = ''
  }

  function _closeRunStream(runId) {
    const es = activeRunStreams.get(runId)
    if (es) {
      try { es.close() } catch (_) {}
      activeRunStreams.delete(runId)
    }
    if (singleRunId === runId) {
      singleRunId = ''
      runningSingle.value = false
    }
  }

  /**
   * 订阅单个 run 的 SSE 日志流。
   * - source='single'：单次注册页启动，更新 runningSingle / lastRunResult
   * - source='auto'：自动批量并发 worker 启动，多流并行不互相挤掉
   */
  function streamRun(runId, { source = 'single' } = {}) {
    if (!runId) return
    if (source === 'single') {
      if (singleRunId && singleRunId !== runId) _closeRunStream(singleRunId)
      singleRunId = runId
      runningSingle.value = true
    } else if (activeRunStreams.has(runId)) {
      return
    }

    const prefix = source === 'auto' ? `[${runId.slice(0, 6)}] ` : ''
    const es = createSSE(
      `/api/runs/${encodeURIComponent(runId)}/stream`,
      {
        log: (e) => {
          try {
            const d = JSON.parse(e.data)
            if (d.line) addLog(prefix + d.line)
          } catch (_) {}
        },
        status: (e) => {
          try {
            const d = JSON.parse(e.data)
            if (d.kind === 'done') {
              if (source === 'single') {
                lastRunResult.value = {
                  email: d.email,
                  password: d.password || '',
                  access_token_len: d.access_token_len || 0,
                  totp_secret: d.totp_secret || '',
                  partial: !!d.partial,
                }
              }
              addLog(
                `${prefix}注册完成: ${d.email}${d.password ? ' / ' + d.password : ''}`
                + ` (access_token=${d.access_token_len}${d.partial ? ', 部分凭证' : ''})`,
                'ok',
              )
            } else if (d.kind === 'error') {
              if (source === 'single') {
                lastRunResult.value = { email: d.email, error: d.message }
              }
              addLog(`${prefix}错误: ${d.message}`, 'err')
            } else if (d.kind === 'phase') {
              if (d.phase === 'plan_checked') {
                addLog(`${prefix}[plan] ${d.email} → ${d.label || d.plan_label || '未知'}`, 'evt')
              } else if (d.message) {
                addLog(`${prefix}[${d.phase}] ${d.message}`, 'evt')
              } else {
                addLog(`${prefix}phase=${d.phase} email=${d.email || ''}`, 'evt')
              }
            }
          } catch (_) {}
        },
        end: () => {
          _closeRunStream(runId)
          useStatsStore().refresh()
          bumpData()
        },
      },
      () => {
        _closeRunStream(runId)
      },
    )
    activeRunStreams.set(runId, es)
  }

  function connectAutoStream() {
    if (reconnectTimer) {
      clearTimeout(reconnectTimer)
      reconnectTimer = null
    }
    if (autoEs) {
      try { autoEs.close() } catch (_) {}
      autoEs = null
    }
    sseState.value = 'connecting'
    const es = createSSE(
      '/api/auto/stream',
      {
        state: (e) => {
          try { autoStatus.value = JSON.parse(e.data) } catch (_) {}
        },
        run_started: (e) => {
          try {
            const d = JSON.parse(e.data)
            addLog(`[auto] 开始注册 ${d.email} (run=${d.run_id})`, 'evt')
            streamRun(d.run_id, { source: 'auto' })
          } catch (_) {}
        },
        run_finished: (e) => {
          try {
            const d = JSON.parse(e.data)
            const tag = d.ok
              ? '[成功]'
              : (d.category === 'network' ? '[网络错误，号已 release]' : '[失败]')
            addLog(`[auto] ${tag} ${d.email} 完成`, d.ok ? 'ok' : 'err')
            useStatsStore().refresh()
            bumpData()
          } catch (_) {}
        },
        circuit_break: (e) => {
          try {
            const d = JSON.parse(e.data)
            addLog(`[auto] 熔断: ${d.reason}`, 'err')
            banner.value = d.reason
          } catch (_) {}
        },
      },
      () => {
        try { es.close() } catch (_) {}
        autoEs = null
        sseState.value = 'reconnecting'
        reconnectTimer = setTimeout(connectAutoStream, autoRetryDelay)
        autoRetryDelay = Math.min(30000, Math.round(autoRetryDelay * 1.5))
      },
    )
    es.onopen = () => {
      autoRetryDelay = 2000
      sseState.value = 'connected'
    }
    autoEs = es
  }

  function disconnectAll() {
    if (reconnectTimer) {
      clearTimeout(reconnectTimer)
      reconnectTimer = null
    }
    if (autoEs) {
      try { autoEs.close() } catch (_) {}
      autoEs = null
    }
    for (const runId of [...activeRunStreams.keys()]) {
      _closeRunStream(runId)
    }
    sseState.value = 'connecting'
  }

  return {
    logs, logSeq, autoStatus, banner, lastRunResult, dataVersion, runningSingle, sseState,
    addLog, clearLogs, bumpData, dismissBanner, streamRun, connectAutoStream, disconnectAll,
  }
})
