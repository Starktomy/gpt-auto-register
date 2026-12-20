"""Mint a Codex refresh token or re-login an existing account.

Supports both fast refresh paths (Codex ``refresh_token`` / ChatGPT
``session_token``) and full protocol login (password + optional TOTP 2FA +
mailbox OTP across ``outlook``, ``imap``, ``icloud_relay``, ``remail``, and
``cf_temp``).
"""

from __future__ import annotations

import base64
import json
import logging
import time
from typing import Optional

from regix.config import Config
from regix.openai.auth_flow import AuthFlow
from regix.providers.sms.provider import PhoneCallbackController
from regix.storage import facade as db

logger = logging.getLogger(__name__)


class CodexLoginError(RuntimeError):
    """Re-login failed; the account row was left untouched."""


class _NoMailboxProvider:
    """Placeholder mailbox used when an account has password/2FA and might not need email OTP."""

    kind = "none"
    pooled = False
    ephemeral = False

    def __init__(self, email: str) -> None:
        self.email = email
        self.last_persona = None

    def create_mailbox(self) -> str:
        return self.email

    def peek_otp(self, _email_addr: str, **_kwargs) -> Optional[str]:
        return None

    def wait_for_otp(self, _email_addr: str, **_kwargs) -> str:
        raise CodexLoginError(
            f"OpenAI 要求邮箱验证码，但 {self.email} 没有可用的收件邮箱凭证"
        )


def build_mail_provider(email: str, *, allow_missing: bool = False):
    from regix.providers.mail import MailProviderError, create_mail_provider

    normalized = str(email or "").strip().lower()
    settings = db.get_mail_settings()

    row = db.get_account(normalized)
    if row:
        kind = (row.get("kind") or "outlook").strip().lower()
        if kind in {"outlook", "imap", "icloud_relay"}:
            try:
                provider = create_mail_provider(kind, settings, row)
                setattr(provider, "_allow_tm1", True)
                return provider
            except (MailProviderError, ValueError) as exc:
                raise CodexLoginError(f"构造 {kind} 邮箱客户端失败: {exc}") from exc
        if not allow_missing:
            raise CodexLoginError(
                f"暂只支持 outlook / imap / icloud_relay 号池重登（当前是 {kind}）"
            )

    order = db.find_remail_order_by_email(normalized, with_token=True)
    if order and str(order.get("service_token") or "").strip():
        from regix.providers.mail.remail import RemailMailProvider

        api_base = str(settings.get("remail_api_base") or "https://remail.aishop6.com").strip()
        api_key = str(settings.get("remail_api_key") or "").strip() or "pickup-only"
        try:
            pid = int(order.get("project_id") or settings.get("remail_project_id") or 0)
        except (TypeError, ValueError):
            pid = 0
        provider = RemailMailProvider(
            api_base=api_base,
            api_key=api_key,
            project_id=pid,
            email_suffix=str(order.get("suffix") or settings.get("remail_email_suffix") or "outlook"),
            service_mode=str(order.get("service_mode") or "purchase"),
            supply_policy=str(order.get("supply_policy") or "private_first"),
        )
        provider._email = normalized
        provider._service_token = str(order["service_token"]).strip()
        provider._order_no = str(order.get("order_no") or "").strip()
        return provider

    cf_api_url = str(settings.get("cf_api_url") or "").strip()
    cf_domain = str(settings.get("cf_domain") or "").strip().lower()
    if cf_api_url and cf_domain and normalized.endswith(f"@{cf_domain}"):
        from regix.providers.mail.cf_temp import CFTempEmailProvider

        cf_token = str(settings.get("cf_admin_token") or "").strip()
        provider = CFTempEmailProvider(
            api_url=cf_api_url,
            admin_token=cf_token,
            domain=cf_domain,
        )
        provider._current_email = normalized
        return provider

    if allow_missing:
        return _NoMailboxProvider(normalized)
    raise CodexLoginError(f"号池里没有 {normalized}，取不到验证码用的邮箱凭证")


def _build_sms_callback() -> Optional[PhoneCallbackController]:
    cfg = db.get_sms_internal_config()
    if not cfg.get("sms_enabled"):
        return None
    api_key = (cfg.get("sms_api_key") or "").strip()
    if not api_key:
        return None
    try:
        return PhoneCallbackController(
            provider_key=cfg["sms_provider"],
            config=cfg,
            service=cfg.get("sms_service") or "openai",
            country=cfg.get("sms_country") or "52",
            log_fn=lambda msg: logger.info("[sms] %s", msg),
            auto_select_country=bool(cfg.get("sms_auto_country")),
        )
    except Exception as exc:  # noqa: BLE001 - SMS is optional here
        logger.warning("[codex-login] 创建接码 controller 失败: %s", exc)
        return None


