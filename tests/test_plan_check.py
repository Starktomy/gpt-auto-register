"""Tests for post-registration plan and Plus trial eligibility checks."""

from __future__ import annotations

import base64
import json
import time
from datetime import datetime, timezone

import pytest

from regix.services.plan_check import (
    ACCOUNTS_CHECK_PATH,
    AccountPlanResult,
    PlanCheckError,
    check_account_plan,
    check_registered_plan,
    error_to_check_dict,
    normalize_access_token,
    parse_accounts_check,
    plan_request_headers,
    result_to_check_dict,
)


def _jwt(account_id: str, *, plan_type: str = "free", exp: int | None = None) -> str:
    payload = {
        "https://api.openai.com/auth": {
            "chatgpt_account_id": account_id,
            "chatgpt_plan_type": plan_type,
        }
    }
    if exp is not None:
        payload["exp"] = exp
    encoded = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return f"header.{encoded}.signature"


def _account_item(
    *,
    plan: str,
    active: bool,
    plus_campaign: str | None = None,
    team_campaign: str | None = None,
    account_id: str = "target",
) -> dict:
    campaigns = {}
    if plus_campaign:
        campaigns["plus"] = {"id": plus_campaign}
    if team_campaign:
        campaigns["team"] = {"id": team_campaign}
    return {
        "account": {"account_id": account_id, "plan_type": plan},
        "entitlement": {
            "subscription_plan": f"chatgpt{plan}plan",
            "has_active_subscription": active,
        },
        "eligible_promo_campaigns": campaigns,
    }


def test_normalize_access_token_and_headers():
    assert normalize_access_token(" token ") == "token"
    assert normalize_access_token("Bearer token") == "token"
    assert normalize_access_token("Authorization: Bearer token") == "token"

    headers = plan_request_headers("Bearer token", device_id="device-1")
    assert headers["authorization"] == "Bearer token"
    assert headers["oai-device-id"] == "device-1"
    assert headers["x-openai-target-path"] == ACCOUNTS_CHECK_PATH
    assert headers["x-openai-target-route"] == ACCOUNTS_CHECK_PATH


@pytest.mark.parametrize(
    ("item", "status", "eligible"),
    [
        (_account_item(plan="free", active=False, plus_campaign="plus-1-month-free"),
         "plus_eligible", True),
        (_account_item(plan="free", active=False), "free", False),
        (_account_item(plan="plus", active=True, plus_campaign="ignored"),
         "plus_active", False),
        (_account_item(plan="pro", active=True), "plus_active", False),
    ],
)
def test_parse_selects_jwt_account_and_classifies_plan(item, status, eligible):
    token = _jwt("target")
    result = parse_accounts_check(
        {"accounts": {"other": _account_item(plan="plus", active=True, account_id="other"), "target": item}},
        access_token=token,
    )
    info = result_to_check_dict(result)

    assert result.account_id == "target"
    assert result.plus_trial_eligible is eligible
    assert info["status"] == status


def test_deactivated_account_is_banned():
    token = _jwt("target")
    with pytest.raises(PlanCheckError, match="account_deactivated"):
        parse_accounts_check(
            {
                "accounts": {
                    "target": {
                        "account": {"account_id": "target", "is_deactivated": True}
                    }
                }
            },
            access_token=token,
        )

    info = error_to_check_dict(PlanCheckError("account_deactivated", http_status=401))
    assert info["status"] == "banned"
    assert info["http_status"] == 401


class FakeResponse:
    def __init__(self, status: int, payload: dict | bytes | None = None):
        self.status_code = status
        self.content = (
            payload if isinstance(payload, bytes)
            else json.dumps(payload or {}).encode()
        )
        self.headers: dict[str, str] = {}


class FakeSession:
    def __init__(self, responses: list[FakeResponse]):
        self.responses = responses
        self.requests: list[tuple[str, dict]] = []
        self.closed = False

    def get(self, url: str, **kwargs):
        self.requests.append((url, kwargs))
        return self.responses.pop(0)

    def close(self):
        self.closed = True


