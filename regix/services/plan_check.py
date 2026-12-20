"""Post-registration ChatGPT plan and Plus trial eligibility checks."""

from __future__ import annotations

import base64
import json
import logging
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any, Callable
from urllib.parse import quote
from uuid import uuid4

from regix.fingerprint.generator import pick_impersonate
from regix.http.client import create_http_session

logger = logging.getLogger(__name__)

ACCOUNTS_CHECK_PATH = "/backend-api/accounts/check/v4-2023-04-27"
ACCOUNTS_CHECK_URL = f"https://chatgpt.com{ACCOUNTS_CHECK_PATH}"
PLAN_RESPONSE_MAX_BYTES = 524_288

_DEACTIVATED_MARKERS = (
    "account_deactivated",
    "accountdeactivated",
    "deactivated",
    "has been deactivated",
    "disabled",
    "suspended",
    "banned",
    "violat",
    "potential abuse",
    "terminated",
)


class PlanCheckError(RuntimeError):
    def __init__(
        self,
        code: str,
        *,
        http_status: int | None = None,
        retryable: bool = False,
        attempt_count: int = 1,
        elapsed_ms: int = 0,
    ) -> None:
        super().__init__(code)
        self.code = code
        self.http_status = http_status
        self.retryable = retryable
        self.attempt_count = max(1, attempt_count)
        self.elapsed_ms = max(0, elapsed_ms)


@dataclass(frozen=True, slots=True)
class TokenClaims:
    account_id: str | None
    claim_plan_type: str | None
    expires_at: datetime | None
    expired: bool | None


@dataclass(frozen=True, slots=True)
class AccountPlanResult:
    checked_at: datetime
    account_id: str | None
    current_plan_type: str | None
    subscription_plan: str | None
    has_active_subscription: bool
    expires_at: datetime | None
    renews_at: datetime | None
    plus_trial_eligible: bool
    plus_trial_campaign_id: str | None
    # Team 试用资格（与 plus 同构：eligible_promo_campaigns 里的 team* 活动）。
    # Team 没有独立的 is_eligible_for_* 布尔字段，活动 id 是唯一可靠信号。
    team_trial_eligible: bool = False
    team_trial_campaign_id: str | None = None
    # 除套餐本身之外的优惠/权益摘要（折扣、试用、免费订阅、促销活动、
    # 各类资格标志…）。已知字段翻译，未知字段保留原始 key。纯展示，不含密钥。
    offers: tuple[str, ...] = ()
    # eligible_promo_campaigns 全量原始值 {活动 key: 完整原始 dict} ——
    # metadata（文案/折扣/时长）全保留，上游新增活动类型不用改代码。
    promo_campaigns: dict[str, Any] = field(default_factory=dict)
    http_status: int = 200
    attempt_count: int = 1
    elapsed_ms: int = 0


def normalize_access_token(value: str) -> str:
    token = str(value or "").strip().strip('"').strip("'")
    if token.casefold().startswith("authorization:"):
        token = token.split(":", 1)[1].strip()
    if token.casefold().startswith("bearer "):
        token = token[7:].strip()
    return token


def token_claims(value: str) -> TokenClaims:
    token = normalize_access_token(value)
    try:
        parts = token.split(".")
        if len(parts) < 2:
            return TokenClaims(None, None, None, None)
        encoded = parts[1] + "=" * (-len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(encoded.encode("ascii")))
    except Exception:
        return TokenClaims(None, None, None, None)
    if not isinstance(payload, dict):
        return TokenClaims(None, None, None, None)
    auth = payload.get("https://api.openai.com/auth")
    if not isinstance(auth, dict):
        auth = {}
    raw_exp = payload.get("exp")
    expires_at = None
    expired = None
    if isinstance(raw_exp, (int, float)) and not isinstance(raw_exp, bool):
        try:
            expires_at = datetime.fromtimestamp(float(raw_exp), tz=timezone.utc)
            expired = datetime.now(timezone.utc) >= expires_at
        except (OverflowError, OSError, ValueError):
            pass
    account_id = auth.get("chatgpt_account_id")
    plan_type = auth.get("chatgpt_plan_type")
    return TokenClaims(
        str(account_id) if account_id else None,
        str(plan_type) if plan_type else None,
        expires_at,
        expired,
    )


def _parse_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _short_date(value) -> str:
    """'2027-01-07T02:28:20+00:00' → '2027-01-07'；解析不了返回空串。"""
    text = str(value or "").strip()
    return text[:10] if len(text) >= 10 and text[4] == "-" and text[7] == "-" else ""


