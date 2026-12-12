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
        lambda session, device_id, ua=None, **_: minted.append(1) or "sentinel-token",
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
    # 401 重铸后再 401 才上抛。建单步（2026-12-07 起也铸 sentinel）
    # + confirm + 重铸 = 3 次
    assert len(no_sentinel) == 3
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


# ── OpenAI 会话复用 / hosted 分流 ──


class _SequencedRouter:
    """create 逐次出不同结果：第 N 次 create 用第 N 个 scenario。

    scenario 键：create（create 响应）、detail（detail 响应）、
    confirm（confirm 响应）；同一轮 create/detail/confirm 共用一个 scenario。
    """

    def __init__(self, scenarios):
        self.scenarios = list(scenarios)
        self.create_calls = 0
        self.ctoken_mints = 0
        self._current = None

    def _scenario(self):
        return self.scenarios[min(self.create_calls - 1, len(self.scenarios) - 1)]

    def route(self, method, url, *, headers=None, json_body=None, data=None, params=None):
        if url == card_payment.CHECKOUT_API:
            self.create_calls += 1
            self._current = self._scenario()
            return _Response(payload=dict(self._current["create"]))
        if url == f"{card_payment.CHECKOUT_API}/update":
            return _Response(payload={"success": True})
        if url == f"{card_payment.CHECKOUT_API}/confirm":
            current = self._current or self.scenarios[0]
            return _Response(payload=dict(current["confirm"]))
        if method == "POST" and "/payment_pages/" in url and url.endswith("/init"):
            current = self._current or self.scenarios[0]
            return _Response(payload=dict(current["hosted_init"]))
        if method == "POST" and "/payment_pages/" in url and url.endswith("/confirm"):
            current = self._current or self.scenarios[0]
            hosted = current["hosted_confirm"]
            if hosted.get("__status__"):
                return _Response(
                    status_code=int(hosted["__status__"]),
                    payload={"error": hosted["error"]},
                )
            return _Response(payload={k: v for k, v in hosted.items() if k != "__status__"})
        if method == "GET" and "/payments/checkout/" in url:
            # checkout_id 直付模式没有 create —— 回落到首个 scenario
            current = self._current or self.scenarios[0]
            return _Response(payload=dict(current["detail"]))
        if url == "https://m.stripe.com/6":
            return _Response(payload={"muid": "m1", "guid": "g1", "sid": "s1"})
        if url == "https://js.stripe.com/v3/.deploy_status_henson.json":
            return _Response(payload={"deployedRevisions": ["abcdef1234"]})
        if url == "https://api.stripe.com/v1/elements/sessions":
            return _Response(payload={"session_id": "ess_1", "config_id": "cfg_1"})
        if url == "https://api.stripe.com/v1/confirmation_tokens":
            self.ctoken_mints += 1
            return _Response(payload={
                "id": f"ctoken_{self.ctoken_mints}",
                "payment_method_preview": {"card": {"brand": "visa", "last4": "4242"}},
            })
        if method == "POST" and "setup_intents" in url:
            return _Response(payload={"status": "succeeded"})
        if "payment_intents" in url and method == "POST":
            return _Response(payload={"status": "succeeded"})
        raise AssertionError(f"unexpected call: {method} {url}")


_HEALTHY_CREATE = {
    "checkout_session_id": "oaics_fresh",
    "processor_entity": "openai_llc",
    "checkout_session": {"checkout_session_id": "oaics_fresh"},
}
_HEALTHY_DETAIL = {
    "business_minimum_seats": 1, "amount_due": 2500, "currency": "usd",
    "publishable_key": "pk_live_test",
    "url": "https://chatgpt.com/checkout/openai_llc/oaics_fresh",
    "status": "complete",
}
_HEALTHY_CONFIRM = {
    "status": "success", "type": "payment_intent",
    "client_secret": "pi_test1_secret_x",
}
_EXPIRED_DETAIL = {"status": "expired"}
# payment_pages 直付腿（cs_live）的假响应
_HOSTED_INIT = {
    "init_checksum": "MbdB1Dk15gA3LqACPdBuPu1iavH86whl",
    "total_summary": {"due": 5000},
    "currency": "usd",
    "consent_collection": {"terms_of_service": "required"},
}
_HOSTED_CONFIRM_OK = {"status": "succeeded"}


