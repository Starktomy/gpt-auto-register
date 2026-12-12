"""账号指纹粘性：同一个号反复用同一套身份，除非它被 CF 封了或到期了。

为什么粘（2026-12-07 设计）：AuthFlow 以前每次登录无条件重滚一套指纹 ——
同一个号今天 Chrome150/Windows、明天 Safari18/macOS、后天 Firefox133，屏幕、
语言、时区、navigator 属性全跟着变。真实用户不会天天换浏览器引擎，风控最看重
的恰恰是设备一致性；每次登录换身份等于每个号都像被多人共用或被自动化工具轮流
操作。粘住之后，号看起来像「一台设备一个人」。

为什么不永久粘（三条配套纪律）：
  ① 撞墙就换：CF 403 是指纹级的（同一出口换指纹就 200），warmup 撞墙时
     记命中（storage.fingerprints），超阈值全局封禁，这个号换一份新指纹重来；
  ② 有 TTL：真实用户浏览器会自动升级，一个号挂 Chrome 150 三个月，UA 版本
     落后于全网分布反而成了新的离群特征 —— 到期主动换；
  ③ 存整份：指纹是一组互证信号（TLS + UA + CH 有无 + 屏幕 + 语言时区 +
     navigator 属性），只存 TLS 版本其余随机 = 造出「Chrome TLS + Safari UA」
     这种 CF 必杀的组合。所以整份 dict 存取，重滚时整份重生成。
"""
from __future__ import annotations

import logging
import time
from typing import Optional

from regix.storage import facade as db

logger = logging.getLogger(__name__)

# 到期换新：45 天或 30 次成功使用，先到先算。
FINGERPRINT_TTL_DAYS = 45
FINGERPRINT_MAX_USES = 30


def sticky_impersonate(email: str) -> str:
    """这个号该用的 TLS 指纹（对既有账号的任何操作都用它，别再写死版本）。

    有粘住的指纹 → 沿用（Safari 注册的号一辈子是 Safari，直到 TTL/封禁换新）；
    没有（老号）→ chrome150（2026 年的活版本）。每次重登/测活成功都会把
    本次指纹粘住，所以「没有」只是暂时的。
    """
    fp = load_sticky_fingerprint(str(email or "").strip().lower()) or {}
    imp = str(fp.get("impersonate") or "")
    if imp:
        return imp
    from regix.fingerprint.generator import pick_impersonate

    return pick_impersonate("chrome", prefer="chrome150")


def load_sticky_fingerprint(email: str) -> Optional[dict]:
    """取这个号该用的指纹；没存过 / 到期 / 存坏了 → None（调用方生成新的）。

    返回的是**整份**指纹 dict（generate_fingerprint 的原始产物），可直接喂给
    AuthFlow(fingerprint=...)。到期不删库 —— 只让本次调用走「换新」，新指纹由
    save_sticky_fingerprint 覆盖。
    """
    normalized = str(email or "").strip().lower()
    if not normalized:
        return None
    wrapper = db.get_registered_fingerprint(normalized)
    if not wrapper:
        return None
    fp = wrapper.get("fingerprint") or {}
    impersonate = str(fp.get("impersonate") or "")
    if not impersonate:
        return None

    from regix.fingerprint.generator import impersonate_is_dead

    if impersonate_is_dead(impersonate):
        logger.info("[fingerprint] %s 存的指纹 %s 已被封，本次换新", normalized, impersonate)
        return None

    rotated_at = float(wrapper.get("rotated_at") or 0)
    uses = int(wrapper.get("uses") or 0)
    age_days = (time.time() - rotated_at) / 86400 if rotated_at else 0
    if rotated_at and age_days > FINGERPRINT_TTL_DAYS:
        logger.info("[fingerprint] %s 指纹已用 %.0f 天（TTL %d 天），本次换新", normalized, age_days, FINGERPRINT_TTL_DAYS)
        return None
    if uses >= FINGERPRINT_MAX_USES:
        logger.info("[fingerprint] %s 指纹已用 %d 次（上限 %d），本次换新", normalized, uses, FINGERPRINT_MAX_USES)
        return None
    return fp


def save_sticky_fingerprint(email: str, fingerprint: dict) -> bool:
    """把这个号本次实际用的指纹粘住（重新计时、次数归零）。"""
    normalized = str(email or "").strip().lower()
    if not normalized or not isinstance(fingerprint, dict):
        return False
    return db.set_registered_fingerprint(
        normalized,
        {"fingerprint": fingerprint, "rotated_at": time.time(), "uses": 0},
    )


def mark_fingerprint_used(email: str) -> None:
    """成功用了一次 → uses+1（TTL 的「次数」维度靠它累计）。"""
    normalized = str(email or "").strip().lower()
    wrapper = db.get_registered_fingerprint(normalized) if normalized else None
    if not wrapper:
        return
    wrapper["uses"] = int(wrapper.get("uses") or 0) + 1
    db.set_registered_fingerprint(normalized, wrapper)


def record_warmup_403(impersonate: str, reason: str = "") -> int:
    """warmup 撞墙一次 → 记命中（阈值到了全局封）。失败不影响登录流程。"""
    try:
        return db.record_fingerprint_403(impersonate, reason)
    except Exception as exc:  # noqa: BLE001 - 记账失败不能把登录链带崩
        logger.warning("[fingerprint] 403 命中记账失败: %s", exc)
        return 0