def _close_flow_session(flow) -> None:
    try:
        session = getattr(flow, "session", None)
        close = getattr(session, "close", None)
        if callable(close):
            close()
    except Exception:
        pass


def _persist_flow_result(email: str, result: dict, row: dict) -> None:
    access_token = str(result.get("access_token") or "").strip()
    refresh_token = str(result.get("refresh_token") or "").strip()
    id_token = str(result.get("id_token") or "").strip()
    session_token = str(result.get("session_token") or "").strip()
    cookie_header = str(result.get("cookie_header") or "").strip()
    device_id = str(result.get("device_id") or "").strip()
    csrf_token = str(result.get("csrf_token") or "").strip()
    session_json = str(result.get("session_json") or "").strip()

    updated = db.update_registered_session(
        email,
        access_token=access_token or None,
        refresh_token=refresh_token or None,
        id_token=id_token or None,
        session_token=session_token or None,
        cookie_header=cookie_header or None,
        device_id=device_id or None,
        csrf_token=csrf_token or None,
        session_json=session_json or None,
    )
    if not updated:
        payload = {
            "email": email,
            "password": str(row.get("password") or ""),
            "access_token": access_token or str(row.get("access_token") or ""),
            "session_token": session_token or str(row.get("session_token") or ""),
            "refresh_token": refresh_token or str(row.get("refresh_token") or ""),
            "id_token": id_token or str(row.get("id_token") or ""),
            "cookie_header": cookie_header or str(row.get("cookie_header") or ""),
            "device_id": device_id or str(row.get("device_id") or ""),
            "csrf_token": csrf_token or str(row.get("csrf_token") or ""),
            "totp_secret": str(row.get("totp_secret") or ""),
            "totp_factor_id": str(row.get("totp_factor_id") or ""),
            "session_json": session_json or str(row.get("session_json") or ""),
        }
        if isinstance(row.get("extra"), dict):
            payload.update(row["extra"])
        db.save_registered(payload)


def _fetch_web_session_after_codex(flow: AuthFlow) -> None:
    """When Codex OAuth succeeded on an authenticated auth.openai.com session,
    silently complete chatgpt.com's NextAuth callback so session_token / session_json
    are populated too, while preserving any Codex access_token already minted.
    """
    codex_at = str(getattr(flow.result, "access_token", "") or "").strip()
    try:
        csrf = flow.get_csrf_token()
        auth_url = flow.get_auth_url(csrf, extra_params={"prompt": "", "screen_hint": ""})
        auth_url = flow._drop_query_keys(auth_url, {"prompt"}) or auth_url
        cb_url, _final_url = flow.follow_redirect_chain(auth_url)
        if cb_url and "code=" in cb_url:
            flow._consume_callback_for_session(cb_url)
        flow.get_auth_session()
        if codex_at:
            flow.result.access_token = codex_at
    except Exception as exc:  # noqa: BLE001
        logger.warning("[codex-login] 补拿 web session 失败（不影响 AT/RT）: %s", exc)
        if codex_at:
            flow.result.access_token = codex_at


