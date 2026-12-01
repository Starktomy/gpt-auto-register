"""Card pool storage for protocol-level card payments.

Complete PAN and CVC stay inside the local SQLite database and backend memory;
every listing/public helper only returns masked metadata (brand, bin6, last4,
expiry, billing summary, usage counts, status).
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from typing import Any, Optional

from .database import _db, _lock

# 常见发卡行 BIN 识别（仅用于前端展示）
def detect_card_brand(digits: str) -> str:
    d = re.sub(r"\D", "", str(digits or ""))
    if not d:
        return "unknown"
    if d.startswith("4"):
        return "visa"
    if re.match(r"^(5[1-5]|222[1-9]|22[3-9]\d|2[3-6]\d{2}|27[01]\d|2720)", d):
        return "mastercard"
    if re.match(r"^3[47]", d):
        return "amex"
    if re.match(r"^(6011|65|64[4-9]|622)", d):
        return "discover"
    if re.match(r"^35(2[89]|[3-8]\d)", d):
        return "jcb"
    if re.match(r"^62", d):
        return "unionpay"
    return "card"


def card_fingerprint(number: str, exp_month: int, exp_year: str) -> str:
    digits = re.sub(r"\D", "", str(number or ""))
    yr = str(exp_year or "").strip()
    if len(yr) == 2 and yr.isdigit():
        yr = f"20{yr}"
    raw = f"{digits}|{int(exp_month):02d}|{yr}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def _normalize_year(raw: Any) -> str:
    s = str(raw or "").strip()
    if not re.fullmatch(r"\d{2,4}", s):
        raise ValueError(f"有效期年份非法: {s!r}")
    if len(s) == 2:
        return f"20{s}"
    return s


def _normalize_month(raw: Any) -> int:
    s = str(raw or "").strip()
    if not s.isdigit():
        raise ValueError(f"有效期月份非法: {s!r}")
    m = int(s)
    if not 1 <= m <= 12:
        raise ValueError(f"有效期月份需在 1-12: {m}")
    return m


def _normalize_entry(d: dict[str, Any]) -> dict[str, Any]:
    digits = re.sub(r"\D", "", str(d.get("number") or d.get("card_number") or ""))
    if not 12 <= len(digits) <= 19:
        raise ValueError(f"卡号位数不对（{len(digits)} 位）")
    exp_month = _normalize_month(d.get("exp_month"))
    exp_year = _normalize_year(d.get("exp_year"))
    cvc = re.sub(r"\D", "", str(d.get("cvc") or d.get("cvv") or ""))
    if not 3 <= len(cvc) <= 4:
        raise ValueError("CVC 需 3-4 位")

    billing_country = str(d.get("billing_country") or d.get("country") or "").strip().upper()
    if billing_country and not re.fullmatch(r"[A-Z]{2}", billing_country):
        billing_country = ""

    return {
        "fingerprint": card_fingerprint(digits, exp_month, exp_year),
        "brand": detect_card_brand(digits),
        "bin6": digits[:6],
        "last4": digits[-4:],
        "card_number": digits,
        "exp_month": exp_month,
        "exp_year": exp_year,
        "cvc": cvc,
        "billing_name": str(d.get("billing_name") or d.get("name") or "").strip(),
        "billing_email": str(d.get("billing_email") or d.get("email") or "").strip(),
        "billing_line1": str(d.get("billing_line1") or d.get("line1") or "").strip(),
        "billing_line2": str(d.get("billing_line2") or d.get("line2") or "").strip(),
        "billing_city": str(d.get("billing_city") or d.get("city") or "").strip(),
        "billing_state": str(d.get("billing_state") or d.get("state") or "").strip(),
        "billing_postal": str(d.get("billing_postal") or d.get("postal_code") or d.get("zip") or "").strip(),
        "billing_country": billing_country,
        "phone": str(d.get("phone") or "").strip(),
        "note": str(d.get("note") or "").strip(),
    }


def parse_card_line(line: str) -> dict[str, Any]:
    """解析单行卡片。

    支持：
      1) JSON 对象（{"card": {...}, "billing": {...}} 或扁平键）
      2) 4 段基础格式：number|mm|yyyy|cvc（或 ---- / 逗号 / 冒号分隔）
      3) 10/11+ 段含账单格式（兼容 card.test / card.test2）：
         number|mm|yyyy|cvc|name|line1|city|state|postal|country[|phone|email|...]
    """
    raw = (line or "").strip()
    if not raw:
        raise ValueError("空行")
    if raw.startswith("{"):
        try:
            obj = json.loads(raw)
        except Exception as exc:
            raise ValueError(f"JSON 格式非法: {exc}") from exc
        if not isinstance(obj, dict):
            raise ValueError("JSON 行必须是对象")
        card = obj.get("card") if isinstance(obj.get("card"), dict) else obj
        billing = obj.get("billing") if isinstance(obj.get("billing"), dict) else obj
        return _normalize_entry({
            "number": card.get("number") or card.get("card_number") or card.get("pan"),
            "exp_month": card.get("exp_month") or card.get("month"),
            "exp_year": card.get("exp_year") or card.get("year"),
            "cvc": card.get("cvc") or card.get("cvv"),
            "billing_name": billing.get("name") or billing.get("billing_name"),
            "billing_email": billing.get("email") or billing.get("billing_email"),
            "billing_line1": billing.get("line1") or billing.get("address") or billing.get("street"),
            "billing_line2": billing.get("line2") or "",
            "billing_city": billing.get("city"),
            "billing_state": billing.get("state"),
            "billing_postal": billing.get("postal_code") or billing.get("zip") or billing.get("postal"),
            "billing_country": billing.get("country"),
            "phone": billing.get("phone") or obj.get("phone") or "",
            "note": obj.get("note") or "",
        })

    if "|" in raw:
        parts = [p.strip() for p in raw.split("|")]
    elif "----" in raw:
        parts = [p.strip() for p in raw.split("----")]
    elif "\t" in raw:
        parts = [p.strip() for p in raw.split("\t")]
    elif "," in raw:
        parts = [p.strip() for p in raw.split(",")]
    else:
        parts = [p.strip() for p in raw.split(":")]

    # 支持 number|mm/yy|cvc 三段写法
    if len(parts) >= 3 and "/" in parts[1]:
        mm, _, yy = parts[1].partition("/")
        parts = [parts[0], mm.strip(), yy.strip(), *parts[2:]]

    if len(parts) < 4:
        raise ValueError(f"至少需要 4 段（卡号|月|年|CVC），实际 {len(parts)} 段")

    data: dict[str, Any] = {
        "number": parts[0],
        "exp_month": parts[1],
        "exp_year": parts[2],
        "cvc": parts[3],
    }
    if len(parts) >= 10:
        data["billing_name"] = parts[4]
        data["billing_line1"] = parts[5]
        data["billing_city"] = parts[6]
        data["billing_state"] = parts[7]
        data["billing_postal"] = parts[8]
        data["billing_country"] = parts[9]
        if len(parts) >= 11:
            data["phone"] = parts[10]
        if len(parts) >= 12 and "@" in parts[11]:
            data["billing_email"] = parts[11]
    elif len(parts) >= 5:
        # 5-9 段：第 5 段可能是持卡人名或备注
        data["billing_name"] = parts[4]
        if len(parts) >= 6:
            data["billing_line1"] = parts[5]
        if len(parts) >= 7:
            data["billing_city"] = parts[6]
        if len(parts) >= 8:
            data["billing_state"] = parts[7]
        if len(parts) >= 9:
            data["billing_postal"] = parts[8]

    return _normalize_entry(data)


def parse_card_text(text: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """解析多行卡片文本，返回 (合法卡片列表, 错误列表)。"""
    valid: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    seen: set[str] = set()
    for idx, raw in enumerate((text or "").replace("\ufeff", "", 1).splitlines(), 1):
        s = raw.strip()
        if not s or s.startswith("#"):
            continue
        try:
            entry = parse_card_line(s)
            fp = entry["fingerprint"]
            if fp in seen:
                raise ValueError(f"同批重复卡片（尾号 {entry['last4']}）")
            seen.add(fp)
            valid.append(entry)
        except ValueError as exc:
            errors.append({"line": idx, "error": str(exc)})
    return valid, errors


def _card_row_to_public(row) -> dict[str, Any]:
    d = dict(row)
    # 绝不向前端暴露完整卡号与 CVC
    d.pop("card_number", None)
    d.pop("cvc", None)
    d["enabled"] = bool(d.get("enabled"))
    d["max_uses"] = int(d.get("max_uses") or 0)
    d["used_count"] = int(d.get("used_count") or 0)
    d["failed_count"] = int(d.get("failed_count") or 0)
    d["exp_month"] = int(d.get("exp_month") or 0)
    d["masked_pan"] = f"{d.get('bin6', '')}******{d.get('last4', '')}" if d.get("last4") else "****"
    d["has_billing"] = bool(
        d.get("billing_name") and d.get("billing_line1") and d.get("billing_city") and d.get("billing_postal")
    )
    exhausted = bool(d["max_uses"] and d["used_count"] >= d["max_uses"])
    d["exhausted"] = exhausted
    if not d["enabled"]:
        d["effective_status"] = "disabled"
    elif d.get("status") == "dead":
        d["effective_status"] = "dead"
    elif exhausted:
        d["effective_status"] = "exhausted"
    else:
        d["effective_status"] = "available"
    return d


def _card_row_to_secret(row) -> dict[str, Any]:
    """内部支付链专用：返回含明文 card/billing 结构的字典，严禁直接返回给前端。"""
    d = dict(row)
    return {
        "id": int(d["id"]),
        "brand": d.get("brand") or "",
        "bin6": d.get("bin6") or "",
        "last4": d.get("last4") or "",
        "card": {
            "number": d["card_number"],
            "exp_month": int(d["exp_month"]),
            "exp_year": str(d["exp_year"]),
            "cvc": str(d["cvc"]),
        },
        "billing": {
            "name": d.get("billing_name") or "",
            "email": d.get("billing_email") or "",
            "line1": d.get("billing_line1") or "",
            "line2": d.get("billing_line2") or "",
            "city": d.get("billing_city") or "",
            "state": d.get("billing_state") or "",
            "postal_code": d.get("billing_postal") or "",
            "country": d.get("billing_country") or "",
        },
    }


def import_cards(
    text: str, *, max_uses: int = 1, note: str = ""
) -> dict[str, Any]:
    """批量导入卡库。有一行非法就整批拒绝，返回错误行号和原因。"""
    rows, errors = parse_card_text(text)
    if errors:
        return {"ok": False, "errors": errors}
    if not rows:
        return {"ok": False, "errors": [{"line": 0, "error": "没有可导入的卡片"}]}

    max_u = max(0, int(max_uses if max_uses is not None else 1))
    now = time.time()
    inserted = updated = skipped = 0
    with _lock, _db() as con:
        for r in rows:
            existing = con.execute(
                "SELECT id, cvc, billing_name, billing_line1, billing_postal FROM card_pool WHERE fingerprint=?",
                (r["fingerprint"],),
            ).fetchone()
            row_note = r["note"] or str(note or "").strip()
            if existing is None:
                con.execute(
                    "INSERT INTO card_pool ("
                    "fingerprint, brand, bin6, last4, card_number, exp_month, exp_year, cvc, "
                    "billing_name, billing_email, billing_line1, billing_line2, billing_city, "
                    "billing_state, billing_postal, billing_country, phone, "
                    "enabled, max_uses, used_count, failed_count, status, note, created_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, 0, 0, 'available', ?, ?)",
                    (
                        r["fingerprint"], r["brand"], r["bin6"], r["last4"],
                        r["card_number"], r["exp_month"], r["exp_year"], r["cvc"],
                        r["billing_name"], r["billing_email"], r["billing_line1"], r["billing_line2"],
                        r["billing_city"], r["billing_state"], r["billing_postal"], r["billing_country"],
                        r["phone"], max_u, row_note, now,
                    ),
                )
                inserted += 1
            elif (
                (existing["cvc"] or "") != r["cvc"]
                or (r["billing_name"] and existing["billing_name"] != r["billing_name"])
                or (r["billing_line1"] and existing["billing_line1"] != r["billing_line1"])
                or (r["billing_postal"] and existing["billing_postal"] != r["billing_postal"])
            ):
                con.execute(
                    "UPDATE card_pool SET cvc=?, billing_name=COALESCE(NULLIF(?,''), billing_name), "
                    "billing_email=COALESCE(NULLIF(?,''), billing_email), "
                    "billing_line1=COALESCE(NULLIF(?,''), billing_line1), "
                    "billing_line2=COALESCE(NULLIF(?,''), billing_line2), "
                    "billing_city=COALESCE(NULLIF(?,''), billing_city), "
                    "billing_state=COALESCE(NULLIF(?,''), billing_state), "
                    "billing_postal=COALESCE(NULLIF(?,''), billing_postal), "
                    "billing_country=COALESCE(NULLIF(?,''), billing_country), "
                    "phone=COALESCE(NULLIF(?,''), phone) WHERE id=?",
                    (
                        r["cvc"], r["billing_name"], r["billing_email"], r["billing_line1"],
                        r["billing_line2"], r["billing_city"], r["billing_state"],
                        r["billing_postal"], r["billing_country"], r["phone"], existing["id"],
                    ),
                )
                updated += 1
            else:
                skipped += 1
        con.commit()
    return {
        "ok": True,
        "parsed": len(rows),
        "inserted": inserted,
        "updated": updated,
        "skipped": skipped,
    }


def list_cards(
    *, status: str = "", search: str = "", limit: int = 200, offset: int = 0
) -> list[dict[str, Any]]:
    where, args = [], []
    st = (status or "").strip().lower()
    if st == "available":
        where.append("enabled=1 AND status='available' AND (max_uses=0 OR used_count < max_uses)")
    elif st == "exhausted":
        where.append("enabled=1 AND status!='dead' AND max_uses>0 AND used_count >= max_uses")
    elif st == "dead":
        where.append("status='dead'")
    elif st == "disabled":
        where.append("enabled=0")
    q = (search or "").strip().lower()
    if q:
        where.append(
            "(last4 LIKE ? OR bin6 LIKE ? OR lower(brand) LIKE ? OR lower(billing_name) LIKE ? "
            "OR lower(billing_country) LIKE ? OR lower(note) LIKE ?)"
        )
        pat = f"%{q}%"
        args.extend([pat, pat, pat, pat, pat, pat])
    sql = "SELECT * FROM card_pool"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY id DESC LIMIT ? OFFSET ?"
    args.extend([max(1, min(int(limit or 200), 500)), max(0, int(offset or 0))])
    with _db() as con:
        return [_card_row_to_public(r) for r in con.execute(sql, args).fetchall()]


def card_pool_stats() -> dict[str, int]:
    with _db() as con:
        rows = con.execute("SELECT enabled, status, max_uses, used_count FROM card_pool").fetchall()
    total = len(rows)
    available = disabled = exhausted = dead = 0
    for r in rows:
        if not r["enabled"]:
            disabled += 1
        elif r["status"] == "dead":
            dead += 1
        elif r["max_uses"] and (r["used_count"] or 0) >= r["max_uses"]:
            exhausted += 1
        else:
            available += 1
    return {
        "total": total,
        "available": available,
        "exhausted": exhausted,
        "dead": dead,
        "disabled": disabled,
    }


def get_card_secret(card_id: int) -> Optional[dict[str, Any]]:
    with _db() as con:
        row = con.execute("SELECT * FROM card_pool WHERE id=?", (int(card_id),)).fetchone()
        return _card_row_to_secret(row) if row else None


def pick_card_secret(
    *, card_id: Optional[int] = None, exclude_ids: set[int] | None = None,
    billing_country: str = "",
) -> Optional[dict[str, Any]]:
    """按指定 ID 或自动策略挑一张可用卡（优先用得少、失败少）。"""
    excluded = {int(x) for x in (exclude_ids or set())}
    with _db() as con:
        if card_id is not None:
            row = con.execute(
                "SELECT * FROM card_pool WHERE id=? AND enabled=1 AND status!='dead'",
                (int(card_id),),
            ).fetchone()
            return _card_row_to_secret(row) if row else None

        sql = (
            "SELECT * FROM card_pool "
            "WHERE enabled=1 AND status='available' AND (max_uses=0 OR used_count < max_uses)"
        )
        params: list[Any] = []
        bc = str(billing_country or "").strip().upper()
        if bc:
            sql += " AND (billing_country=? OR billing_country='')"
            params.append(bc)
        sql += " ORDER BY used_count ASC, failed_count ASC, id ASC"
        for row in con.execute(sql, params).fetchall():
            if int(row["id"]) in excluded:
                continue
            return _card_row_to_secret(row)
        return None


def record_card_outcome(
    card_id: int,
    *,
    ok: bool,
    email: str = "",
    error: str = "",
    mark_dead: bool = False,
) -> bool:
    now = time.time()
    with _lock, _db() as con:
        if ok:
            cur = con.execute(
                "UPDATE card_pool SET used_count=used_count+1, last_used_at=?, "
                "last_email=?, last_error=NULL WHERE id=?",
                (now, (email or "").strip().lower(), int(card_id)),
            )
        else:
            next_status = "dead" if mark_dead else "available"
            cur = con.execute(
                "UPDATE card_pool SET failed_count=failed_count+1, last_used_at=?, "
                "last_email=?, last_error=?, "
                "status=CASE WHEN ?='dead' THEN 'dead' ELSE status END "
                "WHERE id=?",
                (now, (email or "").strip().lower(), (error or "")[:240], next_status, int(card_id)),
            )
        con.commit()
        return cur.rowcount > 0


def update_card(
    card_id: int,
    *,
    enabled: Optional[bool] = None,
    max_uses: Optional[int] = None,
    status: Optional[str] = None,
    note: Optional[str] = None,
) -> bool:
    sets, vals = [], []
    if enabled is not None:
        sets.append("enabled=?")
        vals.append(1 if enabled else 0)
    if max_uses is not None:
        sets.append("max_uses=?")
        vals.append(max(0, int(max_uses)))
    if status is not None:
        st = str(status).strip().lower()
        if st not in ("available", "dead"):
            return False
        sets.append("status=?")
        vals.append(st)
        if st == "available":
            sets.append("last_error=NULL")
    if note is not None:
        sets.append("note=?")
        vals.append(str(note))
    if not sets:
        return False
    with _lock, _db() as con:
        cur = con.execute(
            f"UPDATE card_pool SET {', '.join(sets)} WHERE id=?",
            [*vals, int(card_id)],
        )
        con.commit()
        return cur.rowcount > 0


def reset_card_counts(card_id: Optional[int] = None) -> int:
    with _lock, _db() as con:
        if card_id is not None:
            cur = con.execute(
                "UPDATE card_pool SET used_count=0, failed_count=0, status='available', last_error=NULL WHERE id=?",
                (int(card_id),),
            )
        else:
            cur = con.execute(
                "UPDATE card_pool SET used_count=0, failed_count=0, status='available', last_error=NULL"
            )
        con.commit()
        return cur.rowcount


def delete_card(card_id: int) -> bool:
    with _lock, _db() as con:
        cur = con.execute("DELETE FROM card_pool WHERE id=?", (int(card_id),))
        con.commit()
        return cur.rowcount > 0


def delete_cards(card_ids: list[int]) -> int:
    cleaned = [int(x) for x in (card_ids or []) if str(x).isdigit()]
    if not cleaned:
        return 0
    total = 0
    with _lock, _db() as con:
        for i in range(0, len(cleaned), 500):
            part = cleaned[i:i + 500]
            placeholders = ",".join("?" for _ in part)
            cur = con.execute(f"DELETE FROM card_pool WHERE id IN ({placeholders})", part)
            total += cur.rowcount
        con.commit()
        return total


def clear_cards() -> int:
    with _lock, _db() as con:
        cur = con.execute("DELETE FROM card_pool")
        con.commit()
        return cur.rowcount
