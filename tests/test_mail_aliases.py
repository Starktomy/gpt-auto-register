"""Outlook 别名支持：认证用父邮箱，注册地址 / OTP 收件人用别名（2026-12-08）。

背景：goodstack-nonprofit 的组织联系邮箱大多是 Outlook.com 别名 —— 邮件落进
父邮箱，但注册要用别名地址本身。mailkit 侧本来就支持（`wait_for_outlook_code`
的 `recipient=` 过滤），缺的是号池侧「alias → 父邮箱」的映射：

  - `outlook_accounts.mailbox_email` 列：别名行的认证邮箱
  - `import_mail_aliases()`：凭据抄父邮箱那行
  - `OutlookMailProvider`：mailkit 认证走 mailbox_email，收件人仍是注册地址
"""

from __future__ import annotations

import pytest


def test_import_mail_aliases_copies_parent_credentials(clean_db):
    clean_db.import_accounts("parent@outlook.com----pw----cid----rt_0123456789abcdefghij", kind="outlook")

    res = clean_db.import_mail_aliases([
        {"email": "alias@outlook.com", "mailbox_email": "parent@outlook.com"},
        # 自别名（地址本身就是邮箱，goodstack 里真有 83 条这种）→ 必须跳过，
        # 否则会把邮箱自己的凭据覆盖成父邮箱的
        {"email": "parent@outlook.com", "mailbox_email": "parent@outlook.com"},
        # 父邮箱不在池里 → 计数跳过，不抛
        {"email": "orphan@outlook.com", "mailbox_email": "nobody@outlook.com"},
    ])
    assert res == {"parsed": 3, "inserted": 1, "skipped": 1, "missing_parent": 1}

    alias = clean_db.get_account("alias@outlook.com")
    assert alias["mailbox_email"] == "parent@outlook.com"
    assert (alias["client_id"], alias["refresh_token"], alias["password"]) == ("cid", "rt_0123456789abcdefghij", "pw")
    assert alias["status"] == "available"

    # 邮箱自己的行没被动过
    parent = clean_db.get_account("parent@outlook.com")
    assert not parent.get("mailbox_email")
    assert parent["client_id"] == "cid"


def test_import_mail_aliases_updates_existing_alias(clean_db):
    clean_db.import_accounts("parent@outlook.com----pw----cid----rt_0123456789abcdefghij", kind="outlook")
    clean_db.import_mail_aliases([{"email": "alias@outlook.com", "mailbox_email": "parent@outlook.com"}])
    # 父邮箱凭据轮换后再导一次 → 别名跟着更新并重新可用
    clean_db.import_accounts("parent@outlook.com----pw----cid----rt_NEW0123456789abcdefghij", kind="outlook")
    res = clean_db.import_mail_aliases([{"email": "alias@outlook.com", "mailbox_email": "parent@outlook.com"}])
    assert res["inserted"] == 0
    assert clean_db.get_account("alias@outlook.com")["refresh_token"] == "rt_NEW0123456789abcdefghij"


def test_provider_authenticates_parent_but_registers_alias():
    from regix.providers.mail.outlook import OutlookMailProvider

    p = OutlookMailProvider.from_config({}, {
        "email": "alias@outlook.com", "password": "pw", "client_id": "cid",
        "refresh_token": "rt_0123456789abcdefghij", "mailbox_email": "parent@outlook.com",
    })
    assert p.email == "alias@outlook.com"           # 注册地址
    assert p.mailbox_email == "parent@outlook.com"  # 认证邮箱
    assert p.create_mailbox() == "alias@outlook.com"

    # 没给 mailbox_email → 退化成自己（普通邮箱行）
    plain = OutlookMailProvider.from_config({}, {
        "email": "solo@outlook.com", "password": "pw", "client_id": "cid", "refresh_token": "rt_0123456789abcdefghij",
    })
    assert plain.mailbox_email == "solo@outlook.com"


def test_wait_for_otp_filters_recipient_to_alias(monkeypatch):
    import mailkit
    from regix.providers.mail.outlook import OutlookMailProvider

    captured: dict = {}

    def fake(account, **kw):
        captured["account"] = account
        captured.update(kw)
        return "123456"

    monkeypatch.setattr(mailkit, "wait_for_outlook_code", fake)
    p = OutlookMailProvider("alias@outlook.com", "pw", "cid", "rt_0123456789abcdefghij",
                            mailbox_email="parent@outlook.com")
    assert p.wait_for_otp("alias@outlook.com", timeout=30) == "123456"
    assert captured["account"] == "parent@outlook.com"      # 认证走父邮箱
    assert captured["recipient"] == "alias@outlook.com"     # 收件人过滤到别名
    assert captured["client_id"] == "cid"
