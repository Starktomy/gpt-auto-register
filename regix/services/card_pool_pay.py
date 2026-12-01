"""Card-pool backed protocol payment service.

Picks cards from the local SQLite ``card_pool`` table, supplies a fallback
US tax-free billing address when a card row does not carry one, executes the
existing pure-protocol ``pay_with_card_for_account`` chain, handles automatic
same-session card rotation on decline, and persists usage/decline telemetry
back to ``card_pool`` without ever exposing raw PAN/CVC outside backend memory.
"""

from __future__ import annotations

import logging
import random
from typing import Any, Optional

from regix.services.card_payment import CardPaymentError, pay_with_card_for_account
from regix.storage import facade as db

logger = logging.getLogger(__name__)

# 永久死卡错误特征（卡号失效 / 被盗 / 冻结 / 余额不足等）
_HARD_DEAD_MARKERS = (
    "expired_card",
    "incorrect_number",
    "invalid_number",
    "invalid_expiry",
    "invalid_cvc",
    "incorrect_cvc",
    "stolen_card",
    "lost_card",
    "pickup_card",
    "card_not_supported",
    "currency_not_supported",
    "do_not_try_again",
    "fraudulent",
    "insufficient_funds",
)

# 缺省免税州账单地址样例（对齐 jinmo AK/DE/MT/OR 免税州策略，仅在卡行无账单地址时兜底）
_FALLBACK_FIRST_NAMES = (
    "Alex", "Morgan", "Taylor", "Jordan", "Casey", "Cameron",
    "Avery", "Jamie", "Riley", "Sam", "Drew", "Quinn",
)
_FALLBACK_LAST_NAMES = (
    "Miller", "Foster", "Wilson", "Parker", "Bennett", "Morgan",
    "Reed", "Brooks", "Hayes", "Collins", "Stewart", "Bailey",
)
_FALLBACK_ADDRESSES = (
    {"line1": "1201 N Market St", "city": "Wilmington", "state": "DE", "postal_code": "19801", "country": "US"},
    {"line1": "800 SW 5th Ave", "city": "Portland", "state": "OR", "postal_code": "97204", "country": "US"},
    {"line1": "100 N Last Chance Gulch", "city": "Helena", "state": "MT", "postal_code": "59601", "country": "US"},
    {"line1": "510 L St", "city": "Anchorage", "state": "AK", "postal_code": "99501", "country": "US"},
)


def _is_hard_dead_decline(exc: CardPaymentError) -> bool:
    if exc.code != "stripe_card_declined":
        return False
    text = f"{exc.code} {exc.detail}".lower()
    return any(m in text for m in _HARD_DEAD_MARKERS)


def _build_effective_billing(
    card_billing: dict[str, Any],
    override_billing: Optional[dict[str, Any]],
    email: str,
    checkout_country: str,
) -> dict[str, Any]:
    merged: dict[str, str] = {}
    for key in ("name", "email", "line1", "line2", "city", "state", "postal_code", "country"):
        val = ""
        if override_billing and str(override_billing.get(key) or "").strip():
            val = str(override_billing.get(key) or "").strip()
        elif card_billing and str(card_billing.get(key) or "").strip():
            val = str(card_billing.get(key) or "").strip()
        merged[key] = val

    if not merged["email"]:
        merged["email"] = str(email or "").strip().lower()

    # 若卡片与前端都没填账单地址，自动补一套免税州兜底地址
    if not (merged["line1"] and merged["city"] and merged["postal_code"]):
        sample = random.choice(_FALLBACK_ADDRESSES)
        merged["line1"] = merged["line1"] or sample["line1"]
        merged["city"] = merged["city"] or sample["city"]
        merged["state"] = merged["state"] or sample["state"]
        merged["postal_code"] = merged["postal_code"] or sample["postal_code"]
        merged["country"] = merged["country"] or sample["country"]

    if not merged["name"]:
        merged["name"] = f"{random.choice(_FALLBACK_FIRST_NAMES)} {random.choice(_FALLBACK_LAST_NAMES)}"
    if not merged["country"]:
        merged["country"] = str(checkout_country or "US").strip().upper() or "US"
    return merged


