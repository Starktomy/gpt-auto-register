import axios from 'axios'
import { ElMessage } from 'element-plus'

export const API_BASE = import.meta.env.VITE_API_BASE || ''

const http = axios.create({
  baseURL: API_BASE,
  headers: { 'Content-Type': 'application/json' },
  timeout: 60000,
})

http.interceptors.response.use(
  (resp) => resp.data,
  (error) => {
    if (axios.isCancel(error)) {
      const err = new Error('请求已取消')
      err.canceled = true
      return Promise.reject(err)
    }
    const data = error?.response?.data
    const detail =
      data?.detail ||
      data?.message ||
      error?.response?.statusText ||
      error?.message ||
      '请求失败'
    const err = new Error(detail)
    err.status = error?.response?.status
    err.data = data
    err.code = data?.code || ''
    return Promise.reject(err)
  },
)

export default http

export function getErrorMessage(err, fallback = '操作失败') {
  if (!err) return fallback
  return err.data?.detail || err.data?.message || err.message || fallback
}

export function createSSE(path, handlers = {}, onError) {
  const es = new EventSource(API_BASE + path)
  for (const [event, cb] of Object.entries(handlers)) {
    es.addEventListener(event, cb)
  }
  es.onerror = (err) => {
    if (onError) onError(err)
    else {
      try { es.close() } catch (_) {}
    }
  }
  return es
}

export async function copyText(text) {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text)
    } else {
      const ta = document.createElement('textarea')
      ta.value = text
      ta.style.cssText = 'position:fixed;left:-9999px'
      document.body.appendChild(ta)
      ta.select()
      document.execCommand('copy')
      document.body.removeChild(ta)
    }
    ElMessage.success('已复制到剪贴板')
    return true
  } catch (e) {
    ElMessage.error('复制失败: ' + e.message)
    return false
  }
}

export function fmtTime(ts) {
  if (!ts) return '-'
  return new Date(ts * 1000).toLocaleString('zh-CN', { hour12: false })
}
