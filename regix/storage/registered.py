"""Registered account credential persistence."""

from __future__ import annotations

import base64
import json
import time
from typing import Optional

from .database import _db, _lock


def _load_extra_json(raw: Optional[str]) -> dict:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _unpack_registered_row(row) -> dict:
    d = dict(row)
    extra = _load_extra_json(d.pop("extra_json", None))
    d["extra"] = extra
    d["proxy"] = str(extra.get("proxy") or "").strip()
    d["abnormal"] = bool(extra.get("abnormal"))
    return d


# ──────────────────────── 注册结果存储 ────────────────────────


def save_registered(d: dict) -> None:
    """保存注册成功（或部分成功）的凭证。覆盖同邮箱旧记录。

    凭证三件套（access_token / session_token / refresh_token）单独存列；
    其余字段（如 device_id / cookie_header / id_token / 自定义元数据）打包进 extra_json。
    """
    email = (d.get("email") or "").lower()
    if not email:
        return
    password = d.get("password", "") or ""
    extra = {k: v for k, v in d.items() if k not in {
        "email", "password", "access_token", "session_token", "refresh_token",
        "id_token", "device_id", "csrf_token", "cookie_header",
        "totp_secret", "totp_factor_id", "session_json",
    }}
    with _lock, _db() as con:
        # ⚠️ INSERT OR REPLACE 是**整行替换**，不是按字段合并 —— 没写的列会被清空。
        #    重跑同一个邮箱时这会咬人：第一轮 register_password 设了密码但 OTP 超时，
        #    save_password_early 把密码存下了；第二轮 OpenAI 已经认识这个邮箱了，
        #    走 passwordless_login 分支根本不调 register_password，
        #    这一轮的 d["password"] 是空的 —— 直接 REPLACE 就把上一轮的密码冲没了。
        #    密码是 OpenAI 侧的**持久状态**，"这一轮没设" ≠ "这个号没有密码"，
        #    所以空值不覆盖非空旧值。
        #    token 三件套正相反：每轮跑都是全新的，旧的可能已失效，照常整列覆盖。
        # totp_secret 和密码同理，甚至更严：secret【一次性下发、服务端取不回】，
        #    丢了 = 该号 2FA 永久锁死。重跑同邮箱（已绑过 2FA）时这一轮不会再绑，
        #    d 里没有 secret —— 绝不能拿空值把库里已存的 secret 冲没。
        #    与密码合成一次 SELECT，顺带把两列旧值一起兜住。
        totp_secret = (d.get("totp_secret") or "").strip()
        totp_factor_id = (d.get("totp_factor_id") or "").strip()
        if not password or not totp_secret:
            row = con.execute(
                "SELECT password, totp_secret, totp_factor_id FROM registered WHERE email=?",
                (email,),
            ).fetchone()
            if row:
                if not password and (row["password"] or "").strip():
                    password = row["password"]
                if not totp_secret and (row["totp_secret"] or "").strip():
                    totp_secret = row["totp_secret"]
                    # factor_id 跟着 secret 走：本轮没绑就沿用旧的
                    totp_factor_id = totp_factor_id or (row["totp_factor_id"] or "")
        con.execute(
            "INSERT OR REPLACE INTO registered "
            "(email, password, access_token, session_token, refresh_token, "
            "id_token, device_id, csrf_token, cookie_header, "
            "totp_secret, totp_factor_id, session_json, extra_json, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                email,
                password,
                d.get("access_token", ""),
                d.get("session_token", ""),
                d.get("refresh_token", ""),
                d.get("id_token", ""),
                d.get("device_id", ""),
                d.get("csrf_token", ""),
                d.get("cookie_header", ""),
                totp_secret,
                totp_factor_id,
                # session 接口的完整响应 JSON 原文（空则留 None）
                str(d.get("session_json") or "").strip() or None,
                json.dumps(extra, ensure_ascii=False) if extra else None,
                time.time(),
            ),
        )
        con.commit()


