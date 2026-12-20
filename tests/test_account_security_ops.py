"""Tests for 401 relogin, one-click password change, and full 2FA management."""

from __future__ import annotations

import base64
import json
from types import SimpleNamespace

import pytest


def _jwt(account_id: str | dict = "acct-1") -> str:
    if isinstance(account_id, dict):
        payload = account_id
    else:
        payload = {
            "https://api.openai.com/auth": {
                "chatgpt_account_id": account_id,
                "chatgpt_plan_type": "free",
            }
        }
    encoded = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return f"header.{encoded}.signature"


# ─────────────────────── mailbox provider resolution ───────────────────────


def test_build_mail_provider_supports_icloud_relay_remail_cf_and_missing(clean_db):
    from regix.providers.mail.cf_temp import CFTempEmailProvider
    from regix.providers.mail.icloud_relay import ICloudRelayProvider
    from regix.providers.mail.remail import RemailMailProvider
    from regix.services.codex_login import CodexLoginError, _NoMailboxProvider, build_mail_provider

    clean_db.import_accounts(
        "ic@example.com----https://mail.example.com/messages/tok123/ic@example.com",
        kind="icloud_relay",
    )
    p_ic = build_mail_provider("ic@example.com")
    assert isinstance(p_ic, ICloudRelayProvider)

    clean_db.save_remail_order(
        {
            "order_no": "ORD-1",
            "email": "rm@example.com",
            "suffix": "outlook",
            "service_mode": "purchase",
            "supply_policy": "private_first",
            "project_id": 1001,
            "order_status": "paid",
            "service_token": "st-secret-1",
        }
    )
    p_rm = build_mail_provider("rm@example.com")
    assert isinstance(p_rm, RemailMailProvider)
    assert p_rm._service_token == "st-secret-1"

    clean_db.save_mail_config(
        {
            "cf_api_url": "https://cf.example.com",
            "cf_domain": "cfbox.test",
            "cf_admin_token": "adm-tok",
        }
    )
    p_cf = build_mail_provider("user1@cfbox.test")
    assert isinstance(p_cf, CFTempEmailProvider)
    assert p_cf._current_email == "user1@cfbox.test"

    p_none = build_mail_provider("nomail@unknown.test", allow_missing=True)
    assert isinstance(p_none, _NoMailboxProvider)
    with pytest.raises(CodexLoginError):
        p_none.wait_for_otp("nomail@unknown.test")


# ─────────────────────── 401 relogin & plan_check ───────────────────────


def test_relogin_fast_paths_and_plan_check_auto_relogin(monkeypatch, clean_db):
    import regix.services.plan_check as pc
    import regix.services.token_ops as token_ops_module

    clean_db.save_registered(
        {
            "email": "rel@example.com",
            "password": "OldPassword123!",
            "access_token": "expired-at",
            "refresh_token": "rt-old",
            "totp_secret": "JBSWY3DPEHPK3PXP",
            "proxy": "socks5://127.0.0.1:1080",
        }
    )

    # 刷新缝统一在 token_ops（2026-12-07 起全应用唯一实现）
    monkeypatch.setattr(
        token_ops_module,
        "refresh_codex_token",
        lambda rt, timeout=30, proxy="", impersonate="": {
            "access_token": "fresh-at",
            "refresh_token": "rt-new",
            "id_token": "id-new",
        },
    )

    def _fake_check_account_plan(token, proxy_url="", device_id="", **_kwargs):
        if token == "expired-at":
            raise pc.PlanCheckError("access_token_unauthorized", http_status=401)
        return pc.AccountPlanResult(
            checked_at=pc.datetime.now(pc.timezone.utc),
            account_id="acct-1",
            current_plan_type="free",
            subscription_plan="chatgptfreeplan",
            has_active_subscription=False,
            expires_at=None,
            renews_at=None,
            plus_trial_eligible=True,
            plus_trial_campaign_id="plus-1-month-free",
        )

    monkeypatch.setattr(pc, "check_account_plan", _fake_check_account_plan)

    info = pc.check_registered_plan("rel@example.com", auto_relogin=True)
    assert info["status"] == "plus_eligible"
    assert info["relogged_in"] is True
    assert info["relogin_method"] == "codex_refresh"

    stored = clean_db.get_registered("rel@example.com")
    assert stored["access_token"] == "fresh-at"
    assert stored["refresh_token"] == "rt-new"
    assert stored["password"] == "OldPassword123!"
    assert stored["totp_secret"] == "JBSWY3DPEHPK3PXP"


def test_plan_check_auto_relogin_skips_banned_accounts(monkeypatch, clean_db):
    import regix.services.codex_login as cl
    import regix.services.plan_check as pc

    clean_db.save_registered(
        {
            "email": "banned@example.com",
            "access_token": "at-1",
            "refresh_token": "rt-1",
        }
    )
    called = []
    monkeypatch.setattr(cl, "relogin_account", lambda *a, **kw: called.append(a))
    monkeypatch.setattr(
        pc,
        "check_account_plan",
        lambda *a, **kw: (_ for _ in ()).throw(
            pc.PlanCheckError("account_deactivated", http_status=401)
        ),
    )

    info = pc.check_registered_plan("banned@example.com", auto_relogin=True)
    assert info["status"] == "banned"
    assert called == []


# ─────────────────────── one-click password change ───────────────────────


class _FakePwSession:
    def close(self):
        pass


