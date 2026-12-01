import http from './request'

export const listCards = (params = {}) => http.get('/api/cards', { params })

export const importCards = (text, max_uses = 1, note = '') =>
  http.post('/api/cards/import', { text, max_uses, note })

export const updateCard = (id, patch) => http.patch(`/api/cards/${id}`, patch)

export const resetCards = (card_id = null) =>
  http.post('/api/cards/reset', null, { params: card_id ? { card_id } : {} })

export const deleteCard = (id) => http.delete(`/api/cards/${id}`)

export const bulkDeleteCards = (ids) => http.post('/api/cards/bulk_delete', { ids })

export const clearCards = () => http.delete('/api/cards')

export const payFromCardPool = (payload) =>
  http.post('/api/payment/card_pool', payload, { timeout: 420000 })

export const batchPayFromCardPool = (payload) =>
  http.post('/api/payment/card_pool/batch', payload, { timeout: 900000 })
