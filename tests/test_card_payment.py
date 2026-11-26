"""卡直付（custom oaics_ checkout + Stripe ConfirmationToken）回归。

字段集移植自 reverse-short-checkout 的 2026-11-26 实网抓包；这里钉住：

  1. Team 1 席舞步：create 按 2 席建单 → min_seats=1 → update 降 1 席，
     优惠码在 create 与 update 各带一次，promo_campaign 仅 create 生效
  2. 卡号只出现在 Stripe ctoken 一条请求里，结果与日志均只有掩码
  3. 3DS：next_action 原样返回，不伪造成功
  4. confirm 401/403 重铸 Sentinel 再试一次
"""

from __future__ import annotations

import base64
import json

import pytest

from regix.services import card_payment
from regix.services.card_payment import (
    CardPaymentError,
    build_custom_checkout_body,
    build_update_one_seat_body,
    checkout_status_for_account,
    deep_find,
    mask_pan,
    pay_with_card,
    validate_card_payload,
)


def _jwt(account_id: str = "acct-1") -> str:
    payload = {
        "https://api.openai.com/auth": {
            "chatgpt_account_id": account_id,
            "chatgpt_plan_type": "free",
        }
    }
    encoded = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return f"header.{encoded}.signature"


CARD = {"number": "4242424242424242", "exp_month": 12, "exp_year": 2030, "cvc": 123}
BILLING = {
    "name": "Card Holder", "email": "user@example.com", "line1": "1 Main St",
    "city": "New York", "postal_code": "10001", "country": "US",
}


class _Response:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload

    @property
    def content(self):
        return json.dumps(self._payload).encode()

    @property
    def text(self):
        return json.dumps(self._payload)


class _Router:
    """按 URL 分发假响应；intent_confirm 可以按测试覆写。"""

    def __init__(self, *, min_seats=1, intent_payload=None, confirm_status=200):
        self.min_seats = min_seats
        self.intent_payload = intent_payload or {"status": "succeeded"}
        self.confirm_status = confirm_status
        self.detail_calls = 0

    def route(self, method, url, *, headers=None, json_body=None, data=None, params=None):
        if url == card_payment.CHECKOUT_API:
            assert json_body["checkout_ui_mode"] == "custom"
            return _Response(payload={
                "checkout_session_id": "oaics_test1",
                "processor_entity": "openai_llc",
                "checkout_session": {"checkout_session_id": "oaics_test1"},
            })
        if url == f"{card_payment.CHECKOUT_API}/update":
            return _Response(payload={"success": True})
        if url == f"{card_payment.CHECKOUT_API}/confirm":
            if self.confirm_status != 200:
                return _Response(status_code=self.confirm_status, payload={"detail": "denied"})
            return _Response(payload={"status": "complete", "client_secret": "pi_test1_secret_abc"})
        if "/payments/checkout/openai_llc/oaics_test1" in url:
            self.detail_calls += 1
            return _Response(payload={
                "business_minimum_seats": self.min_seats,
                "amount_due": 2500,
                "currency": "usd",
                "publishable_key": "pk_live_test",
                "url": "https://chatgpt.com/checkout/openai_llc/oaics_test1",
                "return_url": "https://chatgpt.com/checkout/verify?x=1",
                "status": "complete",
            })
        if url == "https://m.stripe.com/6":
            return _Response(payload={"muid": "m1", "guid": "g1", "sid": "s1"})
        if url == "https://js.stripe.com/v3/.deploy_status_henson.json":
            return _Response(payload={"deployedRevisions": ["abcdef1234567890"]})
        if url == "https://api.stripe.com/v1/elements/sessions":
            return _Response(payload={"session_id": "ess_1", "config_id": "cfg_1"})
        if url == "https://api.stripe.com/v1/confirmation_tokens":
            return _Response(payload={
                "id": "ctoken_test1",
                "payment_method_preview": {"card": {"brand": "visa", "last4": "4242"}},
            })
        if url == "https://api.stripe.com/v1/payment_intents/pi_test1/confirm":
            return _Response(payload=self.intent_payload)
        raise AssertionError(f"unexpected call: {method} {url}")


