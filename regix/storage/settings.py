"""Application, mail, SMS, and export settings persistence."""

from __future__ import annotations

import json

from .database import _conn, _db, _lock


# ──────────────────────── settings (KV) ────────────────────────


def get_setting(key: str, default: str = "") -> str:
    with _db() as con:
        cur = con.execute("SELECT value FROM settings WHERE key=?", (key,))
        row = cur.fetchone()
        return row["value"] if row else default


def set_setting(key: str, value) -> None:
    with _lock, _db() as con:
        con.execute(
            "INSERT INTO settings(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(value)),
        )
        con.commit()


def _get_settings_map(keys: list[str] | tuple[str, ...]) -> dict[str, str]:
    """Read multiple settings keys in a single SQLite round trip."""
    cleaned = [k for k in dict.fromkeys(keys) if k]
    if not cleaned:
        return {}
    placeholders = ",".join("?" * len(cleaned))
    with _db() as con:
        rows = con.execute(
            f"SELECT key, value FROM settings WHERE key IN ({placeholders})",
            cleaned,
        ).fetchall()
        return {r["key"]: r["value"] for r in rows}


def _set_settings_batch(items: dict[str, str]) -> None:
    """Write multiple settings keys atomically in a single transaction."""
    if not items:
        return
    with _lock, _db() as con:
        con.executemany(
            "INSERT INTO settings(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            [(k, str(v)) for k, v in items.items()],
        )
        con.commit()


# ──────────────────────── UI preferences ────────────────────────


def get_prefs() -> dict:
    """Read browser-independent UI preferences from SQLite."""
    raw = get_setting("prefs", "")
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_prefs(patch: dict) -> dict:
    """Merge one preference patch and return the complete stored value."""
    if not isinstance(patch, dict):
        patch = {}
    with _lock, _db() as con:
        row = con.execute("SELECT value FROM settings WHERE key='prefs'").fetchone()
        data: dict = {}
        if row and row["value"]:
            try:
                loaded = json.loads(row["value"])
                if isinstance(loaded, dict):
                    data = loaded
            except Exception:
                data = {}
        for k, v in patch.items():
            if not isinstance(k, str) or not k:
                continue
            data[k] = v
        con.execute(
            "INSERT INTO settings(key, value) VALUES ('prefs', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (json.dumps(data, ensure_ascii=False),),
        )
        con.commit()
    return data


# ──────────────────────── 邮箱来源配置 ────────────────────────


def get_mail_config() -> dict:
    """返回邮箱来源配置（密码类字段隐藏明文）。

    provider 声明的配置项自动带出来 —— 加新邮箱时这里不用改，
    新 provider 的 config_fields 会自动出现在返回值里。
    """
    from regix.providers.mail import list_providers

    providers = list_providers()
    keys = ["mail_source"] + [f["key"] for p in providers for f in p["config_fields"]]
    vals = _get_settings_map(keys)
    out = {"mail_source": vals.get("mail_source", "outlook")}
    for p in providers:
        for f in p["config_fields"]:
            key = f["key"]
            if f.get("type") == "password":
                out[key] = "***" if vals.get(key) else ""
            else:
                out[key] = vals.get(key, "")
    return out


def save_mail_config(data: dict) -> None:
    """保存邮箱配置。password 类字段传 '***' 表示不修改。

    mail_source 校验改成查 mail_providers 注册表：
        以前是写死的白名单 ("outlook", "cf_temp")，选了别的会被
        **静默改回 outlook** —— 用户看到的是"保存成功但选择没生效"。
        现在未知来源直接抛错，问题当场暴露。
    """
    from regix.providers.mail import get_provider_class, list_providers

    batch: dict[str, str] = {}
    if "mail_source" in data:
        src = str(data["mail_source"]).strip().lower()
        get_provider_class(src)  # 未注册的 kind 会抛 MailProviderError
        batch["mail_source"] = src

    # 按 provider 声明的字段保存，加新邮箱时这里零改动
    for p in list_providers():
        for f in p["config_fields"]:
            key = f["key"]
            if key not in data:
                continue
            val = data[key]
            if f.get("type") == "password":
                if not val or val == "***":
                    continue  # 没填 / 是掩码 → 保持原值
            batch[key] = str(val).strip()
    _set_settings_batch(batch)


def get_secret_setting(key: str) -> str:
    """内部用：拿密码类配置的明文。"""
    return get_setting(key, "")