def _offer_expiry(d: dict) -> str:
    """从任意优惠结构里找到期日（YYYY-MM-DD）；找不到返回空串。

    已知键优先，未知键按名字猜（含 expir / 以 _end、_until 结尾）——
    上游改了字段名也能带上到期日。
    """
    if not isinstance(d, dict):
        return ""
    for key in (
        "discount_expires_at", "expires_at", "expires", "expiry", "expiration",
        "end_time", "ends_at", "end_date", "valid_until",
    ):
        date = _short_date(d.get(key))
        if date:
            return date
    for key, value in d.items():
        name = str(key).casefold()
        if any(marker in name for marker in ("expir", "until", "end")):
            date = _short_date(value)
            if date:
                return date
    return ""


def _discount_label(discount: dict) -> str:
    amount = discount.get("amount")
    try:
        amount_text = f"{float(amount):g}"
    except (TypeError, ValueError):
        amount_text = str(amount or "")
    dtype = str(discount.get("discount_type") or "").casefold()
    if dtype == "percentage":
        label = f"{amount_text}% 折扣"
    elif dtype in ("amount", "fixed"):
        label = f"-${amount_text} 折扣"
    else:
        label = "折扣"
    expires = _offer_expiry(discount)
    return f"{label}(至 {expires})" if expires else label


# 已知优惠标志 → 中文。表里没有的（上游以后新增的）照样展示，只是用原始 key。
# 注意:has_eligible_promotion 只作兜底（有活动标签时不重复显示），见 _extract_offers。
_OFFER_FLAG_LABELS = {
    "has_eligible_promotion": "可享促销",
    "is_eligible_for_yearly_plus_subscription": "年付 Plus 可购",
    "is_eligible_for_pro_200_pause_2026_09": "Pro 200 暂停优惠",
    "is_eligible_for_cp": "可用 CP",
}

# 会被当作「优惠标志」扫描的 key 前缀。上游新增 is_eligible_for_xxx 之类
# 自动被捡到并原样展示，不用改代码。
_OFFER_FLAG_PREFIXES = ("is_eligible_for", "has_eligible", "eligible_for", "is_pro_")

# 已证实的平台级噪音（2026-12-12 实网 7 号原始响应 + 277 号库内分布验证）：
#   is_pro_200_purchase_available                      7/7 true
#   is_eligible_for_yearly_plus_new_user_subscription  ⟺ free（154/154 free 全亮）
#   is_eligible_for_yearly_plus_existing_user_sub…     ⟺ 付费过
#   is_eligible_for_free_thinking_preview_upsell       ⟺ 非付费
# 这些只反映「当前是否付费」这类账号状态，不代表该号有任何特殊优惠，展示全是垃圾。
_OFFER_FLAG_NOISE = frozenset({
    "is_eligible_for_yearly_plus_new_user_subscription",
    "is_eligible_for_yearly_plus_existing_user_subscription",
    "is_pro_200_purchase_available",
    "is_eligible_for_free_thinking_preview_upsell",
})

# 活动计划名 → 展示名。未知 key 原样。
_CAMPAIGN_PLAN_LABELS = {
    "plus": "Plus",
    "team": "Team",
    "pro": "Pro",
    "go": "Go",
    "business": "Business",
    "enterprise": "Enterprise",
}


def _promo_campaigns(item: dict) -> dict[str, Any]:
    """eligible_promo_campaigns 全量存原始值：{活动 key: 完整原始 dict}。

    metadata（标题/折扣/时长/文案…）全保留——上游以后加了新活动类型
    （如 team / pro / 新优惠）或 metadata 新字段，都在这里，不用改代码。
    """
    campaigns = item.get("eligible_promo_campaigns")
    out: dict[str, Any] = {}
    if isinstance(campaigns, dict):
        for key, value in campaigns.items():
            out[str(key)] = value
    return out


