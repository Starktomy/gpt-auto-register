"""支付出口代理：按账单国家生成 + 验活（proxykit）。

OpenAI 校验 ``billing_details.country`` 必须等于请求出口 IP 的国家 ——
之前只能等 OpenAI 打回 ``Billing country must match request country``。
这条链把「选国家 → 拿到该国出口」变成事前的确定性步骤：

  1. 显式/账号代理**先验活**：出口国家已匹配就直接用 —— 账号在哪个 IP
     注册就在哪个 IP 付款最稳（库里 ``registered.extra.proxy`` 的语义）。
  2. 没有代理 / 验活失败 / 国家不匹配 → proxykit 已配置的供应商
     （``~/.config/proxykit/config.json`` 或 ``PROXYKIT_<KEY>_TEMPLATE``
     环境变量）按目标国家生成 **sticky** 代理 —— 整条支付链必须同一个
     出口，轮换代理会在半路换 IP。
  3. 每条候选都过 ``proxykit.check_proxy``（出口 IP + 国家 + 延迟），
     **检测通过才返回**；一批全灭换一批 sid 再试，轮数用尽才报错。

返回的 meta 里代理 URL 一律掩码（密码绝不出后端）；完整 URL 只在
服务端内存里传给支付链。
"""

from __future__ import annotations

import logging
import threading
from collections import OrderedDict
from typing import Callable

from proxykit.check import check_proxy
from proxykit.registry import load_config

logger = logging.getLogger(__name__)

# sticky 会话时长（分钟）。**必须覆盖支付全程**：降席舞步 + Stripe 腿 +
# confirm + 3DS 等持卡人操作 + 状态回查 —— 支付流程中出口 IP 绝不能变
# （OpenAI 风控看的就是「同一会话同一 IP」）。直接取家族上限 90 分钟
# （SwiftProxy 家族文档口径 time ≤ 90），宁可会话开长也不冒中途换 IP 的险；
# 个别供应商上限更低时按其 max_ttl 收敛。
DEFAULT_TTL_MINUTES = 90
# 每轮生成几条候选、最多几轮。sticky sid 每轮都换新，轮换出一批坏出口
# （被风控的网段等）时换 sid 再来一批才有意义。
DEFAULT_CANDIDATES = 3
DEFAULT_ROUNDS = 2

# checkout → 支付时实际使用的代理（含凭据的完整 URL）。
# ⚠️ 只放内存：凭据绝不落库。3DS 后的状态回查必须走**支付时的同一条代理**，
# 前端只拿得到掩码 URL，回查凭这个注册表找到原代理。
_PAYMENT_PROXIES: "OrderedDict[str, str]" = OrderedDict()
_PAYMENT_PROXIES_MAX = 128
_PAYMENT_PROXIES_LOCK = threading.Lock()


def remember_payment_proxy(checkout_id: str, proxy_url: str) -> None:
    """登记一次卡支付实际使用的代理，供后续状态回查走同一出口。"""
    key = str(checkout_id or "").strip()
    if not key or not proxy_url:
        return
    with _PAYMENT_PROXIES_LOCK:
        _PAYMENT_PROXIES[key] = str(proxy_url)
        _PAYMENT_PROXIES.move_to_end(key)
        while len(_PAYMENT_PROXIES) > _PAYMENT_PROXIES_MAX:
            _PAYMENT_PROXIES.popitem(last=False)


def lookup_payment_proxy(checkout_id: str) -> str:
    with _PAYMENT_PROXIES_LOCK:
        return _PAYMENT_PROXIES.get(str(checkout_id or "").strip(), "")


class PaymentProxyError(RuntimeError):
    """出口代理无法满足账单国家要求。``code`` 机读，``detail`` 无凭证。"""

    def __init__(self, code: str, *, detail: str = ""):
        super().__init__(code)
        self.code = code
        self.detail = detail


def mask_proxy_url(url: str) -> str:
    """掩码代理 URL 的密码段；没有凭据的 URL 原样返回。"""
    raw = str(url or "")
    if "@" not in raw:
        return raw
    creds, host = raw.rsplit("@", 1)
    scheme, sep, rest = creds.partition("://")
    username = rest.partition(":")[0]
    if sep:
        return f"{scheme}://{username}:***@{host}"
    return f"{username}:***@{host}"


def check_exit(proxy_url: str, *, timeout: float = 25.0) -> dict:
    """验活一条代理并返回出口信息（不含任何凭证）。"""
    result = check_proxy(proxy_url, timeout=timeout)
    return {
        "ok": bool(result.ok),
        "exit_ip": str(result.exit_ip or ""),
        "exit_country": str(result.country_code or "").upper(),
        "latency_ms": result.latency_ms,
        "error": str(result.error or ""),
    }


def _configured_providers() -> dict:
    try:
        return load_config()
    except Exception:  # noqa: BLE001 - 配置损坏视为未配置，错误里说明修法
        logger.warning("[payment-proxy] proxykit 配置读取失败，按未配置处理")
        return {}