class _FakePwFlow:
    def __init__(self, cfg, env_overrides=None, account_callback=None, *, behavior="reauth_ok"):
        self.session = _FakePwSession()
        self.behavior = behavior
        self.calls = []
        self.result = SimpleNamespace(
            to_dict=lambda: {
                "access_token": "pw-at",
                "refresh_token": "pw-rt",
                "id_token": "pw-id",
                "session_token": "pw-st",
                "cookie_header": "",
                "device_id": "dev-1",
                "csrf_token": "csrf-1",
                "session_json": "",
            }
        )

    def warmup(self):
        return True

    def get_csrf_token(self):
        return "csrf-1"

    def get_auth_url(self, csrf, email="", extra_params=None):
        self.calls.append(("get_auth_url", extra_params))
        return "https://auth.openai.com/authorize"

    def auth_oauth_init(self, auth_url):
        return "dev-1"

    def get_sentinel_token(self, device_id):
        return "sent-1"

    def authorize_continue(self, email, sentinel, **kwargs):
        if self.behavior == "reauth_fail_then_reset" and kwargs.get("trace_step") == "change_pw_reauth":
            return {"page": {"type": "login_password"}, "continue_url": "/log-in/password"}
        if kwargs.get("trace_step") == "change_pw_reauth":
            return {"page": {"type": "login_password"}, "continue_url": "/log-in/password"}
        return {"page": {"type": "reset_password_start"}}

    def login_password_verify(self, password):
        if self.behavior == "reauth_fail_then_reset":
            raise RuntimeError("密码登录失败: 401")
        return {"page": {"type": "reset_password_new_password"}, "continue_url": "/reset-password/new-password"}

    def _extract_page_type(self, step):
        return (step.get("page") or {}).get("type", "")

    def _extract_continue_url_from_step(self, step):
        return step.get("continue_url", "")

    def _normalize_continue_url(self, url):
        return url or ""

    def _solve_mfa_challenge_step(self, step, continue_url, email):
        return self._extract_page_type(step), self._normalize_continue_url(continue_url)

    def password_reset_send_otp(self):
        self.calls.append(("password_reset_send_otp",))
        return {}

    def verify_otp(self, code):
        self.calls.append(("verify_otp", code))
        return {"page": {"type": "reset_password_new_password"}, "continue_url": "/reset-password/new-password"}

    def submit_new_password(self, new_password, add_mode=False, device_id=""):
        self.calls.append(("submit_new_password", new_password, add_mode))
        return {"continue_url": "https://chatgpt.com/api/auth/callback/openai?code=abc"}

    def follow_redirect_chain(self, cu):
        return cu, cu

    def _consume_callback_for_session(self, cu):
        if self.behavior == "token_refresh_boom":
            raise RuntimeError("session refresh failed")
        return True

    def get_auth_session(self):
        return "pw-st", "pw-at"

    def oauth_codex_rt_exchange(self, mail_provider=None):
        if self.behavior == "token_refresh_boom":
            raise RuntimeError("codex exchange failed")
        return True


def test_change_password_reauth_and_fallback_and_early_persist(monkeypatch, clean_db):
    import regix.services.password_change as pc

    clean_db.save_registered(
        {
            "email": "pw@example.com",
            "password": "OldPassword123!",
            "access_token": _jwt(),
            "totp_secret": "JBSWY3DPEHPK3PXP",
        }
    )

    monkeypatch.setattr(
        pc,
        "AuthFlow",
        lambda cfg, env_overrides=None, account_callback=None, fingerprint=None: _FakePwFlow(
            cfg, env_overrides, account_callback, behavior="reauth_ok"
        ),
    )
    res = pc.change_account_password("pw@example.com", new_password="NewStrongPassword#1", mode="auto")
    assert res["ok"] is True
    assert res["mode"] == "reauth"
    assert res["tokens_refreshed"] is True
    assert clean_db.get_registered("pw@example.com")["password"] == "NewStrongPassword#1"

    # Fallback from reauth -> reset
    class _FakeMail:
        def wait_for_otp(self, *a, **kw):
            return "654321"

    monkeypatch.setattr(pc, "build_mail_provider", lambda *a, **kw: _FakeMail())
    monkeypatch.setattr(
        pc,
        "AuthFlow",
        lambda cfg, env_overrides=None, account_callback=None, fingerprint=None: _FakePwFlow(
            cfg, env_overrides, account_callback, behavior="reauth_fail_then_reset"
        ),
    )
    res2 = pc.change_account_password("pw@example.com", new_password="NewStrongPassword#2", mode="auto")
    assert res2["ok"] is True
    assert res2["mode"] == "reset"
    assert clean_db.get_registered("pw@example.com")["password"] == "NewStrongPassword#2"

    # Password still saved even if token refresh throws
    monkeypatch.setattr(
        pc,
        "AuthFlow",
        lambda cfg, env_overrides=None, account_callback=None, fingerprint=None: _FakePwFlow(
            cfg, env_overrides, account_callback, behavior="token_refresh_boom"
        ),
    )
    res3 = pc.change_account_password("pw@example.com", new_password="NewStrongPassword#3", mode="reauth")
    assert res3["ok"] is True
    assert res3["tokens_refreshed"] is False
    assert clean_db.get_registered("pw@example.com")["password"] == "NewStrongPassword#3"


# ─────────────────────── full 2FA management & API/CLI ───────────────────────


