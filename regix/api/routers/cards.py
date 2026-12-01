"""Card pool CRUD and card-pool protocol payment API routes."""

from __future__ import annotations

import logging
from typing import Any, Optional

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from ...services.card_payment import CardPaymentError
from ...services.card_pool_pay import pay_from_card_pool
from ...storage import facade as db
from .payment import _ERROR_MESSAGES

router = APIRouter()
logger = logging.getLogger("webui")


class CardImportReq(BaseModel):
    text: str = Field(..., description="每行一张卡（支持 | / ---- / JSON，含或不含账单地址）")
    max_uses: int = Field(1, description="每张卡最大成功使用次数（0=不限）")
    note: str = Field("", description="批量备注")


class CardUpdateReq(BaseModel):
    enabled: Optional[bool] = None
    max_uses: Optional[int] = None
    status: Optional[str] = Field(None, description="available / dead")
    note: Optional[str] = None


class CardBulkDeleteReq(BaseModel):
    ids: list[int] = Field(default_factory=list)


class CardPoolPayReq(BaseModel):
    """从卡库选卡并执行纯协议支付（单账号）。"""

    email: str = Field(..., description="已注册账号邮箱")
    card_id: Optional[int] = Field(None, description="指定卡 ID；留空 = 自动从卡库挑可用卡")
    billing: Optional[dict[str, Any]] = Field(None, description="可选覆盖账单地址；留空优先用卡片自带地址")
    plan: str = Field("team", description="go / plus / pro_lite / pro / pro_max / team")
    country: str = Field("US", description="结账国家（须与出口 IP 一致）")
    currency: str = Field("USD", description="结账币种")
    workspace_name: str = Field("MyTeam", description="Team 工作区名称")
    interval: str = Field("month", description="month / year")
    seats: int = Field(1, description="Team 席位数；1 = 自动走 2→1 降席")
    promo_code: str = Field("", description="优惠码或 chatgpt.com/p/xxx 链接")
    promo_campaign_id: str = Field("", description="官方试用活动 ID")
    proxy: str = Field("", description="显式代理；留空则用账号代理或 proxykit 自动匹配")
    auto_proxy: bool = Field(True, description="是否用 proxykit 按结账国家自动匹配 sticky 出口代理")
    checkout_id: str = Field("", description="已有会话 ID（oaics_ / cs_live_），留空新建")
    poll: bool = Field(True, description="confirm 后轮询终态")
    max_card_retries: int = Field(2, description="自动选卡模式下拒卡最多换几张卡（1-5）")
    auto_mark_dead: bool = Field(True, description="遇到永久拒卡/失效卡自动标死")


class CardPoolBatchPayReq(BaseModel):
    """从卡库批量为多个已注册账号执行纯协议支付。"""

    emails: list[str] = Field(..., description="要支付的已注册账号邮箱列表")
    card_id: Optional[int] = Field(None, description="指定单张卡（适合 max_uses>1 或不限）")
    plan: str = Field("team")
    country: str = Field("US")
    currency: str = Field("USD")
    workspace_name: str = Field("MyTeam")
    interval: str = Field("month")
    seats: int = Field(1)
    promo_code: str = Field("")
    promo_campaign_id: str = Field("")
    proxy: str = Field("")
    auto_proxy: bool = Field(True)
    poll: bool = Field(True)
    max_card_retries: int = Field(2)
    auto_mark_dead: bool = Field(True)


def _format_card_error(exc: CardPaymentError) -> str:
    if exc.code == "card_pool_empty":
        return exc.detail or "卡库中没有可用卡片"
    message = _ERROR_MESSAGES.get(exc.code, exc.code)
    for key, value in (
        ("{http_status}", exc.http_status or ""),
        ("{detail}", exc.detail or ""),
    ):
        if key in message:
            message = message.replace(key, str(value))
    return message


@router.get("/api/cards")
def api_cards_list(status: str = "", search: str = "", limit: int = 200, offset: int = 0):
    items = db.list_cards(status=status, search=search, limit=limit, offset=offset)
    return {"ok": True, "items": items, "stats": db.card_pool_stats()}


@router.post("/api/cards/import")
def api_cards_import(req: CardImportReq):
    res = db.import_cards(req.text, max_uses=req.max_uses, note=req.note)
    if not res.get("ok"):
        return JSONResponse(
            status_code=422,
            content={"ok": False, "message": "存在格式非法的卡片行", "errors": res.get("errors") or []},
        )
    return {
        "ok": True,
        "parsed": res["parsed"],
        "inserted": res["inserted"],
        "updated": res["updated"],
        "skipped": res["skipped"],
        "items": db.list_cards(),
        "stats": db.card_pool_stats(),
    }