def test_check_retries_transient_failure_and_returns_secret_free_result():
    sessions = [
        FakeSession([FakeResponse(503)]),
        FakeSession(
            [
                FakeResponse(
                    200,
                    {
                        "accounts": {
                            "default": _account_item(
                                plan="free",
                                active=False,
                                plus_campaign="trial",
                            )
                        }
                    },
                )
            ]
        ),
    ]
    result = check_account_plan(
        "TEST_ACCESS_TOKEN",
        proxy_url="http://user:PRIVATE_PASSWORD@proxy.test:1000",
        retry_delay_seconds=0,
        session_factory=lambda: sessions.pop(0),
    )
    info = result_to_check_dict(result)

    assert info["plus_trial_eligible"] is True
    assert info["status"] == "plus_eligible"
    assert "TEST_ACCESS_TOKEN" not in repr(result)
    assert "PRIVATE_PASSWORD" not in repr(result)


def test_check_handles_401_without_leaking_response_body():
    session = FakeSession(
        [FakeResponse(401, b'{"error":"PRIVATE_RESPONSE_BODY"}')]
    )
    with pytest.raises(PlanCheckError) as exc_info:
        check_account_plan(
            "token",
            max_attempts=1,
            session_factory=lambda: session,
        )
    assert exc_info.value.code == "access_token_unauthorized"
    info = error_to_check_dict(exc_info.value)
    assert info["status"] == "token_invalid"
    assert "PRIVATE_RESPONSE_BODY" not in repr(info)
    assert session.closed is True


def test_expired_jwt_is_rejected_before_network_call():
    with pytest.raises(PlanCheckError, match="access_token_expired"):
        check_account_plan(_jwt("target", exp=int(time.time()) - 10))


def test_registered_plan_result_is_persisted_without_secrets(clean_db, monkeypatch):
    import regix.services.plan_check as module

    token = _jwt("target")
    clean_db.save_registered({"email": "plan@example.com", "access_token": token})
    result = AccountPlanResult(
        checked_at=datetime.now(timezone.utc),
        account_id="target",
        current_plan_type="free",
        subscription_plan="chatgptfreeplan",
        has_active_subscription=False,
        expires_at=None,
        renews_at=None,
        plus_trial_eligible=True,
        plus_trial_campaign_id="plus-1-month-free",
    )
    monkeypatch.setattr(module, "check_account_plan", lambda *args, **kwargs: result)

    info = check_registered_plan("PLAN@example.com", proxy_url="socks5h://proxy")
    saved = clean_db.get_registered("plan@example.com")
    serialized_check = json.dumps(saved["extra"]["plus_check"], ensure_ascii=False)

    assert info["status"] == "plus_eligible"
    assert info["plan_label"] == "Free"
    assert saved["extra"]["plus_check"]["plus_trial_eligible"] is True
    assert saved["extra"]["plus_check"]["plus_trial_campaign_id"] == "plus-1-month-free"
    assert token not in serialized_check
    assert "socks5h://proxy" not in serialized_check


def test_free_filter_does_not_include_plus_eligible(clean_db):
    clean_db.save_registered(
        {
            "email": "free@example.com",
            "access_token": "free",
            "plus_check": {"status": "free", "label": "Free"},
        }
    )
    clean_db.save_registered(
        {
            "email": "trial@example.com",
            "access_token": "trial",
            "plus_check": {"status": "plus_eligible", "label": "可领 Plus 试用"},
        }
    )
    assert [row["email"] for row in clean_db.list_registered(filter_rt="free")] == [
        "free@example.com"
    ]
    assert [row["email"] for row in clean_db.list_registered(filter_rt="plus")] == [
        "trial@example.com"
    ]


