"""支付出口代理（proxykit 生成 + 验活）回归。

钉住四件事：

  1. 账号注册代理出口国家匹配 → 直接用，不生成（保持注册 IP 一致性）
  2. 不匹配/验活失败 → proxykit 供应商按国家生成 sticky 候选，逐条检测，
     检测通过才返回
  3. 无已配置供应商且显式代理不可用 → 明确报错（说清修法）
  4. 回传前端的代理 URL 一律掩码，密码绝不出后端
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from regix.services import payment_proxy
from regix.services.card_payment import (
    CardPaymentError,
    checkout_status_for_account,
    pay_with_card_for_account,
)
from regix.services.payment_proxy import (
    PaymentProxyError,
    ensure_payment_proxy,
    mask_proxy_url,
)


class _Spec:
    def __init__(self, url: str):
        self.url = url


class _FakeProvider:
    key = "fakeprov"
    capabilities = {"country", "sticky", "ttl"}

    def __init__(self, urls):
        self.urls = list(urls)
        self.generate_calls = []

    def generate(self, *, country, ttl, sticky, count=1):
        self.generate_calls.append(
            {"country": country, "ttl": ttl, "sticky": sticky, "count": count},
        )
        return [_Spec(u) for u in self.urls[:count]]


def _check_result(ok=True, ip="1.2.3.4", country="US", error=""):
    return SimpleNamespace(
        ok=ok, exit_ip=ip if ok else "", country_code=country if ok else "",
        latency_ms=42, error=error,
    )


def _patch_check(monkeypatch, results):
    """results: url 前缀 → CheckResult；未命中返回失败。"""
    def fake_check(url, timeout=25.0):
        for prefix, result in results.items():
            if str(url).startswith(prefix):
                return result
        return _check_result(ok=False, error="dead proxy")

    monkeypatch.setattr(payment_proxy, "check_proxy", fake_check)


# ── 纯函数 ──


def test_mask_proxy_url():
    assert mask_proxy_url("http://user:secret@host:7878") == "http://user:***@host:7878"
    assert mask_proxy_url("socks5://acc_pw@1.2.3.4:1080") == "socks5://acc_pw:***@1.2.3.4:1080"
    assert mask_proxy_url("http://host:7878") == "http://host:7878"
    assert mask_proxy_url("") == ""


# ── ensure_payment_proxy ──


def test_explicit_proxy_matching_country_is_reused(monkeypatch):
    provider = _FakeProvider(["http://gen:1@host:7878"])
    monkeypatch.setattr(payment_proxy, "load_config", lambda: {"fakeprov": provider})
    _patch_check(monkeypatch, {"socks5://acct": _check_result(country="US")})

    meta = ensure_payment_proxy("US", explicit_proxy="socks5://acct:1080")
    assert meta["proxy"] == "socks5://acct:1080"
    assert meta["source"] == "account"
    assert meta["exit_country"] == "US"
    # 出口匹配就没有任何生成调用
    assert provider.generate_calls == []


def test_mismatched_proxy_falls_back_to_generated_sticky(monkeypatch):
    provider = _FakeProvider([
        "http://cand1:pw@bad:7878",   # 验活失败
        "http://cand2:pw@good:7878",  # 出口 US，命中
    ])
    monkeypatch.setattr(payment_proxy, "load_config", lambda: {"fakeprov": provider})
    _patch_check(monkeypatch, {
        "socks5://acct": _check_result(country="DE"),   # 账号代理在德国
        "http://cand1": _check_result(ok=False, error="timeout"),
        "http://cand2": _check_result(country="US"),
    })

    meta = ensure_payment_proxy(
        "US", explicit_proxy="socks5://acct:1080", candidates=2, rounds=1,
    )
    assert meta["proxy"] == "http://cand2:pw@good:7878"
    assert meta["source"] == "generated"
    assert meta["provider"] == "fakeprov"
    assert meta["sticky"] is True and meta["ttl"] == 90
    # 生成参数：目标国家 + sticky
    assert provider.generate_calls[0]["country"] == "US"
    assert provider.generate_calls[0]["sticky"] is True
    # 掩码不含密码
    assert "pw" not in meta["masked"].split("***")[0]


def test_no_provider_configured_reports_fix(monkeypatch):
    monkeypatch.setattr(payment_proxy, "load_config", lambda: {})
    _patch_check(monkeypatch, {"socks5://acct": _check_result(country="DE")})

    with pytest.raises(PaymentProxyError) as excinfo:
        ensure_payment_proxy("US", explicit_proxy="socks5://acct:1080")
    assert excinfo.value.code == "proxy_no_provider"
    assert "config.json" in excinfo.value.detail


def test_generation_rounds_exhausted(monkeypatch):
    provider = _FakeProvider(["http://dead:pw@gate:7878"])
    monkeypatch.setattr(payment_proxy, "load_config", lambda: {"fakeprov": provider})
    _patch_check(monkeypatch, {"socks5://acct": _check_result(country="DE")})

    with pytest.raises(PaymentProxyError) as excinfo:
        ensure_payment_proxy(
            "US", explicit_proxy="socks5://acct:1080", candidates=1, rounds=2,
        )
    assert excinfo.value.code == "proxy_generate_exhausted"
    # 换轮 = 换 sid 再生成一批
    assert len(provider.generate_calls) == 2


# ── checkout → 支付代理注册表（3DS 回查走同一出口）──


def test_payment_proxy_registry_roundtrip_and_bound():
    from regix.services.payment_proxy import (
        _PAYMENT_PROXIES,
        lookup_payment_proxy,
        remember_payment_proxy,
    )

    _PAYMENT_PROXIES.clear()
    remember_payment_proxy("oaics_1", "http://u:p@host:7878")
    remember_payment_proxy("oaics_2", "http://u:p@host:7879")
    assert lookup_payment_proxy("oaics_1") == "http://u:p@host:7878"
    assert lookup_payment_proxy("missing") == ""
    assert lookup_payment_proxy("") == ""

    for i in range(200):
        remember_payment_proxy(f"oaics_bulk_{i}", "http://u:p@host:78")
    # FIFO 上限，最早的条目被逐出，总量不超上限
    assert len(_PAYMENT_PROXIES) <= 128
    assert lookup_payment_proxy("oaics_1") == ""      # 最早的两个已被逐出
    assert lookup_payment_proxy("oaics_bulk_199") != ""
    _PAYMENT_PROXIES.clear()


# ── pay_with_card_for_account 集成 ──


class _Response:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}

    def json(self):
        return self._payload

    @property
    def content(self):
        import json as _json
        return _json.dumps(self._payload).encode()


class _Session:
    def __init__(self):
        self.calls = []
        self.closed = False

    def get(self, url, *, params=None, headers=None, timeout=0.0):
        self.calls.append(("GET", url))
        if "elements/sessions" in url:
            return _Response(payload={"session_id": "ess_1", "config_id": "cfg_1"})
        if "deploy_status" in url:
            return _Response(payload={"deployedRevisions": ["abcdef1234"]})
        return _Response(payload={
            "business_minimum_seats": 1, "amount_due": 2500, "currency": "usd",
            "publishable_key": "pk_live_test",
            "url": "https://chatgpt.com/checkout/openai_llc/oaics_test1",
            "status": "complete",
        })

    def post(self, url, *, data=None, json=None, headers=None, timeout=0.0):
        self.calls.append(("POST", url))
        if url == "https://m.stripe.com/6":
            return _Response(payload={"muid": "m1", "guid": "g1", "sid": "s1"})
        if "confirmation_tokens" in url:
            return _Response(payload={
                "id": "ctoken_test1",
                "payment_method_preview": {"card": {"brand": "visa", "last4": "4242"}},
            })
        if "payment_intents" in url:   # 先于 /confirm：PI confirm URL 也含 /confirm
            return _Response(payload={"status": "succeeded"})
        if "/confirm" in url:
            return _Response(payload={"status": "complete", "client_secret": "pi_test1_secret_x"})
        return _Response(payload={
            "checkout_session_id": "oaics_test1", "processor_entity": "openai_llc",
        })

    def close(self):
        self.closed = True


def test_card_pay_uses_generated_proxy_when_account_mismatches(clean_db, monkeypatch):
    import regix.services.card_payment as card_payment

    db = clean_db
    db.save_registered({"email": "gen@example.com", "access_token": "tok"})
    db.update_registered_proxy("gen@example.com", "socks5://acct:1080")

    sessions = []

    def fake_session(proxy=None, impersonate=None):
        assert proxy == "http://cand2:pw@good:7878", "支付链必须走验活过的生成代理"
        sess = _Session()
        sessions.append(sess)
        return sess

    provider = _FakeProvider([
        "http://cand1:pw@bad:7878",
        "http://cand2:pw@good:7878",
    ])
    monkeypatch.setattr(card_payment, "create_http_session", fake_session)
    monkeypatch.setattr(payment_proxy, "load_config", lambda: {"fakeprov": provider})
    _patch_check(monkeypatch, {
        "socks5://acct": _check_result(country="DE"),
        "http://cand1": _check_result(ok=False),
        "http://cand2": _check_result(country="US"),
    })
    monkeypatch.setattr(card_payment, "_mint_checkout_sentinel", lambda s, d, ua=None: "sentinel")

    result = pay_with_card_for_account(
        "gen@example.com",
        card={"number": "4242424242424242", "exp_month": 12, "exp_year": 2030, "cvc": 123},
        billing={"name": "H", "line1": "1 St", "city": "NYC", "postal_code": "10001"},
        country="US", currency="USD", plan="team", seats=1,
        auto_proxy=True, poll=False,
    )
    assert result["status"] == "succeeded"
    assert result["proxy"]["source"] == "generated"
    assert result["proxy"]["exit_country"] == "US"
    assert result["proxy"]["ttl"] == 90
    # 掩码 URL 回前端，密码绝不出后端
    assert "pw" not in result["proxy"]["masked"]
    # ⚠️ 整条支付链（ChatGPT + Sentinel + Stripe）共用同一个 session = 同一出口
    assert len(sessions) == 1
    assert sessions[0].closed


def test_card_pay_status_reuses_registered_payment_proxy(clean_db, monkeypatch):
    """3DS 回查必须走支付时的同一条代理，绝不能切回账号注册代理。"""
    import regix.services.card_payment as card_payment
    from regix.services.payment_proxy import _PAYMENT_PROXIES

    db = clean_db
    db.save_registered({"email": "gen@example.com", "access_token": "tok"})
    db.update_registered_proxy("gen@example.com", "socks5://acct:1080")

    # 支付走生成的代理（先跑一遍完整链完成登记）
    provider = _FakeProvider(["http://cand2:pw@good:7878"])
    monkeypatch.setattr(card_payment, "create_http_session", lambda proxy=None, impersonate=None: _Session())
    monkeypatch.setattr(payment_proxy, "load_config", lambda: {"fakeprov": provider})
    _patch_check(monkeypatch, {
        "socks5://acct": _check_result(country="DE"),
        "http://cand2": _check_result(country="US"),
    })
    monkeypatch.setattr(card_payment, "_mint_checkout_sentinel", lambda s, d, ua=None: "sentinel")

    pay_with_card_for_account(
        "gen@example.com",
        card={"number": "4242424242424242", "exp_month": 12, "exp_year": 2030, "cvc": 123},
        billing={"name": "H", "line1": "1 St", "city": "NYC", "postal_code": "10001"},
        country="US", currency="USD", plan="team", seats=1,
        auto_proxy=True, poll=False,
    )
    assert _PAYMENT_PROXIES.get("oaics_test1") == "http://cand2:pw@good:7878"

    # 回查：不传 proxy 时必须拿登记的代理，而不是账号注册的 socks5://acct
    seen_proxies = []

    def status_session(proxy=None, impersonate=None):
        seen_proxies.append(proxy)
        return _Session()

    monkeypatch.setattr(card_payment, "create_http_session", status_session)
    state = checkout_status_for_account("gen@example.com", "oaics_test1")
    assert state["ok"] is True
    assert seen_proxies == ["http://cand2:pw@good:7878"]
    _PAYMENT_PROXIES.clear()


def test_card_pay_proxy_unavailable_maps_to_clear_error(clean_db, monkeypatch):
    import regix.services.card_payment as card_payment

    db = clean_db
    db.save_registered({"email": "gen@example.com", "access_token": "tok"})
    db.update_registered_proxy("gen@example.com", "socks5://acct:1080")

    monkeypatch.setattr(payment_proxy, "load_config", lambda: {})
    _patch_check(monkeypatch, {"socks5://acct": _check_result(country="DE")})

    with pytest.raises(CardPaymentError) as excinfo:
        pay_with_card_for_account(
            "gen@example.com",
            card={"number": "4242424242424242", "exp_month": 12, "exp_year": 2030, "cvc": 123},
            billing={"name": "H", "line1": "1 St", "city": "NYC", "postal_code": "10001"},
            country="US", currency="USD",
            auto_proxy=True, poll=False,
        )
    assert excinfo.value.code == "payment_proxy_unavailable"
    assert "config.json" in excinfo.value.detail


def test_card_pay_auto_proxy_off_keeps_account_proxy(clean_db, monkeypatch):
    import regix.services.card_payment as card_payment

    db = clean_db
    db.save_registered({"email": "gen@example.com", "access_token": "tok"})
    db.update_registered_proxy("gen@example.com", "socks5://acct:1080")

    seen = []

    def fake_session(proxy=None, impersonate=None):
        assert proxy == "socks5://acct:1080"
        seen.append(proxy)
        return _Session()

    monkeypatch.setattr(card_payment, "create_http_session", fake_session)
    _patch_check(monkeypatch, {})  # 任何检测都不会被调用
    monkeypatch.setattr(card_payment, "_mint_checkout_sentinel", lambda s, d, ua=None: "sentinel")

    calls = []
    monkeypatch.setattr(
        payment_proxy, "check_proxy",
        lambda url, timeout=25.0: calls.append(url) or _check_result(),
    )

    result = pay_with_card_for_account(
        "gen@example.com",
        card={"number": "4242424242424242", "exp_month": 12, "exp_year": 2030, "cvc": 123},
        billing={"name": "H", "line1": "1 St", "city": "NYC", "postal_code": "10001"},
        country="US", currency="USD", plan="plus",
        auto_proxy=False, poll=False,
    )
    assert result["status"] == "succeeded"
    # auto_proxy=False 时不做任何出口检测，也不回传 proxy meta
    assert calls == []
    assert "proxy" not in result


def test_proxykit_env_json_config_is_honored(monkeypatch, tmp_path):
    """PROXYKIT_<KEY>_* 扁平凭据变量(一个字段一个变量)可配置 9http。"""
    from proxykit.registry import load_config

    for name in list(__import__("os").environ):
        if name.startswith("PROXYKIT_"):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PROXYKIT_9HTTP_ACCOUNT", "acc")
    monkeypatch.setenv("PROXYKIT_9HTTP_PASSWORD", "pw")
    monkeypatch.setenv("PROXYKIT_9HTTP_DEFAULT_COUNTRY", "US")
    monkeypatch.setenv("PROXYKIT_9HTTP_DEFAULT_TTL", "120")
    cfg = load_config(tmp_path / "nope.json")
    assert "9http" in cfg and cfg["9http"].account == "acc"
    assert cfg["9http"].default_country == "US" and cfg["9http"].default_ttl == 120
