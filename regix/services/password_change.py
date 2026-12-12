"""Programmatic OpenAI password change / reset service."""

from __future__ import annotations

import base64
import json
import logging
import secrets
import string
import time
from typing import Optional
from urllib.parse import parse_qs, urlparse

from regix.config import Config
from regix.fingerprint.generator import pick_impersonate
from regix.openai.auth_flow import AuthFlow
from regix.services.codex_login import CodexLoginError, build_mail_provider
from regix.storage import facade as db

logger = logging.getLogger(__name__)


class PasswordChangeError(RuntimeError):
    """Raised when changing the account password fails."""


def generate_strong_password(
    email: str = "",
    old_password: str = "",
    length: int = 16,
) -> str:
    """Generate a random >=12-char strong password distinct from old_password and email."""
    target_len = max(12, int(length or 16))
    upper = string.ascii_uppercase
    lower = string.ascii_lowercase
    digits = string.digits
    special = "!@#$%^&*"
    all_chars = upper + lower + digits + special
    local_part = str(email or "").split("@", 1)[0].strip().lower()

    for _ in range(20):
        chars = [
            secrets.choice(upper),
            secrets.choice(lower),
            secrets.choice(digits),
            secrets.choice(special),
        ] + [secrets.choice(all_chars) for _ in range(target_len - 4)]
        secrets.SystemRandom().shuffle(chars)
        candidate = "".join(chars)
        if old_password and candidate == old_password:
            continue
        if len(local_part) >= 3 and local_part in candidate.lower():
            continue
        return candidate
    return "".join(secrets.choice(all_chars) for _ in range(target_len))


def validate_new_password(
    new_password: str,
    *,
    email: str = "",
    old_password: str = "",
) -> str:
    pw = str(new_password or "")
    if len(pw) < 12:
        raise PasswordChangeError("新密码长度至少需要 12 位")
    if old_password and pw == old_password:
        raise PasswordChangeError("新密码不能与当前密码相同")
    return pw


def _close_flow(flow: Optional[AuthFlow]) -> None:
    if flow is None:
        return
    try:
        session = getattr(flow, "session", None)
        close = getattr(session, "close", None)
        if callable(close):
            close()
    except Exception:
        pass


def _is_new_password_page(page_type: str, continue_url: str) -> tuple[bool, bool]:
    pt = (page_type or "").lower()
    cu = (continue_url or "").lower()
    add_mode = (
        "add" in pt
        or "add_password" in pt
        or "post_login_add_password" in cu
        or "/password/add" in cu
        or "/add-password" in cu
    )
    is_reset = (
        "reset_password_new_password" in pt
        or "/reset-password/new-password" in cu
        or "/reset-password" in cu
        or "password" in pt
        or add_mode
    )
    return is_reset, add_mode


def _check_password_action(row: dict, proxy: str = "") -> str:
    """Return 'add', 'reset', or 'unknown' by querying ChatGPT password eligibility."""
    at = str((row or {}).get("access_token") or "").strip()
    if not at:
        return "unknown"
    session = None
    try:
        from regix.http.client import create_http_session
        from regix.services.plan_check import token_claims

        from regix.services.fingerprint_ops import sticky_impersonate

        # 改密资格探测走账号身份:粘住的指纹,不再写死 chrome136。
        session = create_http_session(
            proxy=proxy or None,
            impersonate=sticky_impersonate(str((row or {}).get("email") or "")),
        )
        headers = {
            "Accept": "application/json",
            "Authorization": f"Bearer {at}",
            "oai-device-id": str(row.get("device_id") or "00000000-0000-4000-8000-000000000000"),
        }
        account_id = token_claims(at).account_id
        if account_id:
            headers["ChatGPT-Account-ID"] = account_id
        base = "https://chatgpt.com/backend-api/accounts"
        r1 = session.get(f"{base}/change_password/eligibility", headers=headers, timeout=15)
        if r1.status_code == 200:
            data1 = r1.json() or {}
            if data1.get("eligible") is True:
                return "reset"
            r2 = session.get(f"{base}/add_password/eligibility", headers=headers, timeout=15)
            if r2.status_code == 200 and (r2.json() or {}).get("eligible") is True:
                return "add"
    except Exception:
        return "unknown"
    finally:
        if session is not None:
            try:
                session.close()
            except Exception:
                pass
    return "unknown"