def test_status_filters_are_granular(clean_db):
    """注册结果页的状态筛选：每个 plus_check.status 都能单独筛，plus 仍是合并档。"""
    for email, check in (
        ("active@example.com", {"status": "plus_active", "label": "Plus 生效中"}),
        ("trial@example.com", {"status": "plus_eligible", "label": "可领 Plus 试用"}),
        ("free@example.com", {"status": "free", "label": "Free"}),
        ("expired@example.com", {"status": "token_invalid", "label": "凭证失效"}),
        ("errored@example.com", {"status": "error", "label": "查询失败"}),
        ("noat@example.com", {"status": "no_at", "label": "无AT"}),
    ):
        clean_db.save_registered({"email": email, "access_token": "x", "plus_check": check})
    clean_db.save_registered({"email": "unchecked@example.com", "access_token": "x"})
    clean_db.save_registered({
        "email": "teamtrial@example.com",
        "access_token": "x",
        "plus_check": {"status": "free", "label": "Free", "team_trial_eligible": True},
    })

    def ids(filt):
        return [row["email"] for row in clean_db.list_registered(filter_rt=filt)]

    assert ids("plus_active") == ["active@example.com"]
    assert ids("plus_eligible") == ["trial@example.com"]
    assert sorted(ids("plus")) == ["active@example.com", "trial@example.com"]
    # team 试用资格的号本身也是 free，一并命中
    assert sorted(ids("free")) == ["free@example.com", "teamtrial@example.com"]
    assert ids("token_invalid") == ["expired@example.com"]
    assert ids("error") == ["errored@example.com"]
    assert ids("no_at") == ["noat@example.com"]
    assert ids("unchecked") == ["unchecked@example.com"]
    assert ids("team_trial") == ["teamtrial@example.com"]


def test_manual_check_endpoint_uses_shared_plan_service(clean_db, monkeypatch):
    from regix.api.routers.exports import CheckPlusReq, api_check_plus
    import regix.services.plan_check as module

    clean_db.save_registered(
        {"email": "manual@example.com", "access_token": _jwt("manual")}
    )
    monkeypatch.setattr(
        module,
        "check_registered_plan",
        lambda email, **kwargs: {
            "status": "free",
            "label": "Free",
            "current_plan_type": "free",
            "plan_label": "Free",
            "plus_trial_eligible": False,
        },
    )
    response = api_check_plus(
        CheckPlusReq(emails=["manual@example.com"], proxy="")
    )
    assert response["ok"] is True
    assert response["results"]["manual@example.com"]["plan_label"] == "Free"


def test_registration_plan_helper_is_best_effort(monkeypatch):
    from regix.services import registration
    import regix.services.plan_check as module

    monkeypatch.setattr(
        module,
        "check_registered_plan",
        lambda email, **kwargs: {
            "status": "plus_active",
            "label": "Plus 生效中",
            "current_plan_type": "plus",
            "plan_label": "Plus",
            "plus_trial_eligible": False,
        },
    )
    info = registration._check_plan_after_registration(
        "run-plan",
        {"email": "active@example.com", "access_token": _jwt("active")},
    )
    assert info["status"] == "plus_active"
    assert info["plan_label"] == "Plus"

    assert registration._check_plan_after_registration(
        "run-no-at", {"email": "missing@example.com"}
    ) == {"status": "no_at", "label": "无AT"}


def test_parse_surfaces_offers_beyond_the_plan_itself():
    """除套餐外的优惠也进 plus_check.offers：折扣 / 试用 / 免费订阅 / 非 plus 活动 / 年付资格。"""
    token = _jwt("target")
    item = {
        "account": {"account_id": "target", "plan_type": "plus"},
        "entitlement": {
            "subscription_plan": "chatgptplusplan",
            "has_active_subscription": True,
            "applied_discounts": [
                {"discount_type": "percentage", "amount": 100.0,
                 "discount_expires_at": "2027-01-07T02:28:20+00:00"}
            ],
            "trial": {"trial_end": "2026-12-20T00:00:00+00:00"},
        },
        "eligible_promo_campaigns": {"plus": {"id": "plus-1"}, "team": {"id": "team-promo-9"}},
        "has_eligible_promotion": True,
        "is_eligible_for_yearly_plus_subscription": True,
    }
    info = result_to_check_dict(parse_accounts_check({"accounts": {"target": item}}, access_token=token))

    offers = info["offers"]
    # 生效订阅上的折扣已经享受,不进 offers
    assert all("折扣" not in o for o in offers)
    assert "试用(至 2026-12-20)" in offers
    # plus/team 活动现在也进 offers（富标签）;无 metadata 时退回 id
    assert "Plus优惠: plus-1" in offers
    assert "Team优惠: team-promo-9" in offers
    # 有活动标签时 has_eligible_promotion 不再重复展示
    assert "可享促销" not in offers
    assert "年付 Plus 可购" in offers
    # team 活动 id 记在专属字段（非 free 号不算试用资格）
    assert info["team_trial_campaign_id"] == "team-promo-9"
    assert info["team_trial_eligible"] is False


