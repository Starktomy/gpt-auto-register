"""Stripe ``payment_pages`` 直付腿 —— cs_live 会话（hosted 长链 / custom 分流）。

2026-12-01 逆向结论（controller-f7c2e76a / custom-checkout-4a0e2e07 /
实网验证，见 docs/PAYMENT_PAGES.md）：旧仓库传说的反自动化三件套只剩两件，
且全部可解：

  - ``init_checksum`` —— ``payment_pages/{cs}/init`` 响应里服务端发的
    （每会话不同，直接读）
  - ``rv_timestamp`` —— **纯 Python 可算**：loader 模块 49079 的三个盐
    （rvTs 固定串、rv = deploy build、sv = 第二盐）→ ``JSON.stringify`` →
    XOR(5)+base64 → ``encodeURIComponent`` → 95 字符可打印表位移 +11
  - ``js_checksum`` —— 当前部署的 confirm schema（fT/hT）里**已经删除**，
    不需要
  - mids = guid/muid/sid —— m.stripe.com/6（regix 已有实现）

confirm 形状（实网 402 验证，一路打到发卡侧）::

    confirmation_token + expected_amount + expected_payment_method_type=card
    + rv_timestamp + guid/muid/sid + return_url + consent[terms_of_service]
    + elements_session_client[...] + key + _stripe_version

⚠️ hosted 会话要求买家 email（``checkout_email_missing``）：email 必须烘进
ctoken 的 ``billing_details.email``，confirm 顶层与 ``customer_data`` 互斥。
"""

from __future__ import annotations

import base64
import logging
import re
import threading
import time
from typing import Any
from urllib.parse import quote, urlencode

from regix.services.payment import (
    STRIPE_API_VERSION,
    STRIPE_INIT_BASE,
    build_stripe_init_body,
    stripe_init_headers,
)
from regix.services.card_payment import CARD_UA, CardPaymentError, STRIPE_HEADERS, deep_find

logger = logging.getLogger(__name__)

LOADER_URL = "https://js.stripe.com/v3/"
# 模块 49079 的 rvTs 锚点（固定串，随部署漂移时需要重新逆向）。
_RVTS_ANCHOR = "2024-01-01 00:00:00 -0000"
_SALT_RE = re.compile(r'"([0-9a-f]{40,64})"')
# 盐缓存：loader 一次拉取几小时内复用（deploy 不频繁；TTL 到期重抓）。
_SALT_TTL = 3600.0
_salt_cache: dict[str, Any] = {}
_salt_lock = threading.Lock()
POLL_URL_BASE = "https://api.stripe.com/v1/payment_pages/"


def fetch_build_salts(session: Any, *, timeout: float = 20.0) -> dict[str, str]:
    """从 js.stripe.com/v3 loader 现抓 rv_timestamp 的三个原料。

    返回 ``{"rvts", "rv", "sv", "version"}``；rv 即当前 deploy build
    （与 deploy_status 的 deployedRevisions[0] 同值），sv 是第二构建盐。
    """
    now = time.monotonic()
    with _salt_lock:
        cached = _salt_cache.get("value")
        if cached and now - _salt_cache.get("ts", 0) < _SALT_TTL:
            return dict(cached)

    loader = session.get(LOADER_URL, timeout=timeout, headers={"Accept": "*/*"}).text or ""
    anchor = loader.find(f'"{_RVTS_ANCHOR}"')
    if anchor < 0:
        raise CardPaymentError(
            "stripe_salts_unavailable",
            detail="v3 loader 里找不到 rvTs 锚点，Stripe 构建结构变了，需重新逆向",
        )
    salts = _SALT_RE.findall(loader[anchor:anchor + 600])
    if len(salts) < 2:
        raise CardPaymentError("stripe_salts_unavailable", detail="loader 盐解析失败")
    value = {
        "rvts": _RVTS_ANCHOR,
        "rv": salts[0],
        "sv": salts[1],
        "version": salts[0][:10],
    }
    with _salt_lock:
        _salt_cache["value"] = dict(value)
        _salt_cache["ts"] = now
    logger.info("[payment-pages] build salts: rv=%s… version=%s", value["rv"][:16], value["version"])
    return value


def compute_rv_timestamp(salts: dict[str, str]) -> str:
    """rv_timestamp —— 对齐 loader 23950/49079 + chunk 的 P/k 函数。

    JSON.stringify({rvTs, rv, sv})（键序固定）→ 补空格到 3 的倍数 →
    逐字符 XOR(5) → base64 → JS encodeURIComponent → 95 字符表位移 +11。
    """

    def _encode(value: str) -> str:
        padded = value + " " * ((3 - len(value) % 3) % 3)
        xored = "".join(chr(5 ^ ord(ch)) for ch in padded).encode("latin-1")
        return quote(base64.b64encode(xored).decode(), safe="-_.!~*'()")

    def _shift(value: str) -> str:
        return "".join(chr((ord(ch) - 32 + 11) % 95 + 32) for ch in value)

    import json as _json

    payload = _json.dumps(
        {"rvTs": salts["rvts"], "rv": salts["rv"], "sv": salts["sv"]},
        separators=(",", ":"),
    )
    return _shift(_encode(payload))