def _decode_auth_error_code(url: str) -> str:
    """Extract errorCode from OpenAI auth /error?payload=... redirect URLs."""
    text = str(url or "").strip()
    if "/error" not in text or "payload=" not in text:
        return ""
    try:
        raw = parse_qs(urlparse(text).query).get("payload", [""])[0]
        if not raw:
            return ""
        raw += "=" * (-len(raw) % 4)
        data = json.loads(base64.urlsafe_b64decode(raw.encode("utf-8")).decode("utf-8"))
        if isinstance(data, dict):
            return str(data.get("errorCode") or "").strip()
    except Exception:
        return ""
    return ""


def change_account_password(
    email: str,
    *,
    new_password: str = "",
    mode: str = "auto",
    proxy: str = "",
    otp_timeout: int = 180,
    refresh_tokens: bool = True,
) -> dict:
    """Change an account's OpenAI password via reauth or email-OTP reset, then persist."""
    normalized = str(email or "").strip().lower()
    if not normalized:
        raise PasswordChangeError("缺少邮箱")

    row = db.get_registered(normalized)
    if not row:
        raise PasswordChangeError(f"注册结果里没有 {normalized}")

    old_password = str(row.get("password") or "").strip()
    totp_secret = str(row.get("totp_secret") or "").strip()

    if new_password:
        target_password = validate_new_password(
            new_password, email=normalized, old_password=old_password
        )
    else:
        target_password = generate_strong_password(
            email=normalized, old_password=old_password
        )

    mode_norm = str(mode or "auto").strip().lower()
    if mode_norm not in {"auto", "reauth", "reset"}:
        raise PasswordChangeError(f"未知换密模式: {mode}")
    if mode_norm == "reauth" and not old_password:
        raise PasswordChangeError("该账号没有旧密码，无法走 reauth 模式，请改用 reset 模式")

    extra = row.get("extra") if isinstance(row.get("extra"), dict) else {}
    effective_proxy = str(proxy or "").strip() or str(extra.get("proxy") or "").strip()
    timeout_val = max(60, int(otp_timeout or 180))

    def _new_flow() -> AuthFlow:
        cfg = Config()
        cfg.proxy = effective_proxy or None
        env_overrides = {
            "WEBUI_ALLOW_LOGIN": "1",
            "OTP_TIMEOUT": str(timeout_val),
            "OAUTH_CODEX_RT_EXCHANGE": "0",
            "OAUTH_CODEX_RT_BEFORE_CALLBACK": "0",
            "OAUTH_SECONDARY_AUTHORIZE_EXCHANGE": "0",
            "OAUTH_CODEX_PROMPT": "",
        }

        def _account_callback(_email: str) -> dict:
            return {"password": old_password, "totp_secret": totp_secret}

        # 指纹粘性（2026-12-07）：改密是这个号的操作，沿用它存着的指纹 ——
        # 换个身份来改密，号就像被两个人经手。取不到（没存过/到期/被封）才随机。
        try:
            from regix.services.fingerprint_ops import load_sticky_fingerprint

            sticky_fp = load_sticky_fingerprint(str(email or ""))
        except Exception as exc:  # noqa: BLE001 - 取不到就当没存过
            logger.warning("[pwchange] 读粘性指纹失败: %s", exc)
            sticky_fp = None

        flow = AuthFlow(
            cfg,
            env_overrides=env_overrides,
            account_callback=_account_callback,
            fingerprint=sticky_fp,
        )
        flow._is_existing_account = True
        return flow

    active_flow: Optional[AuthFlow] = None
    reset_resp: dict = {}
    used_mode = ""
    used_add = False
    saw_ineligible = False
    mail_provider = None

    preferred_action = _check_password_action(row, proxy=effective_proxy)
    want_add = preferred_action == "add"
    post_login_param = "post_login_add_password" if want_add else "post_login_password_reset"

    try:
        # ── 路径 A: reauth（已有旧密码或 add_password 时优先尝试）──
        if mode_norm == "reauth" or (mode_norm == "auto" and (old_password or want_add)):
            flow = _new_flow()
            no_fallback = False
            try:
                if not flow.warmup():
                    raise PasswordChangeError("warmup 失败，未能获取 oai-did")
                csrf = flow.get_csrf_token()
                auth_url = flow.get_auth_url(
                    csrf,
                    extra_params={
                        "reauth": "password",
                        "max_age": "0",
                        post_login_param: "true",
                        "screen_hint": "login",
                    },
                )
                device_id = flow.auth_oauth_init(auth_url)
                err_code = _decode_auth_error_code(getattr(flow, "_oauth_init_final_url", ""))
                if err_code:
                    no_fallback = True
                    raise PasswordChangeError(
                        f"OpenAI 拒绝进入改密流程 ({err_code})，请稍后重试"
                    )
                sentinel = flow.get_sentinel_token(device_id)
                step = flow.authorize_continue(
                    normalized,
                    sentinel,
                    screen_hint="login",
                    referer="https://auth.openai.com/log-in",
                    trace_step="change_pw_reauth",
                )
                page_type = (flow._extract_page_type(step) or "").lower()
                continue_url = flow._normalize_continue_url(
                    flow._extract_continue_url_from_step(step)
                )

                pw_verified = False
                allows_pw = bool(
                    old_password
                    and callable(getattr(flow, "_step_allows_password", None))
                    and flow._step_allows_password(step)
                )
                if (page_type == "login_password" or "/log-in/password" in continue_url or allows_pw) and old_password:
                    step = flow.login_password_verify(old_password)
                    pw_verified = True
                    page_type = (flow._extract_page_type(step) or "").lower()
                    continue_url = flow._normalize_continue_url(
                        flow._extract_continue_url_from_step(step)
                    )
                    page_type, continue_url = flow._solve_mfa_challenge_step(
                        step, continue_url, normalized
                    )

                if page_type == "email_otp_verification" or "/email-verification" in continue_url:
                    try:
                        mail_provider = build_mail_provider(normalized, allow_missing=False)
                    except CodexLoginError as exc:
                        no_fallback = True
                        if pw_verified:
                            raise PasswordChangeError(
                                "旧密码与 2FA 已验证通过，但 OpenAI 仍强制要求邮箱验证码确认改密；该账号未配置收件邮箱凭证"
                            ) from exc
                        raise PasswordChangeError(
                            f"OpenAI 要求邮箱验证码，且该账号未配置收件邮箱凭证（{exc}）"
                        ) from exc
                    otp_sent_at = time.time()
                    if not flow.kickoff_otp_delivery("existing_change_pw_reauth"):
                        flow.send_otp(referer="https://auth.openai.com/email-verification")
                    otp_code = mail_provider.wait_for_otp(
                        normalized, timeout=timeout_val, issued_after=otp_sent_at
                    )
                    otp_resp = flow.verify_otp(otp_code)
                    page_type, continue_url = flow._solve_mfa_challenge_step(
                        otp_resp,
                        flow._extract_continue_url_from_step(otp_resp),
                        normalized,
                    )

                is_reset, add_mode = _is_new_password_page(page_type, continue_url)
                if want_add:
                    add_mode = True
                if not is_reset and not want_add:
                    raise PasswordChangeError(
                        f"reauth 未进入改密页 (page_type={page_type}, continue_url={continue_url})"
                    )
                reset_resp = flow.submit_new_password(
                    target_password, add_mode=add_mode, device_id=device_id
                )
                used_mode = "reauth"
                used_add = bool(add_mode)
                active_flow = flow
            except Exception as exc:  # noqa: BLE001
                _close_flow(flow)
                if "change_password_ineligible" in str(exc) and not want_add:
                    saw_ineligible = True
                if mode_norm == "reauth" or no_fallback:
                    raise PasswordChangeError(str(exc)) from exc
                logger.info("[change-pw] %s reauth 回退到 reset 模式: %s", normalized, exc)

        # ── 路径 B: reset（忘记密码邮箱 OTP 重置 / add_password）──
        if active_flow is None:
            if mail_provider is None:
                try:
                    mail_provider = build_mail_provider(normalized, allow_missing=False)
                except CodexLoginError as exc:
                    raise PasswordChangeError(str(exc)) from exc

            use_add_b = want_add or saw_ineligible
            flow = _new_flow()
            try:
                if not flow.warmup():
                    raise PasswordChangeError("warmup 失败，未能获取 oai-did")
                csrf = flow.get_csrf_token()
                auth_url = flow.get_auth_url(
                    csrf,
                    extra_params={
                        "post_login_add_password" if use_add_b else "post_login_password_reset": "true",
                        "screen_hint": "login",
                    },
                )
                device_id = flow.auth_oauth_init(auth_url)
                sentinel = flow.get_sentinel_token(device_id)
                step = flow.authorize_continue(
                    normalized,
                    sentinel,
                    screen_hint="login",
                    referer="https://auth.openai.com/log-in",
                    trace_step="change_pw_reset",
                )
                page_type = (flow._extract_page_type(step) or "").lower()
                continue_url = flow._normalize_continue_url(
                    flow._extract_continue_url_from_step(step)
                )
                otp_sent_at = time.time()
                if page_type == "email_otp_verification" or "/email-verification" in continue_url:
                    if not flow.kickoff_otp_delivery("existing_change_pw_reset"):
                        flow.send_otp(referer="https://auth.openai.com/email-verification")
                else:
                    flow.password_reset_send_otp()
                otp_code = mail_provider.wait_for_otp(
                    normalized, timeout=timeout_val, issued_after=otp_sent_at
                )
                otp_resp = flow.verify_otp(otp_code)
                page_type, continue_url = flow._solve_mfa_challenge_step(
                    otp_resp,
                    flow._extract_continue_url_from_step(otp_resp),
                    normalized,
                )
                _is_reset, add_mode = _is_new_password_page(page_type, continue_url)
                final_add_mode = bool(add_mode or use_add_b)
                reset_resp = flow.submit_new_password(
                    target_password, add_mode=final_add_mode, device_id=device_id
                )
                used_mode = "reset"
                used_add = final_add_mode
                active_flow = flow
            except Exception as exc:  # noqa: BLE001
                _close_flow(flow)
                raise PasswordChangeError(str(exc)) from exc

        # ★ 关键顺序：submit_new_password 返回 200 后立刻落库新密码，
        #   绝不能因为后续 token 刷新失败而丢掉已生效的新密码。
        db.update_registered_manual(normalized, password=target_password)
        logger.info("[change-pw] %s 新密码已落库 (mode=%s)", normalized, used_mode)

        tokens_refreshed = False
        if refresh_tokens:
            try:
                cu = active_flow._normalize_continue_url(
                    active_flow._extract_continue_url_from_step(reset_resp)
                )
                if cu:
                    cb_url, _final = active_flow.follow_redirect_chain(cu)
                    active_flow._consume_callback_for_session(cb_url or cu)
                    active_flow.get_auth_session()
                    try:
                        active_flow.oauth_codex_rt_exchange(mail_provider=mail_provider)
                    except Exception as exc:  # noqa: BLE001
                        logger.debug("[change-pw] Codex 交换跳过: %s", exc)
                    if not str(getattr(active_flow.result, "session_token", "") or "").strip() and (
                        str(getattr(active_flow.result, "refresh_token", "") or "").strip()
                        or str(getattr(active_flow.result, "access_token", "") or "").strip()
                    ):
                        from regix.services.codex_login import _fetch_web_session_after_codex

                        _fetch_web_session_after_codex(active_flow)
                    res = active_flow.result.to_dict()
                    if any(res.get(k) for k in ("access_token", "refresh_token", "session_token")):
                        db.update_registered_session(
                            normalized,
                            access_token=str(res.get("access_token") or "").strip() or None,
                            refresh_token=str(res.get("refresh_token") or "").strip() or None,
                            id_token=str(res.get("id_token") or "").strip() or None,
                            session_token=str(res.get("session_token") or "").strip() or None,
                            cookie_header=str(res.get("cookie_header") or "").strip() or None,
                            device_id=str(res.get("device_id") or "").strip() or None,
                            csrf_token=str(res.get("csrf_token") or "").strip() or None,
                            session_json=str(res.get("session_json") or "").strip() or None,
                        )
                        tokens_refreshed = True
            except Exception as exc:  # noqa: BLE001
                logger.warning("[change-pw] %s 密码已改成功，但刷新 token 失败: %s", normalized, exc)

        return {
            "ok": True,
            "email": normalized,
            "password": target_password,
            "mode": used_mode,
            "action": "add" if used_add else "reset",
            "tokens_refreshed": tokens_refreshed,
        }
    finally:
        _close_flow(active_flow)