def test_parse_offers_empty_when_nothing_extra():
    token = _jwt("target")
    item = _account_item(plan="free", active=False)
    info = result_to_check_dict(parse_accounts_check({"accounts": {"target": item}}, access_token=token))
    assert info["offers"] == []


def test_parse_detects_team_trial_eligibility():
    """Team 试用资格：eligible_promo_campaigns 里的 team* 活动（与 plus 同构）。"""
    token = _jwt("target")
    item = _account_item(plan="free", active=False, team_campaign="team-trial-1mo")
    info = result_to_check_dict(parse_accounts_check({"accounts": {"target": item}}, access_token=token))
    assert info["team_trial_eligible"] is True
    assert info["team_trial_campaign_id"] == "team-trial-1mo"

    # 已付费的号不算试用资格
    paid = _account_item(plan="plus", active=True, team_campaign="team-trial-1mo")
    info2 = result_to_check_dict(parse_accounts_check({"accounts": {"target": paid}}, access_token=token))
    assert info2["team_trial_eligible"] is False
    # team 活动不再重复进 offers（有专属字段）
    assert all("活动 team" not in o for o in info["offers"])


def test_unknown_future_offer_fields_are_shown_raw_not_dropped():
    """上游以后新增的优惠字段:不用改代码,已知前缀自动捡到并原样展示,活动全量保留。"""
    token = _jwt("target")
    item = {
        "account": {
            "account_id": "target", "plan_type": "free",
            "promo_data": {"secret_santa": True},
        },
        "entitlement": {"subscription_plan": "chatgptfreeplan", "has_active_subscription": False},
        "eligible_promo_campaigns": {"plus": {"id": "p1"}, "team": {"id": "t1"}, "brand_new_thing": {"id": "n1"}},
        "is_eligible_for_some_future_promo_2027": True,
        "has_eligible_new_benefit": True,
    }
    info = result_to_check_dict(parse_accounts_check({"accounts": {"target": item}}, access_token=token))

    assert "is_eligible_for_some_future_promo_2027" in info["offers"]  # 未知 → 原始 key
    assert "has_eligible_new_benefit" in info["offers"]
    assert "brand_new_thing优惠: n1" in info["offers"]
    assert any(o.startswith("promo_data:") for o in info["offers"])
    # 活动全量原始值(meteor完整 dict,含 metadata)进库,不丢
    assert info["promo_campaigns"] == {
        "plus": {"id": "p1"}, "team": {"id": "t1"},
        "brand_new_thing": {"id": "n1"},
    }


def test_offer_expiry_dates_are_shown_for_campaigns_and_benefits():
    """凡上游带到期的优惠都展示日期：折扣 / 试用 / 活动 / 权益,未知键名也能猜到。"""
    token = _jwt("target")
    item = {
        "account": {"account_id": "target", "plan_type": "free"},
        "entitlement": {
            "subscription_plan": "chatgptfreeplan",
            "has_active_subscription": False,
            "applied_benefits": [
                {"name": "extended_context", "expires_at": "2027-02-01T00:00:00+00:00"},
                {"benefit_id": "img_gen", "valid_until": "2027-03-05T00:00:00+00:00"},
            ],
        },
        "eligible_promo_campaigns": {
            "go": {"id": "go-9", "expires_at": "2027-01-15T00:00:00+00:00"},
            "mystery": {"id": "m-1", "some_future_end_time": "2027-04-01T00:00:00+00:00"},
        },
    }
    info = result_to_check_dict(parse_accounts_check({"accounts": {"target": item}}, access_token=token))

    assert "Go优惠: go-9(资格至 2027-01-15)" in info["offers"]
    assert "mystery优惠: m-1(资格至 2027-04-01)" in info["offers"]  # 未知键名靠 _end_time 猜到
    assert "权益 extended_context(至 2027-02-01)" in info["offers"]
    assert "权益 img_gen(至 2027-03-05)" in info["offers"]