@router.patch("/api/cards/{card_id}")
def api_cards_update(card_id: int, req: CardUpdateReq):
    ok = db.update_card(
        card_id,
        enabled=req.enabled,
        max_uses=req.max_uses,
        status=req.status,
        note=req.note,
    )
    if not ok:
        raise HTTPException(404, "卡片不存在或没有可修改字段")
    return {"ok": True, "items": db.list_cards(), "stats": db.card_pool_stats()}


@router.post("/api/cards/reset")
def api_cards_reset(card_id: Optional[int] = None):
    n = db.reset_card_counts(card_id)
    return {"ok": True, "reset": n, "items": db.list_cards(), "stats": db.card_pool_stats()}


@router.delete("/api/cards/{card_id}")
def api_cards_delete(card_id: int):
    ok = db.delete_card(card_id)
    if not ok:
        raise HTTPException(404, "卡片不存在")
    return {"ok": True, "items": db.list_cards(), "stats": db.card_pool_stats()}


@router.post("/api/cards/bulk_delete")
def api_cards_bulk_delete(req: CardBulkDeleteReq):
    n = db.delete_cards(req.ids)
    return {"ok": True, "deleted": n, "items": db.list_cards(), "stats": db.card_pool_stats()}


@router.delete("/api/cards")
def api_cards_clear():
    n = db.clear_cards()
    return {"ok": True, "removed": n, "items": [], "stats": db.card_pool_stats()}


@router.post("/api/payment/card_pool")
def api_payment_from_card_pool(req: CardPoolPayReq):
    """使用卡库卡片对单个已注册账号发起纯协议支付。"""
    try:
        result = pay_from_card_pool(
            req.email,
            card_id=req.card_id,
            billing_override=req.billing,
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
            checkout_id=req.checkout_id,
            poll=bool(req.poll),
            max_card_retries=req.max_card_retries,
            auto_mark_dead=bool(req.auto_mark_dead),
        )
    except CardPaymentError as exc:
        msg = _format_card_error(exc)
        logger.info("[card-pool-pay] %s failed code=%s detail=%s", req.email, exc.code, str(exc.detail or "")[:120])
        return JSONResponse(status_code=400, content={"detail": msg, "code": exc.code})
    except Exception as exc:  # noqa: BLE001
        logger.warning("[card-pool-pay] %s unexpected error: %s", req.email, exc)
        raise HTTPException(500, f"卡库支付失败: {exc}") from exc

    logger.info(
        "[card-pool-pay] %s status=%s card=#%s %s %s",
        req.email,
        result.get("status"),
        result.get("card_id"),
        (result.get("card") or {}).get("brand"),
        (result.get("card") or {}).get("last4"),
    )
    return {
        "ok": True,
        "email": str(req.email or "").strip().lower(),
        "data": result,
        "stats": db.card_pool_stats(),
    }


@router.post("/api/payment/card_pool/batch")
def api_payment_batch_from_card_pool(req: CardPoolBatchPayReq):
    """使用卡库对多个已注册账号顺序执行纯协议支付。"""
    emails = [e for e in dict.fromkeys(str(x or "").strip().lower() for x in (req.emails or [])) if e]
    if not emails:
        raise HTTPException(400, "emails 不能为空")
    if len(emails) > 50:
        raise HTTPException(400, "单次批量支付最多 50 个账号")

    results: list[dict[str, Any]] = []
    ok_count = 0
    action_count = 0
    fail_count = 0
    for em in emails:
        try:
            data = pay_from_card_pool(
                em,
                card_id=req.card_id,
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
                poll=bool(req.poll),
                max_card_retries=req.max_card_retries,
                auto_mark_dead=bool(req.auto_mark_dead),
            )
            st = str(data.get("status") or "")
            if st == "succeeded":
                ok_count += 1
            elif st == "requires_action":
                action_count += 1
            else:
                fail_count += 1
            results.append({"email": em, "ok": st == "succeeded", "status": st, "data": data})
        except CardPaymentError as exc:
            fail_count += 1
            results.append({
                "email": em,
                "ok": False,
                "status": "failed",
                "code": exc.code,
                "error": _format_card_error(exc),
            })
            if exc.code == "card_pool_empty":
                break
        except Exception as exc:  # noqa: BLE001
            fail_count += 1
            results.append({"email": em, "ok": False, "status": "failed", "error": str(exc)})

    return {
        "ok": True,
        "summary": {
            "total": len(emails),
            "succeeded": ok_count,
            "requires_action": action_count,
            "failed": fail_count,
        },
        "results": results,
        "stats": db.card_pool_stats(),
    }
