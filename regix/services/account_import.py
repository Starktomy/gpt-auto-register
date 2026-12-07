"""Import already-registered accounts (credentials) into the registered table.

Accepted line formats:

1. JSON, one object per line, one pretty-printed JSON object, or one JSON array:

       {"email": "...", "password": "...", "totp_secret": "...",
        "access_token": "...", "refresh_token": "...", "session_token": "..."}

   Camel-case keys from a session dump (``accessToken`` etc.), nested
   ``tokens`` / ``auth`` / ``user`` / ``statsigContext`` objects (e.g.
   ChatGPT ``/api/auth/session`` dump) are accepted too.

2. ``----`` separated:

   - ``email----password`` / ``email----AT`` / ``email----RT`` / ``email----ST``
   - ``email----password----2FA`` / ``email----password----relay_url``
   - ``email----password----2FA----relay_url``
   - ``email----password----2FA----access_token----refresh_token----session_token----id_token``
"""

from __future__ import annotations

import base64
import json
from typing import Any

from regix.storage.registered import normalize_totp_secret

# fields that are stored as columns or linked metadata
COLUMNS = (
    "password",
    "totp_secret",
    "totp_factor_id",
    "access_token",
    "refresh_token",
    "session_token",
    "id_token",
    "device_id",
    "csrf_token",
    "cookie_header",
    "session_json",
    "proxy",
    "relay_url",
    "mail_kind",
    "mail_password",
    "mail_client_id",
    "mail_refresh_token",
    "mail_imap_host",
)

_ALIASES = {
    "email": "email",
    "mail": "email",
    "username": "email",
    "password": "password",
    "pw": "password",
    "totp_secret": "totp_secret",
    "totp": "totp_secret",
    "two_factor_secret": "totp_secret",
    "totp_factor_id": "totp_factor_id",
    "factor_id": "totp_factor_id",
    "access_token": "access_token",
    "accesstoken": "access_token",
    "at": "access_token",
    "refresh_token": "refresh_token",
    "refreshtoken": "refresh_token",
    "rt": "refresh_token",
    "session_token": "session_token",
    "sessiontoken": "session_token",
    "st": "session_token",
    "id_token": "id_token",
    "idtoken": "id_token",
    "device_id": "device_id",
    "deviceid": "device_id",
    "oai_did": "device_id",
    "csrf_token": "csrf_token",
    "cookie_header": "cookie_header",
    "cookie": "cookie_header",
    "cookies": "cookie_header",
    "session_json": "session_json",
    "proxy": "proxy",
    "relay_url": "relay_url",
    "mail_url": "relay_url",
    "pickup_url": "relay_url",
    "mail_kind": "mail_kind",
    "mail_password": "mail_password",
    "mail_client_id": "mail_client_id",
    "mail_refresh_token": "mail_refresh_token",
    "mail_imap_host": "mail_imap_host",
}

# order of the `----` format
DASH_ORDER = (
    "email",
    "password",
    "totp_secret",
    "access_token",
    "refresh_token",
    "session_token",
    "id_token",
)


class RegisteredImportError(ValueError):
    def __init__(self, message: str, errors: list[dict] | None = None) -> None:
        super().__init__(message)
        self.errors = errors or []