def _healthy_scenario(create=None, detail=None, confirm=None, hosted_init=None, hosted_confirm=None):
    return {
        "create": dict(_HEALTHY_CREATE, **(create or {})),
        "detail": dict(_HEALTHY_DETAIL, **(detail or {})),
        "confirm": dict(_HEALTHY_CONFIRM, **(confirm or {})),
        "hosted_init": dict(_HOSTED_INIT, **(hosted_init or {})),
        "hosted_confirm": dict(_HOSTED_CONFIRM_OK, **(hosted_confirm or {})),
    }


def test_cs_live_custom_session_routes_to_payment_pages_leg(no_sentinel, monkeypatch):
    """cs_live custom 会话（2026-11-26 breana 实测形态）走 payment_pages 直付腿。

    旧实现在这里快失败（internal confirm 不可用）；2026-12-01 逆向出
    rv_timestamp/init_checksum 后这条腿通了 —— 不再需要换账号。
    """
    from regix.services import payment_pages as pp

    monkeypatch.setattr(
        pp, "fetch_build_salts",
        lambda session, timeout=20.0: {
            "rvts": "2024-01-01 00:00:00 -0000",
            "rv": "01fea00c601de4669fbe75daf3949aa7120d48f8",
            "sv": "eabc926c027fda22574fb9674974cb7cac8d160b6c71298afff5f5b3b4642423",
            "version": "01fea00c60",
        },
    )
    router = _SequencedRouter([
        _healthy_scenario(create={
            "checkout_session_id": "cs_live_abc123",
            "checkout_ui_mode": "custom",
            "tag": "custom_checkout_session",
            "checkout_session": {"checkout_session_id": "cs_live_abc123"},
        }),
    ])
    session = _Session(router)
    result = pay_with_card(
        _jwt(), card=dict(CARD), billing=dict(BILLING, email="buyer@example.com"),
        session_factory=lambda: session,
        plan="team", seats=1, promo_code="", country="US", currency="USD",
        seat_poll_delay=0, poll=False,
    )
    assert result["status"] == "succeeded"
    assert router.ctoken_mints == 1
    # payment_pages confirm 打在 cs id 上，body 带四件套
    confirm_call = next(
        c for c in session.calls
        if c["method"] == "POST" and "/payment_pages/cs_live_abc123/confirm" in c["url"]
    )
    body = confirm_call.get("data") or ""
    assert "rv_timestamp=" in body
    assert "init_checksum=MbdB1Dk15gA3LqACPdBuPu1iavH86whl" in body
    assert "expected_amount=5000" in body
    assert "guid=g1" in body and "muid=m1" in body and "sid=s1" in body
    assert "consent%5Bterms_of_service%5D=accepted" in body
    # 绝不走 ChatGPT 的 internal confirm
    assert not any(c["url"].endswith("/payments/checkout/confirm") for c in session.calls)


def test_genuinely_hosted_session_also_routes_to_payment_pages(no_sentinel, monkeypatch):
    """hosted 模式的 cs_live（payment.py 长链流程的会话）同样由这条腿支付。"""
    from regix.services import payment_pages as pp

    monkeypatch.setattr(
        pp, "fetch_build_salts",
        lambda session, timeout=20.0: {
            "rvts": "2024-01-01 00:00:00 -0000",
            "rv": "01fea00c601de4669fbe75daf3949aa7120d48f8",
            "sv": "eabc926c027fda22574fb9674974cb7cac8d160b6c71298afff5f5b3b4642423",
            "version": "01fea00c60",
        },
    )
    router = _SequencedRouter([
        _healthy_scenario(create={
            "checkout_session_id": "cs_live_hosted",
            "checkout_ui_mode": "hosted",
        }),
    ])
    result = pay_with_card(
        _jwt(), card=dict(CARD), billing=dict(BILLING, email="buyer@example.com"),
        session_factory=lambda: _Session(router),
        plan="team", seats=1, promo_code="", country="US", currency="USD",
        seat_poll_delay=0, poll=False,
    )
    assert result["status"] == "succeeded"