def get_mail_settings() -> dict:
    """内部用：给 create_mail_provider 的 settings（含明文密钥）。

    跟 get_mail_config 的区别：这个不打码，只在服务端构造 provider 时用，
    绝不能直接返回给前端。
    """
    from regix.providers.mail import list_providers

    providers = list_providers()
    keys = ["mail_source"] + [f["key"] for p in providers for f in p["config_fields"]]
    vals = _get_settings_map(keys)
    out = {"mail_source": vals.get("mail_source", "outlook")}
    for p in providers:
        for f in p["config_fields"]:
            out[f["key"]] = vals.get(f["key"], "")
    return out


def get_cf_admin_token() -> str:
    """内部用：拿明文 admin_token。"""
    return get_setting("cf_admin_token", "")


# ──────────────────────── SMS 接码配置 ────────────────────────


_SMS_DEFAULTS = {
    "sms_enabled": "0",
    "sms_provider": "smsbower",
    "sms_api_key": "",
    "sms_country": "52",
    "sms_service": "dr",
    "sms_max_price": "",
    "sms_fixed_price": "",
    "sms_reuse_phone": "0",
    "sms_phone_success_max": "3",
    "sms_auto_country": "0",
    "sms_strict_whitelist": "0",
    "sms_allowed_countries": "",
    "sms_auto_min_stock": "20",
    "sms_auto_max_price": "",
    "sms_max_phone_attempts": "",
    "sms_per_phone_timeout": "80",
    "sms668_prefix": "",
    "sms668_base_url": "",
    "sms668_auth_scheme": "raw",
}


def get_sms_config() -> dict:
    """返回 SMS 接码配置（api_key 隐藏明文）。

    sms_enabled:        '0'/'1' 是否启用接码（命中 add-phone 时才会用）
    sms_provider:       smsbower / herosms / api668
    sms_country:        国家代码或 ID（推荐 '52' = Thailand，OpenAI 走 SMS 的唯一稳定国家）
    sms_service:        服务代码（OpenAI = 'dr'）
    sms_max_price:      号码最高单价（SmsBower / SmsBower 用，单位平台货币；空 / -1 = 不限）
    sms_reuse_phone:    '0'/'1' 同号复用（SmsBower / SmsBower 支持，省钱）
    sms_phone_success_max: 同号最多复用几次（默认 3）
    sms_auto_country:   '0'/'1' 自动选最优国家（按价格 + 库存）
    sms_auto_min_stock: 自动选国家最低库存（默认 20）
    sms_auto_max_price: 自动选国家最高单价（默认 0 = 不限）
    sms668_prefix:      API668 指定的号码前缀（空 = 平台默认）
    sms668_base_url:    API668 服务地址（空 = https://api668.com）
    sms668_auth_scheme: API668 Authorization 格式（raw / bearer）
    """
    vals = _get_settings_map(list(_SMS_DEFAULTS.keys()))
    out = {k: vals.get(k, default) for k, default in _SMS_DEFAULTS.items()}
    out["sms_api_key"] = "***" if vals.get("sms_api_key") else ""
    return out


def save_sms_config(data: dict) -> None:
    """保存 SMS 配置。sms_api_key 传 '***' 表示不修改。"""
    batch: dict[str, str] = {}
    # 校验 provider
    valid_providers = {"smsbower", "herosms", "api668"}
    if "sms_provider" in data:
        p = str(data["sms_provider"]).strip().lower()
        if p not in valid_providers:
            p = "smsbower"
        batch["sms_provider"] = p
    # 字符串字段直接落
    for key in (
        "sms_country", "sms_service", "sms_max_price", "sms_fixed_price",
        "sms_phone_success_max", "sms_auto_min_stock", "sms_auto_max_price",
        "sms_max_phone_attempts", "sms_per_phone_timeout",
        "sms_allowed_countries",
        "sms668_prefix", "sms668_base_url", "sms668_auth_scheme",
    ):
        if key in data:
            batch[key] = str(data[key]).strip()
    # 布尔字段（前端传 '0'/'1' 或 bool）
    for key in ("sms_enabled", "sms_reuse_phone", "sms_auto_country", "sms_strict_whitelist"):
        if key in data:
            v = data[key]
            if isinstance(v, bool):
                batch[key] = "1" if v else "0"
            else:
                s = str(v).strip().lower()
                batch[key] = "1" if s in ("1", "true", "yes", "on") else "0"
    # API key（'***' 不修改）
    if data.get("sms_api_key") and data["sms_api_key"] != "***":
        batch["sms_api_key"] = str(data["sms_api_key"]).strip()
    _set_settings_batch(batch)


