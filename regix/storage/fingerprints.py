"""指纹封禁表的存取（CF 403 的运行期累积）。

CF 封的是 curl_cffi 的 TLS 指纹版本本身 —— 同一出口、同一 URL、同一组请求头，
firefox147 全 403 而 chrome150 全 200（2026-12-07 实测，跨 3 个出口）。所以封禁
必须**全局**共享：A 号在某个指纹上撞墙，B 号就不该再拿到它。

两层黑名单：
  - 代码里的 DEAD_IMPERSONATES（generator.py）：人工验证过的地板，重启不丢；
  - 本表：运行期自动累积，带命中计数 —— 阈值到了自动封，写回 generator 的
    运行期注册表，create_http_session / pick_impersonate / 指纹抽取三处同时生效。

阈值为什么是 2：单次 403 可能是代理出口 IP 抽风（历史上真有过），两次独立
命中才符合「指纹级」的形态（今天实测死指纹是 3/3 全灭）。
"""
from __future__ import annotations

import time

from .database import _db, _lock

BAN_HIT_THRESHOLD = 2


def record_fingerprint_403(impersonate: str, reason: str = "") -> int:
    """记一次 CF 403 命中；达到阈值自动封禁。返回当前 hits。"""
    imp = str(impersonate or "").strip()
    if not imp:
        return 0
    now = time.time()
    with _lock, _db() as con:
        row = con.execute(
            "SELECT hits, banned_at FROM fingerprint_bans WHERE impersonate=?", (imp,)
        ).fetchone()
        hits = int(row[0] or 0) + 1 if row else 1
        banned_at = row[1] if row else None
        if banned_at is None and hits >= BAN_HIT_THRESHOLD:
            banned_at = now
        con.execute(
            "INSERT INTO fingerprint_bans(impersonate, hits, banned_at, reason, first_hit_at) "
            "VALUES(?,?,?,?,?) "
            "ON CONFLICT(impersonate) DO UPDATE SET hits=excluded.hits, "
            "banned_at=COALESCE(fingerprint_bans.banned_at, excluded.banned_at), "
            "reason=excluded.reason",
            (imp, hits, banned_at, str(reason or "")[:200], now),
        )
        con.commit()
    if banned_at is not None:
        _sync_registry(imp)
    return hits


def list_banned_impersonates() -> list[str]:
    """已封禁的 impersonate 列表（banned_at 非空）。"""
    with _db() as con:
        rows = con.execute(
            "SELECT impersonate FROM fingerprint_bans WHERE banned_at IS NOT NULL"
        ).fetchall()
    return [r[0] for r in rows]


def list_fingerprint_hits() -> list[dict]:
    """全部命中记录（给运维看：哪些指纹在撞墙、撞了几次、封没封）。"""
    with _db() as con:
        rows = con.execute(
            "SELECT impersonate, hits, banned_at, reason, first_hit_at "
            "FROM fingerprint_bans ORDER BY hits DESC"
        ).fetchall()
    return [
        {
            "impersonate": r[0],
            "hits": int(r[1] or 0),
            "banned": r[2] is not None,
            "banned_at": r[2],
            "reason": r[3] or "",
            "first_hit_at": r[4],
        }
        for r in rows
    ]


def clear_fingerprint_ban(impersonate: str) -> bool:
    """解除封禁（误封时用：比如某个出口 IP 集体抽风导致的连续 403）。"""
    imp = str(impersonate or "").strip()
    if not imp:
        return False
    with _lock, _db() as con:
        cur = con.execute("DELETE FROM fingerprint_bans WHERE impersonate=?", (imp,))
        con.commit()
        removed = cur.rowcount > 0
    _unsync_registry(imp)
    return removed


def sync_bans_to_registry() -> list[str]:
    """把表里的封禁同步进 generator 的运行期注册表（进程启动时调一次）。"""
    banned = list_banned_impersonates()
    from regix.fingerprint.generator import reset_runtime_bans

    reset_runtime_bans(banned)
    return banned


def _sync_registry(impersonate: str) -> None:
    from regix.fingerprint.generator import add_runtime_ban

    add_runtime_ban(impersonate)


def _unsync_registry(impersonate: str) -> None:
    from regix.fingerprint.generator import remove_runtime_ban

    remove_runtime_ban(impersonate)