class _Fake2FASession:
    def __init__(self, *, fail_disable=False, fail_enroll=False):
        self.fail_disable = fail_disable
        self.fail_enroll = fail_enroll
        self.disabled = False

    def get(self, url, headers=None, timeout=None):
        if self.disabled:
            return SimpleNamespace(
                status_code=200,
                text="",
                json=lambda: {"mfa_enabled": True, "factors": {"totp": [{"id": "factor-new"}]}},
            )
        return SimpleNamespace(
            status_code=200,
            text="",
            json=lambda: {"mfa_enabled": True, "factors": {"totp": [{"id": "factor-old"}]}},
        )

    def post(self, url, headers=None, json=None, timeout=None):
        if url.endswith("/disable_in_house"):
            if self.fail_disable:
                return SimpleNamespace(status_code=500, text="err", json=lambda: {})
            self.disabled = True
            return SimpleNamespace(status_code=200, text="", json=lambda: {"success": True})
        if url.endswith("/mfa/enroll"):
            if self.fail_enroll:
                return SimpleNamespace(status_code=500, text="err", json=lambda: {})
            return SimpleNamespace(
                status_code=200,
                text="",
                json=lambda: {
                    "secret": "JBSWY3DPEHPK3PXP",
                    "session_id": "sid-2",
                    "factor": {"id": "factor-new"},
                },
            )
        if url.endswith("/activate_enrollment"):
            return SimpleNamespace(status_code=200, text="", json=lambda: {"success": True})
        return SimpleNamespace(status_code=404, text="", json=lambda: {})

    def close(self):
        pass


class _Fake2FAFlow:
    def __init__(self, session):
        self.session = session

    def _common_headers(self, url):
        return {}


def test_rotate_and_disable_2fa_and_totp_code(monkeypatch, clean_db):
    import regix.services.codex_login as cl
    import regix.services.two_factor as tf

    clean_db.save_registered(
        {
            "email": "mfa@example.com",
            "password": "Pw123456789!",
            "access_token": _jwt(),
            "totp_secret": "MFRGGZDFMZTWQ2LK",
            "totp_factor_id": "factor-old",
        }
    )

    code_info = tf.get_totp_code("mfa@example.com")
    assert code_info["ok"] is True
    assert len(code_info["code"]) == 6 and code_info["code"].isdigit()
    assert 1 <= code_info["remaining"] <= 30

    # 1) disable failure preserves old secret
    monkeypatch.setattr(
        cl,
        "login_and_exchange",
        lambda email, proxy="", otp_timeout=180, save=True: (
            _Fake2FAFlow(_Fake2FASession(fail_disable=True)),
            {"access_token": _jwt()},
            {},
        ),
    )
    fail_res = tf.rotate_totp_2fa("mfa@example.com")
    assert fail_res["ok"] is False
    assert fail_res["reason"] == "disable_failed"
    assert clean_db.get_registered("mfa@example.com")["totp_secret"] == "MFRGGZDFMZTWQ2LK"

    # 2) enroll failure after disable clears stale secret
    monkeypatch.setattr(
        cl,
        "login_and_exchange",
        lambda email, proxy="", otp_timeout=180, save=True: (
            _Fake2FAFlow(_Fake2FASession(fail_enroll=True)),
            {"access_token": _jwt()},
            {},
        ),
    )
    enroll_fail = tf.rotate_totp_2fa("mfa@example.com")
    assert enroll_fail["ok"] is False
    assert enroll_fail["reason"] == "disabled_but_enroll_failed"
    assert clean_db.get_registered("mfa@example.com")["totp_secret"] == ""

    # 3) full rotate success
    clean_db.update_registered_manual("mfa@example.com", totp_secret="MFRGGZDFMZTWQ2LK")
    monkeypatch.setattr(
        cl,
        "login_and_exchange",
        lambda email, proxy="", otp_timeout=180, save=True: (
            _Fake2FAFlow(_Fake2FASession()),
            {"access_token": _jwt()},
            {},
        ),
    )
    rot_res = tf.rotate_totp_2fa("mfa@example.com")
    assert rot_res["ok"] is True
    assert rot_res["rotated"] is True
    assert rot_res["totp_secret"] == "JBSWY3DPEHPK3PXP"
    assert clean_db.get_registered("mfa@example.com")["totp_secret"] == "JBSWY3DPEHPK3PXP"

    # 4) disable success
    dis_res = tf.disable_totp_2fa("mfa@example.com")
    assert dis_res["ok"] is True
    assert clean_db.get_registered("mfa@example.com")["totp_secret"] == ""


def test_security_api_routes_and_cli_parser(monkeypatch, clean_db):
    import regix.api.app as app_module
    import regix.services.codex_login as cl
    import regix.services.password_change as pc
    import regix.services.plan_check as plan_check
    import regix.services.two_factor as tf
    from fastapi.testclient import TestClient
    from regix.cli.main import build_parser

    clean_db.save_registered(
        {
            "email": "apiops@example.com",
            "password": "OldPassword123!",
            "access_token": _jwt(),
            "totp_secret": "JBSWY3DPEHPK3PXP",
        }
    )

    monkeypatch.setattr(app_module, "ADMIN_PASSWORD", "")
    app_module._AUTH_FAILED_TIMES.clear()
    client = TestClient(app_module.app)

    monkeypatch.setattr(
        cl,
        "relogin_account",
        lambda email, **kw: {"ok": True, "email": email, "method": "protocol_login"},
    )
    monkeypatch.setattr(
        plan_check,
        "check_registered_plan",
        lambda email, **kw: {"status": "free", "label": "Free"},
    )
    r_rel = client.post("/api/registered/relogin", json={"emails": ["apiops@example.com"]})
    assert r_rel.status_code == 200
    assert r_rel.json()["results"]["apiops@example.com"]["ok"] is True

    monkeypatch.setattr(
        pc,
        "change_account_password",
        lambda email, **kw: {"ok": True, "email": email, "password": "NewPassword#999", "mode": "reauth"},
    )
    monkeypatch.setattr(
        tf,
        "rotate_totp_2fa",
        lambda email, **kw: {"ok": True, "email": email, "totp_secret": "NEWSECRET234567", "factor_id": "f2", "rotated": True},
    )
    r_pw = client.post(
        "/api/registered/change_password",
        json={"email": "apiops@example.com", "also_rotate_2fa": True},
    )
    assert r_pw.status_code == 200
    assert r_pw.json()["password"] == "NewPassword#999"
    assert r_pw.json()["totp_rotated"] is True

    r_code = client.get("/api/registered/apiops@example.com/totp_code")
    assert r_code.status_code == 200
    assert len(r_code.json()["code"]) == 6

    parser = build_parser()
    assert parser.parse_args(["relogin", "a@b.com", "--force"]).force is True
    assert parser.parse_args(["change-password", "a@b.com", "--mode", "reset"]).mode == "reset"
    assert parser.parse_args(["rotate-2fa", "a@b.com"]).command == "rotate-2fa"
    assert parser.parse_args(["disable-2fa", "a@b.com"]).command == "disable-2fa"