def _campaign_label(key: str, value: Any) -> str:
    """把一条 eligible_promo_campaigns 变成人类可读标签（2026-12-12 实网验证）。

    实网样本 athens（3 个月 Plus 5 折）：
      metadata.summary 已是 OpenAI 官方中文文案「你已获得 3 个月的 Plus 套餐
      优惠促销代码。」，优先用它；没有则 title → promotion_type_label → id。
    promotion_type=trial 时前缀「试用」，其它「优惠」。
    offer_eligibility_expires_at 有值时带上资格到期日。
    """
    plan = _CAMPAIGN_PLAN_LABELS.get(str(key).casefold(), str(key))
    if not isinstance(value, dict):
        return f"{plan}优惠: {_raw_summary(value, 48)}"
    meta = value.get("metadata") if isinstance(value.get("metadata"), dict) else {}
    promo_type = str(meta.get("promotion_type") or "").casefold()
    head = f"{plan}试用" if promo_type == "trial" else f"{plan}优惠"
    text = (
        meta.get("summary")
        or meta.get("title")
        or meta.get("promotion_type_label")
        or value.get("id")
        or key
    )
    text = str(text).strip()[:60] or str(key)
    label = f"{head}: {text}"
    expires = _offer_expiry(value)
    return f"{label}(资格至 {expires})" if expires else label


def _raw_summary(value: Any, limit: int = 80) -> str:
    """未知结构压成一行原始摘要（不翻译，但也不丢）。"""
    try:
        text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    except Exception:
        text = str(value)
    return text[:limit]


def _extract_offers(item: dict, entitlement: dict) -> tuple[str, ...]:
    """汇总除套餐本身之外的优惠/权益（2026-12-12 重设计，按实网原始响应分层）。

    分层原则（证据见 _OFFER_FLAG_NOISE 注释）：
      1. 逐号真实优惠 —— 促销活动（含 plus/team，用 OpenAI 官方文案生成富标签）
         / 试用 / 免费订阅 / 计划变更
      2. 生效订阅上的折扣已享受（applied），不展示；
         到期/续费时间走 expires_at / renews_at 字段
      3. 平台级默认资格 —— 全亮标志不展示（_OFFER_FLAG_NOISE）
      4. has_eligible_promotion 降为兜底 —— 有活动标签时不重复显示
      5. eligible_offers 的可购列表不展示 —— 有促销资格的号全是同一串，噪音
      6. 未知未来字段 —— 原样展示（前缀扫描 + 原始摘要），不丢不翻译
    """
    offers: list[str] = []

    discounts: list[dict] = []
    raw_list = entitlement.get("applied_discounts")
    if isinstance(raw_list, list):
        discounts += [d for d in raw_list if isinstance(d, dict)]
    single = entitlement.get("discount")
    if isinstance(single, dict) and single not in discounts:
        discounts.append(single)
    # 生效订阅上的折扣已经享受(applied),不是可领优惠,不进 offers;
    # 到期/续费时间已存在 expires_at / renews_at 字段,计费风险不靠这里展示
    has_active_sub = entitlement.get("has_active_subscription") is True
    for d in discounts:
        if has_active_sub:
            continue
        offers.append(_discount_label(d))

    trial = entitlement.get("trial")
    if isinstance(trial, dict) and trial:
        ends = _offer_expiry(trial)
        offers.append(f"试用(至 {ends})" if ends else "试用中")

    if entitlement.get("is_active_subscription_gratis") is True:
        offers.append("免费订阅")
    change = entitlement.get("scheduled_plan_change")
    if isinstance(change, dict) and change:
        offers.append("计划变更: " + _raw_summary(change, 60))

    # 促销活动:全量（含 plus/team），metadata 富标签
    campaigns_raw = item.get("eligible_promo_campaigns")
    if isinstance(campaigns_raw, dict):
        for key, value in campaigns_raw.items():
            offers.append(_campaign_label(str(key), value))

    # TBO 升级推销:实网 5/5 付费号全亮,是平台对付费用户的默认推销位,
    # 只反映「当前已付费」,不是逐号优惠,不展示(tbo_config.pro_upsell_eligible
    # 同理,free 号全亮)

    # 标志位:已知前缀全部扫描(true 才展示),未知 key 原样展示;
    # 实测全亮的平台级标志(_OFFER_FLAG_NOISE)不展示
    has_promotion = False
    for key, value in item.items():
        if not isinstance(key, str) or value is not True:
            continue
        if key in _OFFER_FLAG_NOISE:
            continue
        if not key.startswith(_OFFER_FLAG_PREFIXES):
            continue
        if key == "has_eligible_promotion":
            has_promotion = True
            continue  # 兜底语义:循环结束再决定是否展示
        offers.append(_OFFER_FLAG_LABELS.get(key, key))

    # 权益:逐条展示(名字 + 到期日),结构未知就原始摘要
    account = item.get("account") if isinstance(item.get("account"), dict) else {}
    benefits = entitlement.get("applied_benefits")
    if isinstance(benefits, list):
        for b in benefits:
            if isinstance(b, dict):
                name = b.get("name") or b.get("benefit_id") or b.get("id") or b.get("type") or b.get("benefit") or _raw_summary(b, 60)
                expires = _offer_expiry(b)
                offers.append("权益 " + str(name) + (f"(至 {expires})" if expires else ""))
            elif b:
                offers.append("权益 " + str(b)[:60])
    elif benefits:
        offers.append("applied_benefits: " + _raw_summary(benefits))

    for key in ("promo_data", "trial_state"):
        value = account.get(key)
        if value:
            offers.append(f"{key}: " + _raw_summary(value))

    # has_eligible_promotion 兜底:活动标签已经说明一切,仅在没有任何
    # 活动时保留这个信号(上游可能有不带 campaign 的促销码场景)
    if has_promotion and not campaigns_raw:
        offers.append("可享促销")

    return tuple(dict.fromkeys(offers))


