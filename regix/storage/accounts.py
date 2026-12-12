"""Account pool persistence."""

from __future__ import annotations

import time
from typing import Optional

from .database import _db, _lock


# ──────────────────────── outlook 号池 ────────────────────────


def parse_lines(text: str, kind: str = "") -> list[dict]:
    """解析导入文本，委托给 mail_providers 注册表。

    kind 指定 → 用该 provider 的格式解析（推荐）
    kind 为空 → 按段数猜（段数唯一时才行，Outlook/Gmail 都是 4 段会猜不出）

    非法行抛 ImportValidationError（带行号和原因），**不再静默跳过**。
    以前这里是 `if len(parts) != 4: continue`，用户看到"导入成功"
    但号少了几个，完全没法排查。
    """
    from regix.providers.mail import parse_import_text

    return parse_import_text(text or "", kind)


def import_mail_aliases(rows: list[dict]) -> dict:
    """别名入库（2026-12-08）：email=别名（注册地址），mailbox_email=父邮箱。

    凭据直接抄父邮箱那一行（Outlook.com 别名和父号共用一套 Graph 凭据，
    邮件也落进父邮箱）—— provider 侧认证用 mailbox_email、OTP 按收件人过滤
    到别名，见 regix/providers/mail/outlook.py。

    rows: ``[{"email": "alias@outlook.com", "mailbox_email": "parent@outlook.com"}, ...]``
    父邮箱不在池里 / 别名已存在 → 跳过并计数，不抛（批量导入不该因一行卡死）。
    """
    now = time.time()
    inserted = skipped = missing_parent = 0
    with _lock, _db() as con:
        for r in rows or []:
            alias = str((r or {}).get("email") or "").strip().lower()
            parent = str((r or {}).get("mailbox_email") or "").strip().lower()
            if not alias or not parent or alias == parent:
                skipped += 1
                continue
            p = con.execute(
                "SELECT password, client_id, refresh_token, relay_url, kind "
                "FROM outlook_accounts WHERE email=?",
                (parent,),
            ).fetchone()
            if p is None:
                missing_parent += 1
                continue
            exists = con.execute(
                "SELECT email FROM outlook_accounts WHERE email=?", (alias,)
            ).fetchone()
            if exists is not None:
                # 父邮箱换了 / 凭据轮换过 → 跟着更新，别名行重新可用
                con.execute(
                    "UPDATE outlook_accounts SET password=?, client_id=?, refresh_token=?, "
                    "relay_url=?, mailbox_email=?, kind=?, status='available', "
                    "imported_at=?, fail_reason=NULL WHERE email=?",
                    (p["password"], p["client_id"], p["refresh_token"], p["relay_url"],
                     parent, p["kind"] or "outlook", now, alias),
                )
                skipped += 1
                continue
            con.execute(
                "INSERT INTO outlook_accounts(email, password, client_id, refresh_token, "
                "relay_url, mailbox_email, kind, status, imported_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 'available', ?)",
                (alias, p["password"], p["client_id"], p["refresh_token"], p["relay_url"],
                 parent, p["kind"] or "outlook", now),
            )
            inserted += 1
        con.commit()
    return {
        "parsed": len(rows or []),
        "inserted": inserted,
        "skipped": skipped,
        "missing_parent": missing_parent,
    }


def import_accounts(text: str, kind: str = "") -> dict:
    """批量入库。已存在的 email 仅在凭证变化时更新。

    解析阶段全对才写：有一行非法就整批拒绝（抛 ImportValidationError），
    不会出现"写进去一半"对不上账的情况。
    """
    rows = parse_lines(text, kind)
    now = time.time()
    inserted = updated = skipped = 0
    with _lock, _db() as con:
        for r in rows:
            row_kind = r.get("kind") or kind or "outlook"
            # 凭证并集：不同 provider 用不同子集，没有的留空字符串
            password = r.get("password", "") or ""
            client_id = r.get("client_id", "") or ""
            refresh = r.get("refresh_token", "") or ""
            relay = r.get("relay_url", "") or ""

            cur = con.execute(
                "SELECT refresh_token, relay_url, kind FROM outlook_accounts WHERE email=?",
                (r["email"],),
            )
            existing = cur.fetchone()
            if existing is None:
                con.execute(
                    "INSERT INTO outlook_accounts(email, password, client_id, refresh_token, "
                    "relay_url, kind, status, imported_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, 'available', ?)",
                    (r["email"], password, client_id, refresh, relay, row_kind, now),
                )
                inserted += 1
            elif (
                (existing["refresh_token"] or "") != refresh
                or (existing["relay_url"] or "") != relay
                or (existing["kind"] or "") != row_kind
            ):
                # 凭证或类型变了 → 覆盖并重置为可用
                con.execute(
                    "UPDATE outlook_accounts SET refresh_token=?, password=?, client_id=?, "
                    "relay_url=?, kind=?, status='available', imported_at=?, fail_reason=NULL "
                    "WHERE email=?",
                    (refresh, password, client_id, relay, row_kind, now, r["email"]),
                )
                updated += 1
            else:
                skipped += 1
        con.commit()
    return {"parsed": len(rows), "inserted": inserted, "updated": updated, "skipped": skipped}