def login_and_exchange(
    email: str,
    *,
    proxy: str = "",
    otp_timeout: int = 180,
    save: bool = True,
    require_refresh_token: bool = True,
    fingerprint: Optional[dict] = None,
) -> tuple[AuthFlow, dict, dict]:
    """Log an existing account back in and run the Codex OAuth exchange.

    Returns ``(flow, result, row)``. With ``save=True`` the refreshed tokens
    and session fields are written back in-place without touching password,
    2FA secret, or ``extra_json``.

    ``fingerprint``：沿用这个号粘住的指纹（services.fingerprint_ops 负责 TTL /
    封禁判断）。传 None 就随机生成一套新的 —— 首次登录或撞墙换新时走这条。
    """
    normalized = str(email or "").strip().lower()
    row = db.get_registered(normalized)
    if not row:
        raise CodexLoginError(f"注册结果里没有 {normalized}")
    password = str(row.get("password") or "").strip()

    mail = build_mail_provider(normalized, allow_missing=bool(password))
    if not password and isinstance(mail, _NoMailboxProvider):
        raise CodexLoginError(f"{normalized} 既没有密码，也没有可用的收件邮箱凭证，无法重登")

    cfg = Config()
    cfg.proxy = str(proxy or "").strip() or None
    env_overrides = {
        "WEBUI_ALLOW_LOGIN": "1",
        "OTP_TIMEOUT": str(max(60, int(otp_timeout or 180))),
        "OAUTH_CODEX_RT_EXCHANGE": "0",
        "OAUTH_CODEX_RT_BEFORE_CALLBACK": "0",
        "OAUTH_SECONDARY_AUTHORIZE_EXCHANGE": "0",
        "OAUTH_CODEX_PROMPT": "",
    }

    def _account_callback(_email: str) -> dict:
        return {
            "password": str(row.get("password") or ""),
            "totp_secret": str(row.get("totp_secret") or ""),
        }

    flow = AuthFlow(
        cfg,
        sms_callback=_build_sms_callback(),
        env_overrides=env_overrides,
        account_callback=_account_callback,
        fingerprint=fingerprint,
    )
    login_exc: Exception | None = None
    try:
        flow.run_protocol_login(mail, normalized, password)
    except Exception as exc:  # noqa: BLE001
        login_exc = exc
        logger.warning("[codex-login] web session 登录未完成，继续尝试 Codex 授权: %s", exc)

    try:
        flow.oauth_codex_rt_exchange(mail_provider=mail)
    except Exception as exc:  # noqa: BLE001
        if require_refresh_token:
            _close_flow_session(flow)
            raise CodexLoginError(f"Codex 授权失败: {exc}") from exc
        logger.warning("[codex-login] Codex 授权未完成: %s", exc)

    if not str(flow.result.session_token or "").strip() and (
        str(flow.result.refresh_token or "").strip()
        or str(flow.result.access_token or "").strip()
    ):
        _fetch_web_session_after_codex(flow)

    result = flow.result.to_dict()
    refresh_token = str(result.get("refresh_token") or "").strip()
    access_token = str(result.get("access_token") or "").strip()
    session_token = str(result.get("session_token") or "").strip()

    if require_refresh_token and not refresh_token:
        _close_flow_session(flow)
        raise CodexLoginError("重登成功但没有拿到 refresh_token")
    if not (refresh_token or access_token or session_token):
        _close_flow_session(flow)
        detail = f": {login_exc}" if login_exc else ""
        raise CodexLoginError(f"重登失败，未拿到任何有效 token{detail}")

    if save:
        _persist_flow_result(normalized, result, row)
        logger.info("[codex-login] %s 已更新登录凭证", normalized)

    return flow, result, row


def _try_refresh_via_session_token(
    email: str,
    row: dict,
    *,
    proxy: str = "",
) -> Optional[dict]:
    st = str(row.get("session_token") or "").strip()
    if not st:
        return None
    session = None
    try:
        # 会话探测也走账号身份:粘住的指纹(Safari 号还是 Safari),TLS 和 UA
        # 由 impersonate 一致地定 —— 以前 TLS chrome110 + 手写 Chrome/136 UA
        # 自相矛盾,是真 bug。
        from regix.http.client import create_http_session
        from regix.services.fingerprint_ops import sticky_impersonate

        session = create_http_session(
            proxy=proxy or None, impersonate=sticky_impersonate(email)
        )
        session.cookies.set("__Secure-next-auth.session-token", st, domain=".chatgpt.com")
        device_id = str(row.get("device_id") or "").strip()
        if device_id:
            session.cookies.set("oai-did", device_id, domain=".chatgpt.com")
        resp = session.get(
            "https://chatgpt.com/api/auth/session",
            headers={
                "Accept": "application/json",
                "Referer": "https://chatgpt.com/",
            },
            timeout=20,
        )
        if int(resp.status_code) != 200:
            return None
        data = resp.json() if hasattr(resp, "json") else json.loads(resp.text)
        if not isinstance(data, dict):
            return None
        new_at = str(data.get("accessToken") or "").strip()
        if not new_at:
            return None
        new_st = str(data.get("sessionToken") or "").strip()
        try:
            cookie_st = session.cookies.get("__Secure-next-auth.session-token")
            if cookie_st:
                new_st = str(cookie_st).strip()
        except Exception:
            pass
        compact_json = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        # ⚠️ /api/auth/session 回 200 ≠ session 活着：实测过它吐出一个月前签发、
        #    exp 已过的 AT。过期就**不写库、报失败**，让 relogin 落到完整登录 ——
        #    以前这里不看 exp 直接写库并返回 ok:true，401 号「重登成功」后复查仍 401。
        if _jwt_expired(new_at):
            logger.info("[relogin] %s session 换出的 AT 已过期（session 实际已死）", email)
            return None
        db.update_registered_session(
            email,
            access_token=new_at,
            session_token=new_st or None,
            session_json=compact_json,
        )
        return {
            "ok": True,
            "email": email,
            "method": "session_refresh",
            "has_access_token": True,
            "has_refresh_token": bool(row.get("refresh_token")),
            "has_session_token": True,
        }
    except Exception as exc:  # noqa: BLE001
        logger.debug("[relogin] session_token 刷新失败 %s: %s", email, exc)
        return None
    finally:
        if session is not None:
            try:
                session.close()
            except Exception:
                pass