def get_sms_internal_config() -> dict:
    """内部用：拿明文 sms_api_key,供 sms_provider 实例化使用。"""
    vals = _get_settings_map(list(_SMS_DEFAULTS.keys()))
    out = {k: vals.get(k, default) for k, default in _SMS_DEFAULTS.items()}
    for bool_key in ("sms_enabled", "sms_reuse_phone", "sms_auto_country", "sms_strict_whitelist"):
        out[bool_key] = out[bool_key] in ("1", "true")
    return out


# ──────────────────────── 自动导出配置 (CPA / SUB2API) ────────────────────────


_EXPORT_KEYS = (
    "export_cpa_enabled",
    "export_cpa_url",
    "export_cpa_mgmt_key",
    "export_cpa_timeout",
    "export_sub2api_enabled",
    "export_sub2api_url",
    "export_sub2api_api_key",
    "export_sub2api_group_ids",
    "export_sub2api_timeout",
)


def get_export_config() -> dict:
    """返回导出配置（敏感字段做明文/'***' 占位）。

    给前端展示用：
      cpa_mgmt_key / sub2api_api_key 已设置时返回 '***'，未设置返回 ''。
      保存时传 '***' 代表不修改。
    """
    vals = _get_settings_map(_EXPORT_KEYS)
    return {
        # CPA
        "cpa_enabled":     vals.get("export_cpa_enabled", "0"),
        "cpa_url":         vals.get("export_cpa_url", ""),
        "cpa_mgmt_key":    "***" if vals.get("export_cpa_mgmt_key") else "",
        "cpa_timeout":     vals.get("export_cpa_timeout", "30"),
        # SUB2API
        "sub2api_enabled":    vals.get("export_sub2api_enabled", "0"),
        "sub2api_url":        vals.get("export_sub2api_url", ""),
        "sub2api_api_key":    "***" if vals.get("export_sub2api_api_key") else "",
        "sub2api_group_ids":  vals.get("export_sub2api_group_ids", "2"),
        "sub2api_timeout":    vals.get("export_sub2api_timeout", "30"),
    }


def save_export_config(data: dict) -> None:
    """保存导出配置。密文字段传 '***' 表示不修改。"""
    batch: dict[str, str] = {}
    # 布尔开关
    for key_in, key_out in (
        ("cpa_enabled",     "export_cpa_enabled"),
        ("sub2api_enabled", "export_sub2api_enabled"),
    ):
        if key_in in data:
            v = data[key_in]
            if isinstance(v, bool):
                batch[key_out] = "1" if v else "0"
            else:
                s = str(v).strip().lower()
                batch[key_out] = "1" if s in ("1", "true", "yes", "on") else "0"
    # 字符串字段（明文）
    for key_in, key_out in (
        ("cpa_url",            "export_cpa_url"),
        ("cpa_timeout",        "export_cpa_timeout"),
        ("sub2api_url",        "export_sub2api_url"),
        ("sub2api_group_ids",  "export_sub2api_group_ids"),
        ("sub2api_timeout",    "export_sub2api_timeout"),
    ):
        if key_in in data:
            batch[key_out] = str(data[key_in] or "").strip()
    # 密文字段（'***' 不修改）
    if data.get("cpa_mgmt_key") and data["cpa_mgmt_key"] != "***":
        batch["export_cpa_mgmt_key"] = str(data["cpa_mgmt_key"]).strip()
    if data.get("sub2api_api_key") and data["sub2api_api_key"] != "***":
        batch["export_sub2api_api_key"] = str(data["sub2api_api_key"]).strip()
    _set_settings_batch(batch)


def get_export_internal_config() -> dict:
    """内部用：拿明文密钥 + 解析后的 enabled 布尔。供 registrar / app.test 调用。

    返回两个子配置 dict，可分别传给 exporter.export_to_cpa / export_to_sub2api。
    """
    vals = _get_settings_map(_EXPORT_KEYS)
    cpa = {
        "enabled":      vals.get("export_cpa_enabled", "0") in ("1", "true"),
        "cpa_url":      vals.get("export_cpa_url", ""),
        "cpa_mgmt_key": vals.get("export_cpa_mgmt_key", ""),
        "cpa_timeout":  vals.get("export_cpa_timeout", "30"),
    }
    sub2api = {
        "enabled":            vals.get("export_sub2api_enabled", "0") in ("1", "true"),
        "sub2api_url":        vals.get("export_sub2api_url", ""),
        "sub2api_api_key":    vals.get("export_sub2api_api_key", ""),
        "sub2api_group_ids":  vals.get("export_sub2api_group_ids", "2"),
        "sub2api_timeout":    vals.get("export_sub2api_timeout", "30"),
    }
    return {"cpa": cpa, "sub2api": sub2api}