def test_platform_wide_noise_flags_are_suppressed():
    """实网 277 号验证:年付/Pro200/Thinking 等标志在同类套餐 100% 全亮,
    属平台级默认资格而非该号的优惠,不展示;其它标志(含未知 key)不受影响。"""
    token = _jwt("target")
    item = {
        "account": {"account_id": "target", "plan_type": "free"},
        "entitlement": {"subscription_plan": "chatgptfreeplan", "has_active_subscription": False},
        "is_eligible_for_yearly_plus_new_user_subscription": True,
        "is_eligible_for_yearly_plus_existing_user_subscription": True,
        "is_pro_200_purchase_available": True,
        "is_eligible_for_free_thinking_preview_upsell": True,
        "has_eligible_promotion": True,
        "is_eligible_for_yearly_plus_subscription": True,
        "is_eligible_for_unheard_of_2027_bonus": True,
    }
    info = result_to_check_dict(parse_accounts_check({"accounts": {"target": item}}, access_token=token))
    offers = info["offers"]
    assert all("年付 Plus 新用户" not in o for o in offers)
    assert all("年付 Plus 老用户" not in o for o in offers)
    assert all("Pro 200 可购" not in o for o in offers)
    assert all("Thinking" not in o for o in offers)
    # 差异化的标志仍展示:已知的翻译,未知的原样
    assert "可享促销" in offers
    assert "年付 Plus 可购" in offers
    assert "is_eligible_for_unheard_of_2027_bonus" in offers

def _athens_style_campaign() -> dict:
    """实网 athens 号的真实活动结构（3 个月 Plus 5 折,OpenAI 已给中文 summary）。"""
    return {
        "id": "plus-3-months-50-pct-off",
        "metadata": {
            "plan_name": "chatgptplusplan",
            "title": "Get a 50% discount on Plus for 3 months",
            "summary": "你已获得 3 个月的 Plus 套餐优惠促销代码。",
            "discount": {"percentage": 50},
            "duration": {"num_periods": 3, "period": "month"},
            "promotion_type": "discount",
            "promotion_type_label": "3-month 50% off",
        },
        "offer_eligibility_expires_at": None,
    }


def test_campaign_rich_label_prefers_upstream_summary():
    """活动富标签优先用 OpenAI 官方文案(中文 summary),不到处是干巴巴的 id。"""
    token = _jwt("target")
    item = {
        "account": {"account_id": "target", "plan_type": "free"},
        "entitlement": {"subscription_plan": "chatgptfreeplan", "has_active_subscription": False},
        "eligible_promo_campaigns": {"plus": _athens_style_campaign()},
    }
    info = result_to_check_dict(parse_accounts_check({"accounts": {"target": item}}, access_token=token))
    assert "Plus优惠: 你已获得 3 个月的 Plus 套餐优惠促销代码。" in info["offers"]
    # 全量原始 metadata 进库
    assert info["promo_campaigns"]["plus"]["metadata"]["discount"] == {"percentage": 50}


def test_campaign_rich_label_fallback_chain_and_trial_prefix():
    """无 summary 退 title,再退 label;promotion_type=trial 前缀「试用」;资格到期日带上。"""
    token = _jwt("target")
    item = {
        "account": {"account_id": "target", "plan_type": "free"},
        "entitlement": {"subscription_plan": "chatgptfreeplan", "has_active_subscription": False},
        "eligible_promo_campaigns": {
            "plus": {  # 无 summary → title
                "id": "plus-trial-7d",
                "metadata": {"title": "Try Plus free for 7 days", "promotion_type": "trial"},
                "offer_eligibility_expires_at": "2027-01-15T00:00:00+00:00",
            },
            "team": {"id": "team-x", "metadata": {"promotion_type_label": "1-month free"}},  # 退 label
            "go": {"id": "go-bare"},  # 无 metadata → id
        },
    }
    info = result_to_check_dict(parse_accounts_check({"accounts": {"target": item}}, access_token=token))
    assert "Plus试用: Try Plus free for 7 days(资格至 2027-01-15)" in info["offers"]
    assert "Team优惠: 1-month free" in info["offers"]
    assert "Go优惠: go-bare" in info["offers"]