def parse_accounts_check(
    data: dict[str, Any],
    *,
    access_token: str = "",
    checked_at: datetime | None = None,
) -> AccountPlanResult:
    claims = token_claims(access_token)
    accounts = data.get("accounts") if isinstance(data, dict) else None
    if not isinstance(accounts, dict):
        raise PlanCheckError("plan_response_accounts_missing")

    item: dict[str, Any] | None = None
    account_key: str | None = None
    if claims.account_id and isinstance(accounts.get(claims.account_id), dict):
        item = accounts[claims.account_id]
        account_key = claims.account_id
    elif isinstance(accounts.get("default"), dict):
        item = accounts["default"]
        account_key = "default"
    else:
        for key, value in accounts.items():
            if isinstance(value, dict):
                item = value
                account_key = str(key)
                break
    if item is None:
        raise PlanCheckError("plan_response_account_missing")

    account = item.get("account") if isinstance(item.get("account"), dict) else {}
    entitlement = (
        item.get("entitlement")
        if isinstance(item.get("entitlement"), dict)
        else {}
    )
    campaigns = (
        item.get("eligible_promo_campaigns")
        if isinstance(item.get("eligible_promo_campaigns"), dict)
        else {}
    )
    if account.get("is_deactivated") is True:
        raise PlanCheckError("account_deactivated", http_status=200)

    plus_campaign = campaigns.get("plus")
    if not isinstance(plus_campaign, dict):
        plus_campaign = None
    # Team 试用：campaigns 里 key 以 team 开头（team / team_trial / team_monthly…）
    team_campaign = None
    for key, value in campaigns.items():
        if str(key).casefold().startswith("team") and isinstance(value, dict):
            team_campaign = value
            break
    raw_plan_type = account.get("plan_type") or claims.claim_plan_type
    raw_subscription_plan = entitlement.get("subscription_plan")
    plan_type = str(raw_plan_type) if raw_plan_type else None
    subscription_plan = (
        str(raw_subscription_plan) if raw_subscription_plan else None
    )
    is_free = (plan_type or "").casefold() == "free" or (
        subscription_plan or ""
    ).casefold() == "chatgptfreeplan"
    account_id = account.get("account_id")
    campaign_id = plus_campaign.get("id") if plus_campaign else None
    team_campaign_id = team_campaign.get("id") if team_campaign else None

    return AccountPlanResult(
        checked_at=(checked_at or datetime.now(timezone.utc)).astimezone(timezone.utc),
        account_id=str(account_id) if account_id else claims.account_id or account_key,
        current_plan_type=plan_type,
        subscription_plan=subscription_plan,
        has_active_subscription=bool(entitlement.get("has_active_subscription")),
        expires_at=_parse_datetime(entitlement.get("expires_at")),
        renews_at=_parse_datetime(entitlement.get("renews_at")),
        plus_trial_eligible=bool(is_free and plus_campaign),
        plus_trial_campaign_id=str(campaign_id) if campaign_id else None,
        team_trial_eligible=bool(is_free and team_campaign),
        team_trial_campaign_id=str(team_campaign_id) if team_campaign_id else None,
        offers=_extract_offers(item, entitlement),
        promo_campaigns=_promo_campaigns(item),
    )


