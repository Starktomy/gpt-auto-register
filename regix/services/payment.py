"""ChatGPT Plus / Team payment-link generation.

Mirrors the three-step flow of the reference toolbox
(``1837620622/chatgpt-specimen-toolbox``):

  1. ``POST https://chatgpt.com/backend-api/payments/checkout``
     -> ``checkout_session_id`` + ``client_secret`` + ``publishable_key``
  2. ``POST https://api.stripe.com/v1/payment_pages/{cs_id}/init``
     -> ``stripe_hosted_url`` (carries the authoritative ``#fid`` fragment)
  3. rewrite the host ``checkout.stripe.com`` -> ``pay.openai.com``

Step 2 is the part that matters: in ``hosted`` mode OpenAI frequently returns a
URL without the ``#fid`` fragment, and a link built from ``client_secret``
alone then refuses to open. Asking Stripe directly is the only reliable way to
get the full long link.

The result is a *standalone* Stripe link that can be opened in a clean browser
(it does not depend on the ChatGPT session), plus the ChatGPT-internal wrapper
link for the account that owns the session.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import quote, urlencode, urlsplit, urlunsplit
from uuid import uuid4

from regix.fingerprint.generator import pick_impersonate
from regix.http.client import create_http_session
from regix.services.plan_check import normalize_access_token, token_claims

logger = logging.getLogger(__name__)

CHECKOUT_PATH = "/backend-api/payments/checkout"
CHECKOUT_URL = f"https://chatgpt.com{CHECKOUT_PATH}"
STRIPE_INIT_BASE = "https://api.stripe.com/v1/payment_pages/"

# Public Stripe live key that OpenAI ships inside its checkout bundle. Only used
# when the checkout response does not carry a publishable key of its own.
DEFAULT_STRIPE_PK = (
    "pk_live_51HOrSwC6h1nxGoI3lTAgRjYVrz4dU3fVOabyCcKR3pbEJguCVAlqCxdxCUvoRh1XWw"
    "RacViovU3kLKvpkjh7IqkW00iXQsjo3n"
)
# Must match the _stripe_version ChatGPT's own checkout sends, otherwise Stripe
# answers with an older client shape (and the hosted URL loses its fragment).
STRIPE_API_VERSION = (
    "2025-03-31.basil; checkout_server_update_beta=v1; checkout_manual_approval_preview=v1"
)
CANCEL_URL = "https://chatgpt.com/#pricing"

PLAN_GO = "chatgptgoplan"
PLAN_PLUS = "chatgptplusplan"
PLAN_PRO_LITE = "chatgptproliteplan"
PLAN_PRO = "chatgptproplan"
PLAN_PRO_MAX = "chatgptpromaxplan"
PLAN_TEAM = "chatgptteamplan"

PLAN_NAME_MAP: dict[str, str] = {
    "go": PLAN_GO,
    "plus": PLAN_PLUS,
    "pro_lite": PLAN_PRO_LITE,
    "pro": PLAN_PRO,
    "pro_max": PLAN_PRO_MAX,
    "team": PLAN_TEAM,
}

# jinmo v61 首月免费活动限制地区（KR/JP/DE 不支持首月免费）
FREE_TRIAL_UNSUPPORTED_COUNTRIES = frozenset({"KR", "JP", "DE"})

# 2026-12-01 实测自 aitools.jinmotech.com /api/price-reference（v61 live）
_JINMO_PRICE_REF_URL = "https://aitools.jinmotech.com/api/price-reference"
_PRICE_REF_TTL = 1800.0  # 30 分钟缓存
_price_ref_cache: dict[str, tuple[float, dict]] = {}
_price_ref_lock = threading.Lock()

# 2026-12-01 实测自 aitools.jinmotech.com /api/price-reference（官方上游
# 的 Team 月付矩阵）：OpenAI checkout 接受的 billing_details.country 远多
# 于精选预设 —— 链接模式与卡直付都可直接使用这套 94 国矩阵。
# 行结构: (国家, 币种, 每席月价[主货币单位，如 USD 25、EGP 1150、JPY 3850], 税是否含在价内)
BILLING_COUNTRY_MATRIX: tuple[tuple[str, str, float, bool], ...] = (
    ("EG", "EGP", 1150, False), ("PH", "PHP", 1450, False), ("TH", "THB", 780, False),
    ("TZ", "TZS", 64800, False), ("NG", "NGN", 33600, False), ("ZA", "ZAR", 400, False),
    ("SE", "SEK", 220, False), ("GB", "GBP", 18, False), ("CA", "CAD", 34, False),
    ("US", "USD", 25, False), ("SG", "SGD", 32, False), ("FR", "EUR", 21.67, False),
    ("CI", "USD", 25, False), ("ET", "USD", 25, False), ("GH", "USD", 25, False),
    ("KE", "USD", 25, False), ("MU", "USD", 25, False), ("UG", "USD", 25, False),
    ("IN", "INR", 2250, False), ("ID", "IDR", 421000, False), ("VN", "VND", 649000, False),
    ("MY", "MYR", 97, False), ("PK", "PKR", 7000, False), ("JP", "JPY", 3850, False),
    ("KR", "KRW", 36100, False), ("TW", "TWD", 790, False), ("KZ", "KZT", 12300, False),
    ("AU", "AUD", 35, False), ("NZ", "NZD", 41, False), ("DE", "EUR", 21.85, False),
    ("IT", "EUR", 21.31, False), ("ES", "EUR", 21.49, False), ("NL", "EUR", 21.49, False),
    ("IE", "EUR", 21.14, False), ("AT", "EUR", 21.67, False), ("BE", "EUR", 21.49, False),
    ("PT", "EUR", 21.14, False), ("FI", "EUR", 20.72, False), ("GR", "EUR", 20.97, False),
    ("HR", "EUR", 20.8, False), ("EE", "EUR", 20.97, False), ("BG", "EUR", 21.67, False),
    ("RS", "EUR", 25.2, True), ("SK", "EUR", 21.14, False), ("SI", "EUR", 21.31, False),
    ("LT", "EUR", 21.49, False), ("LV", "EUR", 21.49, False), ("LU", "EUR", 22.22, False),
    ("CY", "EUR", 21.85, False), ("MT", "EUR", 22.03, False), ("IS", "EUR", 21, False),
    ("ME", "EUR", 25.41, True), ("NO", "NOK", 240, False), ("DK", "DKK", 160, False),
    ("CH", "CHF", 20.54, True), ("PL", "PLN", 89, False), ("CZ", "CZK", 510, False),
    ("RO", "RON", 110, False), ("HU", "HUF", 7950, False), ("AE", "AED", 92, False),
    ("SA", "SAR", 94, False), ("QA", "QAR", 91, False), ("IL", "ILS", 78, False),
    ("BR", "BRL", 130, False), ("MX", "MXN", 430, False), ("CL", "CLP", 21600, False),
    ("CO", "COP", 91400, False), ("PE", "PEN", 99.12, True), ("TR", "USD", 25, False),
    ("AR", "USD", 25, False), ("UA", "USD", 25, False), ("GE", "USD", 25, False),
    ("AM", "USD", 25, False), ("AZ", "USD", 25, False), ("UZ", "USD", 25, False),
    ("KW", "USD", 25, False), ("BH", "USD", 25, False), ("OM", "USD", 25, False),
    ("JO", "USD", 25, False), ("BD", "USD", 25, False), ("KH", "USD", 25, False),
    ("LK", "USD", 25, False), ("NP", "USD", 25, False), ("MM", "USD", 25, False),
    ("LA", "USD", 25, False), ("MN", "USD", 25, False), ("UY", "USD", 25, False),
    ("EC", "USD", 25, False), ("CR", "USD", 25, False), ("PA", "USD", 25, False),
    ("SR", "USD", 25, False), ("MA", "USD", 25, False), ("DZ", "USD", 25, False),
    ("TN", "USD", 25, False),
)

# 国家中文名（同步自 jinmo /api/countries 证据）
_BILLING_COUNTRY_NAMES_CN: dict[str, str] = {
    "EG": "埃及", "PH": "菲律宾", "TH": "泰国", "TZ": "坦桑尼亚", "NG": "尼日利亚",
    "ZA": "南非", "SE": "瑞典", "GB": "英国", "CA": "加拿大", "US": "美国",
    "SG": "新加坡", "FR": "法国", "CI": "科特迪瓦", "ET": "埃塞俄比亚", "GH": "加纳",
    "KE": "肯尼亚", "MU": "毛里求斯", "UG": "乌干达", "IN": "印度", "ID": "印度尼西亚",
    "VN": "越南", "MY": "马来西亚", "PK": "巴基斯坦", "JP": "日本", "KR": "韩国",
    "TW": "中国台湾", "KZ": "哈萨克斯坦", "AU": "澳大利亚", "NZ": "新西兰", "DE": "德国",
    "IT": "意大利", "ES": "西班牙", "NL": "荷兰", "IE": "爱尔兰", "AT": "奥地利",
    "BE": "比利时", "PT": "葡萄牙", "FI": "芬兰", "GR": "希腊", "HR": "克罗地亚",
    "EE": "爱沙尼亚", "BG": "保加利亚", "RS": "塞尔维亚", "SK": "斯洛伐克", "SI": "斯洛文尼亚",
    "LT": "立陶宛", "LV": "拉脱维亚", "LU": "卢森堡", "CY": "塞浦路斯", "MT": "马耳他",
    "IS": "冰岛", "ME": "黑山", "NO": "挪威", "DK": "丹麦", "CH": "瑞士",
    "PL": "波兰", "CZ": "捷克", "RO": "罗马尼亚", "HU": "匈牙利", "AE": "阿联酋",
    "SA": "沙特阿拉伯", "QA": "卡塔尔", "IL": "以色列", "BR": "巴西", "MX": "墨西哥",
    "CL": "智利", "CO": "哥伦比亚", "PE": "秘鲁", "TR": "土耳其", "AR": "阿根廷",
    "UA": "乌克兰", "GE": "格鲁吉亚", "AM": "亚美尼亚", "AZ": "阿塞拜疆", "UZ": "乌兹别克斯坦",
    "KW": "科威特", "BH": "巴林", "OM": "阿曼", "JO": "约旦", "BD": "孟加拉国",
    "KH": "柬埔寨", "LK": "斯里兰卡", "NP": "尼泊尔", "MM": "缅甸", "LA": "老挝",
    "MN": "蒙古", "UY": "乌拉圭", "EC": "厄瓜多尔", "CR": "哥斯达黎加", "PA": "巴拿马",
    "SR": "苏里南", "MA": "摩洛哥", "DZ": "阿尔及利亚", "TN": "突尼斯",
}


def billing_countries() -> list[dict]:
    """上游接受的全部账单国家（country/name/currency/每席月价/含税标志）。"""
    return [
        {
            "country": country,
            "name": _BILLING_COUNTRY_NAMES_CN.get(country, country),
            "currency": currency,
            "unit_amount": unit,
            "tax_inclusive": tax_in,
        }
        for country, currency, unit, tax_in in BILLING_COUNTRY_MATRIX
    ]


def fetch_jinmo_price_reference(
    plan: str = "team",
    *,
    seats: int = 1,
    timeout_seconds: float = 8.0,
    force: bool = False,
) -> dict:
    """实时同步 aitools.jinmotech.com/api/price-reference（30 分钟缓存），失败回落本地 94 国矩阵。"""
    plan_key = normalize_plan(plan)
    cache_key = f"{plan_key}:{max(1, int(seats or 1))}"
    now = time.monotonic()
    if not force:
        with _price_ref_lock:
            cached = _price_ref_cache.get(cache_key)
            if cached and now - cached[0] < _PRICE_REF_TTL:
                return dict(cached[1])

    fallback_rows = [
        {
            "country": c,
            "name": _BILLING_COUNTRY_NAMES_CN.get(c, c),
            "currency": cur,
            "unit_amount": unit,
            "unit_usd": None,
            "unit_cny": None,
            "tax_inclusive": tax_in,
            "free_trial_unsupported": c in FREE_TRIAL_UNSUPPORTED_COUNTRIES,
        }
        for c, cur, unit, tax_in in BILLING_COUNTRY_MATRIX
    ]

    session = None
    try:
        session = create_http_session(proxy=None, impersonate=pick_impersonate("chrome", prefer="chrome150"))
        url = (
            f"{_JINMO_PRICE_REF_URL}?seats={max(1, int(seats or 1))}"
            f"&plan={quote(plan_key, safe='')}"
        )
        resp = session.get(url, timeout=timeout_seconds)
        if 200 <= int(resp.status_code) < 300:
            raw = json.loads(bytes(resp.content or b"").decode("utf-8", "ignore"))
            rows_in = raw.get("rows") if isinstance(raw, dict) else None
            if isinstance(rows_in, list) and rows_in:
                rows_out = []
                for item in rows_in:
                    if not isinstance(item, dict):
                        continue
                    code = str(item.get("country") or "").strip().upper()
                    cur = str(item.get("currency") or "").strip().upper()
                    if not code or not cur:
                        continue
                    rows_out.append({
                        "country": code,
                        "name": _BILLING_COUNTRY_NAMES_CN.get(code, code),
                        "currency": cur,
                        "unit_amount": item.get("unitAmount"),
                        "unit_usd": item.get("unitUsd"),
                        "unit_cny": item.get("unitCny"),
                        "tax_inclusive": str(item.get("taxTreatment") or "").lower() == "inclusive",
                        "free_trial_unsupported": code in FREE_TRIAL_UNSUPPORTED_COUNTRIES,
                    })
                if rows_out:
                    # 按折合美元价从低到高排序（与 jinmo 保持一致）
                    rows_out.sort(
                        key=lambda r: (
                            r["unit_usd"] is None,
                            float(r["unit_usd"]) if r["unit_usd"] is not None else 1e9,
                        )
                    )
                    result = {
                        "plan": plan_key,
                        "source": "jinmo_live",
                        "rate_date": str(raw.get("rateDate") or ""),
                        "rows": rows_out,
                    }
                    with _price_ref_lock:
                        _price_ref_cache[cache_key] = (now, result)
                    return dict(result)
    except Exception as exc:  # noqa: BLE001
        logger.debug("[payment] jinmo price-reference fallback (%s): %s", plan_key, exc)
    finally:
        if session is not None:
            try:
                session.close()
            except Exception:
                pass

    return {
        "plan": plan_key,
        "source": "builtin_matrix",
        "rate_date": "",
        "rows": fallback_rows,
    }


def normalize_promo_code(raw_value: str) -> str:
    """对齐 jinmo normalizePromoCode：支持直接填优惠码，或粘贴 chatgpt.com/p/xxx、?promoCode=xxx 链接。"""
    raw = str(raw_value or "").strip()
    if not raw:
        return ""
    lower = raw.lower()
    if lower.startswith(("http://", "https://", "//", "chatgpt.com/", "www.chatgpt.com/")):
        candidate = (
            f"https://{raw}"
            if lower.startswith(("chatgpt.com/", "www.chatgpt.com/"))
            else (f"https:{raw}" if raw.startswith("//") else raw)
        )
        parts = urlsplit(candidate)
        host = (parts.hostname or "").lower()
        if host not in {"chatgpt.com", "www.chatgpt.com"}:
            raise PaymentLinkError("promo_code_invalid", detail="优惠链接必须使用 chatgpt.com 官方域名")
        from urllib.parse import parse_qs, unquote

        qs = parse_qs(parts.query)
        for k, vals in qs.items():
            if k.lower() == "promocode" and vals:
                code = vals[0].strip().rstrip(" ,，.。;；、!！")
                if code:
                    return code
        m = re.match(r"^/p/([^/]+)/?$", parts.path or "")
        if m:
            code = unquote(m.group(1)).strip().rstrip(" ,，.。;；、!！")
            if code:
                return code
        raise PaymentLinkError("promo_code_invalid", detail="优惠链接中缺少 /p/ 路径或 promoCode 参数")
    return raw

_STRIPE_HOST = "checkout.stripe.com"
_OPENAI_HOST = "pay.openai.com"

# OpenAI validates billing_details.country against the country the request
# exits from, so a preset that does not match the exit IP is rejected with
# "Billing country must match request country". Knowing the exit country lets
# the UI warn before the request instead of after the failure.
_EXIT_COUNTRY_URL = "https://ipinfo.io/json"
_EXIT_COUNTRY_TTL = 600.0
_EXIT_COUNTRY_FAIL_TTL = 30.0
_exit_country_cache: dict[str, tuple[float, str]] = {}
_exit_country_lock = threading.Lock()

_SESSION_ID_RE = re.compile(r"(cs_(?:live|test)_[A-Za-z0-9]+)")
_ENTITY_RE = re.compile(r"/checkout/([^/]+)/cs_(?:live|test)_")

# Merchant entity used by OpenAI per billing country. The checkout response
# normally carries it, this is only the fallback for a response without it.
_IE_COUNTRIES = {
    "DE", "FR", "IT", "ES", "NL", "BE", "AT", "PT", "IE", "LU",
    "FI", "GR", "CY", "EE", "LV", "LT", "MT", "SK", "SI", "GB",
}


class PaymentLinkError(RuntimeError):
    """Payment-link generation failed.

    ``code`` is a stable machine-readable reason; ``http_status`` carries the
    upstream status when there was one.
    """

    def __init__(
        self,
        code: str,
        *,
        http_status: int | None = None,
        detail: str = "",
        exit_country: str = "",
    ) -> None:
        super().__init__(code)
        self.code = code
        self.http_status = http_status
        self.detail = detail
        # Filled in for checkout_country_mismatch: the country the request
        # actually exits from, which is what billing_details.country must match.
        self.exit_country = exit_country


@dataclass(frozen=True)
class PaymentProfile:
    """A country/currency pair that shapes the payment page."""

    id: str
    label: str
    country: str
    currency: str
    locale: str = "en"
    note: str = ""


# Payment-page presets. country/currency decide the locale, the currency and
# the payment methods Stripe offers on the page; the trial entitlement itself is
# decided by the exit IP of the request, not by these fields.
PAYMENT_PROFILES: tuple[PaymentProfile, ...] = (
    PaymentProfile("paypal_de", "PayPal · 德国", "DE", "EUR", "en", "欧元区常用 · 可能显示 PayPal"),
    PaymentProfile("paypal_fr", "PayPal · 法国", "FR", "EUR", "en", "欧元区备选 · 德区拒卡时可换"),
    PaymentProfile("paypal_it", "PayPal · 意大利", "IT", "EUR", "en", "欧元区备选"),
    PaymentProfile("paypal_es", "PayPal · 西班牙", "ES", "EUR", "en", "欧元区备选"),
    PaymentProfile("paypal_nl", "PayPal · 荷兰", "NL", "EUR", "en", "欧元区备选 · 可能含 iDEAL"),
    PaymentProfile("paypal_be", "PayPal · 比利时", "BE", "EUR", "en", "欧元区备选 · 可能含 Bancontact"),
    PaymentProfile("paypal_at", "PayPal · 奥地利", "AT", "EUR", "en", "欧元区备选 · 可能含 EPS"),
    PaymentProfile("paypal_pt", "PayPal · 葡萄牙", "PT", "EUR", "en", "欧元区备选 · 使用较少"),
    PaymentProfile("paypal_ie", "PayPal · 爱尔兰", "IE", "EUR", "en", "欧元区备选 · 英语界面较多"),
    PaymentProfile("direct_jp", "日区直绑 · JPY", "JP", "JPY", "ja", "日卡 / Wise 直绑（非 PayPal）"),
    PaymentProfile("gopay_id", "GoPay · 印尼", "ID", "IDR", "en", "印尼区 GoPay · 风控较严"),
    PaymentProfile("upi_in", "UPI · 印度", "IN", "INR", "en", "印度 UPI · INR · 需本地银行能力"),
    PaymentProfile("pix_br", "PIX · 巴西", "BR", "BRL", "pt-BR", "巴西 PIX · BRL · 需本地支付能力"),
    PaymentProfile("paypal_gb", "PayPal · 英国", "GB", "GBP", "en", "英镑区 · 有时显示 PayPal"),
    PaymentProfile("us_default", "美区 · USD", "US", "USD", "en", "OpenAI 默认区域 · 多为卡直付"),
)

_DEFAULT_PROFILE = PAYMENT_PROFILES[-1]


@dataclass(frozen=True)
class PaymentLink:
    """One generated checkout session and every link derived from it."""

    url: str
    urls: dict[str, str]
    plan: str
    plan_name: str
    country: str
    currency: str
    locale: str
    checkout_session_id: str = ""
    processor_entity: str = ""
    stripe_hosted: bool = False
    elapsed_ms: int = 0
    warnings: list[str] = field(default_factory=list)

    link_type: str = "long"  # "long" (hosted cs_live_) | "short" (custom oaics_ 1-seat)
    amount_due: int | None = None
    business_minimum_seats: int | None = None

    def to_dict(self) -> dict:
        return {
            "url": self.url,
            "urls": dict(self.urls),
            "plan": self.plan,
            "plan_name": self.plan_name,
            "country": self.country,
            "currency": self.currency,
            "locale": self.locale,
            "checkout_session_id": self.checkout_session_id,
            "processor_entity": self.processor_entity,
            "stripe_hosted": self.stripe_hosted,
            "elapsed_ms": self.elapsed_ms,
            "warnings": list(self.warnings),
            "link_type": self.link_type,
            "amount_due": self.amount_due,
            "business_minimum_seats": self.business_minimum_seats,
        }


# ─────────────────────────── pure helpers ───────────────────────────


def normalize_plan(plan: str) -> str:
    """Map a user-facing plan name onto ``go`` / ``plus`` / ``pro_lite`` / ``pro`` / ``pro_max`` / ``team``."""
    value = str(plan or "").strip().lower().replace("-", "_").replace(" ", "_")
    if value in {"team", "business", "chatgptteamplan", "team_plan"}:
        return "team"
    if value in {"go", "chatgptgoplan"}:
        return "go"
    if value in {"pro_lite", "pro100", "pro_100", "chatgptproliteplan"}:
        return "pro_lite"
    if value in {"pro", "pro200", "pro_200", "chatgptproplan"}:
        return "pro"
    if value in {"pro_max", "pro500", "pro_500", "chatgptpromaxplan"}:
        return "pro_max"
    return "plus"


def resolve_profile(
    *,
    profile: str = "",
    country: str = "",
    currency: str = "",
    locale: str = "",
) -> PaymentProfile:
    """Pick the country/currency pair for the payment page.

    An explicit ``country`` wins over a profile id; a profile id fills in
    whatever the caller did not specify. Everything unknown falls back to the
    US default, which is OpenAI's own default region.
    """
    selected: PaymentProfile | None = None
    wanted = str(profile or "").strip().lower()
    if wanted:
        for item in PAYMENT_PROFILES:
            if item.id == wanted:
                selected = item
                break
        if selected is None:
            raise PaymentLinkError("payment_profile_unknown", detail=wanted)
    country_value = str(country or "").strip().upper()
    currency_value = str(currency or "").strip().upper()
    if country_value or currency_value:
        base = selected or _DEFAULT_PROFILE
        return PaymentProfile(
            id=base.id,
            label=base.label,
            country=country_value or base.country,
            currency=currency_value or base.currency,
            locale=(str(locale).strip() or base.locale),
            note=base.note,
        )
    base = selected or _DEFAULT_PROFILE
    if locale:
        return PaymentProfile(
            id=base.id,
            label=base.label,
            country=base.country,
            currency=base.currency,
            locale=str(locale).strip(),
            note=base.note,
        )
    return base


def build_checkout_body(
    plan: str,
    country: str,
    currency: str,
    *,
    workspace_name: str = "",
    interval: str = "month",
    seats: int = 2,
    promo_code: str = "",
    promo_campaign_id: str = "",
) -> dict:
    """Build the ``/backend-api/payments/checkout`` request body.

    Field list is exact on purpose. ``success_url``, ``entry_point``,
    ``promo_campaign``, ``locale`` and ``check_card_proxy`` must NOT be sent:
    the first three make the Stripe session behave oddly (the long link stops
    opening), ``locale`` follows the browser, and ``check_card_proxy`` is a
    retired API field. Letting ChatGPT decide the success URL keeps the
    PayPal return path inside chatgpt.com.
    """
    plan_key = normalize_plan(plan)
    body: dict[str, Any] = {
        "plan_name": PLAN_NAME_MAP.get(plan_key, PLAN_PLUS),
        "checkout_ui_mode": "hosted",
        "billing_details": {
            "country": str(country or "").strip().upper(),
            "currency": str(currency or "").strip().upper(),
        },
        "cancel_url": CANCEL_URL,
    }
    if plan_key == "team":
        body["team_plan_data"] = {
            "workspace_name": str(workspace_name or "").strip() or "我的工作区",
            "price_interval": "year" if str(interval).strip().lower() == "year" else "month",
            "seat_quantity": max(1, int(seats or 2)),
        }
    # 两种优惠是**不同字段**：
    #   promo_code      自定义优惠码（支持粘贴 chatgpt.com/p/xxx 或 ?promoCode=xxx 链接）
    #   promo_campaign  官方试用活动 id（例如 plus-1-month-free），走对象结构
    campaign = str(promo_campaign_id or "").strip()
    if campaign:
        body["promo_campaign"] = {
            "promo_campaign_id": campaign,
            "is_coupon_from_query_param": False,
        }
    promo = normalize_promo_code(promo_code)
    if promo:
        body["promo_code"] = promo
    return body


def build_stripe_init_body(
    publishable_key: str,
    locale: str = "en",
    timezone_name: str = "Asia/Shanghai",
    stripe_js_id: str = "",
) -> str:
    """Build the ``payment_pages/{id}/init`` form body.

    These are the fields ChatGPT's own checkout sends to Stripe; Stripe rejects
    the init call (or answers without a hosted URL) when the betas /
    elements options are missing.
    """
    params = {
        "browser_locale": "en-US",
        "browser_timezone": timezone_name or "Asia/Shanghai",
        "elements_session_client[client_betas][0]": "custom_checkout_server_updates_1",
        "elements_session_client[client_betas][1]": "custom_checkout_manual_approval_1",
        "elements_session_client[elements_init_source]": "custom_checkout",
        "elements_session_client[referrer_host]": "chatgpt.com",
        "elements_session_client[stripe_js_id]": stripe_js_id or str(uuid4()),
        "elements_session_client[locale]": str(locale or "en").strip() or "en",
        "elements_session_client[is_aggregation_expected]": "false",
        "elements_options_client[saved_payment_method][enable_save]": "auto",
        "elements_options_client[saved_payment_method][enable_redisplay]": "auto",
        "key": str(publishable_key or ""),
        "_stripe_version": STRIPE_API_VERSION,
    }
    return urlencode(params)


def fragment_from_client_secret(client_secret: str, session_id: str) -> str:
    """Extract the ``#fragment`` that belongs to a checkout session.

    The client secret embeds the fragment after ``{session_id}_secret_``.
    """
    if not client_secret or not session_id:
        return ""
    marker = f"{session_id}_secret_"
    index = client_secret.find(marker)
    if index < 0:
        return ""
    fragment = client_secret[index + len(marker):]
    return f"#{fragment}" if fragment else ""


def extract_session_id(data: Any) -> str:
    """Read the checkout session id out of a checkout response."""
    if not isinstance(data, dict):
        return ""
    session_id = str(data.get("checkout_session_id") or "").strip()
    if session_id:
        return session_id
    for key in ("checkout_url", "url", "openai_checkout_url"):
        value = data.get(key)
        if isinstance(value, str) and value:
            match = _SESSION_ID_RE.search(value)
            if match:
                return match.group(1)
    return ""


def extract_entity_from_url(url: str) -> str:
    """Read ``openai_ie`` / ``openai_llc`` out of a checkout URL."""
    if not url:
        return ""
    match = _ENTITY_RE.search(str(url))
    return match.group(1) if match else ""


def infer_merchant_path(country: str) -> str:
    """Fallback merchant entity for a billing country."""
    code = str(country or "").strip().upper()
    return "openai_ie" if code in _IE_COUNTRIES else "openai_llc"


def rewrite_host(url: str, host: str) -> str:
    """Swap the host of a URL, keeping path, query and fragment intact.

    The fragment (``#fid=...``) is the part that makes the long link work, so
    it must survive the rewrite untouched.
    """
    if not url or not host:
        return url or ""
    try:
        parts = urlsplit(str(url))
    except ValueError:
        return str(url)
    if not parts.scheme or not parts.netloc:
        return str(url)
    netloc = parts.netloc.rsplit("@", 1)[-1]
    port = ""
    if ":" in netloc:
        netloc, _, port_value = netloc.partition(":")
        port = f":{port_value}"
    return urlunsplit((parts.scheme, f"{host}{port}", parts.path, parts.query, parts.fragment))


def build_payment_urls(
    data: Any,
    country: str = "US",
    hosted_url: str = "",
) -> dict:
    """Derive every usable link from a checkout (and optional Stripe) response.

    ``hosted_url`` is the URL Stripe returned from ``payment_pages/init``. It
    wins over the URL inside the OpenAI response because it carries the
    authoritative ``#fid`` fragment.
    """
    payload = data if isinstance(data, dict) else {}
    session_id = extract_session_id(payload)
    entity = (
        str(payload.get("processor_entity") or "").strip()
        or extract_entity_from_url(str(payload.get("url") or ""))
        or extract_entity_from_url(str(payload.get("checkout_url") or ""))
        or infer_merchant_path(country)
    )

    source = str(hosted_url or "").strip()
    if not source:
        for key in ("url", "checkout_url", "openai_checkout_url"):
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                source = value.strip()
                break

    external = ""
    if source:
        external = rewrite_host(source, _OPENAI_HOST)
    if not external and session_id:
        fragment = fragment_from_client_secret(str(payload.get("client_secret") or ""), session_id)
        if fragment:
            external = rewrite_host(f"https://{_STRIPE_HOST}/c/pay/{session_id}{fragment}", _OPENAI_HOST)

    stripe_mirror = rewrite_host(external, _STRIPE_HOST) if external else ""
    internal = ""
    if session_id:
        internal = f"https://chatgpt.com/checkout/{entity}/{session_id}" if entity else (
            f"https://chatgpt.com/checkout/{session_id}"
        )

    return {
        "openai": external,
        "stripe": stripe_mirror,
        "external": external,
        "internal": internal,
        "checkout_session_id": session_id,
        "processor_entity": entity,
    }


# ─────────────────────────── HTTP layer ───────────────────────────


def checkout_headers(
    access_token: str,
    *,
    cookie_header: str = "",
    device_id: str = "",
    accept_language: str = "en-US,en;q=0.9",
) -> dict[str, str]:
    """Headers for the chatgpt.com checkout call."""
    token = normalize_access_token(access_token)
    claims = token_claims(token)
    headers = {
        "accept": "application/json",
        "content-type": "application/json",
        "authorization": f"Bearer {token}",
        "accept-language": accept_language or "en-US,en;q=0.9",
        "oai-device-id": str(device_id or uuid4()),
        "origin": "https://chatgpt.com",
        "referer": "https://chatgpt.com/",
        "x-openai-target-path": CHECKOUT_PATH,
        "x-openai-target-route": CHECKOUT_PATH,
    }
    if claims.account_id:
        headers["chatgpt-account-id"] = claims.account_id
    cookies = str(cookie_header or "").strip()
    if cookies:
        headers["cookie"] = cookies
    return headers


def stripe_init_headers(publishable_key: str, user_agent: str = "") -> dict[str, str]:
    """Headers for the Stripe ``payment_pages/init`` call.

    No ``Origin`` header: Stripe treats a browser origin it cannot match as
    cross-site and rejects the init call.
    """
    headers = {
        "accept": "application/json",
        "authorization": f"Bearer {publishable_key}",
        "content-type": "application/x-www-form-urlencoded",
    }
    if user_agent:
        headers["user-agent"] = user_agent
    return headers


def _decode_json(content: bytes | str) -> Any:
    try:
        return json.loads(content)
    except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError):
        return None


def _classify_checkout_error(detail: str, status: int) -> str:
    """Turn OpenAI's checkout error text into a stable error code.

    Two of the failures are worth telling apart because they need different
    fixes: a risk block is about the account/exit IP, a country mismatch is
    about the chosen payment preset.
    """
    lowered = str(detail or "").lower()
    if "billing country must match" in lowered:
        return "checkout_country_mismatch"
    if "unusual activity" in lowered:
        return "checkout_risk_blocked"
    if status == 429:
        return "checkout_rate_limited"
    return "checkout_http_failed"


def _looks_like_proxy_failure(exc: Exception) -> bool:
    """True when the request never reached OpenAI because the proxy is gone.

    Short-lived sticky proxies expire; the old entry stays in
    ``registered.extra.proxy`` and every later request dies with
    ``curl: (97) cannot complete SOCKS5 connection``. That is a proxy problem,
    not an account problem, so it gets its own error code.
    """
    text = f"{type(exc).__name__}: {exc}".lower()
    markers = (
        "curl: (97)", "cannot complete socks", "proxyerror",
        "proxy connect", "failed to perform",
    )
    return any(marker in text for marker in markers)


def detect_exit_country(proxy: str = "", timeout_seconds: float = 8.0) -> str:
    """Best-effort country of the IP this host exits from.

    Empty string when the lookup fails - it is only a hint, never a hard
    requirement. The result is cached per proxy for ten minutes so opening
    the dialog repeatedly does not hammer the geo endpoint.
    """
    key = str(proxy or "")
    now = time.monotonic()
    with _exit_country_lock:
        cached = _exit_country_cache.get(key)
        if cached:
            ttl = _EXIT_COUNTRY_TTL if cached[1] else _EXIT_COUNTRY_FAIL_TTL
            if now - cached[0] < ttl:
                return cached[1]

    country = ""
    session = None
    try:
        session = create_http_session(proxy=proxy or None, impersonate=pick_impersonate("chrome", prefer="chrome150"))
        response = session.get(_EXIT_COUNTRY_URL, timeout=timeout_seconds)
        if 200 <= int(response.status_code) < 300:
            payload = json.loads(bytes(response.content or b"").decode("utf-8", "ignore"))
            if isinstance(payload, dict):
                country = str(payload.get("country") or "").strip().upper()
    except Exception:
        country = ""
    finally:
        if session is not None:
            try:
                session.close()
            except Exception:
                pass

    # 回收过期项：这是个按代理名 key 的常驻缓存，长期跑 + 大量短效粘性代理
    # 时不回收会无界增长（每项只是时间戳+国家码，但架不住键多）。
    with _exit_country_lock:
        if len(_exit_country_cache) > 256:
            for cache_key, entry in list(_exit_country_cache.items()):
                ttl = _EXIT_COUNTRY_TTL if entry[1] else _EXIT_COUNTRY_FAIL_TTL
                if now - entry[0] >= ttl:
                    _exit_country_cache.pop(cache_key, None)
        _exit_country_cache[key] = (now, country)
    return country


def _post_checkout(
    session: Any,
    body: dict,
    headers: dict[str, str],
    timeout_seconds: float,
) -> dict:
    response = session.post(
        CHECKOUT_URL,
        headers=headers,
        data=json.dumps(body, ensure_ascii=False),
        timeout=timeout_seconds,
        allow_redirects=False,
    )
    status = int(response.status_code)
    content = bytes(response.content or b"")
    if status in {401, 403}:
        # 401 细分（2026-12-07）：「Could not parse your authentication token」
        # 是 AT 过期/不可用的特征（session 死没死看这个，不看 /api/auth/session
        # 的 200）。报 checkout_token_expired，前端才知道该重登而不是换 IP。
        detail = content.decode("utf-8", errors="ignore")[:200]
        if status == 401 and "could not parse" in detail.lower():
            raise PaymentLinkError("checkout_token_expired", http_status=status, detail=detail)
        raise PaymentLinkError(
            "checkout_unauthorized" if status == 401 else "checkout_forbidden",
            http_status=status,
        )
    if not 200 <= status < 300:
        detail = content.decode("utf-8", errors="ignore")[:200]
        raise PaymentLinkError(
            _classify_checkout_error(detail, status),
            http_status=status,
            detail=detail,
        )
    payload = _decode_json(content)
    if not isinstance(payload, dict):
        raise PaymentLinkError("checkout_response_invalid", http_status=status)
    return payload


def _post_stripe_init(
    session: Any,
    session_id: str,
    publishable_key: str,
    locale: str,
    timeout_seconds: float,
) -> dict:
    url = f"{STRIPE_INIT_BASE}{quote(session_id, safe='')}/init"
    body = build_stripe_init_body(publishable_key, locale=locale)
    response = session.post(
        url,
        headers=stripe_init_headers(publishable_key),
        data=body,
        timeout=timeout_seconds,
        allow_redirects=False,
    )
    status = int(response.status_code)
    content = bytes(response.content or b"")
    if not 200 <= status < 300:
        raise PaymentLinkError(
            "stripe_init_http_failed",
            http_status=status,
            detail=content.decode("utf-8", errors="ignore")[:200],
        )
    payload = _decode_json(content)
    if not isinstance(payload, dict):
        raise PaymentLinkError("stripe_init_response_invalid", http_status=status)
    return payload


def generate_payment_link(
    access_token: str,
    *,
    cookie_header: str = "",
    device_id: str = "",
    proxy: str = "",
    impersonate: str = "",
    plan: str = "plus",
    profile: str = "",
    country: str = "",
    currency: str = "",
    locale: str = "",
    workspace_name: str = "",
    interval: str = "month",
    seats: int = 2,
    promo_code: str = "",
    promo_campaign_id: str = "",
    timeout_seconds: float = 20.0,
    session_factory: Callable[[], Any] | None = None,
) -> PaymentLink:
    """Create a checkout session and return every link that belongs to it.

    Raises :class:`PaymentLinkError` when the checkout itself fails. A failing
    Stripe init call is *not* fatal: the link degrades to the URL OpenAI
    returned (or one rebuilt from the client secret) and the reason is reported
    through ``warnings``.
    """
    token = normalize_access_token(access_token)
    if not token:
        raise PaymentLinkError("access_token_missing")

    resolved = resolve_profile(profile=profile, country=country, currency=currency, locale=locale)
    body = build_checkout_body(
        plan,
        resolved.country,
        resolved.currency,
        workspace_name=workspace_name,
        interval=interval,
        seats=seats,
        promo_code=promo_code,
        promo_campaign_id=promo_campaign_id,
    )
    plan_key = normalize_plan(plan)

    started = time.monotonic()
    session = None
    warnings: list[str] = []
    try:
        session = (
            session_factory()
            if session_factory is not None
            else create_http_session(
                # checkout 是对既有账号的操作:走账号粘住的指纹
                # (Safari 号支付也是 Safari),没有回退 chrome150。
                proxy=proxy or None,
                impersonate=impersonate or pick_impersonate("chrome", prefer="chrome150"),
            )
        )
        try:
            headers = checkout_headers(
                token,
                cookie_header=cookie_header,
                device_id=device_id,
            )
            # Sentinel 是 checkout 的真闸门（2026-12-07 实测：web session AT 不带
            # sentinel → 400 unusual activity,带上 → 200）。铸造失败不致命：
            # Codex AT 不带也能过,web AT 会吃 400 —— 日志留痕,让上层报错自己说话。
            try:
                from regix.services.card_payment import _mint_checkout_sentinel

                headers["OpenAI-Sentinel-Token"] = _mint_checkout_sentinel(
                    session, headers["oai-device-id"]
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("[payment] sentinel 铸造失败（继续用无 sentinel 的头）: %s", exc)
                warnings.append("sentinel_mint_failed")

            payload = _post_checkout(
                session,
                body,
                headers,
                timeout_seconds,
            )
        except PaymentLinkError:
            raise
        except Exception as exc:  # noqa: BLE001
            if _looks_like_proxy_failure(exc):
                raise PaymentLinkError("proxy_unavailable", detail=str(exc)[:200]) from exc
            raise

        session_id = extract_session_id(payload)
        if not session_id:
            raise PaymentLinkError("checkout_no_session")

        publishable_key = str(payload.get("publishable_key") or "").strip() or DEFAULT_STRIPE_PK
        hosted_url = ""
        try:
            stripe_payload = _post_stripe_init(
                session,
                session_id,
                publishable_key,
                resolved.locale,
                timeout_seconds,
            )
            for key in ("stripe_hosted_url", "hosted_url", "url"):
                value = stripe_payload.get(key)
                if isinstance(value, str) and value.strip():
                    hosted_url = value.strip()
                    break
            if not hosted_url:
                warnings.append("stripe_init_no_hosted_url")
        except PaymentLinkError as exc:
            warnings.append(f"stripe_init_failed:{exc.code}")
            logger.info("[payment] stripe init failed code=%s http=%s", exc.code, exc.http_status)

        urls = build_payment_urls(payload, resolved.country, hosted_url=hosted_url)
        url = urls.get("openai") or urls.get("internal") or ""
        if not url:
            raise PaymentLinkError("checkout_no_url")
        return PaymentLink(
            url=url,
            urls=urls,
            plan=plan_key,
            plan_name=body["plan_name"],
            country=resolved.country,
            currency=resolved.currency,
            locale=resolved.locale,
            checkout_session_id=session_id,
            processor_entity=urls.get("processor_entity", ""),
            stripe_hosted=bool(hosted_url),
            elapsed_ms=int((time.monotonic() - started) * 1000),
            warnings=warnings,
        )
    except PaymentLinkError as exc:
        if exc.code == "checkout_country_mismatch" and not exc.exit_country:
            exc.exit_country = detect_exit_country(proxy)
        raise
    finally:
        if session is not None:
            try:
                session.close()
            except Exception:
                pass


def resolve_checkout_token(row: dict, *, proxy: str = "") -> tuple[str, str]:
    """Pick the access token the checkout endpoint accepts.

    2026-12-07 实测（free 号、US 出口、``/backend-api/payments/checkout``）::

        无 Bearer                     → 401 Access token is missing
        任何 AT + 无 sentinel          → 400 unusual activity
        session 现换的 web AT(未过期) + sentinel → 200
        Codex AT(±sentinel)           → 200
        session AT 已过期             → 401 "Could not parse your authentication token"

    两条定稿结论：
      1. **sentinel 是必需的参数**（缺它必 400 风控），token 口味是次要的；
      2. **session 健康的号不需要 Codex token** —— session 现换的 AT 就够。
         但 ``/api/auth/session`` 回 200 ≠ session 活着：实测两个号回 200，
         AT 却是一個月前签发、exp 已过 → 401。所以必须校验 exp。

    取 token 的优先级：
      ① session 现换 AT（exp 未过）→ 不烧 RT
      ② Codex refresh（token_ops，轮换落库）→ session 死了/没存过时的唯一路径
      ③ 库存 access_token → 最后尝试（可能也过期，报错由调用方归因）

    Returns ``(access_token, source)`` where source is ``session`` /
    ``codex_refresh`` / ``codex_refresh_failed``.
    """
    email = str((row or {}).get("email") or "")

    # ① session 现换（带 exp 校验）
    try:
        from regix.services.codex_login import fresh_session_access_token

        fresh_web = fresh_session_access_token(email, proxy=proxy)
        if fresh_web:
            return fresh_web, "session"
    except Exception as exc:  # noqa: BLE001 - session 档挂了不致命，退下一档
        logger.warning("[payment] session 换新 web AT 失败，退到 Codex 档: %s", exc)

    stored = str((row or {}).get("access_token") or "").strip()
    refresh = str((row or {}).get("refresh_token") or "").strip()
    if refresh:
        try:
            # 刷新 + 轮换落库统一走 token_ops（落库失败不抛，号先活，日志可见）
            from regix.services.token_ops import refresh_and_store_tokens

            fresh = refresh_and_store_tokens(email, refresh, proxy=proxy)
            return str(fresh["access_token"]), "codex_refresh"
        except Exception as exc:  # noqa: BLE001 - fall back to the stored token
            logger.warning("[payment] Codex token 刷新失败，改用库里的 access_token: %s", exc)
            return stored, "codex_refresh_failed"
    return stored, "session"


def generate_short_payment_link(
    access_token: str,
    *,
    cookie_header: str = "",
    device_id: str = "",
    proxy: str = "",
    impersonate: str = "",
    plan: str = "team",
    profile: str = "",
    country: str = "",
    currency: str = "",
    locale: str = "",
    workspace_name: str = "MyTeam",
    interval: str = "month",
    seats: int = 1,
    promo_code: str = "",
    promo_campaign_id: str = "",
    max_seat_attempts: int = 5,
    seat_poll_delay: float = 1.2,
    timeout_seconds: float = 30.0,
    session_factory: Callable[[], Any] | None = None,
) -> PaymentLink:
    """生成 jinmo 同款「短链接」（custom checkout oaics_ + Team 1 席降席舞步）。

    流程（与 jinmo ``upstream_one_seat.py`` / ``card_payment.py`` 对齐）：
      - Team 1 席：POST /checkout（custom, 2 席, promo_code）→ GET detail 抽
        ``business_minimum_seats=1`` → POST /checkout/update 降 1 席（再带一次 promo_code）
      - Team ≥2 席或 Plus：直接 custom 建单并读 detail
    返回站内 ``chatgpt.com/checkout/{entity}/{oaics_id}`` 短链接以及 ``checkout_session_id``
    （可直接无缝带入卡直付的同会话重试框直接付款）。
    """
    from regix.services.card_payment import (
        CHECKOUT_API,
        CardPaymentError,
        _checkout_call,
        _session_expired,
        build_custom_checkout_body,
        build_update_one_seat_body,
        card_checkout_headers,
        checkout_detail,
        deep_find,
    )

    token = normalize_access_token(access_token)
    if not token:
        raise PaymentLinkError("access_token_missing")

    plan_key = normalize_plan(plan)
    plan_name = PLAN_NAME_MAP.get(plan_key, PLAN_PLUS)
    resolved = resolve_profile(profile=profile, country=country, currency=currency, locale=locale)
    promo = normalize_promo_code(promo_code)
    campaign = str(promo_campaign_id or "").strip()
    target_seats = max(1, int(seats or 1))
    interval_norm = "year" if str(interval or "").strip().lower() == "year" else "month"

    started = time.monotonic()
    session = None
    try:
        session = (
            session_factory()
            if session_factory is not None
            else create_http_session(
                # checkout 是对既有账号的操作:走账号粘住的指纹
                # (Safari 号支付也是 Safari),没有回退 chrome150。
                proxy=proxy or None,
                impersonate=impersonate or pick_impersonate("chrome", prefer="chrome150"),
            )
        )
        headers = card_checkout_headers(token, cookie_header=cookie_header, device_id=device_id)
        # Sentinel 是 checkout 的真闸门（2026-12-07 实测：web session AT 不带
        # sentinel → 400 unusual activity,带上 → 200）。铸造失败不致命：
        # Codex AT 不带也能过,web AT 会吃 400 —— 报错由 _checkout_call 自己抛。
        try:
            from regix.services.card_payment import _mint_checkout_sentinel

            headers["OpenAI-Sentinel-Token"] = _mint_checkout_sentinel(
                session, headers["oai-device-id"]
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("[payment] 短链 sentinel 铸造失败（继续用无 sentinel 的头）: %s", exc)
        body = build_custom_checkout_body(
            plan_name=plan_name,
            country=resolved.country,
            currency=resolved.currency,
            promo_code=promo,
            promo_campaign_id=campaign,
            workspace_name=workspace_name or "MyTeam",
            interval=interval_norm,
            seats=target_seats if target_seats >= 2 else 2,
        )

        checkout_id = ""
        processor_entity = "openai_llc"
        detail: dict[str, Any] = {}
        min_seats_seen: int | None = None

        try:
            if plan_key == "team" and target_seats == 1:
                created: dict[str, Any] = {}
                reached_one = False
                for _attempt in range(1, max(1, int(max_seat_attempts)) + 1):
                    body["purchase_attempt_id"] = str(uuid4())
                    created = _checkout_call(session, "POST", CHECKOUT_API, headers, body, timeout_seconds)
                    checkout_id = str(deep_find(created, {"checkout_session_id"}) or "")
                    if not checkout_id:
                        time.sleep(seat_poll_delay)
                        continue
                    processor_entity = str(
                        deep_find(created, {"processor_entity", "processorEntity"})
                        or infer_merchant_path(resolved.country)
                    )
                    detail = checkout_detail(
                        session, checkout_id,
                        processor_entity=processor_entity,
                        headers=headers,
                        timeout_seconds=timeout_seconds,
                    )
                    if _session_expired(detail):
                        raise PaymentLinkError(
                            "checkout_session_expired",
                            detail=f"会话已过期（id={checkout_id}）",
                        )
                    raw_min = deep_find(detail, {"business_minimum_seats", "businessMinimumSeats"})
                    try:
                        min_seats_seen = int(raw_min) if raw_min is not None else 2
                    except (TypeError, ValueError):
                        min_seats_seen = 2
                    if min_seats_seen == 1:
                        reached_one = True
                        break
                    time.sleep(seat_poll_delay)
                if not reached_one:
                    raise PaymentLinkError(
                        "min_seats_unreachable",
                        detail=f"{max_seat_attempts} 次尝试内 business_minimum_seats 未降到 1",
                    )
                update_body = build_update_one_seat_body(
                    created,
                    promo_code=promo,
                    processor_entity=processor_entity,
                    interval=interval_norm,
                )
                updated = _checkout_call(
                    session, "POST", f"{CHECKOUT_API}/update", headers, update_body, timeout_seconds
                )
                if isinstance(updated, dict) and updated.get("success") is False:
                    raise PaymentLinkError("checkout_update_failed")
                detail = checkout_detail(
                    session, checkout_id,
                    processor_entity=processor_entity,
                    headers=headers,
                    timeout_seconds=timeout_seconds,
                )
            else:
                created = _checkout_call(session, "POST", CHECKOUT_API, headers, body, timeout_seconds)
                checkout_id = str(deep_find(created, {"checkout_session_id"}) or "")
                if not checkout_id:
                    raise PaymentLinkError("checkout_no_session")
                processor_entity = str(
                    deep_find(created, {"processor_entity", "processorEntity"})
                    or infer_merchant_path(resolved.country)
                )
                detail = checkout_detail(
                    session, checkout_id,
                    processor_entity=processor_entity,
                    headers=headers,
                    timeout_seconds=timeout_seconds,
                )
                if _session_expired(detail):
                    raise PaymentLinkError(
                        "checkout_session_expired",
                        detail=f"会话已过期（id={checkout_id}）",
                    )
        except CardPaymentError as exc:
            raise PaymentLinkError(
                exc.code, http_status=exc.http_status, detail=exc.detail
            ) from exc
        except PaymentLinkError:
            raise
        except Exception as exc:  # noqa: BLE001
            if _looks_like_proxy_failure(exc):
                raise PaymentLinkError("proxy_unavailable", detail=str(exc)[:200]) from exc
            raise

        internal_url = f"https://chatgpt.com/checkout/{processor_entity}/{checkout_id}"
        direct_url = str(
            deep_find(detail, {"url", "checkout_url", "checkoutUrl"}) or internal_url
        ).strip()
        amount_due = deep_find(detail, {"amount_due", "amount_total", "amount"})
        amount_int = int(amount_due) if isinstance(amount_due, int) else None
        currency_found = str(deep_find(detail, {"currency"}) or resolved.currency).strip().upper()

        urls: dict[str, str] = {
            "short": internal_url,
            "internal": internal_url,
            "openai": direct_url if direct_url.startswith("https://pay.openai.com/") else "",
            "stripe": "",
            "checkout_session_id": checkout_id,
            "processor_entity": processor_entity,
        }
        # 若 OpenAI 分流给了 cs_live_ 会话，顺带把 pay.openai.com 长链也补齐
        warnings: list[str] = []
        stripe_hosted = False
        if checkout_id.startswith("cs_"):
            pk = str(
                deep_find(detail, {"publishable_key", "stripe_publishable_key"})
                or DEFAULT_STRIPE_PK
            )
            try:
                stripe_payload = _post_stripe_init(
                    session, checkout_id, pk, resolved.locale, timeout_seconds
                )
                hosted_url = ""
                for key in ("stripe_hosted_url", "hosted_url", "url"):
                    val = stripe_payload.get(key)
                    if isinstance(val, str) and val.strip():
                        hosted_url = val.strip()
                        break
                if hosted_url:
                    urls["stripe"] = hosted_url
                    urls["openai"] = rewrite_host(hosted_url, _OPENAI_HOST)
                    stripe_hosted = True
            except PaymentLinkError as exc:
                warnings.append(f"stripe_init_failed:{exc.code}")

        return PaymentLink(
            url=urls["openai"] or internal_url,
            urls=urls,
            plan=plan_key,
            plan_name=plan_name,
            country=resolved.country,
            currency=currency_found,
            locale=resolved.locale,
            checkout_session_id=checkout_id,
            processor_entity=processor_entity,
            stripe_hosted=stripe_hosted,
            elapsed_ms=int((time.monotonic() - started) * 1000),
            warnings=warnings,
            link_type="short",
            amount_due=amount_int,
            business_minimum_seats=min_seats_seen,
        )
    except PaymentLinkError as exc:
        if exc.code == "checkout_country_mismatch" and not exc.exit_country:
            exc.exit_country = detect_exit_country(proxy)
        raise
    finally:
        if session is not None:
            try:
                session.close()
            except Exception:
                pass


def generate_payment_link_for_account(
    email: str,
    *,
    plan: str = "plus",
    profile: str = "",
    country: str = "",
    currency: str = "",
    locale: str = "",
    workspace_name: str = "",
    interval: str = "month",
    seats: int = 2,
    promo_code: str = "",
    promo_campaign_id: str = "",
    proxy: str = "",
    link_type: str = "long",
    auto_proxy: bool = False,
    auto_relogin: bool = False,
    otp_timeout: int = 180,
    timeout_seconds: float = 20.0,
) -> PaymentLink:
    """Generate a long (hosted) or short (custom 1-seat) payment link for an account."""
    from regix.services.payment_proxy import PaymentProxyError, ensure_payment_proxy
    from regix.storage import facade as db

    normalized = str(email or "").strip().lower()
    if not normalized:
        raise PaymentLinkError("email_missing")
    row = db.get_registered(normalized)
    if not row:
        raise PaymentLinkError("account_not_found")

    extra = row.get("extra") if isinstance(row.get("extra"), dict) else {}
    effective_proxy = str(proxy or "").strip() or str(extra.get("proxy") or "").strip()

    resolved_preview = resolve_profile(
        profile=profile, country=country, currency=currency, locale=locale
    )
    if auto_proxy:
        try:
            proxy_meta = ensure_payment_proxy(
                resolved_preview.country,
                explicit_proxy=effective_proxy,
                log=lambda m: logger.info(m),
            )
            effective_proxy = proxy_meta["proxy"]
        except PaymentProxyError as exc:
            raise PaymentLinkError(
                "payment_proxy_unavailable", detail=exc.detail or exc.code
            ) from exc

    lt = str(link_type or "long").strip().lower()

    def _attempt(target_row: dict) -> PaymentLink:
        token, token_source = resolve_checkout_token(target_row, proxy=effective_proxy)
        # checkout 会话走这个号粘住的指纹(身份一致性,2026-12-12 审计)
        from regix.services.fingerprint_ops import sticky_impersonate

        account_impersonate = sticky_impersonate(normalized)
        if not token:
            raise PaymentLinkError("access_token_missing")
        try:
            if lt == "short":
                link = generate_short_payment_link(
                    token,
                    cookie_header=str(target_row.get("cookie_header") or ""),
                    device_id=str(target_row.get("device_id") or ""),
                    proxy=effective_proxy,
                    impersonate=account_impersonate,
                    plan=plan,
                    profile=profile,
                    country=country,
                    currency=currency,
                    locale=locale,
                    workspace_name=workspace_name or "MyTeam",
                    interval=interval,
                    seats=seats,
                    promo_code=promo_code,
                    promo_campaign_id=promo_campaign_id,
                    timeout_seconds=max(timeout_seconds, 30.0),
                )
            else:
                link = generate_payment_link(
                    token,
                    cookie_header=str(target_row.get("cookie_header") or ""),
                    device_id=str(target_row.get("device_id") or ""),
                    proxy=effective_proxy,
                    impersonate=account_impersonate,
                    plan=plan,
                    profile=profile,
                    country=country,
                    currency=currency,
                    locale=locale,
                    workspace_name=workspace_name,
                    interval=interval,
                    seats=seats,
                    promo_code=promo_code,
                    promo_campaign_id=promo_campaign_id,
                    timeout_seconds=timeout_seconds,
                )
        except PaymentLinkError as exc:
            # Codex 兜底刷新失败时用的库存 token 大概率也是死的 —— 把这类错从
            # 风控/401 里拆出来，前端才能提示「重登」。
            # session 源（exp 校验过的 web AT）是正常路径，它的错原样报：
            # risk_blocked 就是真风控，token_expired 就是 session 该重登。
            if token_source == "codex_refresh_failed" and exc.code in {
                "checkout_risk_blocked", "checkout_unauthorized", "checkout_token_expired",
            }:
                raise PaymentLinkError(
                    "codex_token_refresh_failed",
                    http_status=exc.http_status,
                    detail=exc.detail,
                ) from exc
            raise
        warnings = getattr(link, "warnings", None)
        if isinstance(warnings, list):
            warnings.append(f"token_source:{token_source}")
        return link

    try:
        return _attempt(row)
    except PaymentLinkError as exc:
        if not auto_relogin or exc.code not in {
            "checkout_unauthorized",
            "codex_token_refresh_failed",
            "access_token_missing",
        }:
            raise
        from regix.services.codex_login import CodexLoginError, relogin_account

        logger.info("[payment] %s 遇到 %s，尝试自动重登后重试", normalized, exc.code)
        try:
            relogin_account(
                normalized,
                proxy=effective_proxy,
                otp_timeout=otp_timeout,
                force_full_login=True,
                require_refresh_token=True,
            )
        except CodexLoginError as rel_exc:
            logger.warning("[payment] %s 自动重登失败: %s", normalized, rel_exc)
            raise exc from rel_exc
        refreshed_row = db.get_registered(normalized) or row
        return _attempt(refreshed_row)