def provider_status() -> list[dict]:
    """已注册供应商的配置状态（无凭据），给前端提示「自动匹配可用与否」。"""
    from proxykit.registry import provider_classes

    configured = _configured_providers()
    out = []
    for key, cls in provider_classes().items():
        inst = configured.get(key)
        out.append({
            "key": key,
            "name": getattr(cls, "name", key),
            "capabilities": sorted(getattr(cls, "capabilities", set())),
            "configured": inst is not None,
        })
    return out


def ensure_payment_proxy(
    country: str,
    *,
    explicit_proxy: str = "",
    ttl: int = DEFAULT_TTL_MINUTES,
    candidates: int = DEFAULT_CANDIDATES,
    rounds: int = DEFAULT_ROUNDS,
    check_timeout: float = 25.0,
    log: Callable[[str], None] | None = None,
) -> dict:
    """返回一个「出口国家 == 账单国家」且已验活的代理。

    顺序：显式代理先验活（匹配即用，保持注册 IP 一致）→ 不行再让
    proxykit 配置好的供应商按国家生成 sticky 候选 → 逐条检测取第一个
    命中。返回 ``{"proxy", "masked", "exit_ip", "exit_country", "source",
    "provider", "sticky", "ttl"}``；``proxy`` 是完整 URL，**只供服务端
    内部使用，绝不能回传浏览器**。

    Raises:
        PaymentProxyError: 显式代理不可用且无已配置供应商可生成，
            或生成轮数用尽仍无一条出口落在目标国家。
    """
    log = log or (lambda m: logger.info(m))
    target = str(country or "").strip().upper()
    if not target:
        raise PaymentProxyError("country_missing", detail="缺少账单国家")

    # ── 1. 显式/账号代理：先检测，匹配才用 ──
    explicit = str(explicit_proxy or "").strip()
    if explicit:
        log(f"[payment-proxy] 检测现有代理出口国家 (目标 {target})")
        exit_info = check_exit(explicit, timeout=check_timeout)
        if exit_info["ok"] and exit_info["exit_country"] == target:
            log(
                f"[payment-proxy] 现有代理匹配: {exit_info['exit_ip']} "
                f"({exit_info['exit_country']}, {exit_info['latency_ms']}ms)"
            )
            return {
                "proxy": explicit,
                "masked": mask_proxy_url(explicit),
                "exit_ip": exit_info["exit_ip"],
                "exit_country": exit_info["exit_country"],
                "source": "account",
                "provider": "",
                "sticky": False,
                "ttl": 0,
            }
        reason = (
            f"出口 {exit_info['exit_country'] or '未知'} ≠ {target}"
            if exit_info["ok"]
            else f"验活失败 ({exit_info['error'] or 'unknown'})"
        )
        log(f"[payment-proxy] 现有代理不匹配: {reason}，转生成")

    # ── 2. proxykit 生成 sticky 候选 ──
    providers = _configured_providers()
    if not providers:
        raise PaymentProxyError(
            "proxy_no_provider",
            detail=(
                "现有代理"
                + ("不可用/国家不符" if explicit else "为空")
                + "，且 proxykit 没有已配置的供应商；"
                "请在 ~/.config/proxykit/config.json 配置供应商凭据"
                "或设置 PROXYKIT_<KEY>_TEMPLATE 环境变量"
            ),
        )

    ordered = sorted(providers.items())
    failures: list[str] = []
    for round_no in range(1, max(1, int(rounds)) + 1):
        for key, provider in ordered:
            if "country" not in getattr(provider, "capabilities", set()):
                continue
            # 家族上限各有不同（SwiftProxy 90）：按供应商自身 max_ttl 收敛，
            # 免得一家上限低就把生成直接炸掉。
            provider_ttl = min(int(ttl), int(getattr(provider, "max_ttl", int(ttl))))
            try:
                specs = provider.generate(
                    country=target, ttl=provider_ttl, sticky=True,
                    count=max(1, int(candidates)),
                )
            except Exception as exc:  # noqa: BLE001 - 单家失败不拖垮其余
                failures.append(f"{key}: {type(exc).__name__}")
                continue
            for spec in specs:
                log(
                    f"[payment-proxy] 第 {round_no} 轮 {key} 候选 "
                    f"{mask_proxy_url(spec.url)} 检测中"
                )
                exit_info = check_exit(spec.url, timeout=check_timeout)
                if exit_info["ok"] and exit_info["exit_country"] == target:
                    log(
                        f"[payment-proxy] ✅ {key} 命中 "
                        f"{exit_info['exit_ip']} ({target}, "
                        f"{exit_info['latency_ms']}ms, sticky ttl={provider_ttl}m)"
                    )
                    return {
                        "proxy": spec.url,
                        "masked": mask_proxy_url(spec.url),
                        "exit_ip": exit_info["exit_ip"],
                        "exit_country": exit_info["exit_country"],
                        "source": "generated",
                        "provider": key,
                        "sticky": True,
                        "ttl": provider_ttl,
                    }
                failures.append(
                    f"{key}: " + (
                        f"出口 {exit_info['exit_country'] or '未知'} ≠ {target}"
                        if exit_info["ok"] else "验活失败"
                    )
                )
    detail = "; ".join(failures[-6:]) or "全部候选未命中"
    raise PaymentProxyError(
        "proxy_generate_exhausted",
        detail=f"{rounds} 轮生成共 {len(failures)} 条候选均未落在 {target}: {detail}",
    )