def save_password_early(email: str, password: str) -> None:
    """密码一在 OpenAI 侧生效就落盘，不等整个注册流程跑完。

    由 AuthFlow 的 on_password 回调触发（register_password 里 POST 200 之后）。
    此刻账号+密码在 OpenAI 那边已经建好，但本地还要过发码/验证/建账户三关，
    挂在任何一关都走不到 save_registered ——
    密码只活在内存里，进程一退号就成了谁也登不进去的孤儿。

    只写 email + password；token 三件套留空，等流程跑通后 save_registered
    用同一个 email 主键覆盖同一行补上。extra_json 打 pending 标记，
    方便一眼认出"有密码没凭证"的半成品行（跑通后会被 save_registered 清掉）。

    ⚠️ 行已存在时**只 UPDATE password**，绝不动已有的 token：
       重跑一个之前跑通过的邮箱时，不能把人家的凭证清空。
    """
    email = (email or "").strip().lower()
    password = (password or "").strip()
    if not email or not password:
        return
    with _lock, _db() as con:
        con.execute(
            "INSERT INTO registered "
            "(email, password, access_token, session_token, refresh_token, "
            "id_token, device_id, csrf_token, cookie_header, extra_json, created_at) "
            "VALUES (?, ?, '', '', '', '', '', '', '', ?, ?) "
            "ON CONFLICT(email) DO UPDATE SET password=excluded.password",
            (
                email,
                password,
                json.dumps({"pending": True}, ensure_ascii=False),
                time.time(),
            ),
        )
        con.commit()


def save_totp_early(email: str, secret: str, factor_id: str = "") -> None:
    """2FA secret 一从 enroll 响应拿到就落盘，不等整个注册流程跑完。

    由 registrar 的 _bind_2fa_hook 触发（钩子在「拿到 session」和「Codex 授权 /
    绑手机号接码」之间调 bind_totp_2fa_inline，成功即拿到 secret）。

    ⚠️ 早落盘的理由和 save_password_early 一模一样、甚至更急：
       secret 绑成之后，流程还要走 Codex 授权 + add-phone 接码（可能好几分钟），
       这段时间 secret 只活在 registrar 内存的 _tfa_box 里。接码太久用户一关进程，
       secret 就永久蒸发 —— 而它【一次性下发、服务端取不回】，丢了该号 2FA 锁死。
       所以一拿到手就先写库，后面接码怎么中断都不怕。

    只写 totp 两列；token / 密码留给后续 save_registered 用同一 email 主键补齐。
    ⚠️ 行已存在时**只 UPDATE totp 两列**，绝不动已有的密码 / token
       —— 重跑老号时不能把人家已存的凭证清空。
    """
    email = (email or "").strip().lower()
    secret = (secret or "").strip()
    if not email or not secret:
        return
    factor_id = (factor_id or "").strip()
    with _lock, _db() as con:
        con.execute(
            "INSERT INTO registered "
            "(email, password, access_token, session_token, refresh_token, "
            "id_token, device_id, csrf_token, cookie_header, "
            "totp_secret, totp_factor_id, extra_json, created_at) "
            "VALUES (?, '', '', '', '', '', '', '', '', ?, ?, ?, ?) "
            "ON CONFLICT(email) DO UPDATE SET "
            "totp_secret=excluded.totp_secret, "
            "totp_factor_id=excluded.totp_factor_id",
            (
                email,
                secret,
                factor_id,
                json.dumps({"pending": True}, ensure_ascii=False),
                time.time(),
            ),
        )
        con.commit()


def normalize_totp_secret(raw: str) -> str:
    """把用户手填的 TOTP secret 规范化成可用的 base32，非法值抛 ValueError。

    登录侧（auth_flow._totp_now）拿到 secret 直接 b32decode，**不做任何校验** ——
    脏值存进去要等到真登录时才炸，那时只看到一句 base32 解码异常，
    根本看不出是手填填错了。所以校验必须挡在写库这一关。

    接受的输入：
      - 裸 base32:  JBSWY3DPEHPK3PXP / jbswy3dp ehpk 3pxp / JBSW-Y3DP-EHPK
      - otpauth URI: otpauth://totp/ChatGPT:a@b.com?secret=JBSWY3DP&issuer=...
        （从手机 App 导出/二维码解码出来的就是这个格式，直接粘进来很常见）
    """
    s = (raw or "").strip()
    if not s:
        return ""
    # otpauth:// URI 抽 secret 参数
    if s.lower().startswith("otpauth://"):
        try:
            from urllib.parse import urlparse, parse_qs
            qs = parse_qs(urlparse(s).query)
            s = (qs.get("secret") or [""])[0]
        except Exception:
            raise ValueError("otpauth 链接解析失败，请直接填 secret")
        if not s:
            raise ValueError("otpauth 链接里没有 secret 参数")
    # 去掉分隔符（手机 App 展示时常带空格/连字符）并统一大写
    s = s.replace(" ", "").replace("-", "").replace("_", "").upper()
    # base32 只有 A-Z 和 2-7，先挡掉明显非法字符再解码，报错更好懂
    if not s or any(c not in "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567=" for c in s):
        raise ValueError("TOTP secret 含非法字符（base32 只允许 A-Z 和 2-7）")
    try:
        # 补 padding 后试解，解得开才算合法。auth_flow 那边也是这么补的。
        decoded = base64.b32decode(s + "=" * (-len(s) % 8))
    except Exception:
        raise ValueError("TOTP secret 不是合法的 base32")
    if len(decoded) < 10:
        raise ValueError(f"TOTP secret 太短（解出 {len(decoded)} 字节，通常应为 20 字节）")
    return s


