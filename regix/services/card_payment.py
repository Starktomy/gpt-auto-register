"""协议级卡直付：custom oaics_ checkout + Stripe ConfirmationToken。

移植自 ``reverse-short-checkout``（jinmo）2026-11-26 实网抓包验证的字段集：

  1. POST /backend-api/payments/checkout        （Team 先建 2 席 + promo）
  2. GET  /backend-api/payments/checkout/{entity}/{id}
      轮询 ``business_minimum_seats``，命中 1 才能降席
  3. POST /backend-api/payments/checkout/update （降 1 席，promo 再带一次）
  4. Stripe GET  /v1/elements/sessions           -> session_id / config_id
  5. Stripe POST m.stripe.com/6                  -> muid / guid / sid 设备指纹
  6. Stripe POST /v1/confirmation_tokens        -> ctoken_（卡支付无需 hCaptcha）
  7. ChatGPT POST /backend-api/payments/checkout/confirm（需 Sentinel）
  8. Stripe POST /v1/payment_intents/{pi}/confirm -> succeeded / next_action(3DS) / 拒卡

与 ``services/payment.py`` 的 hosted 长链流程互补：那条链到「生成链接」为止，
这条链走完全部支付。优惠码语义沿用 payment.py：
  ``promo_code``      自定义优惠码（用户手输）
  ``promo_campaign``  官方试用活动 id（仅 Plus create 发；update 按抓包发 null）

卡数据只经内存，绝不落库、绝不写日志（日志只出现 brand/last4 掩码）。
3DS 不绕过：frictionless 静默完成，OTP/银行 App 挑战仍需持卡人点掉，
前端拿到 ``next_action_url`` 后由用户完成，再用 status 接口回查。
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import secrets
import time
from typing import Any, Callable
from urllib.parse import quote, urlencode
from uuid import uuid4

from regix.http.client import create_http_session
from regix.fingerprint.generator import pick_impersonate
from regix.services.payment import (
    DEFAULT_STRIPE_PK,
    PLAN_NAME_MAP,
    PLAN_PLUS,
    PLAN_TEAM,
    _classify_checkout_error,
    checkout_headers,
    normalize_plan,
    normalize_promo_code,
    resolve_checkout_token,
)
from regix.services.payment_proxy import remember_payment_proxy
from regix.services.plan_check import normalize_access_token

logger = logging.getLogger(__name__)

CHATGPT_BASE = "https://chatgpt.com"
CHECKOUT_API = f"{CHATGPT_BASE}/backend-api/payments/checkout"
STRIPE_API = "https://api.stripe.com/v1"
JS_BASE = "https://js.stripe.com/v3"
DEPLOY_STATUS_URL = f"{JS_BASE}/.deploy_status_henson.json"
# 抓包兜底 build（2026-11-26）；正常路径从 deploy_status 现查。
FALLBACK_BUILD = "01fea00c60"
MSTRIPE_URL = "https://m.stripe.com/6"

# 抓包的浏览器 UA：Stripe 腿和 ChatGPT 腿共用，保持同一次支付里指纹一致。
CARD_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36"
)

# Stripe 腿的请求头（浏览器抓包形状，刻意不带 Stripe-Version）。
STRIPE_HEADERS = {
    "Accept": "application/json",
    "Content-Type": "application/x-www-form-urlencoded",
    "Origin": "https://js.stripe.com",
    "Referer": "https://js.stripe.com/",
    "User-Agent": CARD_UA,
}

# m.stripe.network 内层 frame 的加盐部分哈希：每个 Stripe JS deploy 一套，
# 不随商户变（2026-11-26 实测值，见 PROTOCOL.md fingerprint 一节）。
FRAME_URL_HASH = (
    "https://4lKmzd2Lt6gIP1w-uMCBBJY3RWM9whtKjb0PunmDxLk."
    "1qcHDjmGe-fFzdkIj-vSRl_J-1_sbFdCde8lNpgAznY.g2u9"
)
FRAME_TITLE_HASH = "nc9CWD0XNdNAsgNDWXA6a0NiicVlI49xHty-GXmddjM"

# 轮询 business_minimum_seats 的节奏：抓包里这个值要轮询若干次才从 2 变 1。
SEAT_POLL_MAX_ATTEMPTS = 8
SEAT_POLL_DELAY = 1.5
# confirm 之后的 checkout 状态轮询。
POLL_TIMEOUT_DEFAULT = 90.0
POLL_INTERVAL_DEFAULT = 3.0
# 3DS 之后用户在银行页操作，轮询给足时间。
POLL_TIMEOUT_3DS = 300.0


class CardPaymentError(RuntimeError):
    """卡直付失败。``code`` 机读、前端可映射文案；``detail`` 只放安全内容。"""

    def __init__(self, code: str, *, http_status: int | None = None, detail: str = ""):
        super().__init__(code)
        self.code = code
        self.http_status = http_status
        self.detail = detail


# ──────────────────────── 小工具 ────────────────────────


def mask_pan(number: str) -> str:
    digits = "".join(ch for ch in str(number or "") if ch.isdigit())
    return f"**** **** **** {digits[-4:]}" if len(digits) >= 4 else "****"


def deep_find(value: Any, keys: set[str]) -> Any:
    """在嵌套结构里按 key 集合找第一个非空值（OpenAI 响应形状不稳定）。"""
    if isinstance(value, dict):
        for key, item in value.items():
            if key in keys and item not in (None, ""):
                return item
        for item in value.values():
            found = deep_find(item, keys)
            if found not in (None, ""):
                return found
    elif isinstance(value, list):
        for item in value:
            found = deep_find(item, keys)
            if found not in (None, ""):
                return found
    return None


def _session_expired(state: dict[str, Any]) -> bool:
    """OpenAI 复用账号名下旧的未支付 checkout 时，detail/confirm 只报 expired。"""
    return str(deep_find(state, {"status", "checkout_status"}) or "").strip().lower() == "expired"


def validate_card_payload(card: dict, billing: dict) -> None:
    """校验卡与账单字段；只报缺什么，绝不把值带进异常或日志。"""
    card = card or {}
    billing = billing or {}
    missing_card = {"number", "exp_month", "exp_year", "cvc"} - set(card)
    if missing_card:
        raise CardPaymentError(
            "card_fields_missing", detail="缺少卡字段: " + ", ".join(sorted(missing_card)),
        )
    digits = "".join(ch for ch in str(card["number"]) if ch.isdigit())
    if not 12 <= len(digits) <= 19:
        raise CardPaymentError("card_number_invalid", detail="卡号位数不对")
    try:
        month = int(str(card["exp_month"]).strip())
    except (TypeError, ValueError):
        raise CardPaymentError("card_exp_invalid", detail="exp_month 非数字") from None
    if not 1 <= month <= 12:
        raise CardPaymentError("card_exp_invalid", detail="exp_month 需在 1-12")
    year = str(card["exp_year"])
    if len(year) == 2:
        year = "20" + year
    if not (len(year) == 4 and year.isdigit()):
        raise CardPaymentError("card_exp_invalid", detail="exp_year 非法")
    if not 3 <= len(str(card["cvc"]).strip()) <= 4:
        raise CardPaymentError("card_cvc_invalid", detail="CVC 需 3-4 位")
    missing_billing = {"name", "line1", "city", "postal_code", "country"} - set(billing)
    if missing_billing:
        raise CardPaymentError(
            "billing_fields_missing",
            detail="缺少账单字段: " + ", ".join(sorted(missing_billing)),
        )


# ──────────────────────── Stripe 设备指纹 ────────────────────────


def build_device_payload(*, merchant_host: str, ua: str, instance_id: str = "") -> dict[str, Any]:
    """合成 m.stripe.com/6 的设备载荷（结构对齐 out-4.5.45.js 实网抓包）。"""
    now = int(time.time() * 1000)
    nonce = secrets.token_hex(10)
    w_hash = hashlib.sha256((nonce + str(now + 1)).encode()).hexdigest()
    features = {
        "a": {"v": "true", "t": 0},
        "b": {"v": "false", "t": 0},
        "c": {"v": "en-US,en", "t": 0},
        "d": {"v": "Win32", "t": 0},
        "e": {"v": "PDF Viewer,internal-pdf-viewer,application/pdf,pdf++text/"
                    "pdf,pdf, Chrome PDF Viewer,internal-pdf-viewer,application/"
                    "pdf,pdf++text/pdf,pdf, Chromium PDF Viewer,internal-pdf-"
                    "viewer,application/pdf,pdf++text/pdf,pdf, Microsoft Edge "
                    "PDF Viewer,internal-pdf-viewer,application/pdf,pdf++text/"
                    "pdf,pdf, WebKit built-in PDF,internal-pdf-viewer,"
                    "application/pdf,pdf++text/pdf,pdf", "t": 0},
        "f": {"v": "2560w_1392h_24d_1r", "t": 0},
        "g": {"v": "-5", "t": 0},
        "h": {"v": "false", "t": 0},
        "i": {"v": "sessionStorage-enabled, localStorage-enabled", "t": 1},
        "j": {"v": "0100100100011000100110101100010101010010010111110111111", "t": 5},
        "k": {"v": "", "t": 0},
        "l": {"v": ua, "t": 0},
        "m": {"v": "", "t": 0},
        "n": {"v": "false", "t": 5},
        "o": {"v": "7e762357616bba07316d2c7dc81fd6cf", "t": 5},
    }
    return {
        "v2": 2,
        "id": instance_id or hashlib.md5(b"").hexdigest(),
        "t": len(features),
        "tag": "$npm_package_version",
        "src": "js",
        "a": features,
        "b": {
            "a": "",
            "b": FRAME_URL_HASH,
            "c": FRAME_TITLE_HASH,
            "d": None,
            "e": None,
            "f": False,
            "g": True,
            "h": True,
            "i": ["location"],
            "j": [],
            "n": 2749,
            "u": merchant_host,
            "w": f"{now}:{w_hash}",
        },
        "h": nonce,
    }


def mint_device_ids(
    session: Any,
    *,
    merchant_host: str,
    ua: str,
    timeout: float = 20.0,
) -> dict[str, str]:
    """POST 一次合成指纹，返回 Stripe 期望回传的 {muid, guid, sid}。"""
    payload = build_device_payload(merchant_host=merchant_host, ua=ua)
    body = base64.b64encode(
        quote(json.dumps(payload, separators=(",", ":"))).encode()
    ).decode()
    response = session.post(
        MSTRIPE_URL,
        data=body,
        timeout=timeout,
        headers={
            "Content-Type": "text/plain;charset=UTF-8",
            "Origin": "https://m.stripe.network",
            "Referer": "https://m.stripe.network/",
            "User-Agent": ua,
        },
    )
    status = int(getattr(response, "status_code", 0) or 0)
    try:
        data = response.json()
    except Exception:  # noqa: BLE001 - 非 JSON 也按拒绝处理
        data = {}
    if not 200 <= status < 300 or not isinstance(data, dict) or not {"muid", "guid", "sid"} <= set(data):
        raise CardPaymentError(
            "stripe_fingerprint_failed", http_status=status or None,
        )
    return {"muid": data["muid"], "guid": data["guid"], "sid": data["sid"]}


# ──────────────────────── Stripe 协议腿 ────────────────────────


def fetch_stripe_build(session: Any, timeout: float = 15.0) -> str:
    """现查 Stripe.js build hash（payment_user_agent 需要）；查不到用抓包兜底。"""
    try:
        response = session.get(
            DEPLOY_STATUS_URL, timeout=timeout, headers={"Accept": "application/json"},
        )
        revisions = response.json().get("deployedRevisions") or []
        if revisions:
            return str(revisions[0])[:10]
    except Exception:  # noqa: BLE001 - 兜底 build 即可
        pass
    return FALLBACK_BUILD


def payment_user_agent(build: str) -> str:
    return (
        f"stripe.js/{build}; stripe-js-v3/{build}; "
        "payment-element; deferred-intent"
    )


def fetch_elements_session(
    *,
    pk: str,
    amount: int | None,
    currency: str,
    client_session_id: str,
    session: Any,
    mode: str = "subscription",
    timezone_name: str = "America/New_York",
    timeout: float = 20.0,
    ua: str = CARD_UA,
) -> dict[str, Any]:
    """GET /v1/elements/sessions —— ctoken 的 attribution 需要它的 session/config id。

    ``amount == 0``（首月免费等 0 元单）时走 **setup** 模式：不带 amount、
    不带 setup_future_usage，后续 confirm 出来的是 SetupIntent
    （2026-12-01 站内支付实测口径）。
    """
    params = {
        "deferred_intent[mode]": mode,
        "deferred_intent[currency]": currency.lower(),
        "deferred_intent[payment_method_types][0]": "card",
        "currency": currency.lower(),
        "key": pk,
        "elements_init_source": "stripe.elements",
        "referrer_host": "chatgpt.com",
        "stripe_js_id": client_session_id,
        "locale": "en-US",
        "browser_timezone": timezone_name,
        "type": "deferred_intent",
    }
    if amount is not None and amount > 0:
        params["deferred_intent[amount]"] = str(amount)
        params["deferred_intent[setup_future_usage]"] = "off_session"
    response = session.get(
        f"{STRIPE_API}/elements/sessions", params=params,
        headers={**STRIPE_HEADERS, "User-Agent": ua}, timeout=timeout,
    )
    try:
        payload = response.json()
    except Exception:  # noqa: BLE001
        payload = {}
    if not 200 <= int(response.status_code) < 300 or not payload.get("session_id"):
        raise CardPaymentError(
            "stripe_elements_failed", http_status=int(response.status_code),
        )
    return payload


def _attribution_fields(
    *, client_session_id: str, elements_session: dict[str, Any] | None, prefix: str,
) -> dict[str, str]:
    out = {
        f"{prefix}[client_session_id]": client_session_id,
        f"{prefix}[merchant_integration_source]": "elements",
        f"{prefix}[merchant_integration_subtype]": "payment-element",
        f"{prefix}[merchant_integration_version]": "2021",
        f"{prefix}[payment_intent_creation_flow]": "deferred",
        f"{prefix}[payment_method_selection_flow]": "merchant_specified",
    }
    if elements_session:
        out[f"{prefix}[elements_session_id]"] = elements_session["session_id"]
        out[f"{prefix}[elements_session_config_id]"] = str(elements_session.get("config_id") or "")
    out[f"{prefix}[merchant_integration_additional_elements][0]"] = "payment"
    return out


def create_confirmation_token(
    *,
    pk: str,
    card: dict[str, Any],
    billing: dict[str, Any],
    return_url: str,
    currency: str | None,
    amount: int | None,
    device_ids: dict[str, str],
    elements_session: dict[str, Any] | None,
    client_session_id: str,
    build: str,
    time_on_page: int,
    session: Any,
    ua: str = CARD_UA,
    setup_future_usage: str | None = "off_session",
    intent_mode: str = "subscription",
    timeout: float = 40.0,
) -> tuple[str, dict[str, str]]:
    """POST /v1/confirmation_tokens，返回 (ctoken, 卡预览 brand/last4 掩码)。

    卡号只进这一条请求；返回给调用方的只有 ctoken 和掩码预览。
    0 元单（首月免费）：``setup_future_usage=None`` + ``intent_mode="setup"``
    —— 站内支付实测不带 setup_future_usage，client_context 也标 setup。
    """
    data: dict[str, Any] = {
        "payment_method_data[billing_details][name]": billing["name"],
        "payment_method_data[billing_details][email]": billing.get("email", ""),
        "payment_method_data[billing_details][address][line1]": billing["line1"],
        "payment_method_data[billing_details][address][line2]": billing.get("line2", ""),
        "payment_method_data[billing_details][address][city]": billing["city"],
        "payment_method_data[billing_details][address][state]": billing.get("state", ""),
        "payment_method_data[billing_details][address][postal_code]": billing["postal_code"],
        "payment_method_data[billing_details][address][country]": billing["country"],
        "payment_method_data[type]": "card",
        "payment_method_data[card][number]": str(card["number"]),
        "payment_method_data[card][cvc]": str(card["cvc"]),
        "payment_method_data[card][exp_year]": str(card["exp_year"]),
        "payment_method_data[card][exp_month]": str(card["exp_month"]),
        "payment_method_data[allow_redisplay]": "unspecified",
        "payment_method_data[pasted_fields]": "number",
        "payment_method_data[payment_user_agent]": payment_user_agent(build),
        "payment_method_data[referrer]": CHATGPT_BASE,
        "payment_method_data[time_on_page]": str(time_on_page),
        "payment_method_data[guid]": device_ids["guid"],
        "payment_method_data[muid]": device_ids["muid"],
        "payment_method_data[sid]": device_ids["sid"],
        "return_url": return_url,
        "key": pk,
    }
    if setup_future_usage:
        data["setup_future_usage"] = setup_future_usage
    if currency:
        data["client_context[currency]"] = currency.lower()
        data["client_context[mode]"] = intent_mode
        data["client_context[payment_method_types][0]"] = "card"
    attribution = _attribution_fields(
        client_session_id=client_session_id,
        elements_session=elements_session,
        prefix="client_attribution_metadata",
    )
    data.update(attribution)
    data.update({
        k.replace(
            "client_attribution_metadata", "payment_method_data[client_attribution_metadata]", 1,
        ): v
        for k, v in attribution.items()
    })

    response = session.post(
        f"{STRIPE_API}/confirmation_tokens", data=data,
        headers={**STRIPE_HEADERS, "User-Agent": ua}, timeout=timeout,
    )
    try:
        payload = response.json()
    except Exception:  # noqa: BLE001
        payload = {}
    if not 200 <= int(response.status_code) < 300 or "error" in payload:
        error = (payload or {}).get("error") or {}
        # 拒卡发生在这一步时 detail 里也只有品牌与 last4，无敏感值。
        raise CardPaymentError(
            "stripe_card_declined" if error.get("code", "").startswith("card_") else "stripe_ctoken_failed",
            http_status=int(response.status_code),
            detail=str(error.get("message") or "")[:200],
        )
    token = str(payload.get("id") or "")
    if not token.startswith("ctoken_"):
        raise CardPaymentError("stripe_ctoken_invalid")
    preview = payload.get("payment_method_preview", {}).get("card", {})
    card_preview = {
        "brand": str(preview.get("brand") or "?"),
        "last4": str(preview.get("last4") or "????"),
    }
    logger.info(
        "[card-pay] ctoken=%s… (%s %s)", token[:16], card_preview["brand"], card_preview["last4"],
    )
    return token, card_preview


def stripe_get_intent(
    *, pk: str, client_secret: str, intent_type: str, session: Any,
    timeout: float = 30.0, ua: str = CARD_UA,
) -> dict[str, Any]:
    intent_id = client_secret.split("_secret_", 1)[0]
    endpoint = "setup_intents" if intent_type == "setup_intent" or intent_id.startswith("seti_") else "payment_intents"
    response = session.get(
        f"{STRIPE_API}/{endpoint}/{intent_id}",
        params={"client_secret": client_secret, "key": pk},
        headers={**STRIPE_HEADERS, "User-Agent": ua}, timeout=timeout,
    )
    try:
        payload = response.json()
    except Exception:  # noqa: BLE001
        payload = {}
    if not 200 <= int(response.status_code) < 300 or "error" in payload:
        raise CardPaymentError(
            "stripe_intent_read_failed", http_status=int(response.status_code),
        )
    return payload


def stripe_confirm(
    *,
    pk: str,
    client_secret: str,
    ctoken: str,
    return_url: str,
    client_session_id: str,
    intent_type: str,
    session: Any,
    timeout: float = 60.0,
    ua: str = CARD_UA,
) -> dict[str, Any]:
    """POST /v1/payment_intents/{pi}/confirm（浏览器形状，不带 Stripe-Version）。"""
    intent_id = client_secret.split("_secret_", 1)[0]
    endpoint = "setup_intents" if intent_type == "setup_intent" or intent_id.startswith("seti_") else "payment_intents"
    data = {
        "return_url": return_url,
        "key": pk,
        "client_attribution_metadata[client_session_id]": client_session_id,
        "client_attribution_metadata[merchant_integration_source]": "l1",
        "client_secret": client_secret,
        "confirmation_token": ctoken,
    }
    response = session.post(
        f"{STRIPE_API}/{endpoint}/{intent_id}/confirm",
        data=data, headers={**STRIPE_HEADERS, "User-Agent": ua}, timeout=timeout,
    )
    try:
        payload = response.json()
    except Exception:  # noqa: BLE001
        payload = {}
    if not 200 <= int(response.status_code) < 300 or "error" in payload:
        error = (payload or {}).get("error") or {}
        if error.get("code") in {"payment_intent_unexpected_state", "setup_intent_unexpected_state"}:
            return stripe_get_intent(
                pk=pk, client_secret=client_secret, intent_type=intent_type, session=session,
                ua=ua,
            )
        message = str(error.get("message") or f"Stripe HTTP {response.status_code}")
        decline = error.get("code", "").startswith("card_") or error.get("decline_code")
        if decline:
            # decline_code 是「发卡行拒绝（do_not_honor/insufficient_funds…）」
            # 还是「Stripe Radar 拦截（fraudulent…）」的唯一判据，必须带出来。
            code = str(error.get("code") or "")
            decline_code = str(error.get("decline_code") or "")
            extra = " / ".join(part for part in (code, decline_code) if part)
            message = f"{message} [{extra}]" if extra else message
        raise CardPaymentError(
            "stripe_card_declined" if decline else "stripe_confirm_failed",
            http_status=int(response.status_code),
            detail=message[:200],
        )
    return payload


# ──────────────────────── ChatGPT checkout 腿 ────────────────────────


def card_checkout_headers(
    access_token: str,
    *,
    cookie_header: str = "",
    device_id: str = "",
    sentinel_token: str = "",
    accept_language: str = "en-US,en;q=0.9",
) -> dict[str, str]:
    """custom checkout 的请求头：payment.checkout_headers + 抓包的 codex_webview 项。

    这些头来自 2026-11-26 的实网抓包（originator / x-openai-* 系列），
    hosted 长链流程不带它们也能过，custom 流程照抓包原样发。
    """
    headers = checkout_headers(
        access_token, cookie_header=cookie_header, device_id=device_id,
        accept_language=accept_language,
    )
    headers["oai-language"] = "zh-CN"
    headers["originator"] = "Codex Browser"
    headers["x-openai-web-frontend"] = "codex_webview"
    headers["x-openai-codex-window-type"] = "browser"
    headers["x-openai-checkout-source"] = "chatgpt_web_merged"
    if sentinel_token:
        headers["OpenAI-Sentinel-Token"] = sentinel_token
    return headers


def _checkout_call(
    session: Any,
    method: str,
    url: str,
    headers: dict[str, str],
    body: dict[str, Any] | None,
    timeout_seconds: float,
) -> dict[str, Any]:
    # 走 session.get/post 而不是 session.request：http.client 的 _TlsRetrySession
    # 只包 get/post/put，request 直通内层会绕过 TLS 瞬断重试（链路级 5.4% 偶发）。
    if method == "GET":
        response = session.get(url, headers=headers, timeout=timeout_seconds)
    else:
        response = session.post(url, headers=headers, json=body, timeout=timeout_seconds)
    status = int(getattr(response, "status_code", 0) or 0)
    content = bytes(response.content or b"")
    try:
        data = json.loads(content) if content else {}
    except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError):
        data = {}
    # 精确归因（2026-12-07）：sentinel 缺失时的 400 风控 / 401，根因是缺
    # OpenAI-Sentinel-Token 而不是号被风控 —— 报 checkout_sentinel_failed，
    # 别让用户白重登或白换 IP。带 sentinel 还撞风控才是真风控。
    has_sentinel = bool((headers or {}).get("OpenAI-Sentinel-Token"))
    if status in {401, 403}:
        detail_text = content.decode("utf-8", errors="ignore")[:200]
        if status == 401 and "could not parse" in detail_text.lower():
            # AT 过期/不可用（2026-12-07 实测：session 接口回 200 但 AT 是一個月
            # 前签发、exp 已过 → 这里 401）。和「没带 sentinel」区分开，报错才准。
            raise CardPaymentError("checkout_token_expired", http_status=status, detail=detail_text)
        raise CardPaymentError(
            "checkout_sentinel_failed" if (status == 401 and not has_sentinel)
            else ("checkout_unauthorized" if status == 401 else "checkout_forbidden"),
            http_status=status,
        )
    if not 200 <= status < 300:
        detail_text = content.decode("utf-8", errors="ignore")[:200]
        code = _classify_checkout_error(detail_text, status)
        if code == "checkout_risk_blocked" and not has_sentinel:
            code = "checkout_sentinel_failed"
        raise CardPaymentError(code, http_status=status, detail=detail_text)
    return data if isinstance(data, dict) else {}


def build_custom_checkout_body(
    *,
    plan_name: str,
    country: str,
    currency: str,
    promo_code: str,
    promo_campaign_id: str,
    workspace_name: str,
    interval: str,
    seats: int,
) -> dict[str, Any]:
    """custom 模式的 create body。字段集对齐抓包，promo 两种字段语义同 payment.py。

    ⚠️ ``success_url`` / ``locale`` / ``check_card_proxy`` 依然不发 ——
    hosted 流程实测它们会改变 Stripe 会话行为（见 payment.py 同处注释）。
    """
    body: dict[str, Any] = {
        "plan_name": plan_name,
        "billing_details": {
            "country": country.strip().upper(),
            "currency": currency.strip().upper(),
        },
        "checkout_ui_mode": "custom",
        "checkout_source": "chatgpt_web_merged",
        "checkout_appearance": "dark",
        "cancel_url": "https://chatgpt.com/#pricing",
        "purchase_attempt_id": str(uuid4()),
    }
    if plan_name == PLAN_TEAM:
        body["entry_point"] = "team_workspace_purchase_modal"
        body["team_plan_data"] = {
            "workspace_name": workspace_name.strip() or "MyTeam",
            "price_interval": "year" if interval == "year" else "month",
            "seat_quantity": max(2, int(seats)),
            "seat_quantities": [
                {"seat_type": "default", "quantity": max(2, int(seats))},
                {"seat_type": "prolite", "quantity": 0},
            ],
        }
        body["supports_saved_payment_link"] = True
    campaign = promo_campaign_id.strip()
    if campaign:
        body["promo_campaign"] = {
            "promo_campaign_id": campaign,
            "is_coupon_from_query_param": False,
        }
    promo = promo_code.strip()
    if promo:
        body["promo_code"] = promo
    return body


def build_update_one_seat_body(
    created: dict[str, Any],
    *,
    promo_code: str,
    processor_entity: str,
    interval: str = "month",
) -> dict[str, Any]:
    """降席 update body（抓包形状）。promo_code 在 create 与 update 各带一次，
    promo_campaign 按抓包原样置 null —— 试用活动只在 create 时生效。"""
    created_session = created.get("checkout_session") or created
    checkout_id = created_session.get("checkout_session_id") or created.get("checkout_session_id")
    if not checkout_id:
        raise CardPaymentError("checkout_no_session")
    body: dict[str, Any] = {
        "checkout_session_id": checkout_id,
        "processor_entity": (
            created_session.get("processor_entity")
            or created.get("processor_entity")
            or processor_entity
        ),
        "plan_name": created_session.get("plan_name") or created.get("plan_name") or PLAN_TEAM,
        "price_interval": "year" if str(interval or "").strip().lower() == "year" else "month",
        "seat_quantity": 1,
        "seat_quantities": [
            {"seat_type": "default", "quantity": 1},
            {"seat_type": "prolite", "quantity": 0},
        ],
        "promo_campaign": None,
    }
    promo = promo_code.strip()
    if promo:
        body["promo_code"] = promo
    return body


def checkout_detail(
    session: Any,
    checkout_id: str,
    *,
    processor_entity: str,
    headers: dict[str, str],
    timeout_seconds: float,
) -> dict[str, Any]:
    url = (
        f"{CHECKOUT_API}/{processor_entity}/{quote(checkout_id, safe='')}"
        "?supports_business_seat_offer=true"
    )
    return _checkout_call(session, "GET", url, headers, None, timeout_seconds)


# ──────────────────────── 主流程 ────────────────────────


def _resolve_intent_type(client_secret: str, confirmed: dict[str, Any]) -> str:
    return (
        "setup_intent"
        if str(client_secret).startswith("seti_")
        else str(confirmed.get("type") or "payment_intent")
    )


def _mint_checkout_sentinel(session: Any, device_id: str, *, ua: str = CARD_UA) -> str:
    from regix.openai.sentinel import get_sentinel_token

    token, _so = get_sentinel_token(session, device_id, flow="chatgpt_checkout", user_agent=ua)
    return token


def pay_with_card(
    access_token: str,
    *,
    card: dict[str, Any],
    billing: dict[str, Any],
    cookie_header: str = "",
    device_id: str = "",
    proxy: str = "",
    impersonate: str = "",
    user_agent: str = "",
    plan: str = "team",
    country: str = "US",
    currency: str = "USD",
    workspace_name: str = "MyTeam",
    interval: str = "month",
    seats: int = 1,
    promo_code: str = "",
    promo_campaign_id: str = "",
    max_seat_attempts: int = SEAT_POLL_MAX_ATTEMPTS,
    seat_poll_delay: float = SEAT_POLL_DELAY,
    poll: bool = True,
    poll_timeout: float = POLL_TIMEOUT_DEFAULT,
    poll_interval: float = POLL_INTERVAL_DEFAULT,
    timeout_seconds: float = 30.0,
    session_factory: Callable[[], Any] | None = None,
    log: Callable[[str], None] | None = None,
    _expired_retries: int = 2,
    checkout_id: str = "",
    processor_entity: str = "",
) -> dict[str, Any]:
    """对一个 custom checkout 走完全部支付，返回状态与 3DS 链接（如有）。

    流程：create（Team 先 2 席）→ 轮询 ``business_minimum_seats`` → 降 1 席
    （seats>=2 时直接建目标席数，不降席）→ Stripe elements/ctoken →
    ChatGPT confirm（Sentinel，401/403 重铸一次）→ Stripe PI confirm →
    可选轮询 checkout 终态。3DS 的 ``next_action_url`` 原样返回给前端；
    confirm 响应里的 ``confirm_return_url``（chatgpt.com 激活页）作为
    ``activation_url`` 一并返回 —— 扣款成功后要去打开一次订阅才生效。

    ``checkout_id`` 传入时跳过 create/降席，直接对**已有 internal 会话**
    支付：拒卡后同会话换卡重试就是这条路径（站点 change-payment 的
    直连等价物），省一整轮 create。

    OpenAI 会复用账号名下**未支付**的旧 checkout（create 拿回同一个 id，
    甚至过期的会话也照发）：detail 或 confirm 报 ``expired`` 时绝不在其上
    支付 —— 直接关闭、整链重建新会话（``_expired_retries`` 次），额度用尽
    才报 ``checkout_session_expired``。显式 ``checkout_id`` 模式下过期
    直接报错、不自动重建（调用方要的就是那个会话）。
    """
    log = log or (lambda m: logger.info(m))
    validate_card_payload(card, billing)

    token = normalize_access_token(access_token)
    if not token:
        raise CardPaymentError("access_token_missing")

    plan_key = normalize_plan(plan)
    plan_name = PLAN_NAME_MAP.get(plan_key, PLAN_PLUS)
    try:
        promo = normalize_promo_code(promo_code)
    except Exception as exc:  # noqa: BLE001
        raise CardPaymentError("promo_code_invalid", detail=str(exc)) from exc
    campaign = str(promo_campaign_id or "").strip()
    effective_proxy = str(proxy or "").strip()
    started = time.monotonic()
    # UA 跟账号身份成对走(Safari 号就发 Safari UA);没传保持 CARD_UA。
    eff_ua = str(user_agent or "").strip() or CARD_UA

    def _new_session() -> Any:
        if session_factory is not None:
            return session_factory()
        # 会话走账号身份(Safari 号支付也是 Safari);没传则保持自洽的
        # chrome146 TLS + Chrome/146 UA(2026-12-12 前是 110 TLS + 146 UA 矛盾体)。
        return create_http_session(
            proxy=effective_proxy or None,
            impersonate=impersonate or pick_impersonate("chrome", prefer="chrome146"),
        )

    # ⚠️ 整条链（ChatGPT checkout + Sentinel + Stripe 腿 + 状态轮询）共用
    #    **同一个 session**：同一代理 URL、同一个连接池 —— 支付流程中出口 IP
    #    绝不能变；给 Stripe 单开第二个 session 会让出口取决于代理实现细节
    #    （轮换代理 = 直接换 IP）。Authorization 不会因此泄漏：所有请求头都
    #    是逐请求显式传的，ChatGPT 凭证头只发往 chatgpt.com；cookie 按
    #    domain 隔离，不会带去 api.stripe.com。
    session = None
    try:
        session = _new_session()
        headers = card_checkout_headers(
            token, cookie_header=cookie_header, device_id=device_id,
        )
        # 建单步也必须带 Sentinel（2026-12-07 实测：web session AT 不带
        # sentinel → 400 unusual activity；带 → 200）。confirm 步早就在铸，
        # 建单步以前漏了 —— 那是「支付链只认 Codex AT」误诊的源头。
        # 铸造失败**不致命**：Codex AT 不带也能过；web AT 会吃 400，而
        # _checkout_call 会把「没带 sentinel 的 400/401」精确归因成
        # checkout_sentinel_failed（见该函数）。
        try:
            headers["OpenAI-Sentinel-Token"] = _mint_checkout_sentinel(
                session, headers["oai-device-id"], ua=eff_ua
            )
        except Exception as exc:  # noqa: BLE001
            log(f"[card-pay] Sentinel 铸造失败（继续；web AT 会吃 400）: {exc}")

        # 显式 checkout_id = 对已有 internal 会话直付（拒卡换卡重试的路径）。
        direct_checkout_id = str(checkout_id or "").strip()

        def _on_expired(where: str) -> dict[str, Any]:
            """过期会话绝不支付：还有额度就整链重建，否则明确报错。

            递归重跑 pay_with_card（新 session、新 create、新 ctoken）；
            现有 session 由外层 finally 在 return 时正常关闭。
            显式 checkout_id 模式不重建 —— 调用方指定的就是那个会话。
            """
            if direct_checkout_id:
                raise CardPaymentError(
                    "checkout_session_expired",
                    detail=f"目标会话已过期（{where}）；重新发起会生成新会话",
                )
            if _expired_retries > 0:
                log(f"[card-pay] 会话已过期（{where}）—— 不在 OpenAI 复用的旧 checkout 上支付，重建新会话")
                return pay_with_card(
                    access_token,
                    card=card, billing=billing,
                    cookie_header=cookie_header, device_id=device_id,
                    proxy=proxy, plan=plan, country=country, currency=currency,
                    workspace_name=workspace_name, interval=interval, seats=seats,
                    promo_code=promo_code, promo_campaign_id=promo_campaign_id,
                    max_seat_attempts=max_seat_attempts, seat_poll_delay=seat_poll_delay,
                    poll=poll, poll_timeout=poll_timeout, poll_interval=poll_interval,
                    timeout_seconds=timeout_seconds, session_factory=session_factory,
                    log=log, _expired_retries=_expired_retries - 1,
                )
            raise CardPaymentError(
                "checkout_session_expired",
                detail=(
                    f"该账号的 checkout confirm 持续返回 expired（{where}；"
                    "实测全新会话同样如此，是账号级卡死而非单会话问题）；换账号再试"
                ),
            )

        def _pay_hosted_session(
            created: dict[str, Any], detail: dict[str, Any],
        ) -> dict[str, Any]:
            """cs_live 会话直付腿：init → rv_timestamp → ctoken → payment_pages confirm。

            internal confirm 端点只认 oaics（2026-11-26 实测 400）；cs_live
            会话（hosted 长链 + custom 分流）由 Stripe 自己的 payment_pages
            confirm 支付。反自动化依赖 init_checksum（init 响应发）+
            rv_timestamp（纯计算）+ mids；js_checksum 当前部署已删除。
            ⚠️ hosted 会话要求买家 email（checkout_email_missing），且
            customer_data 与 confirmation_token 互斥 —— email 必须烘进
            ctoken 的 billing_details。
            """
            from regix.services import payment_pages as pp

            buyer_email = str(billing.get("email") or "").strip()
            if not buyer_email:
                raise CardPaymentError(
                    "billing_fields_missing",
                    detail="cs_live/hosted 会话要求买家 email（billing.email）",
                )
            pk = str(
                deep_find(created, {"publishable_key", "stripe_publishable_key"})
                or deep_find(detail, {"publishable_key", "stripe_publishable_key"})
                or DEFAULT_STRIPE_PK,
            )
            init = pp.init_payment_page(
                session, checkout_id, pk, timeout=timeout_seconds,
            )
            init_checksum = str(init.get("init_checksum") or "")
            due = int((init.get("total_summary") or {}).get("due") or 0)
            currency_value = str(init.get("currency") or "").strip().upper() or "USD"
            consent_required = str(
                (init.get("consent_collection") or {}).get("terms_of_service") or "",
            ) == "required"
            log(f"[card-pay] payment_pages init: due={due} {currency_value} checksum={init_checksum[:8]}…")

            return_url_value = str(
                deep_find(detail, {"return_url", "returnUrl"})
                or f"{CHATGPT_BASE}/checkout/verify?stripe_session_id={checkout_id}"
                   f"&processor_entity={processor_entity}&plan_type={plan_key}"
            )
            mids = mint_device_ids(
                session, merchant_host="chatgpt.com", ua=eff_ua,
            )
            salts = pp.fetch_build_salts(session)
            rv_timestamp = pp.compute_rv_timestamp(salts)
            build = fetch_stripe_build(session)
            client_session_id = str(uuid4())
            elements = None
            if due:
                try:
                    elements = fetch_elements_session(
                        pk=pk, amount=due, currency=currency_value,
                        client_session_id=client_session_id, session=session,
                        ua=eff_ua,
                    )
                except CardPaymentError as exc:
                    log(f"[card-pay] elements/sessions 降级跳过: {exc.code}")
            zero_amount = due == 0
            ctoken, card_preview = create_confirmation_token(
                pk=pk, card=card, billing=billing,
                return_url=return_url_value,
                currency=currency_value or None,
                amount=due or None,
                device_ids=mids, elements_session=elements,
                client_session_id=client_session_id, build=build,
                time_on_page=24000, session=session, ua=eff_ua,
                setup_future_usage=None if zero_amount else "off_session",
                intent_mode="setup" if zero_amount else "subscription",
            )
            confirmed = pp.confirm_payment_page(
                session, checkout_id, pk, ctoken,
                expected_amount=due,
                return_url=return_url_value,
                mids=mids,
                rv_timestamp=rv_timestamp,
                init_checksum=init_checksum,
                ua=eff_ua,
                consent_terms_required=consent_required,
                timeout=60.0,
            )
            intent_status, next_action_url = pp.hosted_confirm_status(confirmed)
            status = (
                "succeeded" if intent_status in {"succeeded", "complete", "completed", "paid"}
                else "requires_action" if next_action_url
                else intent_status or "processing"
            )
            return _result(
                status == "succeeded", status, checkout_id, processor_entity, checkout_url,
                plan_key, country, currency_value, due, promo, card_preview,
                started, intent_status=intent_status, next_action_url=next_action_url,
                activation_url=return_url_value,
            )

        # ── 1. create：Team 降席舞步（2 席 → min_seats=1 → 1 席）──
        create_seats = max(1, int(seats or 1))
        body = build_custom_checkout_body(
            plan_name=plan_name, country=country, currency=currency,
            promo_code=promo, promo_campaign_id=campaign,
            workspace_name=workspace_name, interval=interval,
            seats=create_seats if create_seats >= 2 else 2,
        )
        checkout_id = ""
        processor_entity = str(processor_entity or "").strip()
        detail: dict[str, Any] = {}
        created: dict[str, Any] = {}
        if direct_checkout_id:
            # 同会话直付：跳过 create/降席，卡直接打在调用方指定的会话上。
            checkout_id = direct_checkout_id
            entity = processor_entity or "openai_llc"
            detail = checkout_detail(
                session, checkout_id,
                processor_entity=entity, headers=headers,
                timeout_seconds=timeout_seconds,
            )
            if _session_expired(detail):
                return _on_expired(f"detail，id={checkout_id}")
            processor_entity = str(
                deep_find(detail, {"processor_entity", "processorEntity"}) or entity,
            )
        elif plan_key == "team" and create_seats == 1:
            created: dict[str, Any] = {}
            reached_one_seat = False
            for attempt in range(1, max(1, int(max_seat_attempts)) + 1):
                body["purchase_attempt_id"] = str(uuid4())
                created = _checkout_call(
                    session, "POST", CHECKOUT_API, headers, body, timeout_seconds,
                )
                found = deep_find(created, {"checkout_session_id"}) or ""
                checkout_id = str(found or "")
                if not checkout_id:
                    log(f"[card-pay] create #{attempt} 未返回 checkout_session_id")
                    time.sleep(seat_poll_delay)
                    continue
                processor_entity = str(
                    deep_find(created, {"processor_entity", "processorEntity"}) or "openai_llc",
                )
                detail = checkout_detail(
                    session, checkout_id,
                    processor_entity=processor_entity, headers=headers,
                    timeout_seconds=timeout_seconds,
                )
                # ⚠️ OpenAI 复用旧 checkout 时会把过期会话原样发回来：
                #    在死会话上轮询 min_seats 没有意义，直接重建。
                if _session_expired(detail):
                    return _on_expired(f"min_seats 轮询，id={checkout_id}")
                minimum = deep_find(detail, {"business_minimum_seats", "businessMinimumSeats"})
                try:
                    minimum = int(minimum) if minimum is not None else 2
                except (TypeError, ValueError):
                    minimum = 2
                log(f"[card-pay] attempt {attempt}: min_seats={minimum}")
                if minimum == 1:
                    reached_one_seat = True
                    break
                time.sleep(seat_poll_delay)
            if not reached_one_seat:
                # jinmo 同款终态：min_seats 一直 > 1 就放弃，绝不能在 2 席上直接扣款。
                raise CardPaymentError(
                    "min_seats_unreachable",
                    detail=f"{max_seat_attempts} 次尝试内 business_minimum_seats 未降到 1",
                )
            update_body = build_update_one_seat_body(
                created, promo_code=promo, processor_entity=processor_entity,
                interval=interval,
            )
            updated = _checkout_call(
                session, "POST", f"{CHECKOUT_API}/update",
                headers, update_body, timeout_seconds,
            )
            if isinstance(updated, dict) and updated.get("success") is False:
                raise CardPaymentError("checkout_update_failed")
            detail = checkout_detail(
                session, checkout_id,
                processor_entity=processor_entity, headers=headers,
                timeout_seconds=timeout_seconds,
            )
            if _session_expired(detail):
                return _on_expired(f"降席后 detail，id={checkout_id}")
        else:
            created = _checkout_call(
                session, "POST", CHECKOUT_API, headers, body, timeout_seconds,
            )
            found = deep_find(created, {"checkout_session_id"}) or ""
            checkout_id = str(found or "")
            if not checkout_id:
                raise CardPaymentError("checkout_no_session")
            processor_entity = str(
                deep_find(created, {"processor_entity", "processorEntity"}) or "openai_llc",
            )
            detail = checkout_detail(
                session, checkout_id,
                processor_entity=processor_entity, headers=headers,
                timeout_seconds=timeout_seconds,
            )
            if _session_expired(detail):
                return _on_expired(f"detail，id={checkout_id}")

        checkout_url = str(
            deep_find(detail, {"url", "checkout_url", "checkoutUrl"})
            or f"{CHATGPT_BASE}/checkout/{processor_entity}/{checkout_id}",
        )

        # ── 登记本次支付实际使用的代理（内存注册表）──
        # 3DS 后的状态回查必须走**支付时的同一条代理**（前端只拿得到掩码
        # URL，回查凭 checkout_id 从这里找原代理）；凭据只进内存，绝不落库。
        if effective_proxy:
            remember_payment_proxy(checkout_id, effective_proxy)

        # ── 1.5 会话族路由：cs_live 走 payment_pages 直付腿（2026-12-01 逆向，
        #     hosted 长链与 custom 分流两类会话都用这条腿付，实网 402 验证
        #     一路打到发卡侧）；oaics 才走下面的 internal confirm。──
        if checkout_id.startswith("cs_"):
            return _pay_hosted_session(created, detail)

        # ── 2. Stripe 腿（同一 session，见函数头注释）──
        pk = str(
            deep_find(detail, {"stripe_publishable_key", "publishable_key", "publishableKey"})
            or "",
        )
        if not pk:
            raise CardPaymentError("stripe_pk_missing", detail="checkout 响应里没有 publishable key")
        amount = deep_find(detail, {"amount_due", "amount_total", "amount"})
        currency_found = deep_find(detail, {"currency"})
        amount = int(amount) if isinstance(amount, int) else None
        currency_value = str(currency_found or currency).strip().upper()
        # 0 元单（首月免费等）：Stripe 腿走 SetupIntent —— elements mode=setup、
        # 不带 amount / setup_future_usage，client_context 也标 setup
        # （2026-12-01 站内支付实测口径）。
        zero_amount = amount == 0

        client_session_id = str(uuid4())
        time_on_page = 24000
        elements = None
        if amount is not None and currency_value:
            try:
                elements = fetch_elements_session(
                    pk=pk, amount=amount, currency=currency_value,
                    client_session_id=client_session_id, session=session,
                    mode="setup" if zero_amount else "subscription",
                    ua=eff_ua,
                )
                log(f"[card-pay] elements session={elements['session_id']}")
            except CardPaymentError as exc:
                # elements/sessions 只喂 attribution；失败不阻断，ctoken 照发。
                log(f"[card-pay] elements/sessions 降级跳过: {exc.code}")
        device_ids = mint_device_ids(
            session, merchant_host="chatgpt.com", ua=eff_ua,
        )
        build = fetch_stripe_build(session)
        ctoken, card_preview = create_confirmation_token(
            pk=pk, card=card, billing=billing,
            return_url=str(
                deep_find(detail, {"return_url", "returnUrl"})
                or f"{CHATGPT_BASE}/checkout/verify?session_id={checkout_id}"
                   f"&processor_entity={processor_entity}&plan_type={plan_key}"
            ),
            currency=currency_value or None,
            amount=amount,
            device_ids=device_ids, elements_session=elements,
            client_session_id=client_session_id, build=build,
            time_on_page=time_on_page, session=session, ua=eff_ua,
            setup_future_usage=None if zero_amount else "off_session",
            intent_mode="setup" if zero_amount else "subscription",
        )

        # ── 3. ChatGPT confirm：带 Sentinel；401/403 重铸一次再试 ──
        sentinel_token = _mint_checkout_sentinel(session, device_id or str(uuid4()), ua=eff_ua)
        confirm_body = {
            "checkout_session_id": checkout_id,
            "confirm_token": ctoken,
            "selected_payment_method_type": "card",
        }
        confirm_url = f"{CHECKOUT_API}/confirm"
        confirm_headers = card_checkout_headers(
            token, cookie_header=cookie_header, device_id=device_id,
            sentinel_token=sentinel_token,
        )
        try:
            confirmed = _checkout_call(
                session, "POST", confirm_url, confirm_headers,
                confirm_body, 60.0,
            )
        except CardPaymentError as exc:
            if exc.http_status not in {401, 403}:
                raise
            log("[card-pay] confirm 401/403，重铸 Sentinel 再试一次")
            sentinel_token = _mint_checkout_sentinel(
                session, device_id or str(uuid4()), ua=eff_ua,
            )
            confirm_headers = card_checkout_headers(
                token, cookie_header=cookie_header, device_id=device_id,
                sentinel_token=sentinel_token,
            )
            confirmed = _checkout_call(
                session, "POST", confirm_url, confirm_headers,
                confirm_body, 60.0,
            )

        confirm_status = str(confirmed.get("status") or "").lower()
        if confirm_status in {"failed", "blocked"}:
            raise CardPaymentError(
                "checkout_confirm_rejected", detail=confirm_status,
            )

        # 支付后的激活页（chatgpt.com/payments/success-team?…）：扣款成功
        # 后要打开一次订阅才生效 —— 站点的 paid_awaiting_activation 语义。
        activation_url = str(
            confirmed.get("confirm_return_url")
            or deep_find(confirmed, {"confirm_return_url", "confirmReturnUrl"})
            or "",
        )

        client_secret = str(
            confirmed.get("client_secret")
            or deep_find(confirmed, {"client_secret", "clientSecret"})
            or "",
        )
        if not client_secret:
            if confirm_status in {"succeeded", "complete", "paid"}:
                return _result(
                    True, "succeeded", checkout_id, processor_entity, checkout_url,
                    plan_key, country, currency_value, amount, promo, card_preview,
                    started, detail_status=str(confirm_status),
                    activation_url=activation_url,
                )
            if confirm_status == "expired":
                # 会话在 confirm 时才暴露过期（estrella/cruz 实测形态）：
                # 卡已经过一次 Stripe，但绝不在这个死会话上继续，重建整链。
                return _on_expired(f"confirm，id={checkout_id}")
            raise CardPaymentError(
                "checkout_confirm_no_secret",
                # 只带状态与响应键名（无敏感值），线上诊断全靠它
                detail=(
                    f"confirm status={confirm_status!r} "
                    f"keys={sorted(confirmed)[:12]}"
                ),
            )

        # ── 4. Stripe PI confirm → succeeded / next_action(3DS) / 拒卡 ──
        intent_type = _resolve_intent_type(client_secret, confirmed)
        intent = stripe_confirm(
            pk=pk, client_secret=client_secret, ctoken=ctoken,
            return_url=str(
                deep_find(detail, {"return_url", "returnUrl"})
                or f"{CHATGPT_BASE}/checkout/verify?session_id={checkout_id}"
                   f"&processor_entity={processor_entity}&plan_type={plan_key}"
            ),
            client_session_id=client_session_id, intent_type=intent_type,
            session=session, ua=eff_ua,
        )
        intent_status = str(intent.get("status") or "")
        next_action = intent.get("next_action") or {}
        next_action_url = str((next_action.get("redirect_to_url") or {}).get("url") or "")

        if intent_status != "succeeded" and not next_action:
            error = intent.get("last_payment_error") or {}
            if error:
                raise CardPaymentError(
                    "stripe_card_declined",
                    detail=str(error.get("message") or "")[:200],
                )

        status = (
            "succeeded" if intent_status == "succeeded"
            else "requires_action" if next_action
            else intent_status or "processing"
        )
        result = _result(
            status == "succeeded", status, checkout_id, processor_entity, checkout_url,
            plan_key, country, currency_value, amount, promo, card_preview,
            started, intent_status=intent_status, next_action_url=next_action_url,
            activation_url=activation_url,
        )

        # ── 5. 轮询 checkout 终态（3DS 后用户在银行页完成挑战）──
        if poll and status != "succeeded":
            deadline = time.monotonic() + (
                poll_timeout if status == "requires_action" else min(poll_timeout, POLL_TIMEOUT_DEFAULT)
            )
            while time.monotonic() < deadline:
                time.sleep(poll_interval)
                try:
                    state = checkout_detail(
                        session, checkout_id,
                        processor_entity=processor_entity, headers=headers,
                        timeout_seconds=timeout_seconds,
                    )
                except CardPaymentError as exc:
                    log(f"[card-pay] 轮询失败（继续）: {exc.code}")
                    continue
                state_status = str(
                    deep_find(state, {"status", "checkout_status"}) or "",
                ).lower()
                log(f"[card-pay] checkout status={state_status}")
                if state_status in {"complete", "completed", "paid", "succeeded"}:
                    result["status"] = "succeeded"
                    result["ok"] = True
                    result["checkout_status"] = state_status
                    break
                if state_status in {"failed", "expired", "blocked"}:
                    result["status"] = "failed"
                    result["ok"] = False
                    result["checkout_status"] = state_status
                    break
                result["checkout_status"] = state_status
        return result
    finally:
        if session is not None:
            try:
                session.close()
            except Exception:  # noqa: BLE001
                pass


def _result(
    ok: bool,
    status: str,
    checkout_id: str,
    processor_entity: str,
    checkout_url: str,
    plan: str,
    country: str,
    currency: str,
    amount: int | None,
    promo_code: str,
    card_preview: dict[str, str],
    started: float,
    *,
    intent_status: str = "",
    next_action_url: str = "",
    detail_status: str = "",
    checkout_status: str = "",
    activation_url: str = "",
) -> dict[str, Any]:
    return {
        "ok": ok,
        "status": status,
        "checkout_id": checkout_id,
        "processor_entity": processor_entity,
        "checkout_url": checkout_url,
        "plan": plan,
        "country": country,
        "currency": currency,
        "amount": amount,
        "promo_code": promo_code,
        "card": card_preview,
        "intent_status": intent_status,
        "checkout_status": checkout_status or detail_status,
        "next_action_url": next_action_url,
        # 扣款成功后需打开一次才生效（站点 paid_awaiting_activation 语义）
        "activation_url": activation_url,
        "elapsed_ms": int((time.monotonic() - started) * 1000),
    }


def pay_with_card_for_account(
    email: str,
    *,
    card: dict[str, Any],
    billing: dict[str, Any],
    plan: str = "team",
    country: str = "",
    currency: str = "",
    workspace_name: str = "MyTeam",
    interval: str = "month",
    seats: int = 1,
    promo_code: str = "",
    promo_campaign_id: str = "",
    proxy: str = "",
    auto_proxy: bool = True,
    auto_relogin: bool = False,
    otp_timeout: int = 180,
    poll: bool = True,
    poll_timeout: float = POLL_TIMEOUT_DEFAULT,
    poll_interval: float = POLL_INTERVAL_DEFAULT,
    timeout_seconds: float = 30.0,
    checkout_id: str = "",
    processor_entity: str = "",
) -> dict[str, Any]:
    """给库里已注册的账号走卡直付。token/cookie/device 走库，卡数据只进内存。

    ``auto_proxy=True``（默认）时先保证出口国家与账单国家一致：账号注册代理
    先验活，匹配直接用；不行就让 proxykit 配置好的供应商按国家生成 sticky
    代理并逐条检测 —— 检测通过才进支付链（OpenAI 校验
    ``billing_details.country`` 必须等于出口 IP 国家，事前对齐比事后吃
    ``checkout_country_mismatch`` 稳）。
    """
    from regix.services.payment_proxy import (
        PaymentProxyError,
        ensure_payment_proxy,
        mask_proxy_url,
    )
    from regix.storage import facade as db

    normalized = str(email or "").strip().lower()
    if not normalized:
        raise CardPaymentError("email_missing")
    row = db.get_registered(normalized)
    if not row:
        raise CardPaymentError("account_not_found")

    extra = row.get("extra") if isinstance(row.get("extra"), dict) else {}
    effective_proxy = str(proxy or "").strip() or str(extra.get("proxy") or "").strip()
    effective_country = str(country or "").strip().upper() or "US"

    proxy_meta: dict[str, Any] = {}
    if auto_proxy:
        try:
            proxy_meta = ensure_payment_proxy(
                effective_country, explicit_proxy=effective_proxy,
                log=lambda m: logger.info(m),
            )
        except PaymentProxyError as exc:
            raise CardPaymentError(
                "payment_proxy_unavailable", detail=exc.detail or exc.code,
            ) from exc
        effective_proxy = proxy_meta["proxy"]
        logger.info(
            "[card-pay] %s 出口代理就绪: source=%s provider=%s exit=%s/%s",
            normalized, proxy_meta.get("source"), proxy_meta.get("provider"),
            proxy_meta.get("exit_ip"), proxy_meta.get("exit_country"),
        )

    billing_email = str(billing.get("email") or "").strip() or normalized

    # 卡支付走账号身份(2026-12-12):会话指纹 + 全链路 UA 都用这个号粘住的
    # 那套;没有指纹保持自洽的 chrome146 + CARD_UA。
    from regix.services.fingerprint_ops import load_sticky_fingerprint

    account_fp = load_sticky_fingerprint(normalized) or {}
    account_impersonate = str(account_fp.get("impersonate") or "")
    account_ua = str(account_fp.get("user_agent") or "")

    def _attempt(target_row: dict) -> dict[str, Any]:
        token, token_source = resolve_checkout_token(target_row, proxy=effective_proxy)
        if not token:
            raise CardPaymentError("access_token_missing")

        try:
            return pay_with_card(
                token,
                card=card,
                # 卡账单地址的 country 可自定（跟发卡行/AVS 对应，允许与支付区域
                # 不同）；没给时才缺省跟随支付国家。
                billing={
                    **billing, "email": billing_email,
                    "country": str(billing.get("country") or "").strip().upper()
                               or effective_country,
                },
                cookie_header=str(target_row.get("cookie_header") or ""),
                device_id=str(target_row.get("device_id") or ""),
                proxy=effective_proxy,
                impersonate=account_impersonate,
                user_agent=account_ua,
                plan=plan,
                country=effective_country,
                currency=currency or "USD",
                workspace_name=workspace_name,
                interval=interval,
                seats=seats,
                promo_code=promo_code,
                promo_campaign_id=promo_campaign_id,
                poll=poll,
                poll_timeout=poll_timeout,
                poll_interval=poll_interval,
                timeout_seconds=timeout_seconds,
                checkout_id=checkout_id,
                processor_entity=processor_entity,
            )
        except CardPaymentError as exc:
            # Codex 兜底刷新失败时用的库存 token 大概率也是死的 → 提示重登。
            # session 源（exp 校验过的 web AT）是正常路径，错误原样报。
            if token_source == "codex_refresh_failed" and exc.code in {
                "checkout_risk_blocked", "checkout_unauthorized", "checkout_token_expired",
            }:
                raise CardPaymentError("codex_token_refresh_failed") from exc
            raise

    try:
        result = _attempt(row)
    except CardPaymentError as exc:
        if not auto_relogin or exc.code not in {
            "checkout_unauthorized",
            "codex_token_refresh_failed",
            "access_token_missing",
        }:
            raise
        from regix.services.codex_login import CodexLoginError, relogin_account

        logger.info("[card-pay] %s 遇到 %s，尝试自动重登后重试", normalized, exc.code)
        try:
            relogin_account(
                normalized,
                proxy=effective_proxy,
                otp_timeout=otp_timeout,
                force_full_login=True,
                require_refresh_token=True,
            )
        except CodexLoginError as rel_exc:
            logger.warning("[card-pay] %s 自动重登失败: %s", normalized, rel_exc)
            raise exc from rel_exc
        refreshed_row = db.get_registered(normalized) or row
        result = _attempt(refreshed_row)

    # 出口信息回传前端（掩码 URL + 出口 IP；完整 URL 与密码绝不出后端）。
    if proxy_meta:
        result["proxy"] = {
            "source": proxy_meta.get("source") or "",
            "provider": proxy_meta.get("provider") or "",
            "exit_ip": proxy_meta.get("exit_ip") or "",
            "exit_country": proxy_meta.get("exit_country") or "",
            "masked": proxy_meta.get("masked") or mask_proxy_url(effective_proxy),
            "sticky": bool(proxy_meta.get("sticky")),
            "ttl": int(proxy_meta.get("ttl") or 0),
        }
    return result


def checkout_status_for_account(
    email: str,
    checkout_id: str,
    *,
    processor_entity: str = "",
    proxy: str = "",
    timeout_seconds: float = 30.0,
) -> dict[str, Any]:
    """3DS 后回查一个 checkout 的终态（前端轮询用）。

    代理解析顺序：显式传入 > **支付时登记的那条代理**（内存注册表）> 账号
    注册代理。回查必须走支付时的同一出口 —— 支付走生成的国家代理、回查
    却切回账号代理，等于流程中途换 IP。
    """
    from regix.services.payment_proxy import lookup_payment_proxy
    from regix.storage import facade as db

    normalized = str(email or "").strip().lower()
    if not normalized:
        raise CardPaymentError("email_missing")
    row = db.get_registered(normalized)
    if not row:
        raise CardPaymentError("account_not_found")
    extra = row.get("extra") if isinstance(row.get("extra"), dict) else {}
    effective_proxy = (
        str(proxy or "").strip()
        or lookup_payment_proxy(checkout_id)
        or str(extra.get("proxy") or "").strip()
    )
    token, _source = resolve_checkout_token(row, proxy=effective_proxy)
    if not token:
        raise CardPaymentError("access_token_missing")

    session = None
    try:
        # 回查轮询也走账号身份:这个号粘住的指纹(checkout 是它的)。
        from regix.services.fingerprint_ops import sticky_impersonate

        session = create_http_session(
            proxy=effective_proxy or None,
            impersonate=sticky_impersonate(str(row.get("email") or "")),
        )
        headers = card_checkout_headers(
            token,
            cookie_header=str(row.get("cookie_header") or ""),
            device_id=str(row.get("device_id") or ""),
        )
        detail = checkout_detail(
            session, str(checkout_id or "").strip(),
            processor_entity=processor_entity.strip() or "openai_llc",
            headers=headers, timeout_seconds=timeout_seconds,
        )
    finally:
        if session is not None:
            try:
                session.close()
            except Exception:  # noqa: BLE001
                pass
    state_status = str(deep_find(detail, {"status", "checkout_status"}) or "").lower()
    return {
        "ok": state_status in {"complete", "completed", "paid", "succeeded"},
        "status": state_status or "unknown",
        "checkout_id": str(checkout_id or "").strip(),
        "amount": deep_find(detail, {"amount_due", "amount_total", "amount"}),
        "currency": deep_find(detail, {"currency"}),
    }