def init_payment_page(
    session: Any,
    cs_id: str,
    pk: str,
    *,
    locale: str = "en",
    timeout: float = 30.0,
) -> dict[str, Any]:
    """POST ``/v1/payment_pages/{cs}/init`` —— 拿 init_checksum / total_summary。

    复用 payment.py 的 hosted 链接 init 形状（elements_session_client 的
    betas / referrer_host / is_aggregation_expected 与实网验证的 body 一致）。
    """
    url = f"{STRIPE_INIT_BASE}{quote(cs_id, safe='')}/init"
    response = session.post(
        url,
        headers=stripe_init_headers(pk),
        data=build_stripe_init_body(pk, locale=locale),
        timeout=timeout,
    )
    status = int(getattr(response, "status_code", 0) or 0)
    try:
        payload = response.json()
    except Exception:  # noqa: BLE001
        payload = {}
    if not 200 <= status < 300 or not isinstance(payload, dict):
        raise CardPaymentError(
            "payment_pages_init_failed", http_status=status or None,
        )
    if not payload.get("init_checksum"):
        # init_checksum 是 confirm 的硬依赖；没有它说明响应形状变了。
        raise CardPaymentError(
            "payment_pages_init_failed",
            http_status=status or None,
            detail="init 响应缺 init_checksum，Stripe 响应结构变了",
        )
    return payload


def confirm_payment_page(
    session: Any,
    cs_id: str,
    pk: str,
    ctoken: str,
    *,
    expected_amount: int,
    return_url: str,
    mids: dict[str, str],
    rv_timestamp: str,
    init_checksum: str,
    locale: str = "en",
    ua: str = CARD_UA,
    consent_terms_required: bool = False,
    timeout: float = 60.0,
) -> dict[str, Any]:
    """POST ``/v1/payment_pages/{cs}/confirm``（cs_live 直付，实网 402 验证）。

    Raises:
        CardPaymentError: ``stripe_card_declined``（带 decline_code）或
            ``payment_pages_confirm_failed``。
    """
    body: dict[str, Any] = {
        "confirmation_token": ctoken,
        "expected_amount": str(int(expected_amount)),
        "expected_payment_method_type": "card",
        "rv_timestamp": rv_timestamp,
        "guid": mids["guid"],
        "muid": mids["muid"],
        "sid": mids["sid"],
        "return_url": return_url,
        "key": pk,
        "_stripe_version": STRIPE_API_VERSION,
        "elements_session_client[session_id]": cs_id,
        "elements_session_client[elements_init_source]": "custom_checkout",
        "elements_session_client[referrer_host]": "chatgpt.com",
        "elements_session_client[is_aggregation_expected]": "false",
        "elements_session_client[client_betas][0]": "custom_checkout_server_updates_1",
        "elements_session_client[client_betas][1]": "custom_checkout_manual_approval_1",
        "elements_session_client[locale]": locale,
        "init_checksum": init_checksum,
    }
    if consent_terms_required:
        body["consent[terms_of_service]"] = "accepted"

    url = f"{POLL_URL_BASE}{quote(cs_id, safe='')}/confirm"
    # UA 跟账号身份走(由调用方传入),别让同一 session 上 Stripe 腿的 UA
    # 和 TLS 对不上。
    response = session.post(
        url, headers={**STRIPE_HEADERS, "User-Agent": ua},
        data=urlencode(body), timeout=timeout,
    )
    status = int(getattr(response, "status_code", 0) or 0)
    try:
        payload = response.json()
    except Exception:  # noqa: BLE001
        payload = {}
    if not isinstance(payload, dict):
        payload = {}

    if 200 <= status < 300:
        return payload

    error = payload.get("error") or {}
    code = str(error.get("code") or "")
    decline_code = str(error.get("decline_code") or "")
    if code == "card_declined" or decline_code:
        message = str(error.get("message") or "Your card was declined.")
        extra = " / ".join(part for part in (code, decline_code) if part)
        raise CardPaymentError(
            "stripe_card_declined",
            http_status=status,
            detail=f"{message} [{extra}]" if extra else message,
        )
    if code == "checkout_confirm_error":
        reason = str(
            (error.get("extra_fields") or {}).get("confirm_error_reason")
            or error.get("message") or ""
        )
        # checkout_email_missing 等：会话状态类错误，换会话没用，明说缺什么
        raise CardPaymentError(
            "payment_pages_confirm_rejected",
            http_status=status,
            detail=reason[:200],
        )
    raise CardPaymentError(
        "payment_pages_confirm_failed",
        http_status=status,
        detail=f"{code or 'HTTP ' + str(status)}: {str(error.get('message') or '')[:160]}",
    )


def hosted_confirm_status(payload: dict[str, Any]) -> tuple[str, str]:
    """从 confirm/poll 响应里取 (状态, 3DS 链接)。

    payment_pages 的成功响应形状没有公开文档，按内部流的同款 deep_find
    口径防御性解析；实网成功样本积累后可收紧。
    """
    status = str(
        deep_find(payload, {"status", "checkout_status", "payment_status"}) or ""
    ).lower()
    next_action = (
        payload.get("next_action")
        or deep_find(payload, {"next_action"})
        or {}
    )
    if not isinstance(next_action, dict):
        next_action = {}
    url = ""
    redirect = next_action.get("redirect_to_url")
    if isinstance(redirect, dict):
        url = str(redirect.get("url") or "")
    elif isinstance(next_action.get("url"), str):
        url = str(next_action["url"])
    return status, url