def fresh_session_access_token(email: str, *, proxy: str = "") -> str:
    """用库里的 session_token 换当前 web access_token，**仅当未过期才返回**。

    ``/api/auth/session`` 回 200 ≠ session 活着：2026-12-07 实测两个号的 session
    接口都回 200，但给的 AT 是一個月前签发、exp 已过，支付端点直接 401
    "Could not parse your authentication token"。所以以 AT 的 exp 为准 ——
    过期就当 session 已死，返回空串让调用方退到 Codex RT 那一档。
    """
    normalized = str(email or "").strip().lower()
    row = db.get_registered(normalized) if normalized else None
    if not row or not str(row.get("session_token") or "").strip():
        return ""
    if not _try_refresh_via_session_token(normalized, row, proxy=proxy):
        return ""
    at = str((db.get_registered(normalized) or {}).get("access_token") or "").strip()
    if not at:
        return ""
    if _jwt_expired(at):
        logger.info("[codex-login] %s 的 session AT 已过期（session 实际已死）", normalized)
        return ""
    return at


def _jwt_expired(token: str, *, skew_seconds: int = 60) -> bool:
    """JWT 的 exp 是否已过（解不出来一律当过期处理 —— 宁可退档）。"""
    try:
        parts = str(token or "").split(".")
        if len(parts) < 2:
            return True
        encoded = parts[1] + "=" * (-len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(encoded.encode("ascii")))
        exp = int(payload.get("exp") or 0)
    except Exception:
        return True
    return exp <= int(time.time()) + max(0, int(skew_seconds))


