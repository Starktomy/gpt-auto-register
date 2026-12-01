"""Mint a Codex refresh token for an account that does not have one.

Why this exists
---------------
The ChatGPT checkout endpoint only accepts an access token that was minted by
the **Codex client**. An account registered without the Codex chain has no
``refresh_token``, so the only token in the database is the web-session one,
and the payments API answers::

    HTTP 400 {"detail": "Our systems have detected unusual activity. ..."}

which looks like an account-level fraud block but is only a token-flavour
problem. Measured 2026-11-07 on the same account: web-session token -> 400,
Codex token -> 200 (checkout session created).

So for those accounts the fix is to log the account back in and run the Codex
authorization once, which mints a refresh token. The flow reuses the existing
login chain (``run_protocol_login``) plus the Codex OAuth exchange
(``oauth_codex_rt_exchange``); the mailbox is still readable through the pool
row, so a verification mail can be fetched when the login asks for one.
"""

from __future__ import annotations

import logging
from typing import Optional

from regix.config import Config
from regix.openai.auth_flow import AuthFlow
from regix.providers.sms.provider import PhoneCallbackController
from regix.storage import facade as db

logger = logging.getLogger(__name__)


class CodexLoginError(RuntimeError):
    """Re-login failed; the account row was left untouched."""


def build_mail_provider(email: str):
    from regix.providers.mail import MailProviderError, create_mail_provider

    row = db.get_account(email)
    if not row:
        raise CodexLoginError(f"号池里没有 {email}，取不到验证码用的邮箱凭证")
    kind = (row.get("kind") or "outlook").strip().lower()
    if kind not in {"outlook", "imap"}:
        raise CodexLoginError(f"暂只支持 outlook / imap 号池重登（当前是 {kind}）")
    try:
        return create_mail_provider(kind, db.get_mail_settings(), row)
    except (MailProviderError, ValueError) as exc:
        raise CodexLoginError(f"构造 {kind} 邮箱客户端失败: {exc}") from exc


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


def login_and_exchange(
    email: str,
    *,
    proxy: str = "",
    otp_timeout: int = 180,
    save: bool = True,
) -> tuple[AuthFlow, dict, dict]:
    """Log an existing account back in and run the Codex OAuth exchange.

    Returns ``(flow, result, row)``. The caller gets the live ``AuthFlow`` so
    it can keep using the fresh session (the 2FA binding needs it): the
    enroll endpoint requires a recently-authenticated session, and only an
    authorization-code exchange produces one.

    With ``save=True`` the rotated tokens are written back to the database.
    """
    normalized = str(email or "").strip().lower()
    row = db.get_registered(normalized)
    if not row:
        raise CodexLoginError(f"注册结果里没有 {normalized}")
    password = str(row.get("password") or "").strip()
    if not password:
        raise CodexLoginError(f"{normalized} 没有密码，无法程序化重登")

    mail = build_mail_provider(normalized)

    cfg = Config()
    cfg.proxy = str(proxy or "").strip() or None
    env_overrides = {
        # 走「已有账号」登录链，不新建账号
        "WEBUI_ALLOW_LOGIN": "1",
        "OTP_TIMEOUT": str(max(60, int(otp_timeout or 180))),
        # ⚠️ 这里必须是 0：run_protocol_login 内部若也跑 Codex 交换，
        #    它会立刻再发一封 OTP（实测 429 rate_limit_exceeded，随后
        #    邮件根本不到，整条登录被拖死）。网页登录成功后，下面显式
        #    调的 oauth_codex_rt_exchange() 会复用这套已认证的 cookie，
        #    通常直接进 consent，不再要第二封码。
        "OAUTH_CODEX_RT_EXCHANGE": "0",
        "OAUTH_CODEX_RT_BEFORE_CALLBACK": "0",
        "OAUTH_SECONDARY_AUTHORIZE_EXCHANGE": "0",
        # 登录已经建立 auth 会话，再带 prompt=login 会强制重登（又发一封
        # OTP → 429）。空值让 authorize 直接复用会话进 consent。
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
    )
    try:
        flow.run_protocol_login(mail, normalized, password)
    except Exception as exc:  # noqa: BLE001
        # 网页 session 拿不到不代表 Codex 授权拿不到：后者有自己的
        # authorize/login 推进，且正是我们真正需要的 refresh_token。
        # 早期实现把两者绑死，导致「session/access token 缺失」直接把
        # 能成功的 Codex 交换也一起放弃了。
        logger.warning("[codex-login] web session 登录未完成，继续尝试 Codex 授权: %s", exc)
    try:
        flow.oauth_codex_rt_exchange(mail_provider=mail)
    except Exception as exc:  # noqa: BLE001
        raise CodexLoginError(f"Codex 授权失败: {exc}") from exc

    result = flow.result.to_dict()
    refresh_token = str(result.get("refresh_token") or "").strip()
    if not refresh_token:
        raise CodexLoginError("重登成功但没有拿到 refresh_token")

    if save:
        # 只更新 token 三件套，绝不覆盖已有的 session_json / extra_json（proxy、plus_check、abnormal）。
        # 原来走 save_registered 会整行 INSERT OR REPLACE，把注册代理、套餐检查结果和 session_json 全部抹掉。
        updated = db.update_registered_tokens(
            normalized,
            access_token=str(result.get("access_token") or "") or None,
            refresh_token=refresh_token,
            id_token=str(result.get("id_token") or "") or None,
        )
        new_session_token = str(result.get("session_token") or "").strip()
        if not updated or new_session_token:
            payload = {
                "email": normalized,
                "password": password,
                "access_token": str(result.get("access_token") or row.get("access_token") or ""),
                "session_token": new_session_token or str(row.get("session_token") or ""),
                "refresh_token": refresh_token,
                "id_token": str(result.get("id_token") or row.get("id_token") or ""),
                "cookie_header": str(row.get("cookie_header") or ""),
                "device_id": str(row.get("device_id") or ""),
                "csrf_token": str(row.get("csrf_token") or ""),
                "totp_secret": str(row.get("totp_secret") or ""),
                "totp_factor_id": str(row.get("totp_factor_id") or ""),
                "session_json": str(row.get("session_json") or ""),
            }
            if isinstance(row.get("extra"), dict):
                payload.update(row["extra"])
            db.save_registered(payload)
        logger.info("[codex-login] %s 已写入新的 refresh_token", normalized)

    return flow, result, row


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
        email, proxy=proxy, otp_timeout=otp_timeout, save=save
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
        # 重登链路只为拿 token，用完立刻放掉底层连接。
        try:
            session = getattr(flow, "session", None)
            close = getattr(session, "close", None)
            if callable(close):
                close()
        except Exception:
            pass
