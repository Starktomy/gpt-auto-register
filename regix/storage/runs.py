"""Registration run persistence."""

from __future__ import annotations

import time

from .database import _db, _lock


# ──────────────────────── 运行记录 ────────────────────────


def create_run(run_id: str, email: str, log_path: str) -> None:
    with _lock, _db() as con:
        con.execute(
            "INSERT INTO runs(run_id, email, status, started_at, log_path) "
            "VALUES (?, ?, 'running', ?, ?)",
            (run_id, email.lower(), time.time(), log_path),
        )
        con.commit()


def finish_run(run_id: str, status: str, error: str = "", category: str = "") -> None:
    with _lock, _db() as con:
        con.execute(
            "UPDATE runs SET status=?, finished_at=?, error=?, error_category=? WHERE run_id=?",
            (status, time.time(), (error or "")[:500], category or None, run_id),
        )
        con.commit()


def get_run(run_id: str) -> dict | None:
    with _db() as con:
        row = con.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
        return dict(row) if row else None


def count_runs(status: str = "", search: str = "") -> int:
    sql = "SELECT COUNT(*) FROM runs"
    where, args = [], []
    st = (status or "").strip().lower()
    if st:
        where.append("status=?")
        args.append(st)
    q = (search or "").strip().lower()
    if q:
        where.append("(lower(email) LIKE ? OR lower(run_id) LIKE ?)")
        args.extend([f"%{q}%", f"%{q}%"])
    if where:
        sql += " WHERE " + " AND ".join(where)
    with _db() as con:
        return con.execute(sql, args).fetchone()[0]


def list_runs(
    limit: int = 50, offset: int = 0, status: str = "", search: str = ""
) -> list[dict]:
    sql = "SELECT * FROM runs"
    where, args = [], []
    st = (status or "").strip().lower()
    if st:
        where.append("status=?")
        args.append(st)
    q = (search or "").strip().lower()
    if q:
        where.append("(lower(email) LIKE ? OR lower(run_id) LIKE ?)")
        args.extend([f"%{q}%", f"%{q}%"])
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY started_at DESC LIMIT ? OFFSET ?"
    args.extend([limit, offset])
    with _db() as con:
        cur = con.execute(sql, args)
        return [dict(r) for r in cur.fetchall()]
