"""指纹粘性 + 运行期封禁表 + token_updated_at 的契约（2026-12-07）。

设计要点（详见 services/fingerprint_ops 与 storage/fingerprints 的注释）：
  ① 同一个号反复用同一套指纹（身份稳定才像真人）；
  ② 撞 CF 墙 → 记命中 → 阈值到了**全局**封禁（CF 封的是指纹版本本身）；
  ③ TTL / 次数上限 → 到期主动换新（避免 UA 版本落后于全网分布）；
  ④ token_updated_at —— 轮换落库的时间证据。
"""

from __future__ import annotations

import time

import pytest

from regix.fingerprint.generator import generate_fingerprint
from regix.http.client import create_http_session


@pytest.fixture
def clean_runtime_bans():
    """运行期封禁是进程全局的，测完必须还原，否则污染别的测试。"""
    import regix.fingerprint.generator as gen

    gen.reset_runtime_bans([])
    yield
    gen.reset_runtime_bans([])


# ──────────────────────── token_updated_at ────────────────────────


def test_token_updated_at_stamped_only_for_token_writes(clean_db):
    clean_db.save_registered({"email": "t@example.com", "access_token": "at", "refresh_token": "rt"})
    assert clean_db.get_registered("t@example.com")["token_updated_at"] is None

    # 只动 session 列 → 不该盖时间戳（否则「最后一次换 token」的时间被污染）
    clean_db.update_registered_session("t@example.com", session_token="st")
    assert clean_db.get_registered("t@example.com")["token_updated_at"] is None

    clean_db.update_registered_session("t@example.com", refresh_token="rt-2")
    stamped = clean_db.get_registered("t@example.com")["token_updated_at"]
    assert stamped and stamped > 0


# ──────────────────────── 指纹包装存取 ────────────────────────


def test_registered_fingerprint_roundtrip(clean_db):
    clean_db.save_registered({"email": "fp@example.com", "access_token": "at"})
    assert clean_db.get_registered_fingerprint("fp@example.com") is None

    fp = {"impersonate": "chrome150", "user_agent": "UA/150", "lang_full": "en-US,en;q=0.9"}
    assert clean_db.set_registered_fingerprint(
        "fp@example.com", {"fingerprint": fp, "rotated_at": 100.0, "uses": 3}
    ) is True

    wrapper = clean_db.get_registered_fingerprint("fp@example.com")
    assert wrapper["fingerprint"]["impersonate"] == "chrome150"
    assert wrapper["rotated_at"] == 100.0
    assert wrapper["uses"] == 3

    # 未知号 / 坏包装 → 拒绝而不是写脏数据
    assert clean_db.set_registered_fingerprint("nobody@example.com", {"fingerprint": fp}) is False
    assert clean_db.set_registered_fingerprint("fp@example.com", {"fingerprint": "not-a-dict"}) is False


# ──────────────────────── 封禁表 ────────────────────────


def test_fingerprint_403_hits_ban_globally_at_threshold(clean_db, clean_runtime_bans):
    import regix.fingerprint.generator as gen

    assert not gen.impersonate_is_dead("chrome150")

    # 单次命中不封（可能是出口 IP 抽风）
    assert clean_db.record_fingerprint_403("chrome150", "warmup 4x 403") == 1
    assert not gen.impersonate_is_dead("chrome150")

    # 阈值 2 → 全局封：三个闸口同时生效
    assert clean_db.record_fingerprint_403("chrome150", "warmup 4x 403 again") == 2
    assert gen.impersonate_is_dead("chrome150")
    assert "chrome150" in clean_db.list_banned_impersonates()
    with pytest.raises(RuntimeError, match="拉黑"):
        create_http_session(impersonate="chrome150")
    # 抽取 / 换挡绕开它
    assert gen.pick_impersonate("chrome", prefer="chrome150") != "chrome150"
    assert all(e["impersonate"] != "chrome150" for e in gen._family("chrome"))

    # 误封可解
    assert clean_db.clear_fingerprint_ban("chrome150") is True
    assert not gen.impersonate_is_dead("chrome150")


def test_fingerprint_bans_survive_restart_via_sync(clean_db, clean_runtime_bans):
    import regix.fingerprint.generator as gen

    clean_db.record_fingerprint_403("firefox133", "warmup 403")
    clean_db.record_fingerprint_403("firefox133", "warmup 403")
    gen.reset_runtime_bans([])  # 模拟进程重启：运行期注册表空了
    assert not gen.impersonate_is_dead("firefox133")

    assert clean_db.sync_bans_to_registry() == ["firefox133"]
    assert gen.impersonate_is_dead("firefox133")


# ──────────────────────── 粘性策略 ────────────────────────


def test_load_sticky_fingerprint_ttl_uses_and_ban(clean_db, clean_runtime_bans):
    import regix.fingerprint.generator as gen
    from regix.services import fingerprint_ops as fops

    clean_db.save_registered({"email": "s@example.com", "access_token": "at"})
    assert fops.load_sticky_fingerprint("s@example.com") is None  # 没存过

    fp = generate_fingerprint()
    fops.save_sticky_fingerprint("s@example.com", fp)
    assert fops.load_sticky_fingerprint("s@example.com")["impersonate"] == fp["impersonate"]

    fops.mark_fingerprint_used("s@example.com")
    assert clean_db.get_registered_fingerprint("s@example.com")["uses"] == 1

    # TTL 过期 → 换新（不删库，只让本次调用走生成）
    clean_db.set_registered_fingerprint(
        "s@example.com",
        {"fingerprint": fp, "rotated_at": time.time() - 60 * 86400, "uses": 0},
    )
    assert fops.load_sticky_fingerprint("s@example.com") is None

    # 次数超限 → 换新
    clean_db.set_registered_fingerprint(
        "s@example.com", {"fingerprint": fp, "rotated_at": time.time(), "uses": 999}
    )
    assert fops.load_sticky_fingerprint("s@example.com") is None

    # 存着的指纹被封 → 换新
    clean_db.set_registered_fingerprint(
        "s@example.com", {"fingerprint": fp, "rotated_at": time.time(), "uses": 0}
    )
    gen.add_runtime_ban(fp["impersonate"])
    assert fops.load_sticky_fingerprint("s@example.com") is None