def test_mfa_challenge_id_and_submit_strip_query(monkeypatch):
    from regix.config import Config
    from regix.openai.auth_flow import AuthFlow

    flow = AuthFlow(Config())
    try:
        # 1) Extracts from step payload factor_id
        cid1 = flow._extract_mfa_challenge_id(
            {"page": {"payload": {"factor_id": "fac_123?auth_page=xyz"}}},
            "https://auth.openai.com/mfa-challenge/fac_other?auth_page=xyz",
        )
        assert cid1 == "fac_123"

        # 2) Extracts clean ID from continue_url with ?auth_page=...
        cid2 = flow._extract_mfa_challenge_id(
            {},
            "https://auth.openai.com/mfa-challenge/6aef1c7a70c48191aae27564db92ccb8?auth_page=MbLkeE9FVq6B",
        )
        assert cid2 == "6aef1c7a70c48191aae27564db92ccb8"

        # 3) submit_mfa_totp strips ?auth_page=..., uses verify_mfa sentinel, and skips GET
        captured = {}
        flow.result.device_id = "dev-123"
        monkeypatch.setattr(
            flow,
            "get_sentinel_token_for_flow",
            lambda did, flow_name: ("st-mfa", "so-mfa") if flow_name == "verify_mfa" else ("", ""),
        )

        def fake_get(*args, **kwargs):
            raise AssertionError("submit_mfa_totp should not issue an extra GET to /mfa-challenge/")

        def fake_post(url, headers=None, json=None, timeout=None):
            captured["url"] = url
            captured["headers"] = headers or {}
            captured["json"] = json
            return SimpleNamespace(
                status_code=200,
                text='{"continue_url": "https://chatgpt.com/"}',
                headers={},
                json=lambda: {"continue_url": "https://chatgpt.com/"},
            )

        orig_session = flow.session
        flow.session = SimpleNamespace(get=fake_get, post=fake_post, close=orig_session.close)
        try:
            res = flow.submit_mfa_totp("123456", "6aef1c7a70c48191?auth_page=abc")
        finally:
            flow.session = orig_session
        assert res["continue_url"] == "https://chatgpt.com/"
        assert captured["url"] == "https://auth.openai.com/api/accounts/mfa/verify"
        assert captured["json"] == {"code": "123456", "type": "totp", "id": "6aef1c7a70c48191"}
        assert captured["headers"]["Referer"] == "https://auth.openai.com/mfa-challenge/6aef1c7a70c48191"
        assert captured["headers"]["openai-sentinel-token"] == "st-mfa"
    finally:
        flow.session.close()


def test_rotate_impersonate_session_preserves_non_cf_cookies(monkeypatch):
    from regix.config import Config
    from regix.openai.auth_flow import AuthFlow
    import regix.openai.client as client_mod

    flow = AuthFlow(Config())
    try:
        # 随机滚到的家族可能只有一条候选（如 firefox 仅 firefox133 存活），
        # 无候选可换时 _rotate 返回 False —— 那是行为不是 bug。把候选钉死成
        # 两条，本测试只测它该测的：旋转时非 CF cookie 的保留。
        flow._impersonate_candidates = ["chrome146", "chrome150"]
        flow._impersonate_idx = 0
        flow.session.cookies.set("__Secure-next-auth.state", "state-val", domain="chatgpt.com")
        flow.session.cookies.set("__Host-next-auth.csrf-token", "csrf-val", domain="chatgpt.com")
        flow.session.cookies.set("oai-did", "did-val", domain=".openai.com")
        flow.session.cookies.set("__cf_bm", "cf-bm-val", domain=".auth.openai.com")
        flow.session.cookies.set("cf_clearance", "cf-clear-val", domain=".chatgpt.com")

        class _DummyJar(list):
            pass

        class _DummyCookies:
            def __init__(self):
                self.jar = _DummyJar()
                self._map = {}

            def set(self, name, value, domain=None, path="/"):
                self._map[name] = value
                self.jar.append(SimpleNamespace(name=name, value=value, domain=domain or "", path=path))

            def get(self, name, default=""):
                return self._map.get(name, default)

        class _DummySession:
            def __init__(self):
                self.cookies = _DummyCookies()

            def close(self):
                pass

        monkeypatch.setattr(client_mod, "create_http_session", lambda **kw: _DummySession())
        assert flow._rotate_impersonate_session() is True
        assert flow.session.cookies.get("__Secure-next-auth.state") == "state-val"
        assert flow.session.cookies.get("__Host-next-auth.csrf-token") == "csrf-val"
        assert flow.session.cookies.get("oai-did") == "did-val"
        assert flow.session.cookies.get("__cf_bm") == ""
        assert flow.session.cookies.get("cf_clearance") == ""
    finally:
        flow.session.close()


