"""Tests for 401 relogin, one-click password change, and full 2FA management."""

from __future__ import annotations

import base64
import json
from types import SimpleNamespace

import pytest


def _jwt(account_id: str = "acct-1") -> str:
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
    import regix.services.codex_login as cl
    import regix.services.plan_check as pc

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

    monkeypatch.setattr(
        cl,
        "refresh_codex_token",
        lambda rt, proxy="": {
            "access_token": "fresh-at",
            "refresh_token": "rt-new",
            "id_token": "id-new",
        },
    )

    def _fake_check_account_plan(token, proxy_url="", device_id=""):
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
        lambda cfg, env_overrides=None, account_callback=None: _FakePwFlow(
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
        lambda cfg, env_overrides=None, account_callback=None: _FakePwFlow(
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
        lambda cfg, env_overrides=None, account_callback=None: _FakePwFlow(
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