class _Session:
    def __init__(self, router: _Router):
        self.router = router
        self.calls: list[dict] = []
        self.closed = False

    def request(self, method, url, *, headers=None, json=None, timeout=0.0):
        self.calls.append({"method": method, "url": url, "headers": headers, "json": json})
        return self.router.route(method, url, headers=headers, json_body=json)

    def get(self, url, *, params=None, headers=None, timeout=0.0):
        self.calls.append({"method": "GET", "url": url, "params": params, "headers": headers})
        return self.router.route("GET", url, headers=headers, params=params)

    def post(self, url, *, data=None, json=None, headers=None, timeout=0.0):
        self.calls.append({"method": "POST", "url": url, "data": data, "json": json, "headers": headers})
        return self.router.route("POST", url, headers=headers, data=data, json_body=json)

    def close(self):
        self.closed = True


@pytest.fixture
def no_sentinel(monkeypatch):
    minted = []
    monkeypatch.setattr(
        card_payment, "_mint_checkout_sentinel",
        lambda session, device_id: minted.append(1) or "sentinel-token",
    )
    return minted


def _pay(router, *, plan="team", seats=1, promo="SAVE20", campaign=""):
    session = _Session(router)
    return pay_with_card(
        _jwt(),
        card=dict(CARD), billing=dict(BILLING),
        session_factory=lambda: session,
        plan=plan, seats=seats, promo_code=promo, promo_campaign_id=campaign,
        country="US", currency="USD",
        seat_poll_delay=0, poll=False,
    )


def _pay(router, *, plan="team", seats=1, promo="SAVE20", campaign=""):
    session = _Session(router)
    result = pay_with_card(
        _jwt(),
        card=dict(CARD), billing=dict(BILLING),
        session_factory=lambda: session,
        plan=plan, seats=seats, promo_code=promo, promo_campaign_id=campaign,
        country="US", currency="USD",
        seat_poll_delay=0, poll=False,
    )
    return result, session


def test_team_one_seat_dance_carries_promo(no_sentinel):
    router = _Router()
    result, session = _pay(router, campaign="plus-1-month-free")

    assert result["status"] == "succeeded"
    assert result["checkout_id"] == "oaics_test1"
    assert result["card"] == {"brand": "visa", "last4": "4242"}

    # create：2 席 + 优惠码 + custom 模式
    create_call = next(c for c in session.calls if c["url"] == card_payment.CHECKOUT_API)
    assert create_call["json"]["team_plan_data"]["seat_quantity"] == 2
    assert create_call["json"]["promo_code"] == "SAVE20"
    assert create_call["json"]["promo_campaign"]["promo_campaign_id"] == "plus-1-month-free"
    assert "success_url" not in create_call["json"]
    assert "locale" not in create_call["json"]

    # update：降 1 席，promo 再带一次，campaign 按抓包置 null
    update_call = next(c for c in session.calls if c["url"].endswith("/update"))
    assert update_call["json"]["seat_quantity"] == 1
    assert update_call["json"]["promo_code"] == "SAVE20"
    assert update_call["json"]["promo_campaign"] is None

    confirm_call = next(c for c in session.calls if c["url"].endswith("/confirm"))
    assert confirm_call["headers"]["OpenAI-Sentinel-Token"] == "sentinel-token"
    assert confirm_call["json"]["confirm_token"] == "ctoken_test1"


def test_card_number_travels_exactly_once(no_sentinel):
    session = _Session(_Router())
    result = pay_with_card(
        _jwt(), card=dict(CARD), billing=dict(BILLING),
        session_factory=lambda: session,
        plan="team", seats=1, promo_code="", country="US", currency="USD",
        seat_poll_delay=0, poll=False,
    )
    # 卡号只出现在 ctoken 一条请求里；结果里只有掩码。
    hits = [
        c for c in session.calls
        if "4242424242424242" in json.dumps(c.get("data") or {}) + json.dumps(c.get("json") or {})
    ]
    assert len(hits) == 1
    assert hits[0]["url"] == "https://api.stripe.com/v1/confirmation_tokens"
    flat = json.dumps(result)
    assert "4242424242424242" not in flat
    assert result["card"]["last4"] == "4242"


def test_three_ds_next_action_is_surfaced(no_sentinel):
    router = _Router(intent_payload={
        "status": "requires_action",
        "next_action": {"redirect_to_url": {"url": "https://bank.example/challenge"}},
    })
    result, _session = _pay(router)
    assert result["status"] == "requires_action"
    assert result["next_action_url"] == "https://bank.example/challenge"
    assert result["ok"] is False