def test_hosted_leg_decline_maps_to_card_error(no_sentinel, monkeypatch):
    from regix.services import payment_pages as pp

    monkeypatch.setattr(
        pp, "fetch_build_salts",
        lambda session, timeout=20.0: {
            "rvts": "2024-01-01 00:00:00 -0000",
            "rv": "01fea00c601de4669fbe75daf3949aa7120d48f8",
            "sv": "eabc926c027fda22574fb9674974cb7cac8d160b6c71298afff5f5b3b4642423",
            "version": "01fea00c60",
        },
    )
    router = _SequencedRouter([
        _healthy_scenario(
            create={"checkout_session_id": "cs_live_decl", "checkout_ui_mode": "custom"},
            hosted_confirm={
                "__status__": 402,
                "error": {
                    "code": "card_declined", "decline_code": "fraudulent",
                    "message": "Your card was declined.",
                },
            },
        ),
    ])
    with pytest.raises(CardPaymentError) as excinfo:
        pay_with_card(
            _jwt(), card=dict(CARD), billing=dict(BILLING, email="buyer@example.com"),
            session_factory=lambda: _Session(router),
            plan="team", seats=1, promo_code="", country="US", currency="USD",
            seat_poll_delay=0, poll=False,
        )
    assert excinfo.value.code == "stripe_card_declined"
    assert "fraudulent" in excinfo.value.detail


def test_hosted_leg_requires_buyer_email(no_sentinel):
    """hosted/cs_live 会话没有买家 email = checkout_email_missing（实网验证）。"""
    router = _SequencedRouter([
        _healthy_scenario(create={"checkout_session_id": "cs_live_noemail", "checkout_ui_mode": "custom"}),
    ])
    billing_no_email = {k: v for k, v in BILLING.items() if k != "email"}
    with pytest.raises(CardPaymentError) as excinfo:
        pay_with_card(
            _jwt(), card=dict(CARD), billing=dict(billing_no_email),
            session_factory=lambda: _Session(router),
            plan="team", seats=1, promo_code="", country="US", currency="USD",
            seat_poll_delay=0, poll=False,
        )
    assert excinfo.value.code == "billing_fields_missing"
    # email 校验在 ctoken 之前 —— 卡一次都没进 Stripe
    assert router.ctoken_mints == 0


def test_direct_pay_cs_live_id_uses_hosted_leg(no_sentinel, monkeypatch):
    """checkout_id 直付模式的 cs_live 会话同样走 payment_pages 腿。"""
    from regix.services import payment_pages as pp

    monkeypatch.setattr(
        pp, "fetch_build_salts",
        lambda session, timeout=20.0: {
            "rvts": "2024-01-01 00:00:00 -0000",
            "rv": "01fea00c601de4669fbe75daf3949aa7120d48f8",
            "sv": "eabc926c027fda22574fb9674974cb7cac8d160b6c71298afff5f5b3b4642423",
            "version": "01fea00c60",
        },
    )
    router = _SequencedRouter([_healthy_scenario()])
    session = _Session(router)
    result = pay_with_card(
        _jwt(), card=dict(CARD), billing=dict(BILLING, email="buyer@example.com"),
        session_factory=lambda: session,
        plan="team", seats=1, promo_code="", country="US", currency="USD",
        checkout_id="cs_live_direct1", poll=False,
    )
    assert result["status"] == "succeeded"
    assert router.create_calls == 0
    assert any(
        c["method"] == "POST" and "/payment_pages/cs_live_direct1/confirm" in c["url"]
        for c in session.calls
    )