def update_registered_manual(email: str, password: Optional[str] = None,
                             totp_secret: Optional[str] = None) -> bool:
    """手动修正某个已注册账号的密码 / TOTP secret。

    ⚠️ 只改**本地库**，不会同步到 OpenAI —— 这里改密码不等于改了账号密码。
       用途是把外部已知的凭证补进来，或修正记录错误。

    传 None = 该字段不动（不是清空）。用 None 而不是空串做"不修改"的标记，
    是为了留出"主人真想清空某字段"的余地（传空串即清空）。

    totp_secret 会先过 normalize_totp_secret 校验，非法直接抛 ValueError；
    宁可这里报错，也不能让脏值躺进库里等登录时才炸。

    返回 False 表示该邮箱不存在（不会凭空插入新行 —— 手填是"修正已有记录"，
    真要新增外部账号是另一件事，走单独的导入功能）。
    """
    email = (email or "").strip().lower()
    if not email:
        return False
    sets, vals = [], []
    if password is not None:
        sets.append("password=?")
        vals.append(password)
    if totp_secret is not None:
        # 空串 = 主人主动清空；非空则必须过校验
        sets.append("totp_secret=?")
        vals.append(normalize_totp_secret(totp_secret) if totp_secret.strip() else "")
    if not sets:
        return False
    with _lock, _db() as con:
        row = con.execute("SELECT email FROM registered WHERE email=?", (email,)).fetchone()
        if not row:
            return False
        vals.append(email)
        con.execute(f"UPDATE registered SET {', '.join(sets)} WHERE email=?", vals)
        con.commit()
        return True


def update_registered_session(
    email: str,
    *,
    access_token: Optional[str] = None,
    refresh_token: Optional[str] = None,
    id_token: Optional[str] = None,
    session_token: Optional[str] = None,
    cookie_header: Optional[str] = None,
    device_id: Optional[str] = None,
    csrf_token: Optional[str] = None,
    session_json: Optional[str] = None,
) -> bool:
    """In-place update of session/token columns without touching password, 2FA, or extra_json.

    注册凭证列的**唯一落库入口**（2026-12-07 起二合一：原 update_registered_tokens
    是本函数的三字段子集，已并入）。

    ⚠️ Codex refresh grant 会**轮换** refresh_token：刷新方（token_ops.
    refresh_and_store_tokens）拿到新 RT 必须立刻从这里写回 —— 旧 RT 当场作废，
    漏写库里就是死 token，下次刷新报 refresh_token_reused，号废。
    None = 该列不动；空串 = 清空该列。

    写 access/refresh/id token 任一列时自动盖 token_updated_at —— 轮换落库的
    时间证据，token_ops 之外的调用方（重登完整链、导入）也一并受益。
    """
    email = (email or "").strip().lower()
    if not email:
        return False
    sets: list[str] = []
    values: list[Optional[str]] = []
    touched_tokens = False
    for column, value in (
        ("access_token", access_token),
        ("refresh_token", refresh_token),
        ("id_token", id_token),
        ("session_token", session_token),
        ("cookie_header", cookie_header),
        ("device_id", device_id),
        ("csrf_token", csrf_token),
    ):
        if value is not None:
            sets.append(f"{column}=?")
            values.append(str(value))
            if column in ("access_token", "refresh_token", "id_token"):
                touched_tokens = True
    if session_json is not None:
        sets.append("session_json=?")
        cleaned = str(session_json).strip()
        values.append(cleaned or None)
    if not sets:
        return False
    if touched_tokens:
        sets.append("token_updated_at=?")
        values.append(time.time())
    with _lock, _db() as con:
        row = con.execute("SELECT email FROM registered WHERE email=?", (email,)).fetchone()
        if not row:
            return False
        values.append(email)
        con.execute(f"UPDATE registered SET {', '.join(sets)} WHERE email=?", values)
        con.commit()
        return True


