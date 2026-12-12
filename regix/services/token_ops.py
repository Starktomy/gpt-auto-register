"""Codex token 刷新 + 轮换落库 —— 全应用唯一实现。

2026-12-07 统一前,「刷新后立刻把轮换出的新 RT 落库」散在四份拷贝里
（exporter.run_exports / payment.resolve_checkout_token /
codex_login.relogin_account / export_formats._refresh_rows_to_codex）,
各写一套 try/except + 日志 + None-vs-空串细节 —— 历史上就有一份漏了落库,
库里留死 RT,下次刷新直接 refresh_token_reused,号废（snows 账号实测死因）。
四份变一份,这类 bug 没有藏身处。

调用方矩阵（各自决定失败回退,本函数只负责「刷 + 存」）：
  - payment.resolve_checkout_token: 失败 → 回退库存 access_token
  - codex_login.relogin_account:     失败 → 回落完整登录链
  - exporter.run_exports:            失败 → 报错终止本轮导出
  - export_formats 下载导出:          失败 → 该号进 skipped 并说明原因
"""
from __future__ import annotations

import logging
from typing import Callable, Optional

from regix.openai.codex_token import refresh_codex_token
from regix.storage import facade as db

logger = logging.getLogger(__name__)


def refresh_and_store_tokens(
    email: str,
    refresh_token: str,
    *,
    proxy: str = "",
    timeout: int = 30,
    log_fn: Optional[Callable[[str, str], None]] = None,
) -> dict:
    """用 refresh_token 换一组新 Codex token，并把轮换结果**立刻落库**。

    refresh grant 会轮换 refresh_token：旧 RT 当场作废。刷新成功却没写回
    新 RT = 库里留死 token，这号的 Codex 通道从此报 reused，直到重登。
    所以落库是本函数的一部分，不是调用方的责任 —— 想只刷不存，直接用
    :func:`regix.openai.codex_token.refresh_codex_token`。

    返回规整后的 dict：``{"access_token", "refresh_token", "id_token",
    "expires_in"}`` —— token 字段保证非空 str（id_token 例外，端点偶尔不发）。
    refresh_token 字段：端点没轮换时回退为传入值（落库等价于不动）。

    刷新失败抛 ``RuntimeError``，回退策略留给调用方（见模块 docstring）。
    落库失败**不抛**：记 warning 后照常返回新 token —— 和历史行为一致，
    导出/支付先干完手头的活，库里的死 RT 问题日志可见、重登可修。
    """
    log = log_fn or (lambda m, lvl="info": logger.info(m))
    rt = str(refresh_token or "").strip()
    if not rt:
        raise RuntimeError("缺少 refresh_token，无法刷新 Codex token")

    # 刷新走账号身份(token 是这个号的,指纹也该是这个号的)。
    from regix.services.fingerprint_ops import sticky_impersonate

    fresh = refresh_codex_token(
        rt, timeout=timeout, proxy=proxy or "",
        impersonate=sticky_impersonate(email),
    )

    new_at = str(fresh.get("access_token") or "").strip()
    if not new_at:
        raise RuntimeError("Codex token 刷新响应里没有 access_token")
    new_rt = str(fresh.get("refresh_token") or "").strip() or rt
    new_id = str(fresh.get("id_token") or "").strip()

    try:
        db.update_registered_session(
            email,
            access_token=new_at,
            refresh_token=new_rt,
            id_token=new_id or None,
        )
        log(f"[token] {email} 轮换后的新 token 已落库", "ok")
    except Exception as exc:  # noqa: BLE001 - 落库失败不阻断，但必须让人看见
        logger.warning(
            "[token] %s 轮换后的 token 落库失败（库里是死 RT，下次刷新会报 reused）: %s",
            email,
            exc,
        )

    return {
        "access_token": new_at,
        "refresh_token": new_rt,
        "id_token": new_id,
        "expires_in": fresh.get("expires_in"),
    }