def pay_from_card_pool(
    email: str,
    *,
    card_id: Optional[int] = None,
    billing_override: Optional[dict[str, Any]] = None,
    plan: str = "team",
    country: str = "US",
    currency: str = "USD",
    workspace_name: str = "MyTeam",
    interval: str = "month",
    seats: int = 1,
    promo_code: str = "",
    promo_campaign_id: str = "",
    proxy: str = "",
    auto_proxy: bool = True,
    checkout_id: str = "",
    poll: bool = True,
    max_card_retries: int = 1,
    auto_mark_dead: bool = True,
) -> dict[str, Any]:
    """从卡库选卡并执行纯协议支付。

    - 指定 ``card_id``：固定使用该张卡（不自动换卡）。
    - 不指定 ``card_id``：自动按最少使用/最少失败选卡；拒卡时最多换卡重试
      ``max_card_retries`` 次（1 = 不重试，2~5 = 自动换下一张可用卡重试）。
    """
    normalized = str(email or "").strip().lower()
    if not normalized:
        raise CardPaymentError("email_missing")

    attempts_limit = 1 if card_id is not None else max(1, min(int(max_card_retries or 1), 5))
    tried_ids: set[int] = set()
    attempts_log: list[dict[str, Any]] = []
    last_exc: Optional[CardPaymentError] = None
    active_checkout_id = str(checkout_id or "").strip()

    for attempt_no in range(1, attempts_limit + 1):
        picked = db.pick_card_secret(card_id=card_id, exclude_ids=tried_ids)
        if not picked:
            if attempts_log:
                break
            raise CardPaymentError(
                "card_pool_empty",
                detail="卡库中没有可用卡片，请先在「卡库」页导入或启用卡片",
            )
        cid = int(picked["id"])
        tried_ids.add(cid)
        masked = f"{picked['brand']} ****{picked['last4']}"
        eff_billing = _build_effective_billing(
            picked.get("billing") or {}, billing_override, normalized, country
        )

        try:
            result = pay_with_card_for_account(
                normalized,
                card=picked["card"],
                billing=eff_billing,
                plan=plan,
                country=country,
                currency=currency,
                workspace_name=workspace_name,
                interval=interval,
                seats=seats,
                promo_code=promo_code,
                promo_campaign_id=promo_campaign_id,
                proxy=proxy,
                auto_proxy=auto_proxy,
                checkout_id=active_checkout_id,
                poll=poll,
            )
        except CardPaymentError as exc:
            last_exc = exc
            is_decline = exc.code == "stripe_card_declined"
            mark_dead = bool(auto_mark_dead and _is_hard_dead_decline(exc))
            if is_decline or exc.code in {"card_number_invalid", "card_exp_invalid", "card_cvc_invalid"}:
                db.record_card_outcome(
                    cid,
                    ok=False,
                    email=normalized,
                    error=f"{exc.code}: {exc.detail}"[:200],
                    mark_dead=mark_dead,
                )
            attempts_log.append({
                "attempt": attempt_no,
                "card_id": cid,
                "card": masked,
                "ok": False,
                "code": exc.code,
                "detail": str(exc.detail or "")[:160],
                "marked_dead": mark_dead,
            })
            logger.info(
                "[card-pool-pay] %s attempt=%d card=#%d(%s) failed code=%s dead=%s",
                normalized, attempt_no, cid, masked, exc.code, mark_dead,
            )
            # 只有拒卡类错误才换下一张卡重试；账号/代理/风控错误立刻停止，避免白烧卡
            if is_decline and card_id is None and attempt_no < attempts_limit:
                continue
            raise

        status = str(result.get("status") or "")
        if status == "succeeded":
            db.record_card_outcome(cid, ok=True, email=normalized)
        elif status == "failed":
            db.record_card_outcome(
                cid, ok=False, email=normalized, error="checkout_failed", mark_dead=False
            )
        attempts_log.append({
            "attempt": attempt_no,
            "card_id": cid,
            "card": masked,
            "ok": status == "succeeded",
            "status": status,
        })
        result["card_id"] = cid
        result["card_pool_attempts"] = attempts_log
        return result

    if last_exc is not None:
        raise last_exc
    raise CardPaymentError("card_pool_empty", detail="卡库中没有可用卡片")
