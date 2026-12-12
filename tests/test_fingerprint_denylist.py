"""死指纹黑名单：CF 拉黑的 impersonate 不允许从任何入口建会话。

背景（2026-12-07 实测，chatgpt.com 跨 3 个出口 IP）：safari260 /
safari260_ios / firefox135 / firefox144 / firefox147 的 TLS 指纹被 CF 全局
403（只发 __cf_bm，无 oai-did）；同出口换活指纹全 200。死指纹滚进登录链
曾让一键重登 4 次 warmup 全撞墙（见 regix/openai/protocol.py:warmup 注释）。

三道闸都要锁死：
  ① 统一指纹表（源头）—— FINGERPRINTS 加载期整表过黑名单，表里不许有死的；
  ② generate_fingerprint 的产出 —— 主指纹与 fallback 全活；
  ③ create_http_session —— 就算有人绕过生成器硬传死指纹，也在建会话前抛错。
"""

from __future__ import annotations

import pytest

from regix.fingerprint.generator import (
    DEAD_IMPERSONATES,
    FINGERPRINTS,
    filter_alive_impersonates,
    generate_fingerprint,
    impersonate_is_dead,
)
from regix.http.client import create_http_session


def test_dead_list_covers_all_fingerprints_validated_dead_on_2026_12_07():
    assert DEAD_IMPERSONATES >= {
        "safari260",
        "safari260_ios",
        "firefox135",
        "firefox144",
        "firefox147",
    }
    assert impersonate_is_dead("safari260")
    assert not impersonate_is_dead("chrome150")
    assert not impersonate_is_dead("")  # 空串 = 不带指纹，不是死指纹


def test_filter_alive_preserves_order_and_drops_dead():
    assert filter_alive_impersonates(
        ["chrome150", "safari260", "firefox133", "firefox147"]
    ) == ["chrome150", "firefox133"]
    assert filter_alive_impersonates([]) == []
    assert filter_alive_impersonates(None) == []


def test_unified_table_cannot_carry_dead_fingerprints():
    dead = [e["impersonate"] for e in FINGERPRINTS if impersonate_is_dead(e["impersonate"])]
    assert dead == [], f"统一指纹表里混进了死指纹: {dead}"


def test_unified_table_covers_all_fingerprints_in_active_use():
    """散装调用点在用的指纹也必须登记在统一表里（接受黑名单闸口管束）。"""
    registered = {e["impersonate"] for e in FINGERPRINTS}
    in_use = {
        "safari18_0",   # create_http_session 默认
        "chrome150",    # payment / codex_token / plan_check / two_factor / exporter
        "chrome146",    # card_payment(对齐 CARD_UA)
        "chrome136",    # 表成员
        "safari17_0", "safari15_5",  # auth_flow 兜底
    }
    assert in_use <= registered, f"散装指纹没归入统一表: {in_use - registered}"


def test_generate_fingerprint_never_emits_dead_primary_or_fallback():
    for _ in range(300):
        fp = generate_fingerprint()
        assert not impersonate_is_dead(fp["impersonate"])
        for cand in fp.get("fallback_impersonates", []):
            assert not impersonate_is_dead(cand)


def test_pick_impersonate_keeps_historical_choice_while_alive():
    from regix.fingerprint.generator import pick_impersonate

    # chrome110(化石)已从表里除名 —— prefer 它等于「不在表」,落到家族第一条
    assert pick_impersonate("chrome", prefer="chrome136") == "chrome136"
    assert pick_impersonate("chrome", prefer="chrome151") == "chrome151"
    assert pick_impersonate("mac_safari", prefer="safari18_0") == "safari18_0"
    # 首选不在表里（typo / 被删）→ 家族第一条活指纹
    assert pick_impersonate("chrome", prefer="chrome999") == "chrome136"
    assert pick_impersonate("chrome", prefer="chrome110") == "chrome136"
    # 不给 prefer 也是家族第一条
    assert pick_impersonate("chrome") == "chrome136"


def test_pick_impersonate_falls_back_when_preferred_dies(monkeypatch):
    """散装调用点的历史首选（chrome110 等）哪天被拉黑，15 个调用点自动换活指纹。"""
    import regix.fingerprint.generator as gen

    monkeypatch.setattr(
        gen, "DEAD_IMPERSONATES", frozenset(gen.DEAD_IMPERSONATES | {"chrome136"})
    )
    picked = gen.pick_impersonate("chrome", prefer="chrome136")
    assert picked == "chrome146"  # chrome 家族去掉 136 后的第一条
    assert not gen.impersonate_is_dead(picked)


def test_pick_impersonate_falls_back_to_other_family_then_raises(monkeypatch):
    import regix.fingerprint.generator as gen

    # chrome 整族死绝 → 退到全表第一条活指纹（不是空串，也不是死的）
    monkeypatch.setattr(
        gen,
        "DEAD_IMPERSONATES",
        frozenset(
            gen.DEAD_IMPERSONATES
            | {"chrome136", "chrome146", "chrome150", "chrome151", "chrome152", "chrome154"}
        ),
    )
    picked = gen.pick_impersonate("chrome", prefer="chrome136")
    assert not gen.impersonate_is_dead(picked)
    assert picked in {e["impersonate"] for e in gen.FINGERPRINTS}

    # 全表死绝 → 炸得响，不返回空串
    monkeypatch.setattr(
        gen, "DEAD_IMPERSONATES", frozenset({e["impersonate"] for e in gen.FINGERPRINTS})
    )
    with pytest.raises(RuntimeError, match="统一指纹表为空"):
        gen.pick_impersonate("chrome", prefer="chrome110")


@pytest.mark.parametrize("dead", sorted(DEAD_IMPERSONATES))
def test_create_http_session_refuses_dead_fingerprints(dead):
    with pytest.raises(RuntimeError, match="拉黑"):
        create_http_session(impersonate=dead)


@pytest.mark.parametrize(
    "alive",
    ["safari18_0", "safari184_ios", "safari2601", "chrome146", "chrome150", "firefox133"],
)
def test_create_http_session_accepts_alive_fingerprints(alive):
    # 只建会话对象，不发任何网络请求
    session = create_http_session(impersonate=alive)
    assert session is not None


def test_create_http_session_default_fingerprint_is_alive():
    assert not impersonate_is_dead("safari18_0")
    assert create_http_session() is not None

def test_generate_fingerprint_skips_runtime_banned_family():
    """运行期封禁整个家族后,generate_fingerprint 实时避开它 —— 不再依赖
    模块加载时的家族快照(实网事故:firefox133 被封后快照过期,抽到 firefox
    就 random.choice(空池) 崩)。"""
    import regix.fingerprint.generator as gen

    saved = set(gen._RUNTIME_BANS)
    try:
        # 把 firefox 家族全封(0.17.1 后家族 4 条:133/153/155/160)
        gen._RUNTIME_BANS.update({"firefox133", "firefox153", "firefox155", "firefox160"})
        picked = set()
        for _ in range(60):
            fp = gen.generate_fingerprint()
            picked.add(fp["browser_type"])
            assert fp.get("impersonate")  # 每份指纹都完整可用
        assert "firefox" not in picked
    finally:
        gen._RUNTIME_BANS.clear()
        gen._RUNTIME_BANS.update(saved)
