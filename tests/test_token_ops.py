"""token_ops.refresh_and_store_tokens —— 刷新 + 轮换落库唯一实现的契约。

四份散装拷贝统一成一个之后，这个函数是所有「刷 Codex token」路径的唯一
心脏（exporter 自动推送 / payment 支付链接 / codex_login 重登 / export_formats
下载导出）。锁死它的三条命门：
  ① 刷新成功 → 轮换出的新 RT/AT/ID 立刻落库（漏了就是死 RT 号废）；
  ② 落库失败不抛（拿得到 token 就先干完，warning 可见）；
  ③ 缺 RT / 刷新失败向上抛，回退策略归调用方。
"""

from __future__ import annotations

import pytest


def _fresh(rt_to_new):
    def fake(rt, *, timeout=30, proxy="", impersonate=""):
        return {
            "access_token": f"codex-at-{rt}",
            "refresh_token": rt_to_new[rt],
            "id_token": "id-new",
            "expires_in": 3600,
        }
    return fake


def test_refresh_and_store_persists_rotation(monkeypatch, clean_db):
    import regix.services.token_ops as token_ops_module

    clean_db.save_registered(
        {"email": "ops@example.com", "access_token": "web-at", "refresh_token": "rt-old"}
    )
    monkeypatch.setattr(token_ops_module, "refresh_codex_token", _fresh({"rt-old": "rt-new"}))

    out = token_ops_module.refresh_and_store_tokens("ops@example.com", "rt-old", proxy="socks5://p:1")

    assert out["access_token"] == "codex-at-rt-old"
    assert out["refresh_token"] == "rt-new"
    row = clean_db.get_registered("ops@example.com")
    assert row["access_token"] == "codex-at-rt-old"
    assert row["refresh_token"] == "rt-new"
    assert row["id_token"] == "id-new"


def test_refresh_and_store_survives_persist_failure(monkeypatch, clean_db):
    """落库抛错不能吞掉刚拿到的新 token —— 调用方先干完手头的活。"""
    import regix.services.token_ops as token_ops_module
    from regix.storage import registered as registered_module

    clean_db.save_registered(
        {"email": "ops@example.com", "access_token": "web-at", "refresh_token": "rt-old"}
    )
    monkeypatch.setattr(token_ops_module, "refresh_codex_token", _fresh({"rt-old": "rt-new"}))
    monkeypatch.setattr(
        registered_module,
        "update_registered_session",
        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("db locked")),
    )

    out = token_ops_module.refresh_and_store_tokens("ops@example.com", "rt-old")
    assert out["access_token"] == "codex-at-rt-old"


def test_refresh_and_store_requires_refresh_token(monkeypatch, clean_db):
    import regix.services.token_ops as token_ops_module

    with pytest.raises(RuntimeError, match="缺少 refresh_token"):
        token_ops_module.refresh_and_store_tokens("ops@example.com", "")


def test_refresh_and_store_propagates_refresh_failure(monkeypatch, clean_db):
    import regix.services.token_ops as token_ops_module

    def boom(rt, *, timeout=30, proxy="", impersonate=""):
        raise RuntimeError("refresh_token_invalidated")

    monkeypatch.setattr(token_ops_module, "refresh_codex_token", boom)
    with pytest.raises(RuntimeError, match="refresh_token_invalidated"):
        token_ops_module.refresh_and_store_tokens("ops@example.com", "rt-dead")

def test_refresh_uses_account_sticky_fingerprint(clean_db, monkeypatch):
    """token 刷新走账号身份:refresh_codex_token 收到这个号粘住的指纹。"""
    import time
    import regix.services.token_ops as token_ops
    from regix.services.fingerprint_ops import save_sticky_fingerprint

    clean_db.save_registered({"email": "fp@example.com", "refresh_token": "rt-1"})
    save_sticky_fingerprint("fp@example.com", {
        "impersonate": "safari17_0", "lang": "en-US", "timezone": "America/Denver",
        "user_agent": "UA-Safari",
    })

    captured: dict = {}

    def fake(rt, *, timeout=30, proxy="", impersonate=""):
        captured["impersonate"] = impersonate
        return {"access_token": "at-new", "refresh_token": "rt-new", "id_token": "id"}

    monkeypatch.setattr(token_ops, "refresh_codex_token", fake)
    token_ops.refresh_and_store_tokens("fp@example.com", "rt-1")
    assert captured["impersonate"] == "safari17_0"