def test_declined_intent_maps_to_card_error(no_sentinel):
    router = _Router(intent_payload={
        "status": "failed",
        "last_payment_error": {"message": "Your card was declined."},
    })
    with pytest.raises(CardPaymentError, match="stripe_card_declined"):
        _pay(router)


def test_confirm_401_remints_sentinel_once(monkeypatch, no_sentinel):
    router = _Router(confirm_status=401)
    with pytest.raises(CardPaymentError) as excinfo:
        _pay(router)
    # 401 重铸后再 401 才上抛：minted 应该是 2 次
    assert len(no_sentinel) == 2
    assert excinfo.value.code == "checkout_unauthorized"


def test_min_seats_never_reaches_one():
    router = _Router(min_seats=2)
    with pytest.raises(CardPaymentError, match="min_seats_unreachable"):
        pay_with_card(
            _jwt(), card=dict(CARD), billing=dict(BILLING),
            session_factory=lambda: _Session(router),
            plan="team", seats=1, promo_code="", country="US", currency="USD",
            max_seat_attempts=2, seat_poll_delay=0, poll=False,
        )


def test_plus_plan_skips_seat_dance(no_sentinel):
    session = _Session(_Router())
    result = pay_with_card(
        _jwt(), card=dict(CARD), billing=dict(BILLING),
        session_factory=lambda: session,
        plan="plus", seats=1, promo_code="SAVE20", promo_campaign_id="plus-1-month-free",
        country="US", currency="USD", poll=False,
    )
    assert result["status"] == "succeeded"
    create_call = next(c for c in session.calls if c["url"] == card_payment.CHECKOUT_API)
    assert create_call["json"]["plan_name"] == "chatgptplusplan"
    assert "team_plan_data" not in create_call["json"]
    assert not any(c["url"].endswith("/update") for c in session.calls)


# ── 纯函数 ──


def test_validate_card_payload_reports_missing_without_leaking_values():
    with pytest.raises(CardPaymentError, match="card_fields_missing"):
        validate_card_payload({"number": "4242424242424242"}, {})
    with pytest.raises(CardPaymentError, match="card_number_invalid"):
        validate_card_payload({**CARD, "number": "123"}, dict(BILLING))
    with pytest.raises(CardPaymentError, match="card_exp_invalid"):
        validate_card_payload({**CARD, "exp_month": 13}, dict(BILLING))
    with pytest.raises(CardPaymentError, match="card_cvc_invalid"):
        validate_card_payload({**CARD, "cvc": "12"}, dict(BILLING))
    with pytest.raises(CardPaymentError, match="billing_fields_missing"):
        validate_card_payload(dict(CARD), {"name": "x"})


def test_mask_pan_and_deep_find():
    assert mask_pan("4242 4242 4242 4242") == "**** **** **** 4242"
    assert mask_pan("") == "****"
    assert deep_find({"a": {"b": [{"checkout_session_id": "oaics_x"}]}}, {"checkout_session_id"}) == "oaics_x"
    assert deep_find({}, {"missing"}) is None


def test_build_bodies_shape():
    body = build_custom_checkout_body(
        plan_name="chatgptteamplan", country="us", currency="usd",
        promo_code="SAVE20", promo_campaign_id="plus-1-month-free",
        workspace_name="MyTeam", interval="month", seats=1,
    )
    assert body["checkout_ui_mode"] == "custom"
    assert body["team_plan_data"]["seat_quantity"] == 2
    assert body["promo_code"] == "SAVE20"
    # hosted 流程实测这三个字段会改变 Stripe 会话行为，绝不能出现
    assert not {"success_url", "locale", "check_card_proxy"} & set(body)

    created = {"checkout_session": {"checkout_session_id": "oaics_1"}}
    update = build_update_one_seat_body(created, promo_code="SAVE20", processor_entity="openai_llc")
    assert update["checkout_session_id"] == "oaics_1"
    assert update["seat_quantity"] == 1
    assert update["promo_code"] == "SAVE20"
    assert update["promo_campaign"] is None


def test_checkout_status_for_account(clean_db, monkeypatch):
    db = clean_db
    db.save_registered({"email": "paid@example.com", "access_token": _jwt()})
    router = _Router()
    session = _Session(router)

    monkeypatch.setattr(card_payment, "create_http_session", lambda proxy=None, impersonate=None: session)
    state = checkout_status_for_account("paid@example.com", "oaics_test1")
    assert state["ok"] is True
    assert state["status"] == "complete"
    assert session.closed