def test_codex_drive_login_solves_mfa_after_otp(monkeypatch):
    from regix.config import Config
    from regix.openai.auth_flow import AuthFlow

    flow = AuthFlow(Config())
    try:
        flow.result.email = "2fa@example.com"
        flow.result.totp_secret = "JBSWY3DPEHPK3PXP"
        flow.result.device_id = "dev-1"

        monkeypatch.setattr(flow, "get_sentinel_token", lambda did: "sent-1")
        monkeypatch.setattr(
            flow,
            "authorize_continue",
            lambda **kw: {
                "page": {"type": "email_otp_verification"},
                "continue_url": "https://auth.openai.com/email-verification",
            },
        )
        monkeypatch.setattr(flow, "kickoff_otp_delivery", lambda mode: True)
        monkeypatch.setattr(
            flow,
            "verify_otp",
            lambda code: {
                "page": {
                    "type": "mfa_challenge",
                    "payload": {"factor_id": "fac_999"},
                },
                "continue_url": "https://auth.openai.com/mfa-challenge/fac_999?auth_page=tok",
            },
        )
        mfa_calls = []
        monkeypatch.setattr(
            flow,
            "submit_mfa_totp",
            lambda code, cid: (
                mfa_calls.append((code, cid)) or {"continue_url": "https://auth.openai.com/consent"}
            ),
        )
        fake_mail = SimpleNamespace(wait_for_otp=lambda *a, **kw: "654321")
        out = flow._codex_drive_login_from_log_in(mail_provider=fake_mail)
        assert out == "https://auth.openai.com/consent"
        assert len(mfa_calls) == 1
        assert len(mfa_calls[0][0]) == 6
        assert mfa_calls[0][1] == "fac_999"
    finally:
        flow.session.close()


def test_fetch_web_session_after_codex_preserves_codex_at(monkeypatch):
    from regix.config import Config
    from regix.openai.auth_flow import AuthFlow
    from regix.services.codex_login import _fetch_web_session_after_codex

    flow = AuthFlow(Config())
    try:
        flow.result.access_token = "codex-at-123"
        monkeypatch.setattr(flow, "get_csrf_token", lambda: "csrf-1")
        monkeypatch.setattr(
            flow,
            "get_auth_url",
            lambda csrf, extra_params=None: "https://auth.openai.com/oauth/authorize?prompt=login&client_id=app_1",
        )
        seen_urls = []
        monkeypatch.setattr(
            flow,
            "follow_redirect_chain",
            lambda url: (seen_urls.append(url) or ("https://chatgpt.com/api/auth/callback/openai?code=abc", "https://chatgpt.com/")),
        )
        consumed = []
        monkeypatch.setattr(flow, "_consume_callback_for_session", lambda url: consumed.append(url) or True)

        def fake_get_auth_session():
            flow.result.session_token = "st-web-123"
            flow.result.session_json = '{"accessToken":"web-at"}'
            flow.result.access_token = "web-at"
            return "st-web-123", "web-at"

        monkeypatch.setattr(flow, "get_auth_session", fake_get_auth_session)
        _fetch_web_session_after_codex(flow)

        assert seen_urls == ["https://auth.openai.com/oauth/authorize?client_id=app_1"]
        assert consumed == ["https://chatgpt.com/api/auth/callback/openai?code=abc"]
        assert flow.result.session_token == "st-web-123"
        assert flow.result.session_json == '{"accessToken":"web-at"}'
        assert flow.result.access_token == "codex-at-123"
    finally:
        flow.session.close()


def test_outlook_allow_tm1_flag(monkeypatch):
    import mailkit
    from regix.providers.mail.outlook import OutlookMailProvider

    seen = []

    def fake_wait(*args, **kwargs):
        seen.append(kwargs.get("excluded_sender_domains"))
        return "123456"

    monkeypatch.setattr(mailkit, "wait_for_outlook_code", fake_wait)
    p = OutlookMailProvider("u@outlook.com", "pw", "cid", "rt-12345678901234567890")
    assert p.wait_for_otp("u@outlook.com", timeout=5) == "123456"
    p._allow_tm1 = True
    assert p.wait_for_otp("u@outlook.com", timeout=5) == "123456"
    assert seen == [("tm1.openai.com",), ()]


def test_change_password_reset_handles_email_otp_verification(monkeypatch, clean_db):
    import regix.services.password_change as pc

    clean_db.save_registered(
        {
            "email": "otp-reset@example.com",
            "password": "OldPassword123!",
            "access_token": _jwt(),
        }
    )

    calls = []

    class _OtpResetFlow(_FakePwFlow):
        def authorize_continue(self, email, sentinel, **kwargs):
            calls.append(("authorize_continue", kwargs.get("trace_step")))
            return {
                "page": {"type": "email_otp_verification"},
                "continue_url": "https://auth.openai.com/email-verification",
            }

        def kickoff_otp_delivery(self, mode=""):
            calls.append(("kickoff_otp_delivery", mode))
            return True

        def password_reset_send_otp(self):
            raise AssertionError("should not call password_reset_send_otp in email_otp_verification state")

    monkeypatch.setattr(pc, "build_mail_provider", lambda *a, **kw: SimpleNamespace(wait_for_otp=lambda *a, **kw: "112233"))
    monkeypatch.setattr(
        pc,
        "AuthFlow",
        lambda cfg, env_overrides=None, account_callback=None, fingerprint=None: _OtpResetFlow(cfg, env_overrides, account_callback),
    )
    res = pc.change_account_password("otp-reset@example.com", new_password="NewStrongPassword#9", mode="reset")
    assert res["ok"] is True
    assert res["mode"] == "reset"
    assert ("kickoff_otp_delivery", "existing_change_pw_reset") in calls
    assert clean_db.get_registered("otp-reset@example.com")["password"] == "NewStrongPassword#9"


