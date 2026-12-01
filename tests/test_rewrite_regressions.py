"""Regression tests for backend storage, proxykit/mailkit integration, and API contracts."""

from __future__ import annotations

import json
from types import SimpleNamespace

from fastapi.testclient import TestClient


def _client(monkeypatch):
    import regix.api.app as app_module

    monkeypatch.setattr(app_module, "ADMIN_PASSWORD", "")
    app_module._AUTH_FAILED_TIMES.clear()
    return TestClient(app_module.app)


def test_replace_proxies_handles_large_pool_and_empty_replace(clean_db):
    db = clean_db
    proxies = [f"http://10.0.{i // 250}.{i % 250}:8080" for i in range(600)]
    db.replace_proxies(proxies, mode="replace")
    db.update_proxy(proxies[0], max_uses=77, enabled=False)
    db.update_proxy(proxies[550], max_uses=88)

    # Re-replacing with >500 proxies must keep existing rows across chunks.
    db.replace_proxies(proxies, mode="replace")
    by_url = {p["proxy"]: p for p in db.list_proxies()}
    assert len(by_url) == 600
    assert by_url[proxies[0]]["max_uses"] == 77
    assert by_url[proxies[0]]["enabled"] is False
    assert by_url[proxies[550]]["max_uses"] == 88

    # Empty replace must clear the pool instead of being a no-op.
    db.replace_proxies([], mode="replace")
    assert db.list_proxies() == []


def test_registered_json_extract_filters_compact_and_search(clean_db):
    db = clean_db
    db.save_registered({"email": "alpha@example.com", "access_token": "at-a"})
    db.save_registered({"email": "beta@example.com", "access_token": "at-b"})

    # Write compact JSON (no spaces after colons) to verify json_extract filter.
    with db._lock, db._conn() as con:
        con.execute(
            "UPDATE registered SET extra_json=? WHERE email=?",
            (json.dumps({"plus_check": {"status": "free"}}, separators=(",", ":")), "alpha@example.com"),
        )
        con.execute(
            "UPDATE registered SET extra_json=? WHERE email=?",
            (json.dumps({"plus_check": {"status": "plus_eligible"}}, separators=(",", ":")), "beta@example.com"),
        )
        con.commit()

    assert [r["email"] for r in db.list_registered(filter_rt="free")] == ["alpha@example.com"]
    assert [r["email"] for r in db.list_registered(filter_rt="plus")] == ["beta@example.com"]
    assert [r["email"] for r in db.list_registered(search="BETA")] == ["beta@example.com"]
    assert db.count_registered(search="alpha") == 1


def test_remail_attempt_increment_false_only_updates_error(clean_db):
    db = clean_db
    db.save_remail_order({
        "order_no": "ord-x",
        "email": "u@remail.test",
        "service_mode": "purchase",
        "order_status": "paid",
        "service_token": "tok",
        "attempt_count": 1,
    })
    assert db.mark_remail_order_attempt("ord-x", ok=False, error="timeout", increment=False) is True
    order = db.get_remail_order("ord-x")
    assert order["attempt_count"] == 1
    assert order["last_error"] == "timeout"


def test_proxykit_api_routes_test_generate_stability_and_body_delete(clean_db, monkeypatch):
    import proxykit.check as pk_check
    import proxykit.registry as pk_reg

    client = _client(monkeypatch)

    # 1) /api/proxy/providers
    resp = client.get("/api/proxy/providers")
    assert resp.status_code == 200
    assert any(p["key"] == "swiftproxy" for p in resp.json()["providers"])

    # 2) /api/proxy/generate
    class _FakeProv:
        def generate(self, **kwargs):
            return [
                SimpleNamespace(
                    url="http://u:p@us.swiftproxy.net:7878",
                    to_dict=lambda mask=True: {"url": "http://u:***@us.swiftproxy.net:7878"},
                )
            ]

    monkeypatch.setattr(pk_reg, "resolve", lambda *a, **kw: _FakeProv())
    resp = client.post("/api/proxy/generate", json={"provider": "swiftproxy", "country": "US", "count": 1})
    assert resp.status_code == 200
    assert resp.json()["generated"] == 1
    assert clean_db.find_proxy("http://u:p@us.swiftproxy.net:7878") is not None

    # 3) /api/proxy/test delegates to proxykit.check.check_proxy
    monkeypatch.setattr(
        pk_check,
        "check_proxy",
        lambda url, timeout=8.0: SimpleNamespace(
            ok=True, latency_ms=42, exit_ip="1.2.3.4", country_code="US", country="United States", isp="TestISP", error=""
        ),
    )
    resp = client.post("/api/proxy/test", json={"proxies": ["http://u:p@us.swiftproxy.net:7878"]})
    assert resp.status_code == 200
    res = resp.json()["results"]["http://u:p@us.swiftproxy.net:7878"]
    assert res == {"ok": True, "latency_ms": 42, "ip": "1.2.3.4", "country": "US", "isp": "TestISP"}

    # 4) /api/proxy/stability delegates to proxykit.check.probe_stability
    monkeypatch.setattr(
        pk_check,
        "probe_stability",
        lambda url, samples=3, timeout=15.0: (True, "出口稳定 1.2.3.4", [("1.2.3.4", ""), ("1.2.3.4", "")]),
    )
    resp = client.post("/api/proxy/stability", json={"proxy": "http://u:p@us.swiftproxy.net:7878"})
    assert resp.status_code == 200
    assert resp.json()["stable"] is True
    assert resp.json()["suggested_type"] == "static"

    # 5) POST /api/proxy/pool/delete handles URLs with slashes cleanly
    resp = client.post("/api/proxy/pool/delete", json={"proxy": "http://u:p@us.swiftproxy.net:7878"})
    assert resp.status_code == 200
    assert clean_db.find_proxy("http://u:p@us.swiftproxy.net:7878") is None


