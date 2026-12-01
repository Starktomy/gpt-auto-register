# payment_pages 直付腿（cs_live 会话）逆向记录

> 逆向时间：2026-12-01。证据：`js.stripe.com/v3/` loader（1.2MB）、
> `custom-checkout-4a0e2e0708b827eaafae2922a628810c.js`（520KB）、
> `controller-f7c2e76a0a7821ed8fe6b66058889d6d.js`（1.9MB）、
> 以及 primus hosted 会话上的实网 confirm（402 打到发卡侧 = 反自动化层全部通过）。
> 实现：`regix/services/payment_pages.py`；接入：`regix/services/card_payment.py`。

## 背景

ChatGPT 的卡直付有两条 confirm 路：

| 会话族 | confirm 端点 | 反自动化 |
|---|---|---|
| `oaics_`（internal） | `chatgpt.com/backend-api/payments/checkout/confirm` | Sentinel（仓库已有 QuickJS 实现） |
| `cs_live_`（hosted 长链 + custom 分流） | `api.stripe.com/v1/payment_pages/{cs}/confirm` | init_checksum / rv_timestamp /（js_checksum） |

jinmo 的 PROTOCOL.md 结论是 hosted 纯请求「依赖三个运行时值，不实现」；
其中 `js_checksum`/`rv_timestamp` 两个名字其实来自 2026-05 停更的
`Gpt-Agreement-Payment` 仓库（配置里就是 `FILL_FROM_CURRENT_STRIPE_CHECKOUT`
占位符——他们也从来没算出来过）。

## 2026-12-01 逆向结论

### 1. `js_checksum` —— 当前部署已删除

当前 controller 的 confirm 请求 schema（`fT`/`hT`，位于 controller 约
@847479）字段为：`confirmation_token|payment_method`、`expected_amount`、
`rv_timestamp`（必填）、`return_url`、`consent`、captcha 可选字段……
**没有 `js_checksum`**。全 bundle 检索 0 命中。旧仓库时代的字段已被
Stripe 下线。

### 2. `rv_timestamp` —— 纯 Python 可算

生成点在 custom-checkout chunk @60682：

```js
rv_timestamp = P(x.l(JSON.stringify({rvTs: C.sK, rv: C.dG, sv: C.QJ})), 11)
```

- `C = t(49079)`（loader 模块 49079）：
  - `sK`（rvTs）= `"2024-01-01 00:00:00 -0000"`（固定串）
  - `dG`（rv）= `"01fea00c601de4669fbe75daf3949aa7120d48f8"` —— 即当前
    deploy build（与 `deploy_status_henson.json` 的 `deployedRevisions[0]`
    同值）
  - `QJ`（sv）= `"eabc926c027fda22574fb9674974cb7cac8d160b6c71298afff5f5b3b4642423"`
    —— 第二构建盐（loader 里标 `/*! STRIPE_JS_BUILD_SALT */`）
- `x.l`（loader 模块 23950）：`encodeURIComponent(btoa(每字符 XOR(5)，
  先补空格到 3 的倍数))`
- `P(s, 11)`：95 字符可打印表的凯撒位移
  `chr((ord(c) - 32 + 11) % 95 + 32)`

三个原料全部能从线上现取：rvTs 固定、rv/sv 从 loader 的 rvTs 锚点后
600 字符内解析（`fetch_build_salts`，进程内缓存 1h）。

### 3. `init_checksum` —— 服务端直接发

`POST /v1/payment_pages/{cs}/init`（仓库 payment.py 的 hosted 链接
流程早已在调的同一个端点）响应里带 `init_checksum`（每会话不同）、
`total_summary.due`（= confirm 的 `expected_amount`）、`config_id`、
`consent_collection`。实测响应样例：

```json
{"init_checksum": "MbdB1Dk15gA3LqACPdBuPu1iavH86whl",
 "total_summary": {"due": 5000}, "currency": "usd", ...}
```

### 4. mids —— 已有实现

controller 的 confirm 构建器 `AT`（@848600）逐请求注入
`guid`/`muid`/`sid`（m.stripe.com/6 三件套，`mint_device_ids` 已实现）。

### 5. hosted 会话的 email 要求（踩坑记录）

- confirm 顶层 `email` → `parameter_unknown`
- 先 update `customer_data[email]` → update 端点不认识 `customer_data`
- confirm 带 `customer_data` → `You may only specify one of these
  parameters: confirmation_token, customer_data`
- **正解**（chunk @72773 的 `$` 函数）：买家 email 烘进 ctoken 的
  `payment_method_data[billing_details][email]` —— internal 流本来就这么干

## confirm 最终形状（实网 402 验证）

```
confirmation_token + expected_amount + expected_payment_method_type=card
+ rv_timestamp + guid/muid/sid + return_url + init_checksum
+ consent[terms_of_service]=accepted（仅 init 报 required 时）
+ elements_session_client[session_id/elements_init_source/referrer_host/
  is_aggregation_expected/client_betas[0..1]/locale]
+ key + _stripe_version
```

## 验证矩阵

- 无卡 init 探针：200，响应含 init_checksum/total_summary ✓
- 实网 confirm（已拒的 Discover 卡）：`402 card_declined / fraudulent` +
  真实 charge 尝试（`ch_...`）—— 反自动化层全部通过，一路打到发卡侧 ✓
- 单元：rv_timestamp golden（防算法回归）、盐解析/锚点漂移报错、
  confirm 错误三分类（拒卡 / 会话状态 / 其他）、email 缺失在 ctoken 前拦截 ✓

## 维护

- Stripe deploy 漂移时：`fetch_build_salts` 从 loader 现抓，无需改代码；
  唯一手写锚点是 rvTs 固定串（`2024-01-01 00:00:00 -0000`），它变了会报
  `stripe_salts_unavailable`，按本文方法重新定位模块 49079 即可。
- 会话状态类拒绝（`checkout_email_missing` 等）走
  `payment_pages_confirm_rejected`，文案里带 Stripe 的
  `confirm_error_reason`，别和拒卡混为一谈。
