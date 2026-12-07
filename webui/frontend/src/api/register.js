import http from './request'

// ──────────────── 单个注册 ────────────────
export const startRegister = (payload) => http.post('/api/register', payload)

// ──────────────── 运行记录 ────────────────
export const listRuns = (params = {}) => {
  const query = typeof params === 'number' ? { limit: params } : params
  return http.get('/api/runs', { params: query })
}

export const getRunLog = (runId, tail = 500) =>
  http.get(`/api/runs/${encodeURIComponent(runId)}/log`, { params: { tail } })

// ──────────────── 注册结果 registered ────────────────
export const listRegistered = (params, config = {}) =>
  http.get('/api/registered', { params, ...config })

export const getRegistered = (email) =>
  http.get(`/api/registered/${encodeURIComponent(email)}`)

export const deleteRegistered = (email) =>
  http.delete(`/api/registered/${encodeURIComponent(email)}`)

export const updateCredentials = (payload) =>
  http.post('/api/registered/update_credentials', payload)

export const bulkDeleteRegistered = (payload) =>
  http.post('/api/registered/bulk_delete', payload)

export const markAbnormal = (payload) =>
  http.post('/api/registered/mark_abnormal', payload)

export const updateRegisteredProxy = (payload) =>
  http.post('/api/registered/update_proxy', payload)

export const bindTotp = (payload) =>
  http.post('/api/registered/bind_2fa', payload, { timeout: 300000 })

export const rotateTotp = (payload) =>
  http.post('/api/registered/rotate_2fa', payload, { timeout: 300000 })

export const disableTotp = (payload) =>
  http.post('/api/registered/disable_2fa', payload, { timeout: 300000 })

export const getTotpCode = (email) =>
  http.get(`/api/registered/${encodeURIComponent(email)}/totp_code`)

export const reloginRegistered = (payload) =>
  http.post('/api/registered/relogin', payload, { timeout: 300000 })

export const changePassword = (payload) =>
  http.post('/api/registered/change_password', payload, { timeout: 300000 })

export const importRegisteredAccounts = (text, defaultProxy = '') =>
  http.post('/api/registered/import', { text, default_proxy: defaultProxy }, { timeout: 120000 })

export { bulkDeleteAccounts } from './accounts'

export const listExportFormats = () => http.get('/api/registered/export/formats')
export const exportRegistered = (payload) => http.post('/api/registered/export', payload)

export const checkPlus = (emails, proxy = '', autoRelogin = false) =>
  http.post('/api/registered/check_plus', { emails, proxy, auto_relogin: autoRelogin }, { timeout: 300000 })

export const exportToPanel = (email, targets) =>
  http.post('/api/registered/export_to_panel', { email, targets }, { timeout: 120000 })

// ──────────────── 自动跑号 auto-loop ────────────────
export const autoStart = (payload) => http.post('/api/auto/start', payload)
export const autoPause = () => http.post('/api/auto/pause')
export const autoResume = () => http.post('/api/auto/resume')
export const autoStop = () => http.post('/api/auto/stop')
export const autoStatus = () => http.get('/api/auto/status')