def test_mailkit_imap_provider_and_pool_inbox_api(clean_db, monkeypatch):
    from regix.providers.mail import list_providers, parse_import_line
    import mailkit

    providers = {p["kind"]: p for p in list_providers()}
    assert "imap" in providers
    assert providers["imap"]["pooled"] is True

    parsed = parse_import_line("user@abcgo.top----secret----mail.abcgo.top:993", "imap")
    assert parsed == {
        "email": "user@abcgo.top",
        "password": "secret",
        "relay_url": "mail.abcgo.top:993",
        "kind": "imap",
    }

    clean_db.import_accounts("user@abcgo.top----secret----mail.abcgo.top:993", kind="imap")

    class _FakeImap:
        def __init__(self, *args, **kwargs):
            pass

        def list_messages(self, **kwargs):
            return [
                SimpleNamespace(
                    id="101", subject="Your OpenAI code", from_addr="noreply@openai.com",
                    date="2026-12-01", folder="INBOX", source="aux-imap", snippet="code is 654321",
                )
            ]

        def extract_codes(self, **kwargs):
            return [
                SimpleNamespace(
                    message_id="101", code="654321",
                    as_dict=lambda: {"message_id": "101", "code": "654321"},
                )
            ]

    monkeypatch.setattr(mailkit, "ImapMailbox", _FakeImap)
    client = _client(monkeypatch)
    resp = client.get("/api/mail/pool/user@abcgo.top/messages")
    assert resp.status_code == 200
    body = resp.json()
    assert body["items"][0]["verificationCode"] == "654321"
    assert body["codes"][0]["code"] == "654321"


def test_run_log_endpoint_returns_tail_and_blocks_outside_paths(clean_db, monkeypatch):
    from regix.services import registration as registrar

    log_file = registrar.LOG_DIR / "test_run_tail.log"
    log_file.write_text("line1\nline2\nline3\n", encoding="utf-8")
    clean_db.create_run("r-tail", "u@example.com", str(log_file))
    clean_db.create_run("r-escape", "u@example.com", "/etc/passwd")

    client = _client(monkeypatch)
    resp = client.get("/api/runs/r-tail/log?tail=2")
    assert resp.status_code == 200
    assert resp.json()["lines"] == ["line2", "line3"]
    assert resp.json()["truncated"] is True

    resp_bad = client.get("/api/runs/r-escape/log")
    assert resp_bad.status_code == 403