def count_accounts(status: str = "", kind: str = "", search: str = "") -> int:
    sql = "SELECT COUNT(*) FROM outlook_accounts"
    where, args = [], []
    if status:
        where.append("status=?")
        args.append(status)
    if kind:
        where.append("kind=?")
        args.append(kind.strip().lower())
    q = (search or "").strip().lower()
    if q:
        where.append("lower(email) LIKE ?")
        args.append(f"%{q}%")
    if where:
        sql += " WHERE " + " AND ".join(where)
    with _db() as con:
        return con.execute(sql, args).fetchone()[0]


def list_accounts(
    status: str = "", limit: int = 50, offset: int = 0, kind: str = "", search: str = ""
) -> list[dict]:
    sql = "SELECT * FROM outlook_accounts"
    where, args = [], []
    if status:
        where.append("status=?")
        args.append(status)
    if kind:
        where.append("kind=?")
        args.append(kind.strip().lower())
    q = (search or "").strip().lower()
    if q:
        where.append("lower(email) LIKE ?")
        args.append(f"%{q}%")
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY imported_at DESC LIMIT ? OFFSET ?"
    args += [limit, offset]
    with _db() as con:
        return [dict(r) for r in con.execute(sql, args).fetchall()]


def stats_by_kind() -> dict:
    """按邮箱类型分组统计，给 WebUI 顶部展示"每种邮箱各有多少号"。"""
    with _db() as con:
        cur = con.execute(
            "SELECT kind, status, COUNT(*) AS n FROM outlook_accounts GROUP BY kind, status"
        )
        rows = cur.fetchall()
    out: dict[str, dict] = {}
    for r in rows:
        k = r["kind"] or "outlook"
        slot = out.setdefault(
            k, {"available": 0, "in_use": 0, "done": 0, "failed": 0, "total": 0}
        )
        slot[r["status"]] = r["n"]
        slot["total"] += r["n"]
    return out


def get_account(email: str) -> Optional[dict]:
    with _db() as con:
        cur = con.execute("SELECT * FROM outlook_accounts WHERE email=?", (email.lower(),))
        row = cur.fetchone()
        return dict(row) if row else None


def claim_account(email: str) -> Optional[dict]:
    """原子 claim 指定邮箱（available / failed -> in_use）。

    failed 也允许重试 claim：之前 OpenAI 风控误判 / 网络抖动等导致 fail 的号
    应允许用户手动重试，已 done 的号才禁止重 claim（防误覆盖凭证）。

    按 email 指定时不过滤 kind —— 用户点名要这个号，它是什么类型
    由记录自己的 kind 列说了算，调用方读 account["kind"] 即可。
    """
    email = (email or "").strip().lower()
    if not email:
        return None
    with _lock, _db() as con:
        cur = con.execute(
            "SELECT * FROM outlook_accounts WHERE email=? AND status IN ('available', 'failed')",
            (email,),
        )
        row = cur.fetchone()
        if not row:
            return None
        rc = con.execute(
            "UPDATE outlook_accounts SET status='in_use', claimed_at=?, fail_reason=NULL "
            "WHERE email=? AND status IN ('available', 'failed')",
            (time.time(), email),
        )
        con.commit()
        if rc.rowcount != 1:
            return None
        return dict(row)


def claim_next(kind: str = "") -> Optional[dict]:
    """原子 claim 任一 available 号。

    kind 指定 → 只从该类型里挑（"选了 gmail 就只跑 gmail 号"）
    kind 为空 → 全池子里挑最早导入的

    多类型混放的关键就在这里：号池里 outlook 和 gmail 并存，
    但当前配置选了哪种，就只 claim 哪种，不会串。
    """
    k = (kind or "").strip().lower()
    with _lock, _db() as con:
        for _ in range(50):  # 有限重试，避免并发抢号时无限递归爆栈
            if k:
                cur = con.execute(
                    "SELECT * FROM outlook_accounts WHERE status='available' AND kind=? "
                    "ORDER BY imported_at ASC LIMIT 1",
                    (k,),
                )
            else:
                cur = con.execute(
                    "SELECT * FROM outlook_accounts WHERE status='available' "
                    "ORDER BY imported_at ASC LIMIT 1"
                )
            row = cur.fetchone()
            if not row:
                return None
            rc = con.execute(
                "UPDATE outlook_accounts SET status='in_use', claimed_at=? "
                "WHERE email=? AND status='available'",
                (time.time(), row["email"]),
            )
            con.commit()
            if rc.rowcount == 1:
                return dict(row)
            # 被别的线程抢走了，换下一个再试
        return None