def clear_registered_totp(email: str) -> bool:
    """Clear stored TOTP secret and factor_id (used when disabling 2FA or rolling back)."""
    email = (email or "").strip().lower()
    if not email:
        return False
    with _lock, _db() as con:
        cur = con.execute(
            "UPDATE registered SET totp_secret='', totp_factor_id='' WHERE email=?",
            (email,),
        )
        con.commit()
        return cur.rowcount > 0


_IMPORT_COLUMNS = (
    "password", "totp_secret", "totp_factor_id",
    "access_token", "refresh_token", "session_token", "id_token",
    "device_id", "csrf_token", "cookie_header", "session_json",
)


def _link_imported_mailbox(con, row: dict, email: str, now: float) -> bool:
    """Upsert mailbox pickup credentials into outlook_accounts (status='done') if provided."""
    relay_url = str(row.get("relay_url") or "").strip()
    mail_refresh = str(row.get("mail_refresh_token") or "").strip()
    mail_client_id = str(row.get("mail_client_id") or "").strip()
    mail_imap_host = str(row.get("mail_imap_host") or "").strip()
    mail_password = str(row.get("mail_password") or "").strip()
    explicit_kind = str(row.get("mail_kind") or "").strip().lower()

    kind = ""
    password = ""
    client_id = ""
    refresh_token = ""
    relay = ""

    if relay_url.lower().startswith(("http://", "https://")) and explicit_kind in ("", "icloud_relay"):
        kind = "icloud_relay"
        relay = relay_url
    elif mail_refresh and mail_client_id:
        kind = explicit_kind or "outlook"
        password = mail_password
        client_id = mail_client_id
        refresh_token = mail_refresh
        relay = relay_url
    elif mail_imap_host and mail_password:
        kind = explicit_kind or "imap"
        password = mail_password
        relay = mail_imap_host
    else:
        return False

    existing = con.execute(
        "SELECT email FROM outlook_accounts WHERE email=?", (email,)
    ).fetchone()
    if existing:
        con.execute(
            "UPDATE outlook_accounts SET password=?, client_id=?, refresh_token=?, "
            "relay_url=?, kind=?, status='done', imported_at=? WHERE email=?",
            (password, client_id, refresh_token, relay, kind, now, email),
        )
    else:
        con.execute(
            "INSERT INTO outlook_accounts(email, password, client_id, refresh_token, "
            "relay_url, kind, status, imported_at, finished_at) "
            "VALUES (?, ?, ?, ?, ?, ?, 'done', ?, ?)",
            (email, password, client_id, refresh_token, relay, kind, now, now),
        )
    return True