def test_expired_session_at_detail_is_rebuilt_not_paid(no_sentinel):
    """OpenAI 复用过期会话（detail 报 expired）：绝不在其上支付，重建新会话。"""
    router = _SequencedRouter([
        {**_healthy_scenario(), "detail": dict(_EXPIRED_DETAIL)},
        _healthy_scenario(),
    ])
    session = _Session(router)
    result = pay_with_card(
        _jwt(), card=dict(CARD), billing=dict(BILLING),
        session_factory=lambda: session,
        plan="team", seats=1, promo_code="", country="US", currency="USD",
        seat_poll_delay=0, poll=False,
    )
    assert result["status"] == "succeeded"
    assert router.create_calls == 2
    # 死会话在 detail 阶段就被拦下 —— 卡从未进过 Stripe
    assert router.ctoken_mints == 1


def test_expired_at_confirm_rebuilds_full_chain(no_sentinel):
    """confirm 才暴露过期（estrella/cruz 实测形态）：整链重建后成功。"""
    router = _SequencedRouter([
        {**_healthy_scenario(), "confirm": {"status": "expired"}},
        _healthy_scenario(),
    ])
    session = _Session(router)
    result = pay_with_card(
        _jwt(), card=dict(CARD), billing=dict(BILLING),
        session_factory=lambda: session,
        plan="team", seats=1, promo_code="", country="US", currency="USD",
        seat_poll_delay=0, poll=False,
    )
    assert result["status"] == "succeeded"
    assert router.create_calls == 2
    # 过期是 confirm 才暴露的：卡在两轮各进过一次 Stripe（有界重试的现实代价）
    assert router.ctoken_mints == 2


def test_expired_sessions_exhausted_raise_clear_error(no_sentinel):
    router = _SequencedRouter([
        {**_healthy_scenario(), "detail": dict(_EXPIRED_DETAIL)},
    ])
    with pytest.raises(CardPaymentError) as excinfo:
        pay_with_card(
            _jwt(), card=dict(CARD), billing=dict(BILLING),
            session_factory=lambda: _Session(router),
            plan="team", seats=1, promo_code="", country="US", currency="USD",
            seat_poll_delay=0, poll=False,
        )
    assert excinfo.value.code == "checkout_session_expired"
    # 默认 2 次重试额度 → 共 3 次重建尝试，全部返回过期
    assert router.create_calls == 3
    assert router.ctoken_mints == 0


def test_plus_plan_expired_detail_also_rebuilds(no_sentinel):
    router = _SequencedRouter([
        {**_healthy_scenario(), "detail": dict(_EXPIRED_DETAIL)},
        _healthy_scenario(),
    ])
    session = _Session(router)
    result = pay_with_card(
        _jwt(), card=dict(CARD), billing=dict(BILLING),
        session_factory=lambda: session,
        plan="plus", seats=1, promo_code="", country="US", currency="USD",
        poll=False,
    )
    assert result["status"] == "succeeded"
    assert router.create_calls == 2


# ── 2026-12-01 站点对齐：激活链接 / 同会话直付 / 零金额 SetupIntent ──


def test_activation_url_is_surfaced(no_sentinel):
    """confirm 响应的 confirm_return_url 是扣款后的激活页，必须回传。"""
    router = _SequencedRouter([
        _healthy_scenario(confirm=dict(
            _HEALTHY_CONFIRM,
            confirm_return_url="https://chatgpt.com/payments/success-team?stripe_session_id=oaics_fresh",
        )),
    ])
    session = _Session(router)
    result = pay_with_card(
        _jwt(), card=dict(CARD), billing=dict(BILLING),
        session_factory=lambda: session,
        plan="team", seats=1, promo_code="", country="US", currency="USD",
        seat_poll_delay=0, poll=False,
    )
    assert result["status"] == "succeeded"
    assert result["activation_url"].startswith("https://chatgpt.com/payments/success-team")


def test_direct_pay_existing_checkout_skips_create(no_sentinel):
    """checkout_id 直付：不 create、不降席，直接对已有会话支付。"""
    router = _SequencedRouter([_healthy_scenario()])
    session = _Session(router)
    result = pay_with_card(
        _jwt(), card=dict(CARD), billing=dict(BILLING),
        session_factory=lambda: session,
        plan="team", seats=1, promo_code="", country="US", currency="USD",
        checkout_id="oaics_existing1", poll=False,
    )
    assert result["status"] == "succeeded"
    assert result["checkout_id"] == "oaics_existing1"
    # 零 create 调用 —— 会话是调用方给的
    assert router.create_calls == 0
    # detail 打在指定 id 上
    detail_calls = [c for c in session.calls if c["method"] == "GET" and "oaics_existing1" in c["url"]]
    assert detail_calls