def mark_done(email: str) -> None:
    with _lock, _db() as con:
        con.execute(
            "UPDATE outlook_accounts SET status='done', finished_at=?, fail_reason=NULL WHERE email=?",
            (time.time(), email.lower()),
        )
        con.commit()


def mark_failed(email: str, reason: str = "") -> None:
    with _lock, _db() as con:
        con.execute(
            "UPDATE outlook_accounts SET status='failed', finished_at=?, fail_reason=? WHERE email=?",
            (time.time(), (reason or "")[:500], email.lower()),
        )
        con.commit()


def release_unused(email: str) -> None:
    """claim 后没真注册（异常 / 用户取消）→ 还回 available。"""
    with _lock, _db() as con:
        con.execute(
            "UPDATE outlook_accounts SET status='available', claimed_at=NULL "
            "WHERE email=? AND status='in_use'",
            (email.lower(),),
        )
        con.commit()


def reset_to_available(email: str) -> bool:
    """手动重置单个号：done / failed → available，清空时间戳和失败原因。

    场景：注册成功但 refresh_token 没拿到，主人想重新跑一遍这个号。
    """
    with _lock, _db() as con:
        rc = con.execute(
            "UPDATE outlook_accounts SET status='available', claimed_at=NULL, "
            "finished_at=NULL, fail_reason=NULL "
            "WHERE lower(email)=lower(?)",
            (email,),
        )
        con.commit()
        return rc.rowcount > 0


def bulk_reset_to_available(emails: list[str]) -> int:
    """批量重置多个号。返回实际被改的行数。"""
    cleaned = [e.strip().lower() for e in (emails or []) if e and e.strip()]
    if not cleaned:
        return 0
    total = 0
    with _lock, _db() as con:
        for i in range(0, len(cleaned), 500):
            part = cleaned[i:i + 500]
            placeholders = ",".join("?" * len(part))
            rc = con.execute(
                f"UPDATE outlook_accounts SET status='available', claimed_at=NULL, "
                f"finished_at=NULL, fail_reason=NULL "
                f"WHERE lower(email) IN ({placeholders})",
                part,
            )
            total += rc.rowcount
        con.commit()
        return total


def reset_failed_to_available() -> int:
    """把所有 failed 号一次性重置为 available（清掉 fail_reason）。返回受影响行数。

    场景：代理短暂抽风导致一波号被冤枉标 failed，主人想给它们一次机会。
    """
    with _lock, _db() as con:
        rc = con.execute(
            "UPDATE outlook_accounts SET status='available', fail_reason=NULL, "
            "finished_at=NULL WHERE status='failed'"
        )
        con.commit()
        return rc.rowcount


def release_stale_in_use(stale_seconds: float = 1800) -> int:
    """把 claimed_at 超过 N 秒还在 in_use 的号释放回 available。

    场景：上次 webui 强退/进程崩溃，号卡在 in_use 永远不释放。默认 30 分钟。
    """
    with _lock, _db() as con:
        cutoff = time.time() - stale_seconds
        rc = con.execute(
            "UPDATE outlook_accounts SET status='available', claimed_at=NULL "
            "WHERE status='in_use' AND (claimed_at IS NULL OR claimed_at < ?)",
            (cutoff,),
        )
        con.commit()
        return rc.rowcount


def delete_account(email: str) -> bool:
    with _lock, _db() as con:
        rc = con.execute("DELETE FROM outlook_accounts WHERE email=?", (email.lower(),))
        con.commit()
        return rc.rowcount > 0


def delete_accounts_by_status(status: str) -> int:
    """按状态批量删除。status 必须是 available/in_use/done/failed 之一；
    传 'all' 删全部。返回受影响行数。"""
    valid = {"available", "in_use", "done", "failed", "all"}
    s = (status or "").strip().lower()
    if s not in valid:
        return 0
    with _lock, _db() as con:
        if s == "all":
            rc = con.execute("DELETE FROM outlook_accounts")
        else:
            rc = con.execute("DELETE FROM outlook_accounts WHERE status=?", (s,))
        con.commit()
        return rc.rowcount


def delete_accounts_by_emails(emails: list[str]) -> int:
    """按 email 列表批量删除。返回受影响行数。"""
    cleaned = [e.strip().lower() for e in (emails or []) if e and e.strip()]
    if not cleaned:
        return 0
    total = 0
    with _lock, _db() as con:
        for i in range(0, len(cleaned), 500):
            part = cleaned[i:i + 500]
            placeholders = ",".join("?" * len(part))
            rc = con.execute(
                f"DELETE FROM outlook_accounts WHERE email IN ({placeholders})",
                part,
            )
            total += rc.rowcount
        con.commit()
        return total


def stats() -> dict:
    with _db() as con:
        cur = con.execute(
            "SELECT status, COUNT(*) AS n FROM outlook_accounts GROUP BY status"
        )
        rows = cur.fetchall()
    out = {"available": 0, "in_use": 0, "done": 0, "failed": 0, "total": 0}
    for r in rows:
        out[r["status"]] = r["n"]
        out["total"] += r["n"]
    return out