def import_registered_accounts(rows: list[dict]) -> dict:
    """Upsert imported credentials atomically, merging with rows that already exist.

    Empty fields in the import never wipe an existing value: importing
    ``email----RT`` on top of an account that already has a password / 2FA /
    session keeps all of them. Anything outside the credential columns
    (``extra.proxy``, ``plus_check``) is preserved as well.
    """
    inserted = updated = mail_linked = 0
    now = time.time()
    with _lock, _db() as con:
        for row in rows or []:
            email = str((row or {}).get("email") or "").strip().lower()
            if not email:
                continue
            existing_row = con.execute(
                "SELECT * FROM registered WHERE email=?", (email,)
            ).fetchone()
            existing = _unpack_registered_row(existing_row) if existing_row else None
            merged: dict = {"email": email}
            for column in _IMPORT_COLUMNS:
                new_value = row.get(column)
                if new_value not in (None, ""):
                    merged[column] = str(new_value)
                elif existing:
                    merged[column] = existing.get(column) or ""
                else:
                    merged[column] = ""
            extra = dict(existing.get("extra") or {}) if existing else {}
            proxy = str(row.get("proxy") or "").strip()
            if proxy:
                extra["proxy"] = proxy
                extra.pop("proxy_released", None)
            if existing:
                updated += 1
            else:
                inserted += 1
            con.execute(
                "INSERT OR REPLACE INTO registered "
                "(email, password, access_token, session_token, refresh_token, "
                "id_token, device_id, csrf_token, cookie_header, "
                "totp_secret, totp_factor_id, session_json, extra_json, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    email,
                    merged.get("password", ""),
                    merged.get("access_token", ""),
                    merged.get("session_token", ""),
                    merged.get("refresh_token", ""),
                    merged.get("id_token", ""),
                    merged.get("device_id", ""),
                    merged.get("csrf_token", ""),
                    merged.get("cookie_header", ""),
                    merged.get("totp_secret", ""),
                    merged.get("totp_factor_id", ""),
                    str(merged.get("session_json") or "").strip() or None,
                    json.dumps(extra, ensure_ascii=False) if extra else None,
                    now,
                ),
            )
            if _link_imported_mailbox(con, row, email, now):
                mail_linked += 1
        con.commit()
    return {"inserted": inserted, "updated": updated, "mail_linked": mail_linked}


def update_registered_proxy(email: str, proxy: str) -> bool:
    """Set (or clear) the per-account proxy stored in ``extra_json.proxy``.

    Quota accounting follows the same rule as registration: a proxy from the
    pool is counted while an account points at it, and the old proxy is
    released when the account moves away. Proxies that are not in the pool are
    still accepted (manual entry) and simply carry no quota.

    Passing an empty string switches the account back to a direct connection.
    Returns ``False`` when the email is unknown.
    """
    email = (email or "").strip().lower()
    if not email:
        return False
    new_proxy = (proxy or "").strip()

    with _lock, _db() as con:
        row = con.execute(
            "SELECT extra_json FROM registered WHERE email=?", (email,)
        ).fetchone()
        if not row:
            return False
        extra: dict = {}
        if row["extra_json"]:
            try:
                extra = json.loads(row["extra_json"]) or {}
            except Exception:
                extra = {}
        old_proxy = str(extra.get("proxy") or "").strip()
        if old_proxy == new_proxy:
            return True

        if old_proxy:
            # 旧代理不再被这个号占用：还一格配额（不会减到负数）
            con.execute(
                "UPDATE proxy_pool SET used_count=MAX(0, used_count-1) WHERE proxy=?",
                (old_proxy,),
            )
        if new_proxy:
            # 新代理若在池里就预占一格；不在池里 = 手填代理，无配额概念
            con.execute(
                "UPDATE proxy_pool SET used_count=used_count+1, last_used_at=? "
                "WHERE proxy=? AND enabled=1 AND (max_uses=0 OR used_count < max_uses)",
                (time.time(), new_proxy),
            )
            extra["proxy"] = new_proxy
            # 新占用生效后，之前的“已释放”标记作废
            extra.pop("proxy_released", None)
        else:
            extra.pop("proxy", None)
            extra.pop("proxy_released", None)

        con.execute(
            "UPDATE registered SET extra_json=? WHERE email=?",
            (json.dumps(extra, ensure_ascii=False) if extra else None, email),
        )
        con.commit()
        return True


def update_plus_check(email: str, plus_info: dict) -> None:
    """把 Plus 检查结果写入 extra_json.plus_check。

    读-改-写全程持锁：plus_check 和 proxy/abnormal 共享同一个 extra_json，
    无锁并发会互相覆盖（谁后写谁把对方刚写的键抹掉）。
    """
    email = email.lower()
    with _lock, _db() as con:
        row = con.execute(
            "SELECT extra_json FROM registered WHERE email=?", (email,)
        ).fetchone()
        if not row:
            return
        extra = {}
        if row["extra_json"]:
            try:
                extra = json.loads(row["extra_json"])
            except Exception:
                extra = {}
        extra["plus_check"] = plus_info
        con.execute(
            "UPDATE registered SET extra_json=? WHERE email=?",
            (json.dumps(extra, ensure_ascii=False), email),
        )
        con.commit()