def relogin_account(
    email: str,
    *,
    proxy: str = "",
    otp_timeout: int = 180,
    force_full_login: bool = False,
    require_refresh_token: bool = False,
) -> dict:
    """Re-authenticate an account, preferring fast token refresh before full protocol login."""
    normalized = str(email or "").strip().lower()
    row = db.get_registered(normalized)
    if not row:
        raise CodexLoginError(f"注册结果里没有 {normalized}")

    extra = row.get("extra") if isinstance(row.get("extra"), dict) else {}
    effective_proxy = str(proxy or "").strip() or str(extra.get("proxy") or "").strip()

    rt_dead = False
    if not force_full_login:
        rt = str(row.get("refresh_token") or "").strip()
        if rt:
            try:
                # 刷新 + 轮换落库统一走 token_ops（缺 RT / 刷新失败抛错，回落完整重登）
                from regix.services.token_ops import refresh_and_store_tokens

                fresh = refresh_and_store_tokens(normalized, rt, proxy=effective_proxy)
                return {
                    "ok": True,
                    "email": normalized,
                    "method": "codex_refresh",
                    "has_access_token": True,
                    "has_refresh_token": bool(fresh.get("refresh_token") or rt),
                    "has_session_token": bool(row.get("session_token")),
                }
            except Exception as exc:  # noqa: BLE001
                # RT 已死（refresh_token_invalidated 等）：session 快路救不了它 ——
                # session 刷新只换 web token，RT 原样残留，导出 CPA/Sub2API 时
                # 跑 Codex 刷新还是 401（实网 2026-12-18：重登显示成功、导出 401）。
                # 所以跳过 session 快路直接完整重登（换发新 Codex RT）；完整重登
                # 不可用（无密码/TOTP）时再退回 session 快路保底。
                rt_dead = True
                logger.info("[relogin] %s RT 刷新失败，跳过 session 快路，走完整重登: %s", normalized, exc)

        if not require_refresh_token and not rt_dead:
            sess_res = _try_refresh_via_session_token(
                normalized, row, proxy=effective_proxy
            )
            if sess_res:
                return sess_res

    def _rt_dead_session_fallback():
        """RT 已死 + 完整重登走不通（无密码/TOTP 等）→ session 快路保底。"""
        if rt_dead and not require_refresh_token:
            return _try_refresh_via_session_token(normalized, row, proxy=effective_proxy)
        return None

    # ── 指纹粘性（2026-12-07）：沿用这个号存着的指纹，撞 CF 墙才换新 ──
    from regix.services.fingerprint_ops import (
        load_sticky_fingerprint,
        mark_fingerprint_used,
        save_sticky_fingerprint,
    )

    sticky_fp = load_sticky_fingerprint(normalized)
    try:
        flow, result, _row = login_and_exchange(
            normalized,
            proxy=effective_proxy,
            otp_timeout=otp_timeout,
            save=True,
            require_refresh_token=require_refresh_token,
            fingerprint=sticky_fp,
        )
    except Exception as exc:  # noqa: BLE001
        # 粘着的指纹撞墙了（warmup 4 连 403 / 候选指纹全被封）→ 记命中已由
        # warmup 做过，这里换一份新指纹重来一次；只重试一次，避免死循环。
        if sticky_fp is None or not _looks_like_fingerprint_block(str(exc)):
            fb = _rt_dead_session_fallback()
            if fb:
                return fb
            raise
        logger.warning(
            "[relogin] %s 粘住的指纹 %s 撞 CF 墙（%s），换新指纹重试",
            normalized,
            sticky_fp.get("impersonate"),
            str(exc)[:120],
        )
        try:
            flow, result, _row = login_and_exchange(
                normalized,
                proxy=effective_proxy,
                otp_timeout=otp_timeout,
                save=True,
                require_refresh_token=require_refresh_token,
                fingerprint=None,
            )
        except Exception:
            fb = _rt_dead_session_fallback()
            if fb:
                return fb
            raise
    # 把本次实际用上的指纹落库：沿用了粘着的那套 → 只记一次使用（保 TTL 计时）；
    # 首次生成或撞墙重滚 → 粘住新的（重新计时、次数归零）。
    try:
        used_fp = getattr(flow, "_fingerprint", {}) or {}
        if sticky_fp is not None and used_fp.get("impersonate") == sticky_fp.get("impersonate"):
            mark_fingerprint_used(normalized)
        else:
            save_sticky_fingerprint(normalized, used_fp)
    except Exception as exc:  # noqa: BLE001 - 粘不住不影响本次登录成功
        logger.warning("[relogin] %s 指纹落库失败: %s", normalized, exc)
    try:
        return {
            "ok": True,
            "email": normalized,
            "method": "protocol_login",
            "has_access_token": bool(result.get("access_token") or _row.get("access_token")),
            "has_refresh_token": bool(result.get("refresh_token") or _row.get("refresh_token")),
            "has_session_token": bool(result.get("session_token") or _row.get("session_token")),
        }
    finally:
        _close_flow_session(flow)


def _looks_like_fingerprint_block(message: str) -> bool:
    """异常文案是否指向「指纹被 CF 拦」而非其它失败（OTP 超时 / 密码错等）。"""
    low = str(message or "").lower()
    return any(
        k in low
        for k in ("warmup", "oai-did", "拉黑", "候选指纹", "invalid_state", "403")
    )


def mint_codex_refresh_token(
    email: str,
    *,
    proxy: str = "",
    otp_timeout: int = 180,
    save: bool = True,
) -> dict:
    """Log an existing account back in and mint a Codex refresh token.

    Returns a dict with ``ok``, ``has_refresh_token`` and the token lengths.
    Raises :class:`CodexLoginError` when the login or the exchange fails.
    """
    flow, result, _row = login_and_exchange(
        email, proxy=proxy, otp_timeout=otp_timeout, save=save, require_refresh_token=True
    )
    try:
        return {
            "ok": True,
            "email": str(result.get("email") or email or "").strip().lower(),
            "has_refresh_token": True,
            "refresh_token_len": len(str(result.get("refresh_token") or "")),
            "access_token_len": len(str(result.get("access_token") or "")),
        }
    finally:
        _close_flow_session(flow)
