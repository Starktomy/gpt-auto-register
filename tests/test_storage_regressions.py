"""Regressions for storage/rotation bugs fixed in the optimization pass.

Each test here pins a concrete failure that was live in the codebase:

1. ``delete_all_registered`` used to SELECT the email list *after* the DELETE,
   so the proxy quota those accounts held was never released back to the pool.
2. ``claim_reusable_remail_order`` used to claim without reserving, so the
   caller-side attempt counting never happened on reuse (a reused paid mailbox
   burned zero attempts until it failed).
3. ``exporter.run_exports`` rotated the Codex refresh token and never wrote the
   rotated value back - the stored RT died with refresh_token_reused.
4. ``pick_proxy`` selection + reservation was split across two lock sections,
   letting a concurrent worker observe "pool exhausted" while slots existed.
"""

from __future__ import annotations

import base64
import json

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


def _used(db, proxy: str) -> int:
    for row in db.list_proxies():
        if row.get("proxy") == proxy:
            return int(row.get("used_count") or 0)
    raise AssertionError(f"proxy not in pool: {proxy}")


def test_delete_all_registered_releases_proxy_quota(clean_db):
    """清空注册结果时，每个号占用的代理配额必须还回池子。

    旧实现先 DELETE 再 SELECT：永远查不到行 → 配额全部悬死。
    """
    db = clean_db
    db.replace_proxies(["socks5://a:1080"])
    for n in range(3):
        db.save_registered({"email": f"acc{n}@example.com", "access_token": _jwt()})
        assert db.update_registered_proxy(f"acc{n}@example.com", "socks5://a:1080") is True
    assert _used(db, "socks5://a:1080") == 3

    deleted = db.delete_all_registered()
    assert deleted == 3
    assert _used(db, "socks5://a:1080") == 0


def test_delete_registered_by_emails_releases_quota(clean_db):
    db = clean_db
    db.replace_proxies(["socks5://a:1080"])
    db.save_registered({"email": "one@example.com", "access_token": _jwt()})
    db.update_registered_proxy("one@example.com", "socks5://a:1080")
    db.save_registered({"email": "two@example.com", "access_token": _jwt()})
    db.update_registered_proxy("two@example.com", "socks5://a:1080")
    assert _used(db, "socks5://a:1080") == 2

    assert db.delete_registered_by_emails(["one@example.com"]) == 1
    assert _used(db, "socks5://a:1080") == 1


def test_claim_reusable_order_records_the_attempt(clean_db):
    """复用已购订单时必须在 claim 里原子记一次尝试。

    旧实现依赖调用方随后补记 —— 复用路径实际没记，10 次上限形同虚设；
    更糟的是并发 worker 能同时领到同一笔已付费邮箱。
    """
    db = clean_db
    db.save_remail_order({
        "order_no": "ord-1",
        "email": "paid@remail.test",
        "suffix": "@remail.test",
        "service_mode": "purchase",
        "order_status": "paid",
        "service_token": "token-1",
        "received_at": 100,
    })

    claimed = db.claim_reusable_remail_order(
        service_mode="purchase", suffix="@remail.test", project_id=None
    )
    assert claimed is not None
    assert db.get_remail_order("ord-1")["attempt_count"] == 1

    # 记满上限后不再可领
    for _ in range(db.REMAIL_MAX_ATTEMPTS - 1):
        assert db.mark_remail_order_attempt("ord-1", False, "otp timeout") is True
    assert db.claim_reusable_remail_order(
        service_mode="purchase", suffix="@remail.test", project_id=None
    ) is None


def test_pick_proxy_exhausts_only_when_pool_is_full(clean_db):
    """选走 + 预占必须在一个事务窗口内：抢满一个候选应换下一个，而不是报空。"""
    db = clean_db
    db.replace_proxies(["socks5://one:1080", "socks5://two:1080"])
    db.update_proxy("socks5://one:1080", max_uses=1)
    db.update_proxy("socks5://two:1080", max_uses=1)

    first = db.pick_proxy()
    second = db.pick_proxy()
    assert {first, second} == {"socks5://one:1080", "socks5://two:1080"}
    # 池子真的满了才是空串
    assert db.pick_proxy() == ""


def test_run_exports_persists_rotated_refresh_token(clean_db, monkeypatch):
    """run_exports 的 refresh grant 会轮换 RT —— 轮换值必须当场落库。"""
    import regix.services.exporter as exporter_module
    import regix.services.token_ops as token_ops_module

    clean_db.save_registered(
        {
            "email": "rotate@example.com",
            "access_token": "web-at",
            "refresh_token": "rt-0",
        }
    )
    # 刷新缝统一在 token_ops（2026-12-07 起全应用唯一实现）
    monkeypatch.setattr(
        token_ops_module,
        "refresh_codex_token",
        lambda rt, timeout=30, proxy="", impersonate="": {
            "access_token": "codex-at-1",
            "refresh_token": "rt-1",
            "id_token": "id-1",
        },
    )
    # 两个目标都关掉不会刷新；开一个走通完整链路
    out = exporter_module.run_exports(
        {"email": "rotate@example.com", "access_token": "web-at", "refresh_token": "rt-0"},
        cpa_cfg=None,
        sub2api_cfg=None,
    )
    assert out["any_attempted"] is False
    assert clean_db.get_registered("rotate@example.com")["refresh_token"] == "rt-0"

    monkeypatch.setattr(
        exporter_module,
        "export_to_sub2api",
        lambda cred, cfg, log_fn=None: {"ok": True, "email": cred["email"]},
    )
    out = exporter_module.run_exports(
        {"email": "rotate@example.com", "access_token": "web-at", "refresh_token": "rt-0"},
        cpa_cfg=None,
        sub2api_cfg={"enabled": True},
    )
    assert out["sub2api"]["ok"] is True
    stored = clean_db.get_registered("rotate@example.com")
    assert stored["refresh_token"] == "rt-1"
    assert stored["access_token"] == "codex-at-1"
    assert stored["id_token"] == "id-1"


def test_update_plus_check_keeps_concurrent_extra_keys(clean_db):
    """plus_check 与 proxy/abnormal 共享 extra_json，写库不能把邻居键抹掉。"""
    db = clean_db
    db.save_registered({"email": "keep@example.com", "access_token": _jwt()})
    db.update_registered_proxy("keep@example.com", "socks5://keep:1080")
    db.update_plus_check("keep@example.com", {"status": "free", "label": "Free"})

    extra = db.get_registered("keep@example.com")["extra"]
    assert extra["proxy"] == "socks5://keep:1080"
    assert extra["plus_check"]["status"] == "free"
