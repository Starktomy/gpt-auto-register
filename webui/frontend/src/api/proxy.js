import http from './request'

export const testProxies = (proxies, timeout = 8) =>
  http.post('/api/proxy/test', { proxies, timeout }, { timeout: 180000 })

export const getProxyPool = () => http.get('/api/proxy/pool')

export const importProxyPool = (text, mode = 'replace') =>
  http.post('/api/proxy/pool', { text, mode })

export const updateProxyItem = (proxy, patch) =>
  http.patch('/api/proxy/pool', { proxy, ...patch })

export const deleteProxyItem = (proxy) =>
  http.post('/api/proxy/pool/delete', { proxy })

export const clearProxyPool = () => http.delete('/api/proxy/pool')

export const resetProxyCounts = (proxy = null) =>
  http.post('/api/proxy/pool/reset', { proxy: proxy || null })

export const resetProxyCfBlocked = (proxy = null) =>
  http.post('/api/proxy/pool/cf_reset', { proxy: proxy || null })

export const testProxyIpv6 = (proxies, timeout = 10) =>
  http.post('/api/proxy/pool/ipv6_test', { proxies, timeout }, { timeout: 180000 })

export const listProxyProviders = () => http.get('/api/proxy/providers')

export const generateProxies = (payload) =>
  http.post('/api/proxy/generate', payload)

export const probeProxyStability = (proxy, samples = 3, timeout = 15) =>
  http.post('/api/proxy/stability', { proxy, samples, timeout }, { timeout: 120000 })