def _extract_email_from_jwt(token: str) -> str:
    tok = str(token or "").strip()
    parts = tok.split(".")
    if len(parts) != 3:
        return ""
    try:
        padded = parts[1] + "=" * (-len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        if not isinstance(payload, dict):
            return ""
        profile = payload.get("https://api.openai.com/profile")
        if isinstance(profile, dict) and profile.get("email"):
            return str(profile["email"]).strip().lower()
        if payload.get("email"):
            return str(payload["email"]).strip().lower()
    except Exception:
        return ""
    return ""


def _classify_token_or_value(val: str) -> tuple[str, str]:
    """Classify a single ambiguous field in `----` lines."""
    s = (val or "").strip()
    if not s:
        return "", ""
    low = s.lower()
    if low.startswith(("http://", "https://")):
        return "relay_url", s
    if s.startswith(("rt.", "rt_")):
        return "refresh_token", s
    if s.startswith("eyJ"):
        # JWE (NextAuth session token) has 5 parts (often empty encrypted key: '..')
        if ".." in s or s.count(".") == 4:
            return "session_token", s
        if s.count(".") == 2 or len(s) > 120:
            return "access_token", s
    if len(s) > 120:
        return "access_token", s
    return "other", s


def _normalize_dict(raw: dict, line: int, *, default_proxy: str = "") -> dict:
    obj: dict[str, Any] = {}
    # nested "tokens" / "auth" objects are common in exported JSON
    for nested_key in ("tokens", "auth"):
        nested = raw.get(nested_key)
        if isinstance(nested, dict):
            obj.update(nested)
    obj.update(raw)

    row: dict[str, Any] = {}
    for key, value in obj.items():
        name = _ALIASES.get(str(key).strip().lower())
        if not name or value is None:
            continue
        if name == "session_json" and isinstance(value, (dict, list)):
            value = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        row[name] = str(value).strip()

    # ChatGPT /api/auth/session dump: user.email & statsigContext.deviceId
    user_obj = raw.get("user")
    if not row.get("email") and isinstance(user_obj, dict) and user_obj.get("email"):
        row["email"] = str(user_obj["email"]).strip().lower()

    if not row.get("email"):
        for tok_key in ("access_token", "id_token"):
            if row.get(tok_key):
                decoded_email = _extract_email_from_jwt(row[tok_key])
                if decoded_email:
                    row["email"] = decoded_email
                    break

    statsig = raw.get("statsigContext")
    if not row.get("device_id") and isinstance(statsig, dict):
        did = statsig.get("deviceId") or statsig.get("device_id")
        if did:
            row["device_id"] = str(did).strip()

    # Auto-preserve raw session_json when pasting a /api/auth/session dump
    is_session_dump = (
        isinstance(raw.get("user"), dict)
        or isinstance(raw.get("account"), dict)
        or "WARNING_BANNER" in raw
        or ("accessToken" in raw and "expires" in raw)
    )
    if is_session_dump and not row.get("session_json"):
        row["session_json"] = json.dumps(raw, ensure_ascii=False, separators=(",", ":"))

    email = row.get("email", "").strip().lower()
    if "@" not in email:
        raise ValueError(f"第 {line} 行缺少合法邮箱")
    row["email"] = email

    if row.get("totp_secret"):
        raw_totp = row["totp_secret"].strip()
        if raw_totp.lower().startswith("otpauth://"):
            try:
                row["totp_secret"] = normalize_totp_secret(raw_totp)
            except ValueError as exc:
                raise ValueError(f"第 {line} 行 2FA secret 非法: {exc}") from exc
        else:
            cleaned_totp = raw_totp.replace(" ", "").replace("-", "").replace("_", "").upper()
            if not cleaned_totp or any(c not in "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567=" for c in cleaned_totp):
                raise ValueError(f"第 {line} 行 2FA secret 非法: TOTP secret 含非法字符（base32 只允许 A-Z 和 2-7）")
            if len(cleaned_totp) >= 8:
                try:
                    base64.b32decode(cleaned_totp + "=" * (-len(cleaned_totp) % 8))
                except Exception as exc:
                    raise ValueError(f"第 {line} 行 2FA secret 非法: 不是合法的 base32") from exc
            row["totp_secret"] = cleaned_totp

    if default_proxy and not row.get("proxy"):
        row["proxy"] = default_proxy.strip()

    has_any_cred = any(
        row.get(k)
        for k in ("password", "access_token", "refresh_token", "session_token")
    )
    if not has_any_cred:
        raise ValueError(
            f"第 {line} 行没有任何凭证（至少需要 password、access_token、refresh_token 或 session_token 之一）"
        )
    return row


def _parse_dash_line(line: str) -> dict[str, Any]:
    parts = [p.strip() for p in line.split("----")]
    if len(parts) < 2:
        raise ValueError("至少需要 邮箱----(密码或 token)")

    row: dict[str, Any] = {name: "" for name in DASH_ORDER}
    row["email"] = parts[0]

    if len(parts) == 2:
        kind, val = _classify_token_or_value(parts[1])
        if kind in ("access_token", "refresh_token", "session_token"):
            row[kind] = val
        else:
            row["password"] = parts[1]
        return row

    if len(parts) == 3:
        row["password"] = parts[1]
        kind, val = _classify_token_or_value(parts[2])
        if kind in ("relay_url", "access_token", "refresh_token", "session_token"):
            row[kind] = val
        else:
            row["totp_secret"] = parts[2]
        return row

    if len(parts) == 4:
        row["password"] = parts[1]
        row["totp_secret"] = parts[2]
        kind, val = _classify_token_or_value(parts[3])
        if kind in ("relay_url", "refresh_token", "session_token"):
            row[kind] = val
        else:
            row["access_token"] = parts[3]
        return row

    for i, name in enumerate(DASH_ORDER):
        row[name] = parts[i] if i < len(parts) else ""
    return row


def parse_registered_import(text: str, *, default_proxy: str = "") -> list[dict]:
    """Parse import text into rows. Raises RegisteredImportError with line details."""
    content = (text or "").strip()
    if not content:
        raise RegisteredImportError("导入内容为空")

    rows: list[dict] = []
    errors: list[dict] = []

    if content.startswith("["):
        try:
            data = json.loads(content)
        except json.JSONDecodeError as exc:
            raise RegisteredImportError(f"JSON 解析失败: {exc}") from exc
        if not isinstance(data, list):
            raise RegisteredImportError("JSON 顶层必须是数组或每行一个对象")
        for index, item in enumerate(data, start=1):
            if not isinstance(item, dict):
                errors.append({"line": index, "error": "不是 JSON 对象"})
                continue
            try:
                rows.append(_normalize_dict(item, index, default_proxy=default_proxy))
            except ValueError as exc:
                errors.append({"line": index, "error": str(exc)})
    else:
        parsed_single = False
        if content.startswith("{"):
            try:
                whole = json.loads(content)
                if isinstance(whole, dict):
                    parsed_single = True
                    try:
                        rows.append(_normalize_dict(whole, 1, default_proxy=default_proxy))
                    except ValueError as exc:
                        errors.append({"line": 1, "error": str(exc)})
            except json.JSONDecodeError:
                parsed_single = False

        if not parsed_single:
            for index, raw_line in enumerate(content.splitlines(), start=1):
                line = raw_line.strip()
                if not line or line.startswith("#"):
                    continue
                if line.startswith("{"):
                    try:
                        item = json.loads(line)
                    except json.JSONDecodeError as exc:
                        errors.append({"line": index, "error": f"JSON 解析失败: {exc}"})
                        continue
                    if not isinstance(item, dict):
                        errors.append({"line": index, "error": "不是 JSON 对象"})
                        continue
                    try:
                        rows.append(_normalize_dict(item, index, default_proxy=default_proxy))
                    except ValueError as exc:
                        errors.append({"line": index, "error": str(exc)})
                    continue

                try:
                    raw_row = _parse_dash_line(line)
                    rows.append(_normalize_dict(raw_row, index, default_proxy=default_proxy))
                except ValueError as exc:
                    errors.append({"line": index, "error": str(exc)})

    if errors:
        raise RegisteredImportError(
            f"有 {len(errors)} 行不合法，整批未导入", errors,
        )
    if not rows:
        raise RegisteredImportError("没有解析出任何账号")
    return rows