def _registered_where(filt: str, search: str = "") -> tuple[str, list]:
    clauses: list[str] = []
    args: list = []
    if filt == "has_rt":
        clauses.append("length(refresh_token) > 0")
    elif filt == "no_rt":
        clauses.append("coalesce(length(refresh_token),0) = 0")
    elif filt == "unchecked":
        clauses.append("(extra_json IS NULL OR json_extract(extra_json, '$.plus_check') IS NULL)")
    elif filt == "free":
        clauses.append("json_extract(extra_json, '$.plus_check.status') = 'free'")
    elif filt == "plus":
        clauses.append(
            "json_extract(extra_json, '$.plus_check.status') IN ('plus_eligible', 'plus_active')"
        )
    elif filt == "plus_active":
        clauses.append("json_extract(extra_json, '$.plus_check.status') = 'plus_active'")
    elif filt == "plus_eligible":
        clauses.append("json_extract(extra_json, '$.plus_check.status') = 'plus_eligible'")
    elif filt == "banned":
        clauses.append("json_extract(extra_json, '$.plus_check.status') = 'banned'")
    elif filt == "token_invalid":
        clauses.append("json_extract(extra_json, '$.plus_check.status') = 'token_invalid'")
    elif filt == "error":
        clauses.append("json_extract(extra_json, '$.plus_check.status') = 'error'")
    elif filt == "no_at":
        clauses.append("json_extract(extra_json, '$.plus_check.status') = 'no_at'")
    elif filt == "team_trial":
        clauses.append("json_extract(extra_json, '$.plus_check.team_trial_eligible') IN (1, 'true')")
    q = (search or "").strip().lower()
    if q:
        clauses.append("lower(email) LIKE ?")
        args.append(f"%{q}%")
    if not clauses:
        return "", args
    return "WHERE " + " AND ".join(clauses), args


def count_registered(filter_rt: str = "all", search: str = "") -> int:
    where, args = _registered_where(filter_rt, search=search)
    with _db() as con:
        cur = con.execute(f"SELECT COUNT(*) FROM registered {where}", args)
        return cur.fetchone()[0]


def list_registered(
    limit: int = 20, offset: int = 0, filter_rt: str = "all", search: str = ""
) -> list[dict]:
    where, args = _registered_where(filter_rt, search=search)
    with _db() as con:
        cur = con.execute(
            f"SELECT email, password, totp_secret, "
            f"length(access_token) AS at_len, length(session_token) AS st_len, "
            f"length(refresh_token) AS rt_len, extra_json, created_at FROM registered "
            f"{where} ORDER BY created_at DESC LIMIT ? OFFSET ?",
            [*args, limit, offset],
        )
        rows = cur.fetchall()
    out: list[dict] = []
    for r in rows:
        d = dict(r)
        extra = _load_extra_json(d.pop("extra_json", None))
        d["plus_check"] = extra.get("plus_check")
        d["proxy"] = str(extra.get("proxy") or "").strip()
        d["abnormal"] = bool(extra.get("abnormal"))
        out.append(d)
    return out


def list_registered_full(limit: int = 5000) -> list[dict]:
    """返回完整凭证（用于批量导出）。每行同 get_registered 的格式，外加 relay_url。

    ⚠️ relay_url（中转取件链接）**不在 registered 表里**，它跟着号池那一行走
       （outlook_accounts.relay_url，icloud_relay 这类号一号一条 token）。
       导出格式「邮箱----密码----2FA----取件url」要用它，所以这里 LEFT JOIN 带出来。
       用 JOIN 而不是给 registered 加列的原因：不用迁移、**已经注册完的老号也能导**
       （只要号池那行还在）；号池行被删掉就是空串，照约定留空、分隔符保留。
    """
    with _db() as con:
        cur = con.execute(
            "SELECT r.*, a.relay_url AS relay_url "
            "FROM registered r LEFT JOIN outlook_accounts a ON a.email = r.email "
            "ORDER BY r.created_at DESC LIMIT ?",
            (limit,),
        )
        rows = cur.fetchall()
    return [_unpack_registered_row(row) for row in rows]