def test_change_password_uses_add_mode_when_eligible(monkeypatch, clean_db):
    import regix.services.password_change as pc

    clean_db.save_registered(
        {
            "email": "addpw@example.com",
            "password": "OldPassword123!",
            "access_token": _jwt(),
        }
    )

    flow_holder = {}

    def _make_flow(cfg, env_overrides=None, account_callback=None, fingerprint=None):
        f = _FakePwFlow(cfg, env_overrides, account_callback, behavior="reauth_ok")
        flow_holder["flow"] = f
        return f

    monkeypatch.setattr(pc, "_check_password_action", lambda row, proxy="": "add")
    monkeypatch.setattr(pc, "AuthFlow", _make_flow)
    res = pc.change_account_password("addpw@example.com", new_password="NewStrongPassword#Add", mode="auto")
    assert res["ok"] is True
    assert res["action"] == "add"
    calls = flow_holder["flow"].calls
    auth_call = [c for c in calls if c[0] == "get_auth_url"][0]
    assert auth_call[1]["post_login_add_password"] == "true"
    sub_call = [c for c in calls if c[0] == "submit_new_password"][0]
    assert sub_call[2] is True


def test_step_allows_password_and_switch_flows(monkeypatch, clean_db):
    import pytest
    from regix.config import Config
    from regix.openai.auth_flow import AuthFlow
    from regix.openai.client import ClientMixin
    import regix.services.codex_login as cl
    import regix.services.password_change as pc

    assert ClientMixin._step_allows_password(
        {"page": {"payload": {"login_methods": [{"type": "passwordless_otp"}, {"type": "password"}]}}}
    ) is True
    assert ClientMixin._step_allows_password(
        {"page": {"payload": {"login_methods": [{"type": "passwordless_otp"}]}}}
    ) is False

    # 1) _codex_drive_login_from_log_in switches from email_otp_verification -> password + MFA without OTP
    flow = AuthFlow(Config())
    try:
        flow.result.email = "pwswitch@example.com"
        flow.result.password = "OldPassword123!"
        flow.result.totp_secret = "JBSWY3DPEHPK3PXP"
        flow.result.device_id = "dev-1"
        monkeypatch.setattr(flow, "get_sentinel_token", lambda did: "sent-1")
        monkeypatch.setattr(
            flow,
            "authorize_continue",
            lambda **kw: {
                "page": {
                    "type": "email_otp_verification",
                    "payload": {"login_methods": [{"type": "passwordless_otp"}, {"type": "password"}]},
                },
                "continue_url": "https://auth.openai.com/email-verification",
            },
        )
        monkeypatch.setattr(
            flow,
            "login_password_verify",
            lambda pw: {
                "page": {"type": "mfa_challenge", "payload": {"factor_id": "fac_switch"}},
                "continue_url": "https://auth.openai.com/mfa-challenge/fac_switch?auth_page=xyz",
            },
        )
        monkeypatch.setattr(
            flow,
            "submit_mfa_totp",
            lambda code, cid: {"continue_url": "https://auth.openai.com/consent"},
        )
        no_otp_mail = SimpleNamespace(
            wait_for_otp=lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should not wait for OTP"))
        )
        out = flow._codex_drive_login_from_log_in(mail_provider=no_otp_mail)
        assert out == "https://auth.openai.com/consent"
    finally:
        flow.session.close()

    # 2) change_account_password switches to password + MFA without touching mailbox when OpenAI advances
    clean_db.save_registered(
        {
            "email": "pwswitch@example.com",
            "password": "OldPassword123!",
            "totp_secret": "JBSWY3DPEHPK3PXP",
            "access_token": _jwt(),
        }
    )

    class _SwitchPwFlow(_FakePwFlow):
        def _step_allows_password(self, step):
            return ClientMixin._step_allows_password(step)

        def authorize_continue(self, email, sentinel, **kwargs):
            return {
                "page": {
                    "type": "email_otp_verification",
                    "payload": {"login_methods": [{"type": "passwordless_otp"}, {"type": "password"}]},
                },
                "continue_url": "https://auth.openai.com/email-verification",
            }

    monkeypatch.setattr(pc, "_check_password_action", lambda row, proxy="": "reset")
    monkeypatch.setattr(
        pc,
        "build_mail_provider",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should not require mailbox when pw+mfa succeeds")),
    )
    monkeypatch.setattr(
        pc,
        "AuthFlow",
        lambda cfg, env_overrides=None, account_callback=None, fingerprint=None: _SwitchPwFlow(cfg, env_overrides, account_callback),
    )
    res_ok = pc.change_account_password("pwswitch@example.com", new_password="NewStrongPassword#10", mode="auto")
    assert res_ok["ok"] is True
    assert res_ok["mode"] == "reauth"

    # 3) If OpenAI still forces email_otp_verification after pw+MFA and no mailbox exists, raise clear error
    class _ForcedOtpAfterPwFlow(_SwitchPwFlow):
        def login_password_verify(self, password):
            return {
                "page": {"type": "email_otp_verification"},
                "continue_url": "https://auth.openai.com/email-verification",
            }

    def _missing_mail(*a, **kw):
        raise cl.CodexLoginError("号池里没有 pwswitch@example.com，取不到验证码用的邮箱凭证")

    monkeypatch.setattr(pc, "build_mail_provider", _missing_mail)
    monkeypatch.setattr(
        pc,
        "AuthFlow",
        lambda cfg, env_overrides=None, account_callback=None, fingerprint=None: _ForcedOtpAfterPwFlow(cfg, env_overrides, account_callback),
    )
    with pytest.raises(pc.PasswordChangeError, match="旧密码与 2FA 已验证通过，但 OpenAI 仍强制要求邮箱验证码确认改密"):
        pc.change_account_password("pwswitch@example.com", new_password="NewStrongPassword#11", mode="auto")