def test_jinmo_promo_normalization_plan_aliases_and_short_link(monkeypatch):
    import pytest
    from regix.services import payment as payment_mod

    assert payment_mod.normalize_promo_code("SAVE20") == "SAVE20"
    assert payment_mod.normalize_promo_code("https://chatgpt.com/p/TEAM50") == "TEAM50"
    assert payment_mod.normalize_promo_code("https://chatgpt.com/invite?promoCode=FREE1M") == "FREE1M"
    with pytest.raises(payment_mod.PaymentLinkError):
        payment_mod.normalize_promo_code("https://evil.example.com/p/BAD")

    assert payment_mod.normalize_plan("go") == "go"
    assert payment_mod.normalize_plan("pro_lite") == "pro_lite"
    assert payment_mod.normalize_plan("pro") == "pro"
    assert payment_mod.normalize_plan("pro_max") == "pro_max"

    # Short link (custom oaics_ 1-seat Team downgrade dance)
    calls = []

    class _Resp:
        def __init__(self, payload, status=200):
            self.status_code = status
            self.content = json.dumps(payload).encode()

    class _Sess:
        def post(self, url, headers=None, json=None, data=None, timeout=None, allow_redirects=None):
            calls.append(("POST", url, json))
            if url.endswith("/payments/checkout"):
                return _Resp({
                    "checkout_session_id": "oaics_short1",
                    "processor_entity": "openai_llc",
                    "checkout_session": {"checkout_session_id": "oaics_short1"},
                })
            if url.endswith("/payments/checkout/update"):
                return _Resp({"success": True})
            raise AssertionError(url)

        def get(self, url, headers=None, timeout=None):
            calls.append(("GET", url, None))
            return _Resp({
                "business_minimum_seats": 1,
                "amount_due": 2500,
                "currency": "usd",
                "url": "https://chatgpt.com/checkout/openai_llc/oaics_short1",
            })

        def close(self):
            pass

    link = payment_mod.generate_short_payment_link(
        "eyJ.e30.sig",
        plan="team",
        country="US",
        currency="USD",
        seats=1,
        promo_code="https://chatgpt.com/p/MYPROMO",
        session_factory=lambda: _Sess(),
    )
    assert link.link_type == "short"
    assert link.checkout_session_id == "oaics_short1"
    assert link.urls["short"] == "https://chatgpt.com/checkout/openai_llc/oaics_short1"
    assert link.amount_due == 2500
    post_create = next(b for m, u, b in calls if m == "POST" and u.endswith("/payments/checkout"))
    post_update = next(b for m, u, b in calls if m == "POST" and u.endswith("/payments/checkout/update"))
    assert post_create["checkout_ui_mode"] == "custom"
    assert post_create["promo_code"] == "MYPROMO"
    assert post_update["seat_quantity"] == 1
    assert post_update["promo_code"] == "MYPROMO"


def test_card_pool_crud_masking_and_protocol_pay_rotation(clean_db, monkeypatch):
    import regix.services.card_pool_pay as pool_pay
    from regix.services.card_payment import CardPaymentError

    client = _client(monkeypatch)
    # 导入 2 张卡（1 张带 11 段完整账单，1 张 4 段无账单）
    sample_text = (
        "4242424242424242|12|2030|123|Alice Smith|1 Main St|Wilmington|DE|19801|US|5551234567\n"
        "5555555555554444|08|2029|456\n"
    )
    resp = client.post("/api/cards/import", json={"text": sample_text, "max_uses": 1, "note": "batch-1"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["inserted"] == 2
    assert body["stats"]["available"] == 2
    # 确认 API 列表绝不泄露明文卡号或 CVC
    for item in body["items"]:
        assert "card_number" not in item
        assert "cvc" not in item
        assert "4242424242424242" not in json.dumps(item)
        assert "5555555555554444" not in json.dumps(item)

    # 模拟卡 1 硬拒卡（stolen_card -> 自动标死并换卡 2），卡 2 支付成功
    seen_calls = []

    def _fake_pay(email, *, card, billing, **kwargs):
        seen_calls.append((email, card["number"], billing))
        if card["number"].endswith("4242"):
            raise CardPaymentError("stripe_card_declined", detail="[card_declined / stolen_card]")
        return {
            "ok": True,
            "status": "succeeded",
            "checkout_id": "oaics_ok_1",
            "card": {"brand": "mastercard", "last4": "4444"},
            "currency": "USD",
            "amount": 2500,
        }

    monkeypatch.setattr(pool_pay, "pay_with_card_for_account", _fake_pay)

    pay_resp = client.post(
        "/api/payment/card_pool",
        json={
            "email": "buyer@example.com",
            "plan": "team",
            "country": "US",
            "currency": "USD",
            "seats": 1,
            "max_card_retries": 2,
            "auto_mark_dead": True,
        },
    )
    assert pay_resp.status_code == 200, pay_resp.text
    pdata = pay_resp.json()
    assert pdata["data"]["status"] == "succeeded"
    assert len(seen_calls) == 2
    # 第 2 张卡无账单，自动补了免税州账单地址
    assert seen_calls[1][2]["line1"]
    assert seen_calls[1][2]["postal_code"]
    assert seen_calls[1][2]["email"] == "buyer@example.com"
    # 卡 1 已被标死，卡 2 用量已满（1/1）
    assert pdata["stats"] == {"total": 2, "available": 0, "exhausted": 1, "dead": 1, "disabled": 0}
