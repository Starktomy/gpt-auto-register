"""payment_pages 直付腿（cs_live 会话）的单元回归。

2026-12-01 逆向钉住的三个事实：

  1. rv_timestamp 可离线复算（golden 值来自实网验证通过的构建盐组合）
  2. 构建盐从 v3 loader 的 rvTs 锚点解析（锚点漂移时报明确错误）
  3. confirm 错误分类：拒卡 / 会话状态 / 其他
"""

from __future__ import annotations

import pytest

from regix.services import payment_pages as pp
from regix.services.card_payment import CardPaymentError


_SALTS = {
    "rvts": "2024-01-01 00:00:00 -0000",
    "rv": "01fea00c601de4669fbe75daf3949aa7120d48f8",
    "sv": "eabc926c027fda22574fb9674974cb7cac8d160b6c71298afff5f5b3b4642423",
    "version": "01fea00c60",
}

# 实网验证通过的组合（rv_timestamp 与 primus hosted 会话的 confirm 一起被
# Stripe 接受，402 打到发卡侧）—— golden 防算法回归。
_GOLDEN_RV_TIMESTAMP = (
    "qto>n<Q=U&CyY&`>X^r<YNr<YN`<Y_C<Y_C<Y^`zY_`<Y^n{U>o&U&CyY_]udR\\<Ybd&"
    "Y_]sdOP&X&$ue=L%XRQvd&dCX_$veOT;Y&asX_<u[^n{U>e&U&CydR]yeu#>X=d<Y&Uudb"
    "\\>Y&L%XbYy[OX%X_#%XbeyXxeveu<sYOX<e&YxXu\\>[O<vd=YuXRX#e&eyX_X$Y&P>Yto?"
)


def test_rv_timestamp_golden():
    assert pp.compute_rv_timestamp(_SALTS) == _GOLDEN_RV_TIMESTAMP


def test_rv_timestamp_key_order_matters():
    """JS JSON.stringify 的键序（rvTs→rv→sv）是算法的一部分。"""
    import json

    salts = {"sv": _SALTS["sv"], "rv": _SALTS["rv"], "rvts": _SALTS["rvts"]}
    raw = json.dumps(
        {"rvTs": salts["rvts"], "rv": salts["rv"], "sv": salts["sv"]},
        separators=(",", ":"),
    )
    assert raw.index('"rvTs"') < raw.index('"rv"') < raw.index('"sv"')


class _LoaderResponse:
    def __init__(self, text: str):
        self.status_code = 200
        self.text = text


class _LoaderSession:
    def __init__(self, text: str):
        self.text = text

    def get(self, url, **_kwargs):
        return _LoaderResponse(self.text)


_LOADER_SNIPPET = (
    'n.d(t,{QJ:function(){return a},dG:function(){return o},sK:function(){return r}});'
    'var r="2024-01-01 00:00:00 -0000",'
    'o=/*! STRIPE_JS_BUILD_SALT 600d66d9df*/"01fea00c601de4669fbe75daf3949aa7120d48f8",'
    'a=/*! STRIPE_JS_BUILD_SALT 600d66d9df*/"eabc926c027fda22574fb9674974cb7cac8d160b6c71298afff5f5b3b4642423"}'
)


def test_fetch_build_salts_parses_loader():
    pp._salt_cache.clear()
    salts = pp.fetch_build_salts(_LoaderSession(_LOADER_SNIPPET))
    assert salts["rv"] == _SALTS["rv"]
    assert salts["sv"] == _SALTS["sv"]
    assert salts["version"] == "01fea00c60"
    pp._salt_cache.clear()


def test_fetch_build_salts_anchor_drift_raises_clear_error():
    pp._salt_cache.clear()
    with pytest.raises(CardPaymentError) as excinfo:
        pp.fetch_build_salts(_LoaderSession("no anchor here"))
    assert excinfo.value.code == "stripe_salts_unavailable"
    assert "锚点" in excinfo.value.detail
    pp._salt_cache.clear()


def test_fetch_build_salts_cached():
    pp._salt_cache.clear()
    session = _LoaderSession(_LOADER_SNIPPET)
    pp.fetch_build_salts(session)
    second = pp.fetch_build_salts(session)
    assert second["rv"] == _SALTS["rv"]
    pp._salt_cache.clear()


# ── confirm 错误分类 ──


class _Resp:
    def __init__(self, status_code: int, payload: dict):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


class _ConfirmSession:
    def __init__(self, status_code: int, payload: dict):
        self.status_code = status_code
        self.payload = payload

    def post(self, url, **_kwargs):
        return _Resp(self.status_code, self.payload)


def test_confirm_decline_carries_decline_code():
    session = _ConfirmSession(402, {"error": {
        "code": "card_declined", "decline_code": "fraudulent",
        "message": "Your card was declined.", "charge": "ch_test1",
    }})
    with pytest.raises(CardPaymentError) as excinfo:
        pp.confirm_payment_page(
            session, "cs_live_x", "pk_test", "ctoken_test",
            expected_amount=5000, return_url="https://chatgpt.com/verify",
            mids={"guid": "g", "muid": "m", "sid": "s"},
            rv_timestamp="rv", init_checksum="ic",
        )
    assert excinfo.value.code == "stripe_card_declined"
    assert "card_declined / fraudulent" in excinfo.value.detail


def test_confirm_session_state_error_is_separate_code():
    session = _ConfirmSession(400, {"error": {
        "code": "checkout_confirm_error",
        "extra_fields": {"confirm_error_reason": "checkout_email_missing"},
        "message": "An error has occurred confirming the Checkout Session.",
    }})
    with pytest.raises(CardPaymentError) as excinfo:
        pp.confirm_payment_page(
            session, "cs_live_x", "pk_test", "ctoken_test",
            expected_amount=5000, return_url="https://chatgpt.com/verify",
            mids={"guid": "g", "muid": "m", "sid": "s"},
            rv_timestamp="rv", init_checksum="ic",
        )
    assert excinfo.value.code == "payment_pages_confirm_rejected"
    assert "checkout_email_missing" in excinfo.value.detail


def test_confirm_other_error_maps_to_failed():
    session = _ConfirmSession(429, {"error": {"code": "rate_limit"}})
    with pytest.raises(CardPaymentError) as excinfo:
        pp.confirm_payment_page(
            session, "cs_live_x", "pk_test", "ctoken_test",
            expected_amount=5000, return_url="https://chatgpt.com/verify",
            mids={"guid": "g", "muid": "m", "sid": "s"},
            rv_timestamp="rv", init_checksum="ic",
        )
    assert excinfo.value.code == "payment_pages_confirm_failed"
    assert excinfo.value.http_status == 429


def test_init_without_checksum_raises():
    class _InitResp(_Resp):
        pass

    class _InitSession:
        def post(self, url, **_kwargs):
            return _InitResp(200, {"total_summary": {"due": 5000}})

    with pytest.raises(CardPaymentError) as excinfo:
        pp.init_payment_page(_InitSession(), "cs_live_x", "pk_test")
    assert excinfo.value.code == "payment_pages_init_failed"


def test_hosted_confirm_status_variants():
    assert pp.hosted_confirm_status({"status": "succeeded"}) == ("succeeded", "")
    status, url = pp.hosted_confirm_status({
        "status": "requires_action",
        "next_action": {"redirect_to_url": {"url": "https://bank.example/3ds"}},
    })
    assert status == "requires_action"
    assert url == "https://bank.example/3ds"