def test_cpa_and_sub2api_json_export_and_api(monkeypatch, clean_db):
    import base64
    import io
    import json
    import zipfile
    import regix.api.app as app_module
    import regix.services.token_ops as token_ops_module
    from fastapi.testclient import TestClient
    from regix.services import export_formats

    # 库里存的是网页 NextAuth 风格 token（aud 只有 api.openai.com/v1），
    # CPA / Sub2API 上游不认 —— 导出前必须刷成 Codex 风格。
    web_at1 = _jwt({"https://api.openai.com/auth": {"chatgpt_account_id": "acct-1", "chatgpt_user_id": "user-1", "organization_id": "org-1"}, "exp": 1900000000})
    web_at2 = _jwt({"https://api.openai.com/auth": {"chatgpt_account_id": "acct-2", "chatgpt_user_id": "user-2", "organization_id": "org-2"}, "exp": 1900000000})

    # 刷新端点吐出来的 Codex 风格 token（claim 层面与网页风格区分不开，
    # 所以导出永远用「现刷出来的那张」，见 _refresh_rows_to_codex 的注释）
    codex_at1 = _jwt({
        "aud": ["https://api.openai.com/v1"],
        "https://api.openai.com/auth": {"chatgpt_account_id": "acct-1", "chatgpt_user_id": "user-1", "organization_id": "org-1"},
        "exp": 1900000000,
    })
    codex_at2 = _jwt({
        "aud": ["https://api.openai.com/v1"],
        "https://api.openai.com/auth": {"chatgpt_account_id": "acct-2", "chatgpt_user_id": "user-2", "organization_id": "org-2"},
        "exp": 1900000000,
    })

    def fake_refresh(rt, *, timeout=30, proxy="", impersonate=""):
        # 轮换是幂等的：rt-1 和 rt-1-new 都换回同一组（真实端点会一直往前滚）
        mapping = {
            "rt-1": (codex_at1, "rt-1-new", "id-1"),
            "rt-1-new": (codex_at1, "rt-1-new", "id-1"),
            "rt-2": (codex_at2, "rt-2-new", "id-2"),
            "rt-2-new": (codex_at2, "rt-2-new", "id-2"),
        }
        if rt not in mapping:
            raise RuntimeError(f"refresh failed for {rt}")
        at, new_rt, idt = mapping[rt]
        return {"access_token": at, "refresh_token": new_rt, "id_token": idt, "expires_in": 3600}

    monkeypatch.setattr(token_ops_module, "refresh_codex_token", fake_refresh)

    clean_db.save_registered({"email": "cpa1@example.com", "access_token": web_at1, "refresh_token": "rt-1"})
    clean_db.save_registered({"email": "cpa2@example.com", "access_token": web_at2, "refresh_token": "rt-2"})
    clean_db.save_registered({"email": "empty-at@example.com", "password": "only-password"})
    clean_db.save_registered({"email": "bad-rt@example.com", "access_token": web_at1, "refresh_token": "rt-dead"})
    # 有 AT 没 RT：claim 层面分不出风格，不许拿库存 token 兜底 -> 必须跳过
    clean_db.save_registered({"email": "imported@example.com", "access_token": codex_at2})

    # 1) 单号：导出的是刷新后的 Codex token，不是库存网页 token
    blob1, fname1, mime1, cnt1, skip1 = export_formats.render_cpa_download([clean_db.get_registered("cpa1@example.com")])
    assert fname1 == "cpa1@example.com.json"
    assert mime1 == "application/json; charset=utf-8"
    assert cnt1 == 1
    assert skip1 == []
    doc1 = json.loads(blob1.decode("utf-8"))
    assert doc1["type"] == "codex"
    assert doc1["email"] == "cpa1@example.com"
    assert doc1["account_id"] == "acct-1"
    assert doc1["access_token"] == codex_at1
    assert doc1["refresh_token"] == "rt-1-new"
    assert doc1["id_token"] == "id-1"

    # 轮换出的新 RT 已落库（旧 RT 当场作废，不落库号就废了）
    row1 = clean_db.get_registered("cpa1@example.com")
    assert row1["refresh_token"] == "rt-1-new"
    assert row1["access_token"] == codex_at1
    assert row1["id_token"] == "id-1"

    # 2) 多号：刷不动的（无凭证 / RT 已死）跳过并说明原因，其余进 zip
    blob2, fname2, mime2, cnt2, skip2 = export_formats.render_cpa_download([
        clean_db.get_registered("cpa1@example.com"),
        clean_db.get_registered("empty-at@example.com"),
        clean_db.get_registered("bad-rt@example.com"),
        clean_db.get_registered("cpa2@example.com"),
    ])
    assert fname2 == "cpa_json.zip"
    assert mime2 == "application/zip"
    assert cnt2 == 2
    assert {s["email"] for s in skip2} == {"empty-at@example.com", "bad-rt@example.com"}
    assert any("刷新失败" in s["reason"] for s in skip2)
    with zipfile.ZipFile(io.BytesIO(blob2), "r") as zf:
        assert sorted(zf.namelist()) == ["cpa1@example.com.json", "cpa2@example.com.json"]
        assert json.loads(zf.read("cpa2@example.com.json").decode("utf-8"))["account_id"] == "acct-2"

    # 3) 有 AT 没 RT：没有可靠判别就不许兜底，跳过并说明原因
    with pytest.raises(ValueError, match="缺 refresh_token"):
        export_formats.render_cpa_download([clean_db.get_registered("imported@example.com")])

    # 4) Sub2API JSON -> sub2api-data v1
    sblob, sfname, smime, scnt, sskip = export_formats.render_sub2api_download([
        clean_db.get_registered("cpa1@example.com"),
        clean_db.get_registered("cpa2@example.com"),
    ])
    assert sfname == "sub2api_data.json"
    assert smime == "application/json; charset=utf-8"
    assert scnt == 2
    assert sskip == []
    sdoc = json.loads(sblob.decode("utf-8"))
    assert sdoc["type"] == "sub2api-data"
    assert sdoc["version"] == 1
    assert len(sdoc["accounts"]) == 2
    assert sdoc["accounts"][0]["credentials"]["chatgpt_account_id"] == "acct-1"
    assert sdoc["accounts"][0]["credentials"]["access_token"] == codex_at1
    assert sdoc["accounts"][0]["credentials"]["token_type"] == "Bearer"
    assert sdoc["accounts"][0]["group_ids"] == [2]

    # 5) 全部刷不动 -> ValueError 聚合原因
    with pytest.raises(ValueError, match="rt-dead"):
        export_formats.render_cpa_download([clean_db.get_registered("bad-rt@example.com")])

    # 6) FastAPI /api/registered/export endpoint
    monkeypatch.setattr(app_module, "ADMIN_PASSWORD", "")
    app_module._AUTH_FAILED_TIMES.clear()
    client = TestClient(app_module.app)

    r_single = client.post("/api/registered/export", json={"format": "cpa_json", "emails": ["cpa1@example.com"]})
    assert r_single.status_code == 200
    assert r_single.json()["filename"] == "cpa1@example.com.json"
    assert r_single.json()["count"] == 1
    assert r_single.json()["skipped"] == []
    assert json.loads(base64.b64decode(r_single.json()["b64"]).decode("utf-8"))["email"] == "cpa1@example.com"

    r_sub2 = client.post("/api/registered/export", json={"format": "sub2api_json", "emails": ["cpa1@example.com"]})
    assert r_sub2.status_code == 200
    assert r_sub2.json()["filename"] == "cpa1@example.com_sub2api.json"
    assert json.loads(base64.b64decode(r_sub2.json()["b64"]).decode("utf-8"))["type"] == "sub2api-data"

    # 部分失败：skipped 随响应带回
    r_partial = client.post(
        "/api/registered/export",
        json={"format": "cpa_json", "emails": ["cpa1@example.com", "empty-at@example.com"]},
    )
    assert r_partial.status_code == 200
    assert r_partial.json()["count"] == 1
    assert [s["email"] for s in r_partial.json()["skipped"]] == ["empty-at@example.com"]

    r_empty = client.post("/api/registered/export", json={"format": "cpa_json", "emails": ["empty-at@example.com"]})
    assert r_empty.status_code == 400