def test_paid_user_upsell_config_is_not_shown():
    """TBO 升级推销位:实网 5/5 付费号全亮,是平台对付费用户的默认推销,
    只反映「当前已付费」,不是逐号优惠,不进 offers。"""
    token = _jwt("target")
    item = {
        "account": {
            "account_id": "target", "plan_type": "plus",
            "tbo_config": {"tbo_available": True, "plan_eligible": True,
                           "waitlist_info": "NO_WAITLIST", "upgrade_plan_types": ["pro"]},
        },
        "entitlement": {"subscription_plan": "chatgptplusplan", "has_active_subscription": True},
    }
    info = result_to_check_dict(parse_accounts_check({"accounts": {"target": item}}, access_token=token))
    assert all("可升级" not in o for o in info["offers"])


def test_purchasable_plan_list_is_no_longer_shown():
    """eligible_offers 可购列表不展示:有促销资格的号全是同一串,纯噪音。"""
    token = _jwt("target")
    item = {
        "account": {"account_id": "target", "plan_type": "free"},
        "entitlement": {"subscription_plan": "chatgptfreeplan", "has_active_subscription": False},
        "has_eligible_promotion": True,
        "eligible_promo_campaigns": {"plus": _athens_style_campaign()},
        "eligible_offers": {"offers": [
            {"id": "chatgptgoplan"}, {"id": "chatgptplusplan"}, {"id": "chatgptprolite"},
        ]},
    }
    info = result_to_check_dict(parse_accounts_check({"accounts": {"target": item}}, access_token=token))
    assert all(not o.startswith("可购") for o in info["offers"])
    # 有活动时 has_eligible_promotion 不重复展示
    assert "可享促销" not in info["offers"]


def test_has_eligible_promotion_fallback_without_campaigns():
    """没有活动对象时 has_eligible_promotion 仍展示(可能是不带 campaign 的促销码场景)。"""
    token = _jwt("target")
    item = {
        "account": {"account_id": "target", "plan_type": "free"},
        "entitlement": {"subscription_plan": "chatgptfreeplan", "has_active_subscription": False},
        "has_eligible_promotion": True,
    }
    info = result_to_check_dict(parse_accounts_check({"accounts": {"target": item}}, access_token=token))
    assert "可享促销" in info["offers"]

def test_active_subscription_discount_is_already_enjoyed_not_shown():
    """实网 plus-1-month-free 号:折扣挂在生效订阅上 = 已经享受,不是可领优惠,
    不进 offers;续费风险走 renews_at / expires_at 字段,不靠优惠列展示。"""
    token = _jwt("target")
    item = {
        "account": {"account_id": "target", "plan_type": "plus"},
        "entitlement": {
            "subscription_plan": "chatgptplusplan",
            "has_active_subscription": True,
            "expires_at": "2027-01-07T08:28:20+00:00",
            "renews_at": "2027-01-07T02:28:20+00:00",
            "discount": {"discount_type": "percentage", "amount": 100.0,
                         "discount_expires_at": "2027-01-07T02:28:20+00:00",
                         "promo_campaign_id": "plus-1-month-free"},
        },
        "last_active_subscription": {"will_renew": True},
    }
    info = result_to_check_dict(parse_accounts_check({"accounts": {"target": item}}, access_token=token))
    assert info["offers"] == []
    # 计费信息不丢:到期/续费时间在结构化字段里
    assert info["expires_at"] and info["renews_at"]

    # 没有生效订阅时(可领的孤立折扣)仍展示
    item3 = {
        "account": {"account_id": "target", "plan_type": "free"},
        "entitlement": {"subscription_plan": "chatgptfreeplan", "has_active_subscription": False,
                        "applied_discounts": [{"discount_type": "percentage", "amount": 100.0,
                                               "discount_expires_at": "2027-01-07T00:00:00+00:00"}]},
    }
    info3 = result_to_check_dict(parse_accounts_check({"accounts": {"target": item3}}, access_token=token))
    assert "100% 折扣(至 2027-01-07)" in info3["offers"]