def test_direct_pay_expired_does_not_rebuild(no_sentinel):
    """显式 checkout_id 模式：会话过期直接报错，绝不自作主张重建新会话。"""
    router = _SequencedRouter([
        {**_healthy_scenario(), "detail": dict(_EXPIRED_DETAIL)},
    ])
    with pytest.raises(CardPaymentError) as excinfo:
        pay_with_card(
            _jwt(), card=dict(CARD), billing=dict(BILLING),
            session_factory=lambda: _Session(router),
            plan="team", seats=1, promo_code="", country="US", currency="USD",
            checkout_id="oaics_stale1", poll=False,
        )
    assert excinfo.value.code == "checkout_session_expired"
    # 没有任何 create —— 调用方要的就是那个会话，重建反而是错的行为
    assert router.create_calls == 0


def test_zero_amount_uses_setup_intent(no_sentinel):
    """0 元单（首月免费）：elements mode=setup 不带 amount/usage，ctoken
    不带 setup_future_usage，confirm 出 seti_ 后走 setup_intents confirm。"""
    router = _SequencedRouter([
        _healthy_scenario(
            detail=dict(_HEALTHY_DETAIL, amount_due=0),
            confirm={
                "status": "success", "type": "setup_intent",
                "client_secret": "seti_test1_secret_x",
            },
        ),
    ])
    session = _Session(router)
    result = pay_with_card(
        _jwt(), card=dict(CARD), billing=dict(BILLING),
        session_factory=lambda: session,
        plan="team", seats=1, promo_code="", country="US", currency="USD",
        seat_poll_delay=0, poll=False,
    )
    assert result["status"] == "succeeded"

    elements_call = next(
        c for c in session.calls if "elements/sessions" in c["url"]
    )
    params = elements_call.get("params") or {}
    assert params["deferred_intent[mode]"] == "setup"
    assert "deferred_intent[amount]" not in params
    assert "deferred_intent[setup_future_usage]" not in params

    ctoken_call = next(
        c for c in session.calls if "confirmation_tokens" in c["url"]
    )
    data = ctoken_call.get("data") or {}
    assert "setup_future_usage" not in data
    assert data["client_context[mode]"] == "setup"
    # seti_ 走 setup_intents 端点
    assert any(
        "setup_intents" in c["url"] and c["method"] == "POST" for c in session.calls
    )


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

def test_card_pay_follows_account_sticky_identity(clean_db, monkeypatch):
    """卡支付走账号身份:for_account 把粘住的指纹(impersonate+UA 成对)传给
    低层 pay_with_card —— Safari 号支付也是 Safari,不再是全员 Chrome146。"""
    import time
    import regix.services.card_payment as cp
    from regix.services.fingerprint_ops import save_sticky_fingerprint

    clean_db.save_registered({
        "email": "safari-pay@example.com", "access_token": "at",
        "extra": {"proxy": "socks5h://x@p:1"},
    })
    save_sticky_fingerprint("safari-pay@example.com", {
        "impersonate": "safari17_0", "lang": "en-US",
        "timezone": "America/Denver", "user_agent": "UA-Safari-17",
    })

    captured: dict = {}

    def fake_pay(token, **kwargs):
        captured.update(kwargs)
        return {"status": "succeeded"}

    monkeypatch.setattr(cp, "pay_with_card", fake_pay)
    cp.pay_with_card_for_account(
        "safari-pay@example.com",
        card={"number": "4242424242424242", "exp_month": 12, "exp_year": 2030, "cvc": 123},
        billing={"name": "H", "line1": "1 St", "city": "NYC", "postal_code": "10001"},
        auto_proxy=False, poll=False,
    )
    assert captured["impersonate"] == "safari17_0"
    assert captured["user_agent"] == "UA-Safari-17"