def test_relogin_dead_rt_skips_session_fast_path_and_full_logs(monkeypatch, clean_db):
    """RT 已死（刷新 401）时:session 快路救不了 RT,必须走完整重登换新 Codex RT。
    实网事故:重登返回 session_refresh 成功,但旧死 RT 残留 → 导出 401。"""
    import regix.services.codex_login as cl
    import regix.services.token_ops as token_ops_module

    clean_db.save_registered({
        "email": "deadrt@example.com", "password": "Pw123456789!abc",
        "access_token": "old-at", "refresh_token": "dead-rt",
        "totp_secret": "JBSWY3DPEHPK3PXP",
    })

    def boom(rt, *, timeout=30, proxy="", impersonate=""):
        raise RuntimeError("Codex token 刷新失败 HTTP 401: refresh_token_invalidated")

    monkeypatch.setattr(token_ops_module, "refresh_codex_token", boom)
    called = {"session": 0, "full": 0}

    def fake_session(email, row, *, proxy=""):
        called["session"] += 1
        return {"ok": True, "email": email, "method": "session_refresh",
                "has_access_token": True, "has_refresh_token": True, "has_session_token": True}

    def fake_full(email, *, proxy="", otp_timeout=180, save=True,
                  require_refresh_token=False, fingerprint=None):
        called["full"] += 1
        return (
            SimpleNamespace(_fingerprint={"impersonate": "chrome150"}),
            {"access_token": "new-codex-at", "refresh_token": "new-rt", "session_token": "st"},
            {"access_token": "new-codex-at", "refresh_token": "new-rt", "session_token": "st"},
        )

    monkeypatch.setattr(cl, "_try_refresh_via_session_token", fake_session)
    monkeypatch.setattr(cl, "login_and_exchange", fake_full)
    monkeypatch.setattr(cl, "_close_flow_session", lambda flow: None)

    res = cl.relogin_account("deadrt@example.com")
    assert res["method"] == "protocol_login"
    assert called == {"session": 0, "full": 1}  # 跳过 session 快路,直接完整登录


def test_relogin_dead_rt_falls_back_to_session_when_full_login_fails(monkeypatch, clean_db):
    """RT 已死 + 完整重登走不通(无密码/TOTP) → 退回 session 快路保底,不裸抛。"""
    import regix.services.codex_login as cl
    import regix.services.token_ops as token_ops_module

    clean_db.save_registered({
        "email": "nopw-deadrt@example.com", "access_token": "old-at", "refresh_token": "dead-rt",
    })

    def boom(rt, *, timeout=30, proxy="", impersonate=""):
        raise RuntimeError("refresh_token_invalidated")

    monkeypatch.setattr(token_ops_module, "refresh_codex_token", boom)

    def fake_full(*a, **k):
        raise cl.CodexLoginError("缺密码,无法完整重登")

    def fake_session(email, row, *, proxy=""):
        return {"ok": True, "email": email, "method": "session_refresh",
                "has_access_token": True, "has_refresh_token": True, "has_session_token": True}

    monkeypatch.setattr(cl, "login_and_exchange", fake_full)
    monkeypatch.setattr(cl, "_try_refresh_via_session_token", fake_session)
    res = cl.relogin_account("nopw-deadrt@example.com")
    assert res["method"] == "session_refresh"