def plan_request_headers(
    access_token: str,
    *,
    language: str = "en-US",
    device_id: str | None = None,
) -> dict[str, str]:
    token = normalize_access_token(access_token)
    if not token:
        raise PlanCheckError("access_token_missing")
    headers = {
        "accept": "application/json",
        "authorization": f"Bearer {token}",
        "oai-device-id": str(device_id or uuid4()),
        "oai-language": language or "zh-CN",
        "referer": "https://chatgpt.com/",
        "x-openai-target-path": ACCOUNTS_CHECK_PATH,
        "x-openai-target-route": ACCOUNTS_CHECK_PATH,
    }
    account_id = token_claims(token).account_id
    if account_id:
        headers["chatgpt-account-id"] = account_id
    return headers


def tz_offset_minutes(zone: str | None) -> str:
    """IANA 时区 → accounts/check 的 timezone_offset_min（北京=-480 的语义）。

    跟着账号指纹的时区走 —— 出口 IP 在美国、声称北京时间是每次测活都在
    发的地理矛盾（2026-12-12 审计）。解析失败回退美东。
    """
    from zoneinfo import ZoneInfo

    def _offset(name: str) -> str:
        return str(-int(datetime.now(ZoneInfo(name)).utcoffset().total_seconds() // 60))

    for name in (str(zone or "").strip(), "America/New_York"):
        if not name:
            continue
        try:
            return _offset(name)
        except Exception:  # noqa: BLE001 - 坏时区名回退下一档
            continue
    return "-300"


def _retryable_status(status: int) -> bool:
    return status in {408, 409, 425, 429} or status >= 500


def _looks_deactivated(body: bytes | str) -> bool:
    if isinstance(body, bytes):
        body = body.decode("utf-8", errors="ignore")
    lowered = str(body or "").lower()
    return any(marker in lowered for marker in _DEACTIVATED_MARKERS)


def _is_proxy_failure(exc: Exception) -> bool:
    """网络异常是不是「代理本身连不上」（和超时/HTTP 错误区分开）。

    判据:curl 的代理错误码(5=SOCKS 协商失败, 97=SOCKS 连接建立失败),
    或异常类型/消息带 proxy/socks。命中即出口死亡,没命中按普通网络
    错误(可重试)处理。
    """
    code = getattr(exc, "code", None)
    if code in (5, 7, 97):
        return True
    name = type(exc).__name__.lower()
    text = str(exc or "").lower()
    return "proxy" in name or "socks" in text or "proxy" in text


def _proxy_exit_alive(proxy: str, *, timeout: float = 8.0) -> bool:
    """候选出口的活性探针:经它打一发 chatgpt.com(连接层通了就算活)。"""
    try:
        probe = create_http_session(
            proxy=proxy or None,
            impersonate=pick_impersonate("chrome", prefer="chrome150"),
        )
        try:
            resp = probe.get(
                "https://chatgpt.com/robots.txt",
                allow_redirects=False,
                timeout=timeout,
            )
            return int(resp.status_code) < 500
        finally:
            probe.close()
    except Exception:  # noqa: BLE001 - 探针失败=候选死
        return False


# 候选探针熔断(2026-12-17):供应商整体故障时探针 100% 失败 —— 逐次标死
# 候选等于一次故障批量误杀整个池子(实网两次:12-16 / 12-17 各 108 个)。
# 连续 _PROBE_FAIL_STREAK_MAX 次探针失败 → 判定「疑似供应商整体故障」,
# 暂停置换且不再标死候选;冷却 _PROBE_COOLDOWN_SECONDS 后半开(放一个探路),
# 探针成功即清零。
_PROBE_FAIL_STREAK = 0
_PROBE_FAIL_STREAK_MAX = 6
_PROBE_LAST_AT = 0.0
_PROBE_COOLDOWN_SECONDS = 600.0


def _probe_breaker_open() -> bool:
    """熔断是否生效(冷却后半开:清零放行)。"""
    global _PROBE_FAIL_STREAK
    if _PROBE_FAIL_STREAK < _PROBE_FAIL_STREAK_MAX:
        return False
    if time.time() - _PROBE_LAST_AT > _PROBE_COOLDOWN_SECONDS:
        _PROBE_FAIL_STREAK = 0
        return False
    return True


def _swap_dead_proxy(email: str, old_proxy: str) -> str:
    """死出口置换:从池里挑≤3 个候选,探针验活,第一个活的绑给这个号。

    死的(含候选)一律 mark_proxy_dead 停用,别让下一个号再踩 —— 但探针
    连续失败达熔断阈值时按「供应商整体故障」处理:不置换、不标死候选。
    池空 / 候选全死 / 熔断 → 返回空串(调用方按失败处理,不重试)。
    """
    global _PROBE_FAIL_STREAK, _PROBE_LAST_AT

    from regix.storage import facade as db
    from regix.storage.proxies import pick_proxy

    for _ in range(3):
        if _probe_breaker_open():
            logger.warning(
                "[plan_check] 候选探针连续失败 %d 次,疑似供应商整体故障 —— "
                "暂停置换,不标死候选(冷却后重试)",
                _PROBE_FAIL_STREAK,
            )
            return ""
        candidate = pick_proxy()
        if not candidate or candidate == old_proxy:
            continue
        _PROBE_LAST_AT = time.time()
        if _proxy_exit_alive(candidate):
            _PROBE_FAIL_STREAK = 0
            db.update_registered_proxy(email, candidate)
            db.mark_proxy_dead(old_proxy, "check: SOCKS 出口死亡,自动置换")
            logger.info(
                "[plan_check] %s 死出口自动置换 → %s", email, candidate.split("@")[-1][:24]
            )
            return candidate
        _PROBE_FAIL_STREAK += 1
        db.mark_proxy_dead(candidate, "check: 候选出口不活,弃用")
    return ""


def check_account_plan(
    access_token: str,
    *,
    proxy_url: str = "",
    device_id: str = "",
    impersonate: str = "",
    language: str = "en-US",
    timezone_offset_min: str = "",
    timeout_seconds: float = 15.0,
    max_attempts: int = 2,
    retry_delay_seconds: float = 1.5,
    session_factory: Callable[[], Any] | None = None,
) -> AccountPlanResult:
    """查一个号的套餐/优惠。

    身份一致性（2026-12-12 审计修复）：impersonate / language /
    timezone_offset_min 由调用方按**账号粘住的指纹**传进来 —— Safari 注册的
    号测活也是 Safari，语言/时区跟注册身份走。没有指纹的号回退 chrome150 /
    en-US / 美东，不再写死 chrome110 + zh-CN + 北京时区。
    """
    token = normalize_access_token(access_token)
    if not token:
        raise PlanCheckError("access_token_missing")
    claims = token_claims(token)
    if claims.expired is True:
        raise PlanCheckError("access_token_expired")

    attempts = max(1, min(4, int(max_attempts)))
    timeout_value = max(1.0, min(60.0, float(timeout_seconds)))
    session_impersonate = impersonate or pick_impersonate("chrome", prefer="chrome150")
    effective_language = language or "en-US"
    offset = timezone_offset_min or tz_offset_minutes("")
    url = f"{ACCOUNTS_CHECK_URL}?timezone_offset_min={quote(str(offset))}"
    started = time.monotonic()
    last_error: PlanCheckError | None = None

    for attempt in range(1, attempts + 1):
        session = None
        response = None
        try:
            session = (
                session_factory()
                if session_factory is not None
                else create_http_session(
                    proxy=proxy_url or None,
                    impersonate=session_impersonate,
                )
            )
            response = session.get(
                url,
                headers=plan_request_headers(
                    token,
                    language=effective_language,
                    device_id=device_id or None,
                ),
                allow_redirects=False,
                timeout=timeout_value,
            )
            status = int(response.status_code)
            elapsed_ms = int((time.monotonic() - started) * 1000)
            if status in {401, 403}:
                body = bytes(response.content or b"")
                if _looks_deactivated(body):
                    raise PlanCheckError(
                        "account_deactivated",
                        http_status=status,
                        attempt_count=attempt,
                        elapsed_ms=elapsed_ms,
                    )
                code = "access_token_unauthorized" if status == 401 else "plan_forbidden"
                raise PlanCheckError(
                    code,
                    http_status=status,
                    attempt_count=attempt,
                    elapsed_ms=elapsed_ms,
                )
            if not 200 <= status < 300:
                raise PlanCheckError(
                    "plan_http_failed",
                    http_status=status,
                    retryable=_retryable_status(status),
                    attempt_count=attempt,
                    elapsed_ms=elapsed_ms,
                )
            raw_body = bytes(response.content or b"")
            if len(raw_body) > PLAN_RESPONSE_MAX_BYTES:
                raise PlanCheckError(
                    "plan_response_too_large",
                    http_status=status,
                    attempt_count=attempt,
                    elapsed_ms=elapsed_ms,
                )
            try:
                payload = json.loads(raw_body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise PlanCheckError(
                    "plan_response_invalid",
                    http_status=status,
                    attempt_count=attempt,
                    elapsed_ms=elapsed_ms,
                ) from None
            if not isinstance(payload, dict):
                raise PlanCheckError(
                    "plan_response_invalid",
                    http_status=status,
                    attempt_count=attempt,
                    elapsed_ms=elapsed_ms,
                )
            parsed = parse_accounts_check(payload, access_token=token)
            return replace(
                parsed,
                http_status=status,
                attempt_count=attempt,
                elapsed_ms=elapsed_ms,
            )
        except PlanCheckError as exc:
            last_error = exc
        except Exception as exc:  # noqa: BLE001 - 网络层异常统一归因
            elapsed_ms = int((time.monotonic() - started) * 1000)
            if _is_proxy_failure(exc):
                # 死出口（SOCKS 建不起连接 / 代理网关拒连）:不是号的问题,
                # 重试同一代理无意义 → 不重试,交给上层换出口。
                last_error = PlanCheckError(
                    "proxy_unreachable",
                    retryable=False,
                    attempt_count=attempt,
                    elapsed_ms=elapsed_ms,
                )
            else:
                last_error = PlanCheckError(
                    "plan_request_failed",
                    retryable=True,
                    attempt_count=attempt,
                    elapsed_ms=elapsed_ms,
                )
        finally:
            if session is not None:
                try:
                    session.close()
                except Exception:
                    pass

        if last_error is None or not last_error.retryable or attempt >= attempts:
            break
        delay = max(0.0, min(30.0, retry_delay_seconds * attempt))
        if response is not None:
            try:
                delay = max(0.0, min(30.0, float(response.headers.get("retry-after", delay))))
            except (TypeError, ValueError, AttributeError):
                pass
        if delay:
            time.sleep(delay)

    raise last_error or PlanCheckError("plan_request_failed")


def _plan_label(plan_type: str | None) -> str:
    key = str(plan_type or "free").strip().casefold()
    return {
        "plus": "Plus",
        "pro": "Pro",
        "team": "Team",
        "business": "Business",
        "enterprise": "Enterprise",
        "free": "Free",
    }.get(key, str(plan_type or "Free"))


def result_to_check_dict(result: AccountPlanResult) -> dict:
    plan_type = str(result.current_plan_type or "free").strip().casefold()
    plan_label = _plan_label(result.current_plan_type)
    if result.has_active_subscription or plan_type not in {"", "free"}:
        status = "plus_active"
        label = f"{plan_label} 生效中"
    elif result.plus_trial_eligible:
        status = "plus_eligible"
        label = "有 Plus 促销"
    else:
        status = "free"
        label = "Free"
    return {
        "status": status,
        "label": label,
        "checked_at": result.checked_at.timestamp(),
        "account_id": result.account_id,
        "current_plan_type": result.current_plan_type or "free",
        "plan_label": plan_label,
        "subscription_plan": result.subscription_plan,
        "has_active_subscription": result.has_active_subscription,
        "expires_at": result.expires_at.isoformat() if result.expires_at else None,
        "renews_at": result.renews_at.isoformat() if result.renews_at else None,
        "plus_trial_eligible": result.plus_trial_eligible,
        "plus_trial_campaign_id": result.plus_trial_campaign_id,
        "team_trial_eligible": result.team_trial_eligible,
        "team_trial_campaign_id": result.team_trial_campaign_id,
        "offers": list(result.offers),
        "promo_campaigns": dict(result.promo_campaigns),
        "http_status": result.http_status,
    }


# error_code → 给主人看的原因(2026-12-14:死代理曾伪装成"凭证失效/查询失败",
# 套餐列必须展示真实原因,否则排障方向全错)
_ERROR_LABELS = {
    "proxy_unreachable": "代理不可用",
    "plan_request_failed": "请求失败(网络)",
    "plan_http_failed": "请求异常",
    "plan_forbidden": "被拒绝(风控)",
    "plan_response_invalid": "响应异常",
    "plan_response_too_large": "响应超限",
    "access_token_missing": "缺凭证",
}


def error_to_check_dict(error: PlanCheckError) -> dict:
    if error.code == "account_deactivated":
        status, label = "banned", "封号"
    elif error.code in {"access_token_unauthorized", "access_token_expired"}:
        status, label = "token_invalid", "凭证失效"
    else:
        status = "error"
        label = _ERROR_LABELS.get(error.code, "查询失败")
    return {
        "status": status,
        "label": label,
        "checked_at": time.time(),
        "error_code": error.code,
        "http_status": error.http_status,
        "plus_trial_eligible": False,
    }


def check_registered_plan(
    email: str,
    *,
    cred: dict | None = None,
    proxy_url: str = "",
    device_id: str = "",
    auto_relogin: bool = False,
    otp_timeout: int = 180,
) -> dict:
    """Check one registered account and persist a secret-free result."""
    from regix.storage import facade as db

    email = str(email or "").strip().lower()
    row = cred if isinstance(cred, dict) else db.get_registered(email)
    if not row:
        return {"status": "not_found", "label": "未找到"}

    # 身份一致性:测活沿用这个号粘住的指纹(Safari 注册就还是 Safari),语言/
    # 时区跟指纹走。没指纹(老号)回退 chrome150/en-US/美东 —— 下次重登会把
    # 本次用的指纹存上,之后测活就固定了。每次 _run_once 都重读:重登后可能
    # 刚粘了新指纹,重试得跟上。
    from regix.services.fingerprint_ops import load_sticky_fingerprint

    def _run_once(target_row: dict) -> tuple[dict, str]:
        token = str(target_row.get("access_token") or "").strip()
        if not token:
            return {"status": "no_at", "label": "无AT"}, "access_token_missing"
        device = str(device_id or target_row.get("device_id") or "").strip()
        sticky_fp = load_sticky_fingerprint(email) or {}
        fp_impersonate = str(sticky_fp.get("impersonate") or "")
        fp_language = str(sticky_fp.get("lang") or "") or "en-US"
        fp_offset = tz_offset_minutes(str(sticky_fp.get("timezone") or ""))
        if fp_impersonate:
            logger.info(
                "[plan_check] %s 沿用指纹 %s lang=%s tz=%s",
                email,
                fp_impersonate,
                fp_language,
                fp_offset,
            )
        try:
            result = check_account_plan(
                token,
                proxy_url=proxy_url,
                device_id=device,
                impersonate=fp_impersonate,
                language=fp_language,
                timezone_offset_min=fp_offset,
            )
            return result_to_check_dict(result), ""
        except PlanCheckError as exc:
            logger.info(
                "[plan_check] %s failed code=%s http=%s attempts=%s",
                email,
                exc.code,
                exc.http_status,
                exc.attempt_count,
            )
            return error_to_check_dict(exc), exc.code
        except Exception:
            return error_to_check_dict(
                PlanCheckError("plan_request_failed", retryable=True)
            ), "plan_request_failed"

    info, err_code = _run_once(row)

    # 死出口自动置换(2026-12-14):死代理曾伪装成 401/查询失败,靠人肉换代理
    # 的环节从此自动化。只置换「账号存档代理」(API 传进来的其实就是它);
    # 调用方指定了别的代理则尊重原值。换不成就按 proxy_unreachable 如实上报。
    if err_code == "proxy_unreachable":
        stored = str((row.get("extra") or {}).get("proxy") or "")
        effective = str(proxy_url or "").strip() or stored
        if stored and effective == stored:
            swapped = _swap_dead_proxy(email, stored)
            if swapped:
                proxy_url = swapped
                row = db.get_registered(email) or row
                info, err_code = _run_once(row)
                if not err_code:
                    info["proxy_swapped"] = True

    _RELOGIN_CODES = {
        "access_token_unauthorized",
        "access_token_expired",
        "access_token_missing",
    }
    if auto_relogin and err_code in _RELOGIN_CODES:
        from regix.services.codex_login import CodexLoginError, relogin_account

        last_relogin_error = ""
        relogin_method = ""
        for force_full in (False, True):
            try:
                rel = relogin_account(
                    email,
                    proxy=proxy_url,
                    otp_timeout=otp_timeout,
                    force_full_login=force_full,
                    require_refresh_token=False,
                )
                relogin_method = str(rel.get("method") or "")
            except (CodexLoginError, Exception) as exc:  # noqa: BLE001
                last_relogin_error = str(exc)
                if not force_full:
                    continue
                break

            refreshed_row = db.get_registered(email) or row
            info, err_code = _run_once(refreshed_row)
            if not err_code:
                info["relogged_in"] = True
                info["relogin_method"] = relogin_method
                break
            if err_code not in _RELOGIN_CODES:
                break
        else:
            pass

        if err_code in _RELOGIN_CODES and last_relogin_error:
            info["relogin_error"] = last_relogin_error

    db.update_plus_check(email, info)
    return info