def test_tz_offset_minutes_follows_zone_with_fallback():
    """时区偏移跟指纹走:北京 -480;美国区按当季实际偏移;坏值回退美东。"""
    from zoneinfo import ZoneInfo
    from datetime import datetime as _dt
    import regix.services.plan_check as module

    assert module.tz_offset_minutes("Asia/Shanghai") == "-480"  # 无夏令时,恒定
    for zone in ("America/New_York", "America/Denver", "America/Chicago"):
        expected = str(-int(_dt.now(ZoneInfo(zone)).utcoffset().total_seconds() // 60))
        assert module.tz_offset_minutes(zone) == expected
    # 坏时区/空值 → 美东
    ny = str(-int(_dt.now(ZoneInfo("America/New_York")).utcoffset().total_seconds() // 60))
    assert module.tz_offset_minutes("not-a-zone") == ny
    assert module.tz_offset_minutes("") == ny


def test_check_registered_plan_uses_account_sticky_fingerprint(clean_db, monkeypatch):
    """测活身份一致性:有指纹的号沿用指纹(Safari 注册就还是 Safari),
    语言/时区跟指纹走;没指纹的号传空回退(重登后会粘上新指纹)。"""
    import time as _time
    import regix.services.plan_check as module

    token = _jwt("target")
    clean_db.save_registered({"email": "fp@example.com", "access_token": token})
    clean_db.set_registered_fingerprint("fp@example.com", {
        "fingerprint": {"impersonate": "safari17_0", "lang": "en-US",
                       "timezone": "America/Denver"},
        "rotated_at": _time.time(), "uses": 0,
    })
    captured: dict = {}
    result = AccountPlanResult(
        checked_at=datetime.now(timezone.utc), account_id="target",
        current_plan_type="free", subscription_plan="chatgptfreeplan",
        has_active_subscription=False, expires_at=None, renews_at=None,
        plus_trial_eligible=False, plus_trial_campaign_id=None,
    )

    def fake_check(at, **kwargs):
        captured.update(kwargs)
        return result

    monkeypatch.setattr(module, "check_account_plan", fake_check)
    module.check_registered_plan("fp@example.com")
    assert captured["impersonate"] == "safari17_0"
    assert captured["language"] == "en-US"
    from zoneinfo import ZoneInfo
    from datetime import datetime as _dt
    assert captured["timezone_offset_min"] == str(
        -int(_dt.now(ZoneInfo("America/Denver")).utcoffset().total_seconds() // 60)
    )

    # 没指纹的老号:空 impersonate / 默认语言,由 check_account_plan 内部回退
    clean_db.save_registered({"email": "nofp@example.com", "access_token": token})
    captured.clear()
    module.check_registered_plan("nofp@example.com")
    assert captured["impersonate"] == ""
    assert captured["language"] == "en-US"

def test_proxy_connect_failure_is_attributed_not_masked():
    """死代理归因为 proxy_unreachable(不可重试)——不再伪装成通用
    plan_request_failed/查询失败,排障方向(换出口)从 label 就能看出来。"""
    class DeadProxySession:
        def __init__(self):
            self.closed = False
        def get(self, *a, **k):
            raise RuntimeError("(97) cannot complete SOCKS5 connection to proxy")
        def close(self):
            self.closed = True

    with pytest.raises(PlanCheckError) as exc_info:
        check_account_plan(
            _jwt("target"),
            max_attempts=3,
            retry_delay_seconds=0,
            session_factory=DeadProxySession,
        )
    assert exc_info.value.code == "proxy_unreachable"
    # 不可重试:3 次机会只实际打了一次
    info = error_to_check_dict(exc_info.value)
    assert info["label"] == "代理不可用"
    assert info["error_code"] == "proxy_unreachable"


def test_timeout_failure_stays_retryable_plan_request_failed():
    """超时仍按普通网络错误(可重试),不误判成代理死亡。"""
    class TimeoutSession:
        def get(self, *a, **k):
            raise RuntimeError("Operation timed out")
        def close(self):
            pass

    with pytest.raises(PlanCheckError) as exc_info:
        check_account_plan(
            _jwt("target"),
            max_attempts=1,
            retry_delay_seconds=0,
            session_factory=TimeoutSession,
        )
    assert exc_info.value.code == "plan_request_failed"
    assert error_to_check_dict(exc_info.value)["label"] == "请求失败(网络)"


def test_dead_proxy_is_auto_swapped_and_retried(clean_db, monkeypatch):
    """死出口自动置换:挑活候选 → 探针验活 → 绑号重试;死候选(含原出口)
    一律停用。显式传入代理时不置换(尊重调用方)。"""
    import regix.services.plan_check as module

    token = _jwt("target")
    # 旧代理先入池(置换后应被停用);代理走顶层 proxy 键入库,和真实注册一致
    clean_db.replace_proxies(["socks5h://dead@old:1"])
    clean_db.save_registered({
        "email": "swap@example.com", "access_token": token,
        "proxy": "socks5h://dead@old:1",
    })
    # 池里两个候选:第一个死、第二个活
    candidates = iter(["socks5h://cand-dead@x:1", "socks5h://cand-good@x:1"])
    monkeypatch.setattr(
        "regix.storage.proxies.pick_proxy", lambda: next(candidates)
    )
    monkeypatch.setattr(module, "_proxy_exit_alive", lambda proxy, **k: proxy.endswith("good@x:1"))
    result = AccountPlanResult(
        checked_at=datetime.now(timezone.utc), account_id="target",
        current_plan_type="free", subscription_plan="chatgptfreeplan",
        has_active_subscription=False, expires_at=None, renews_at=None,
        plus_trial_eligible=False, plus_trial_campaign_id=None,
    )
    calls = []

    def fake_check(at, **kwargs):
        calls.append(kwargs.get("proxy_url"))
        if len(calls) == 1:
            raise PlanCheckError("proxy_unreachable", retryable=False)
        return result

    monkeypatch.setattr(module, "check_account_plan", fake_check)
    info = module.check_registered_plan("swap@example.com")
    assert info["status"] == "free"
    assert info.get("proxy_swapped") is True
    assert calls == ["", "socks5h://cand-good@x:1"]
    stored = clean_db.get_registered("swap@example.com")
    assert stored["extra"]["proxy"] == "socks5h://cand-good@x:1"
    # 原死代理已被停用
    pool = clean_db.find_proxy("socks5h://dead@old:1")
    assert pool is not None and pool.get("enabled") in (0, False)
    # 死候选也被停用
    dead_cand = clean_db.find_proxy("socks5h://cand-dead@x:1")
    assert dead_cand is None or dead_cand.get("enabled") in (0, False)


def test_swap_circuit_breaker_stops_mass_killing_candidates(clean_db, monkeypatch):
    """供应商整体故障(探针 100% 失败)时,连续失败达阈值即熔断:停止置换、
    不再标死候选 —— 不再一次故障误杀 108 个池候选。"""
    import regix.services.plan_check as module

    saved = (module._PROBE_FAIL_STREAK, module._PROBE_LAST_AT)
    try:
        module._PROBE_FAIL_STREAK = 0
        module._PROBE_LAST_AT = 0.0
        import regix.storage.proxies as proxies_mod
        picks = []

        def fake_pick():
            p = f"socks5h://c{len(picks)}@x:1"
            picks.append(p)
            return p

        monkeypatch.setattr(proxies_mod, "pick_proxy", fake_pick)
        monkeypatch.setattr(module, "_proxy_exit_alive", lambda proxy, **k: False)
        dead_marks = []
        original_mark = module._is_proxy_failure  # noqa: F841 (keep module attr check trivial)
        from regix.storage import facade as db_facade
        real_mark = db_facade.mark_proxy_dead
        monkeypatch.setattr(
            db_facade, "mark_proxy_dead",
            lambda proxy, reason="": (dead_marks.append(proxy), real_mark(proxy, reason))[1],
        )

        # 反复置换尝试:每账号最多 3 候选,连续失败 6 次后熔断
        for i in range(8):
            module._swap_dead_proxy(f"u{i}@example.com", f"socks5h://old{i}@x:1")
        assert len(picks) == 6, f"熔断后不应再挑候选,实际挑了 {len(picks)} 个"
        assert len(dead_marks) == 6, "熔断后不应再标死候选"

        # 冷却后半开:允许再探;探针恢复成功 → streak 清零
        module._PROBE_LAST_AT -= module._PROBE_COOLDOWN_SECONDS + 1
        monkeypatch.setattr(module, "_proxy_exit_alive", lambda proxy, **k: True)
        clean_db.save_registered({"email": "ok@example.com", "access_token": _jwt("t"), "proxy": "socks5h://old@x:1"})
        got = module._swap_dead_proxy("ok@example.com", "socks5h://old@x:1")
        assert got.startswith("socks5h://c")
        assert module._PROBE_FAIL_STREAK == 0
    finally:
        module._PROBE_FAIL_STREAK, module._PROBE_LAST_AT = saved
