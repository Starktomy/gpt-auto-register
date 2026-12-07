# 支付链的凭证规则（2026-12-07 实测定稿）

生成支付链接（hosted 长链 / custom 短链 / 卡直付）时，OpenAI 的
`/backend-api/payments/checkout` 到底认什么凭证。本文是实测结论 + 代码落点。

## 一句话结论

**要的是「未过期的 Bearer」+「Sentinel token」**，不是某一种 token 口味。

| 凭证组合 | 结果 |
|---|---|
| 无 Bearer（只带 cookie） | 401 `Access token is missing` |
| 任意 AT + 无 sentinel | 400 `Our systems have detected unusual activity` |
| **session 现换的 web AT（未过期）+ sentinel** | **200** |
| Codex AT（带不带 sentinel 都行） | 200 |
| session AT 已过期 | 401 `Could not parse your authentication token` |

实测条件：free 号、US 出口、`checkout_ui_mode` = custom 与 hosted 都验过。

## 两条容易踩的坑

### ① sentinel 才是那道闸，不是 token 口味

历史上代码里写着「支付端点只认 Codex client 签发的 AT，web token 会 400
unusual activity」（2026-11-07 的 A/B 结论）。**那个结论的因果是错的** ——
当时两组都没带 `OpenAI-Sentinel-Token`。补上 sentinel 之后 web AT 一样 200。

落点：hosted / 短链 / 卡直付**建单步**三条路径都要铸 sentinel
（`card_payment._mint_checkout_sentinel`，QuickJS 跑 OpenAI sdk.js，
`flow=chatgpt_checkout`）。卡直付的建单步以前漏了，只在 confirm 步铸 ——
那正是误诊的源头。

### ② `/api/auth/session` 回 200 ≠ session 活着

要看 **AT 的 `exp`**。实测两个号 session 接口都回 200，但给的 AT 是一個月前
签发、`exp` 已过，支付端点直接 401 `Could not parse your authentication token`。
所以 `resolve_checkout_token` 的 session 档必须校验 exp（`codex_login._jwt_expired`）。

顺带：Codex RT 刷新**不会**触发 session 的 authRecovery（实测刷新后 AT 的
`iat` 不变）—— session 死了只能靠真重登（`codex_login.relogin_account`）。

## 取 token 的优先级（`payment.resolve_checkout_token`）

1. **session 现换 AT（exp 未过）** → `source=session`，**不烧 refresh_token**
2. **Codex refresh**（`token_ops.refresh_and_store_tokens`，轮换落库）→
   `source=codex_refresh`，session 死了 / 没存过时的唯一路径
3. 库存 `access_token` → `source=codex_refresh_failed`（大概率也是死的）

为什么优先 session：轮换 RT 会把旧 RT 当场作废，历史上多个号因此被刷死
（`snows_54larch` / `partheniasudduth764127` 都是这么死的）。session 档不碰 RT。

## 错误归因（别让用户白重登 / 白换 IP）

| 现象 | 错误码 | 含义 |
|---|---|---|
| 400 风控 / 401，且请求头里**没有** sentinel | `checkout_sentinel_failed` | sentinel 铸造失败或漏发 |
| 401 且响应含 `Could not parse your authentication token` | `checkout_token_expired` | AT 过期，session 实际已死 → 重登 |
| `source=codex_refresh_failed` 撞上面任一类 | `codex_token_refresh_failed` | Codex RT 也死了 → 重登 |
| 带了 sentinel 还撞 400 风控 | `checkout_risk_blocked` | 真风控，换出口 IP 或稍后再试 |

落点：`card_payment._checkout_call`（卡直付漏斗）、`payment._post_checkout`
（hosted 漏斗）、两个 `*_for_account` 的映射、路由提示
`regix/api/routers/payment.py`。

## 怎么复验

```python
# 任意号：session 换 AT → 看 exp → 带 sentinel 打一次建单（只建未支付会话）
from regix.services.codex_login import fresh_session_access_token
from regix.services.card_payment import _mint_checkout_sentinel, CHECKOUT_API
at = fresh_session_access_token(email, proxy=row["proxy"])   # exp 过期返回空串
sentinel = _mint_checkout_sentinel(session, device_id)
# POST CHECKOUT_API，headers 带 Authorization / cookie / OpenAI-Sentinel-Token
```

真机验证（2026-12-07）：

- `aureliaalesci81090@outlook.com`（session AT 活）→ `token_source:session`，
  短链生成成功，**RT hash 前后一致（没烧 RT）**
- `cruzronsman862474@outlook.com`（session AT 一月前过期）→
  `token_source:codex_refresh`，短链生成成功，RT 轮换并落库

## 相关代码

- `regix/services/payment.py`：`resolve_checkout_token` / `_post_checkout` /
  `generate_payment_link` / `generate_short_payment_link`
- `regix/services/card_payment.py`：`_mint_checkout_sentinel` / `_checkout_call` /
  `pay_with_card`
- `regix/services/codex_login.py`：`fresh_session_access_token` / `_jwt_expired`
- `regix/services/token_ops.py`：Codex 刷新 + 轮换落库（唯一实现）

## 账号备注

- `partheniasudduth764127@outlook.com` 已删除（2026-12-08）：web session 的 AT
  过期、Codex RT 已死、且 `totp_secret` 为空（开过 2FA 但密钥没入库，重登卡
  `mfa-challenge`）—— 三条路全断，程序化救不回来。