def list_registered_by_emails(emails: list[str]) -> list[dict]:
    """按 email 列表返回完整凭证（批量导出勾选的号用）。

    - 行序 = created_at 倒序，和「注册结果」表格里看到的一致，方便核对。
    - 查不到的 email 直接不出现（号已被删掉的情况），不报错。
    - SQLite 单条语句变量数有上限（默认 999），所以分批查。
    - relay_url 从号池表 LEFT JOIN 带出（原因见 list_registered_full）。
    """
    cleaned = [e.strip().lower() for e in (emails or []) if e and e.strip()]
    if not cleaned:
        return []

    out = []
    CHUNK = 500
    with _db() as con:
        for i in range(0, len(cleaned), CHUNK):
            part = cleaned[i:i + CHUNK]
            placeholders = ",".join("?" * len(part))
            cur = con.execute(
                f"SELECT r.*, a.relay_url AS relay_url "
                f"FROM registered r LEFT JOIN outlook_accounts a ON a.email = r.email "
                f"WHERE r.email IN ({placeholders})",
                part,
            )
            out.extend(_unpack_registered_row(row) for row in cur.fetchall())

    out.sort(key=lambda d: d.get("created_at") or 0, reverse=True)
    return out


def get_registered(email: str) -> Optional[dict]:
    with _db() as con:
        cur = con.execute("SELECT * FROM registered WHERE email=?", (email.lower(),))
        row = cur.fetchone()
        if not row:
            return None
        out = dict(row)
    out["extra"] = _load_extra_json(out.pop("extra_json", None))
    # 与 list_registered 的暴露形态统一：顶层 proxy（registered 表本身没有
    # proxy 列，事实来源是 extra_json.proxy）。以前这里只有 extra["proxy"]
    # 一种读法、列表接口只有 row["proxy"] 一种读法，两套消费代码各记一套，
    # 新代码很容易拿错 —— 2026-12-07 统一成两种都能读。
    out["proxy"] = str(out["extra"].get("proxy") or "").strip()
    return out


def get_registered_fingerprint(email: str) -> Optional[dict]:
    """读这个号粘住的指纹包装 ``{"fingerprint": {...}, "rotated_at": ts, "uses": n}``。

    只做存取，不做策略（TTL / 封禁判断在 services.fingerprint_ops）。没存过或
    存坏了返回 None —— 调用方据此走「首次生成」。
    """
    with _db() as con:
        row = con.execute(
            "SELECT fingerprint_json FROM registered WHERE email=?",
            ((email or "").strip().lower(),),
        ).fetchone()
    if not row or not row[0]:
        return None
    try:
        data = json.loads(row[0])
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("fingerprint"), dict):
        return None
    return data


def set_registered_fingerprint(email: str, wrapper: dict) -> bool:
    """写指纹包装。wrapper 需含 "fingerprint" dict；rotated_at/uses 缺省补齐。"""
    email = (email or "").strip().lower()
    if not email or not isinstance(wrapper, dict) or not isinstance(wrapper.get("fingerprint"), dict):
        return False
    payload = {
        "fingerprint": wrapper["fingerprint"],
        "rotated_at": float(wrapper.get("rotated_at") or time.time()),
        "uses": int(wrapper.get("uses") or 0),
    }
    with _lock, _db() as con:
        row = con.execute("SELECT email FROM registered WHERE email=?", (email,)).fetchone()
        if not row:
            return False
        con.execute(
            "UPDATE registered SET fingerprint_json=? WHERE email=?",
            (json.dumps(payload, ensure_ascii=False), email),
        )
        con.commit()
        return True


def _release_proxy_rows_on(con, rows, *, update_registered: bool = True) -> int:
    """在既有事务连接上对 (email, extra_json) 行还配额。"""
    released = 0
    for row in rows:
        raw_extra = row["extra_json"] if "extra_json" in row.keys() else None
        extra = _load_extra_json(raw_extra)
        if extra.get("proxy_released"):
            continue
        proxy = str(extra.get("proxy") or "").strip()
        if not proxy:
            continue
        con.execute(
            "UPDATE proxy_pool SET used_count=MAX(0, used_count-1) WHERE proxy=?",
            (proxy,),
        )
        if update_registered:
            extra["proxy_released"] = True
            con.execute(
                "UPDATE registered SET extra_json=? WHERE email=?",
                (json.dumps(extra, ensure_ascii=False), row["email"]),
            )
        released += 1
    return released


def _release_proxy_rows(rows) -> int:
    with _lock, _db() as con:
        released = _release_proxy_rows_on(con, rows, update_registered=True)
        con.commit()
    return released


