"""Payment-link API routes.

The client only sends the account email plus the payment options; the access
token, session cookies and device id are read from the local database so no
credential ever travels through the browser.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from ...storage import facade as db
from ...services.card_payment import (
    CardPaymentError,
    checkout_status_for_account,
    pay_with_card_for_account,
)
from ...services.payment import (
    PAYMENT_PROFILES,
    PaymentLinkError,
    generate_payment_link_for_account,
)

router = APIRouter()
logger = logging.getLogger("webui")

# Machine-readable reason -> message the WebUI can show verbatim.
_ERROR_MESSAGES = {
    "email_missing": "缺少邮箱",
    "account_not_found": "未找到该账号",
    "access_token_missing": "该账号没有 access_token，无法发起支付",
    "payment_profile_unknown": "未知的支付区域预设",
    "checkout_unauthorized": "access_token 已失效（HTTP 401）",
    "checkout_forbidden": "OpenAI 拒绝了该请求（HTTP 403），与账号状态或出口 IP 有关",
    "checkout_response_invalid": "checkout 响应不是合法 JSON",
    "checkout_no_session": "checkout 响应里没有 checkout_session_id",
    "checkout_no_url": "未能生成可用的支付链接",
    "stripe_init_http_failed": "Stripe 初始化失败（HTTP {http_status}）",
    "stripe_init_response_invalid": "Stripe 初始化响应不是合法 JSON",
    "checkout_risk_blocked": "OpenAI 风控拦截：该账号被判定为异常活动，换个出口 IP 或稍后再试",
    # 2026-12-07 更正：支付链不再要求 Codex token（sentinel 才是闸门），这条
    # 只在「库里没 access_token 且 Codex 刷新兜底也失败」时才出现。
    "codex_token_missing": "该号库里没有可用的 access_token，Codex 刷新也失败了；先点「重登换 Codex token」",
    "codex_token_refresh_failed": "Codex refresh_token 刷新失败，需要重登一次",
    "checkout_sentinel_failed": "Sentinel token 铸造失败（QuickJS/Node 链），支付请求会被风控拦；检查 node 与 sentinel 版本后重试",
    "checkout_token_expired": "这个号的 web session 的 access_token 已过期（session 实际已死），需要重登一次",
    "proxy_unavailable": "该号绑定的代理已经连不上（粘性代理过期），请清除或更换代理后重试",
    "checkout_country_mismatch": "账单国家必须与请求出口 IP 的国家一致（当前出口 {exit_country}），改用对应区域或先切换代理",
    "checkout_rate_limited": "OpenAI 限流了，稍后再试",
    # ── 卡直付 ──
    "card_fields_missing": "{detail}",
    "card_number_invalid": "卡号位数不对",
    "card_exp_invalid": "有效期非法：{detail}",
    "card_cvc_invalid": "CVC 需 3-4 位",
    "billing_fields_missing": "{detail}",
    "checkout_update_failed": "降席 update 被拒绝，优惠码或账号状态可能不支持 1 席",
    "stripe_pk_missing": "checkout 响应里没有 Stripe publishable key",
    "stripe_elements_failed": "Stripe elements/sessions 失败（HTTP {http_status}）",
    "stripe_fingerprint_failed": "Stripe 设备指纹被拒（m.stripe.com/6）",
    "stripe_ctoken_failed": "Stripe ConfirmationToken 创建失败（HTTP {http_status}）",
    "stripe_ctoken_invalid": "Stripe 返回的 ConfirmationToken 无效",
    "stripe_card_declined": "发卡行拒绝：{detail}",
    "stripe_confirm_failed": "Stripe confirm 失败（HTTP {http_status}）：{detail}",
    "stripe_intent_read_failed": "读取 Stripe intent 失败（HTTP {http_status}）",
    "checkout_confirm_rejected": "OpenAI 拒绝了 confirm：{detail}",
    "checkout_confirm_no_secret": "confirm 未返回 client_secret，支付未完成",
    "min_seats_unreachable": "降席失败：{detail}，这个号或区域当前不支持 1 席 Team",
    "checkout_session_expired": "该账号 checkout 持续 expired：{detail}",
    "payment_proxy_unavailable": "出口代理无法满足账单国家要求：{detail}",
    # ── payment_pages（cs_live）直付腿 ──
    "promo_code_invalid": "优惠码/链接格式无效：{detail}",
    "stripe_salts_unavailable": "Stripe 构建盐不可用：{detail}",
    "payment_pages_init_failed": "payment_pages 初始化失败（HTTP {http_status}）：{detail}",
    "payment_pages_confirm_failed": "payment_pages confirm 失败（HTTP {http_status}）：{detail}",
    "payment_pages_confirm_rejected": "会话状态不满足 confirm：{detail}",
}


class PaymentPrepareReq(BaseModel):
    email: str = Field(..., description="已注册账号的邮箱")
    proxy: str = Field("", description="代理；留空则用该号注册时的代理")
    otp_timeout: int = Field(180, description="等待邮件 OTP 的秒数")


class PaymentLinkReq(BaseModel):
    email: str = Field(..., description="已注册账号的邮箱")
    plan: str = Field("plus", description="plus / team")
    link_type: str = Field("long", description="long=hosted长链(cs_live) / short=custom短链(oaics,支持Team1席降席)")
    profile: str = Field("", description="支付区域预设 id，例如 paypal_de（显式传 country 时优先 country）")
    country: str = Field("", description="账单国家，优先于 profile（支持 jinmo 94 国矩阵）")
    currency: str = Field("", description="账单币种，优先于 profile")
    locale: str = Field("", description="支付页语言标签")
    workspace_name: str = Field("", description="Team 工作区名称")
    interval: str = Field("month", description="Team 周期：month / year")
    seats: int = Field(2, description="Team 席位数；short 模式下填 1 走 2→1 降席舞步")
    promo_code: str = Field("", description="自定义优惠码（手输）")
    promo_campaign_id: str = Field("", description="官方试用活动 id，例如 plus-1-month-free")
    proxy: str = Field("", description="代理；留空则用该号注册时的代理")
    auto_proxy: bool = Field(False, description="是否用 proxykit 按结账国家自动匹配 sticky 出口代理")
    auto_relogin: bool = Field(False, description="遇到 401/RT 失效时是否自动重登并重试")


class CardPayReq(BaseModel):
    """卡直付请求。卡与账单数据只在内存里走一遍，不落库、不写日志。"""

    email: str = Field(..., description="已注册账号的邮箱")
    card: dict = Field(..., description="number / exp_month / exp_year / cvc")
    billing: dict = Field(
        ...,
        description="name / line1 / city / postal_code 等；country 可自定"
                    "（对应发卡行 AVS，允许与支付区域不同），留空跟随支付国家",
    )
    plan: str = Field("team", description="plus / team")
    country: str = Field("US", description="账单国家（须与出口 IP 一致）")
    currency: str = Field("USD", description="账单币种")
    workspace_name: str = Field("MyTeam", description="Team 工作区名称")
    interval: str = Field("month", description="Team 周期：month / year")
    seats: int = Field(1, description="Team 席位数；1 = 走 2 席降 1 席舞步")
    promo_code: str = Field("", description="自定义优惠码，create 与降席 update 各带一次")
    promo_campaign_id: str = Field("", description="官方试用活动 id（仅 Plus create 生效）")
    proxy: str = Field("", description="显式代理；留空则用该号注册时的代理")
    auto_proxy: bool = Field(
        True,
        description="支付前保证出口国家与账单国家一致：账号代理先验活，"
                    "不匹配时用 proxykit 供应商按国家生成 sticky 代理并逐条检测",
    )
    checkout_id: str = Field(
        "",
        description="已有 oaics 会话 id；留空走 create+降席。拒卡后同会话换卡"
                    "重试就填上一次返回的 checkout_id（站点 change-payment 的"
                    "直连等价物）",
    )
    poll: bool = Field(True, description="confirm 后是否轮询 checkout 终态")
    auto_relogin: bool = Field(False, description="遇到 401/RT 失效时是否自动重登并重试")


class CardPayStatusReq(BaseModel):
    email: str = Field(..., description="已注册账号的邮箱")
    checkout_id: str = Field(..., description="卡直付返回的 checkout id")
    processor_entity: str = Field("", description="processor entity；留空按 openai_llc")
    proxy: str = Field("", description="代理；留空则用该号注册时的代理")


@router.get("/api/payment/account/{email}")
def api_payment_account(email: str):
    """Non-secret metadata the payment dialog needs for one account.

    Returns the registration proxy (so later requests can leave from the same
    IP) and the trial campaign id the account is eligible for (so the promo
    field can be filled from the account instead of typed by hand).
    """
    normalized = str(email or "").strip().lower()
    row = db.get_registered(normalized)
    if not row:
        raise HTTPException(404, "未找到该账号")
    extra = row.get("extra") if isinstance(row.get("extra"), dict) else {}
    plus = extra.get("plus_check") if isinstance(extra.get("plus_check"), dict) else {}
    return {
        "ok": True,
        "email": normalized,
        "proxy": str(extra.get("proxy") or "").strip(),
        "promo_campaign_id": str(plus.get("plus_trial_campaign_id") or "").strip(),
        "plus_trial_eligible": bool(plus.get("plus_trial_eligible")),
        "plus_status": str(plus.get("status") or ""),
        "has_refresh_token": bool(str(row.get("refresh_token") or "").strip()),
        "has_access_token": bool(str(row.get("access_token") or "").strip()),
    }


@router.post("/api/payment/prepare")
def api_payment_prepare(req: PaymentPrepareReq):
    """Re-login an account so it has a Codex refresh token.

    The payments endpoint only accepts an access token minted by the Codex
    client; accounts registered without the Codex chain have none. This runs
    the login chain once and stores the refresh token.
    """
    from ...services.codex_login import CodexLoginError, mint_codex_refresh_token

    normalized = str(req.email or "").strip().lower()
    row = db.get_registered(normalized)
    if not row:
        raise HTTPException(400, "未找到该账号")
    extra = row.get("extra") if isinstance(row.get("extra"), dict) else {}
    effective_proxy = str(req.proxy or "").strip() or str(extra.get("proxy") or "").strip()
    try:
        info = mint_codex_refresh_token(
            normalized,
            proxy=effective_proxy,
            otp_timeout=int(req.otp_timeout or 180),
        )
    except CodexLoginError as exc:
        logger.info("[payment] prepare failed %s: %s", normalized, exc)
        raise HTTPException(400, f"重登失败: {exc}") from exc
    except Exception as exc:  # noqa: BLE001
        logger.warning("[payment] prepare unexpected error %s: %s", normalized, exc)
        raise HTTPException(500, f"重登失败: {exc}") from exc
    return {"ok": True, **info}


@router.get("/api/payment/profiles")
def api_payment_profiles(proxy: str = "", plan: str = "team", seats: int = 1, live: bool = True):
    """List payment presets + jinmo 94-country regional pricing matrix.

    When ``live=true`` (default), synchronizes live prices from
    ``https://aitools.jinmotech.com/api/price-reference`` (30-min cache) and
    falls back transparently to the built-in 94-country matrix.
    """
    from ...services.payment import (
        billing_countries,
        detect_exit_country,
        fetch_jinmo_price_reference,
    )
    from ...services.payment_proxy import provider_status

    price_ref = (
        fetch_jinmo_price_reference(plan=plan, seats=seats)
        if live
        else {"plan": plan, "source": "builtin_matrix", "rate_date": "", "rows": billing_countries()}
    )

    return {
        "ok": True,
        "exit_country": detect_exit_country(proxy),
        "proxy_providers": provider_status(),
        "price_plan": price_ref.get("plan") or plan,
        "price_source": price_ref.get("source") or "builtin_matrix",
        "rate_date": price_ref.get("rate_date") or "",
        "countries": price_ref.get("rows") or billing_countries(),
        "items": [
            {
                "id": item.id,
                "label": item.label,
                "country": item.country,
                "currency": item.currency,
                "locale": item.locale,
                "note": item.note,
            }
            for item in PAYMENT_PROFILES
        ],
    }


@router.post("/api/payment/link")
def api_payment_link(req: PaymentLinkReq):
    """Create a checkout session (long hosted or short custom) and return its links."""
    try:
        link = generate_payment_link_for_account(
            req.email,
            plan=req.plan,
            profile=req.profile,
            country=req.country,
            currency=req.currency,
            locale=req.locale,
            workspace_name=req.workspace_name,
            interval=req.interval,
            seats=req.seats,
            promo_code=req.promo_code,
            promo_campaign_id=req.promo_campaign_id,
            proxy=req.proxy,
            link_type=req.link_type,
            auto_proxy=bool(req.auto_proxy),
            auto_relogin=bool(req.auto_relogin),
        )
    except PaymentLinkError as exc:
        message = _ERROR_MESSAGES.get(exc.code, exc.code)
        if "{http_status}" in message:
            message = message.format(http_status=exc.http_status)
        if "{exit_country}" in message:
            message = message.format(exit_country=exc.exit_country or "未知")
        if "{detail}" in message:
            message = message.replace("{detail}", str(exc.detail or ""))
        logger.info("[payment] %s failed code=%s http=%s", req.email, exc.code, exc.http_status)
        return JSONResponse(status_code=400, content={"detail": message, "code": exc.code})
    except Exception as exc:  # noqa: BLE001 - surface the failure to the UI
        logger.warning("[payment] %s unexpected error: %s", req.email, exc)
        raise HTTPException(500, f"生成支付链接失败: {exc}") from exc

    data = link.to_dict()
    return {"ok": True, "email": str(req.email or "").strip().lower(), "data": data}


@router.post("/api/payment/card")
def api_payment_card(req: CardPayReq):
    """协议级卡直付：custom checkout + Stripe ConfirmationToken 全链路。

    卡数据只在内存中走一遍流程，绝不落库；响应只带 brand/last4 掩码。
    3DS 挑战无法也不绕过：返回 ``next_action_url`` 由持卡人完成，前端再轮询。
    """
    try:
        result = pay_with_card_for_account(
            req.email,
            card=req.card,
            billing=req.billing,
            plan=req.plan,
            country=req.country,
            currency=req.currency,
            workspace_name=req.workspace_name,
            interval=req.interval,
            seats=req.seats,
            promo_code=req.promo_code,
            promo_campaign_id=req.promo_campaign_id,
            proxy=req.proxy,
            auto_proxy=bool(req.auto_proxy),
            auto_relogin=bool(req.auto_relogin),
            checkout_id=req.checkout_id,
            poll=bool(req.poll),
        )
    except CardPaymentError as exc:
        message = _ERROR_MESSAGES.get(exc.code, exc.code)
        for key, value in (
            ("{http_status}", exc.http_status or ""),
            ("{detail}", exc.detail or ""),
        ):
            if key in message:
                message = message.replace(key, str(value))
        # detail 只含错误摘要（卡数据从不进 detail），兜一层长度即可。
        logger.info(
            "[card-pay] %s failed code=%s http=%s detail=%s",
            req.email, exc.code, exc.http_status, str(exc.detail or "")[:120],
        )
        return JSONResponse(
            status_code=400,
            content={"detail": message, "code": exc.code},
        )
    except Exception as exc:  # noqa: BLE001 - surface the failure to the UI
        logger.warning("[card-pay] %s unexpected error: %s", req.email, exc)
        raise HTTPException(500, f"卡支付失败: {exc}") from exc

    # 日志只记掩码与状态，卡数据一个字节都不进日志。
    logger.info(
        "[card-pay] %s status=%s card=%s %s",
        req.email, result.get("status"),
        (result.get("card") or {}).get("brand"), (result.get("card") or {}).get("last4"),
    )
    return {"ok": True, "email": str(req.email or "").strip().lower(), "data": result}


@router.post("/api/payment/card/status")
def api_payment_card_status(req: CardPayStatusReq):
    """3DS 完成后回查 checkout 终态。"""
    try:
        state = checkout_status_for_account(
            req.email,
            req.checkout_id,
            processor_entity=req.processor_entity,
            proxy=req.proxy,
        )
    except CardPaymentError as exc:
        message = _ERROR_MESSAGES.get(exc.code, exc.code)
        if "{detail}" in message:
            message = message.replace("{detail}", exc.detail or "")
        if "{http_status}" in message:
            message = message.replace("{http_status}", str(exc.http_status or ""))
        return JSONResponse(
            status_code=400, content={"detail": message, "code": exc.code},
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("[card-pay] %s status poll error: %s", req.email, exc)
        raise HTTPException(500, f"查询支付状态失败: {exc}") from exc
    return {"ok": True, "email": str(req.email or "").strip().lower(), "data": state}