# ──────────────────────── AuthFlow 接管外部指纹 ────────────────────────


def test_authflow_adopts_given_fingerprint():
    from regix.config import Config
    from regix.openai.auth_flow import AuthFlow

    fp = generate_fingerprint()
    flow = AuthFlow(Config(), fingerprint=fp)
    assert flow._fingerprint["impersonate"] == fp["impersonate"]
    assert flow._ua == fp["user_agent"]
    assert flow._impersonate_candidates[0] == fp["impersonate"]

    # 没传 / 传了垃圾 → 随机生成一套自洽的
    fresh = AuthFlow(Config())._fingerprint
    assert fresh.get("impersonate")
    assert AuthFlow(Config(), fingerprint={"impersonate": ""})._fingerprint.get("user_agent")


# ──────────────────────── 重登链路：沿用 + 撞墙换新 + 粘住 ────────────────────────


def test_relogin_uses_sticky_fingerprint_and_rerolls_on_block(monkeypatch, clean_db, clean_runtime_bans):
    import regix.services.codex_login as cl
    from regix.services import fingerprint_ops as fops

    clean_db.save_registered(
        {"email": "r@example.com", "password": "pw", "access_token": "at", "refresh_token": "rt"}
    )
    stored = generate_fingerprint()
    fops.save_sticky_fingerprint("r@example.com", stored)

    seen: list = []

    class _Flow:
        def __init__(self, fp):
            self._fingerprint = fp

    def fake_login(email, *, proxy="", otp_timeout=180, save=True,
                   require_refresh_token=True, fingerprint=None):
        seen.append(fingerprint)
        if fingerprint is not None:
            # 粘着的指纹撞 CF 墙
            raise cl.CodexLoginError("warmup 失败：4 次重试均未拿到 oai-did cookie")
        return _Flow({"impersonate": "chrome150", "user_agent": "UA"}), {
            "access_token": "new-at", "refresh_token": "new-rt", "session_token": "st",
        }, {"email": email}

    monkeypatch.setattr(cl, "login_and_exchange", fake_login)
    monkeypatch.setattr(cl, "_close_flow_session", lambda flow: None)

    res = cl.relogin_account("r@example.com", force_full_login=True, require_refresh_token=False)

    assert res["ok"] is True
    assert seen[0] is not None and seen[0]["impersonate"] == stored["impersonate"]  # 先用粘着的
    assert seen[1] is None  # 撞墙 → 换新重来（只重试一次）
    # 重滚后粘住的是新那套
    assert clean_db.get_registered_fingerprint("r@example.com")["fingerprint"]["impersonate"] == "chrome150"


def test_relogin_keeps_sticky_fingerprint_and_counts_uses(monkeypatch, clean_db, clean_runtime_bans):
    import regix.services.codex_login as cl
    from regix.services import fingerprint_ops as fops

    clean_db.save_registered(
        {"email": "k@example.com", "password": "pw", "access_token": "at", "refresh_token": "rt"}
    )
    stored = generate_fingerprint()
    fops.save_sticky_fingerprint("k@example.com", stored)

    class _Flow:
        def __init__(self, fp):
            self._fingerprint = fp

    def fake_login(email, *, proxy="", otp_timeout=180, save=True,
                   require_refresh_token=True, fingerprint=None):
        return _Flow(fingerprint), {"access_token": "a", "refresh_token": "r", "session_token": "s"}, {"email": email}

    monkeypatch.setattr(cl, "login_and_exchange", fake_login)
    monkeypatch.setattr(cl, "_close_flow_session", lambda flow: None)

    cl.relogin_account("k@example.com", force_full_login=True, require_refresh_token=False)

    wrapper = clean_db.get_registered_fingerprint("k@example.com")
    # 沿用成功 → 指纹不变、只记一次使用（不重置 TTL 计时）
    assert wrapper["fingerprint"]["impersonate"] == stored["impersonate"]
    assert wrapper["uses"] == 1

def test_sticky_impersonate_uses_account_fp_or_falls_back(clean_db):
    """对既有账号的任何操作都走 sticky_impersonate:有指纹沿用,没有回退 chrome150。"""
    import time
    from regix.services.fingerprint_ops import sticky_impersonate

    clean_db.save_registered({"email": "safari@example.com", "access_token": "x"})
    clean_db.set_registered_fingerprint("safari@example.com", {
        "fingerprint": {"impersonate": "safari17_0", "lang": "en-US"},
        "rotated_at": time.time(), "uses": 0,
    })
    assert sticky_impersonate("safari@example.com") == "safari17_0"

    clean_db.save_registered({"email": "nofp@example.com", "access_token": "x"})
    fallback = sticky_impersonate("nofp@example.com")
    assert fallback == "chrome150"  # 2026 活版本,不再是 chrome110 化石

    assert sticky_impersonate("") == "chrome150"
