import http from './request'

export const getStats = () => http.get('/api/stats')

export const importAccounts = (text, kind = '') =>
  http.post('/api/import', { text, kind })

export const listAccounts = (params, config = {}) =>
  http.get('/api/accounts', { params, ...config })

export const deleteAccount = (email) =>
  http.delete(`/api/accounts/${encodeURIComponent(email)}`)

export const bulkDeleteAccounts = (payload) =>
  http.post('/api/accounts/bulk_delete', payload)

export const resetFailed = () => http.post('/api/accounts/reset_failed')

export const resetAccount = (email) =>
  http.post(`/api/accounts/reset/${encodeURIComponent(email)}`)

export const bulkResetAccounts = (emails) =>
  http.post('/api/accounts/bulk_reset', { emails })

export const releaseStale = () => http.post('/api/accounts/release_stale')
