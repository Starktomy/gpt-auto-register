import http from './request'

// 单个账号的非敏感元数据：注册代理、可用的试用活动 id、是否已有 Codex RT
export const getPaymentAccount = (email) =>
  http.get(`/api/payment/account/${encodeURIComponent(email)}`)

// 支付区域预设 + jinmo 94 国实时价格参考（按 plan 拉取不同套餐的低价排序）
export const listPaymentProfiles = (params = {}) =>
  http.get('/api/payment/profiles', { params })

// 为已注册账号生成 Plus/Team 支付链接。
// 只传邮箱和选项，access_token 由后端从本地库里取，不会经过浏览器。
export const createPaymentLink = (payload) => http.post('/api/payment/link', payload)

// 给「没有 Codex refresh_token」的老号补跑一次 Codex OAuth（登录 + 授权）。
// 耗时 30~90 秒，可能触发邮箱验证码和短信验证，所以单给一个长超时。
export const preparePaymentToken = (payload) =>
  http.post('/api/payment/prepare', payload, { timeout: 300000 })

// 卡直付：custom checkout + Stripe ConfirmationToken 全链路。
// 卡数据只在内存走一遍，不落库；3DS 时返回 next_action_url 由持卡人完成。
export const payWithCard = (payload) =>
  http.post('/api/payment/card', payload, { timeout: 420000 })

// 3DS 完成后回查 checkout 终态。
export const getCardPayStatus = (payload) =>
  http.post('/api/payment/card/status', payload, { timeout: 60000 })