def _release_proxy_for_emails(emails: list[str]) -> int:
    cleaned = [e.strip().lower() for e in (emails or []) if e and e.strip()]
    if not cleaned:
        return 0
    with _lock, _db() as con:
        rows: list = []
        for i in range(0, len(cleaned), 500):
            part = cleaned[i:i + 500]
            placeholders = ",".join("?" * len(part))
            rows.extend(con.execute(
                f"SELECT email, extra_json FROM registered WHERE email IN ({placeholders})",
                part,
            ).fetchall())
        released = _release_proxy_rows_on(con, rows, update_registered=True)
        con.commit()
    return released


def delete_registered(email: str) -> bool:
    key = (email or "").strip().lower()
    if not key:
        return False
    with _lock, _db() as con:
        rows = con.execute(
            "SELECT email, extra_json FROM registered WHERE email=?", (key,)
        ).fetchall()
        _release_proxy_rows_on(con, rows, update_registered=False)
        rc = con.execute("DELETE FROM registered WHERE email=?", (key,))
        con.commit()
        return rc.rowcount > 0


def delete_registered_by_emails(emails: list[str]) -> int:
    cleaned = [e.strip().lower() for e in (emails or []) if e and e.strip()]
    if not cleaned:
        return 0
    total = 0
    with _lock, _db() as con:
        CHUNK = 500
        for i in range(0, len(cleaned), CHUNK):
            part = cleaned[i:i + CHUNK]
            placeholders = ",".join("?" * len(part))
            rows = con.execute(
                f"SELECT email, extra_json FROM registered WHERE email IN ({placeholders})",
                part,
            ).fetchall()
            _release_proxy_rows_on(con, rows, update_registered=False)
            rc = con.execute(
                f"DELETE FROM registered WHERE email IN ({placeholders})",
                part,
            )
            total += rc.rowcount
        con.commit()
        return total


def delete_all_registered() -> int:
    with _lock, _db() as con:
        rows = con.execute(
            "SELECT email, extra_json FROM registered"
        ).fetchall()
        _release_proxy_rows_on(con, rows, update_registered=False)
        rc = con.execute("DELETE FROM registered")
        con.commit()
        return rc.rowcount


def mark_registered_abnormal(email: str, abnormal: bool = True) -> bool:
    """标注账号异常（被封 / 额度耗尽 / 不可用），并在同一事务内释放代理配额。"""
    email = str(email or "").strip().lower()
    if not email:
        return False
    with _lock, _db() as con:
        row = con.execute(
            "SELECT email, extra_json FROM registered WHERE email=?", (email,)
        ).fetchone()
        if not row:
            return False
        extra = _load_extra_json(row["extra_json"])
        if abnormal and not extra.get("proxy_released"):
            proxy = str(extra.get("proxy") or "").strip()
            if proxy:
                con.execute(
                    "UPDATE proxy_pool SET used_count=MAX(0, used_count-1) WHERE proxy=?",
                    (proxy,),
                )
                extra["proxy_released"] = True
        extra["abnormal"] = bool(abnormal)
        con.execute(
            "UPDATE registered SET extra_json=? WHERE email=?",
            (json.dumps(extra, ensure_ascii=False), email),
        )
        con.commit()
    return True


def mark_registered_abnormal_by_emails(emails: list[str], abnormal: bool = True) -> int:
    cleaned = [e.strip().lower() for e in (emails or []) if e and e.strip()]
    if not cleaned:
        return 0
    count = 0
    with _lock, _db() as con:
        for email in cleaned:
            row = con.execute(
                "SELECT email, extra_json FROM registered WHERE email=?", (email,)
            ).fetchone()
            if not row:
                continue
            extra = _load_extra_json(row["extra_json"])
            if abnormal and not extra.get("proxy_released"):
                proxy = str(extra.get("proxy") or "").strip()
                if proxy:
                    con.execute(
                        "UPDATE proxy_pool SET used_count=MAX(0, used_count-1) WHERE proxy=?",
                        (proxy,),
                    )
                    extra["proxy_released"] = True
            extra["abnormal"] = bool(abnormal)
            con.execute(
                "UPDATE registered SET extra_json=? WHERE email=?",
                (json.dumps(extra, ensure_ascii=False), email),
            )
            count += 1
        con.commit()
    return count
