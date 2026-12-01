"""Proxy connectivity and proxy pool API routes."""


from typing import Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from ...storage import facade as db
from ...http.client import create_http_session

router = APIRouter()


# ──────────────────────── 代理连通性测试 ────────────────────────


class ProxyTestReq(BaseModel):
    proxies: list[str] = Field(..., description="要测试的代理列表")
    timeout: int = Field(8, description="每个代理超时秒数")
    test_url: str = Field("https://api.ipify.org?format=json",
                          description="测试目标 URL（默认返回出口 IP）")


@router.post("/api/proxy/test")
def api_proxy_test(req: ProxyTestReq):
    """并发测试代理连通性，统一走 proxykit.check.check_proxy（验活 + 出口 IP + 国家 + ISP + 延迟）。

    当调用方显式指定了自定义 test_url（非默认 ipify）时，走 create_http_session 探测自定义地址。
    """
    import time as _t
    from concurrent.futures import ThreadPoolExecutor

    from proxykit import parse_proxy
    from proxykit.check import check_proxy

    timeout = max(1, min(int(req.timeout or 8), 60))
    test_url = (req.test_url or "https://api.ipify.org?format=json").strip()
    use_proxykit = test_url in {
        "https://api.ipify.org?format=json",
        "https://api.ipify.org",
        "",
    }

    proxies = [p.strip() for p in (req.proxies or []) if p and p.strip()]
    if not proxies:
        raise HTTPException(400, "proxies 不能为空")

    def _test_one(proxy: str):
        if use_proxykit:
            try:
                cfg = parse_proxy(proxy)
                if not cfg or not cfg.host:
                    return {"ok": False, "latency_ms": 0, "error": "无效的代理地址"}
                url = cfg.url
                if cfg.scheme == "socks5":
                    url = "socks5h://" + url.split("://", 1)[1]
                r = check_proxy(url, timeout=float(timeout))
                if not r.ok:
                    return {
                        "ok": False,
                        "latency_ms": int(r.latency_ms or 0),
                        "error": (r.error or "连接失败")[:140],
                    }
                return {
                    "ok": True,
                    "latency_ms": int(r.latency_ms or 0),
                    "ip": r.exit_ip or "",
                    "country": r.country_code or r.country or "",
                    "isp": r.isp or "",
                }
            except Exception as e:  # noqa: BLE001
                return {"ok": False, "latency_ms": 0, "error": str(e)[:140]}

        t0 = _t.perf_counter()
        sess = None
        try:
            sess = create_http_session(proxy=proxy)
            resp = sess.get(test_url, timeout=timeout)
            latency = int((_t.perf_counter() - t0) * 1000)
            if resp.status_code != 200:
                return {"ok": False, "latency_ms": latency, "error": f"HTTP {resp.status_code}"}
            ip = ""
            try:
                ip = resp.json().get("ip", "")
            except Exception:
                ip = (resp.text or "").strip()[:64]
            return {"ok": True, "latency_ms": latency, "ip": ip}
        except Exception as e:  # noqa: BLE001
            latency = int((_t.perf_counter() - t0) * 1000)
            return {"ok": False, "latency_ms": latency, "error": str(e)[:140]}
        finally:
            if sess is not None:
                try:
                    sess.close()
                except Exception:
                    pass

    results = {}
    with ThreadPoolExecutor(max_workers=min(20, len(proxies))) as ex:
        for proxy, res in zip(proxies, ex.map(_test_one, proxies)):
            results[proxy] = res
    return {"ok": True, "results": results}


class ProxyGenerateReq(BaseModel):
    provider: str = Field("swiftproxy", description="proxykit 供应商 key")
    country: str = Field("US", description="两位国家码或 global")
    ttl: int = Field(30, description="sticky 会话分钟数")
    count: int = Field(5, description="生成数量（1-50）")
    sticky: bool = Field(True, description="True=sticky 固定会话 / False=轮换")
    state_id: str = Field("", description="可选：州 ID")
    city_id: str = Field("", description="可选：城市 ID")
    template: str = Field("", description="可选：临时模板，留空则读取 proxykit 配置")
    mode: str = Field("append", description="写入代理池模式：append / replace / preview")


class ProxyStabilityReq(BaseModel):
    proxy: str = Field(..., description="要探测稳定性的代理")
    samples: int = Field(3, description="采样次数（2-5）")
    timeout: int = Field(15, description="单次超时秒数")


@router.get("/api/proxy/providers")
def api_proxy_providers():
    """列出 proxykit 已注册与已配置的代理供应商。"""
    from proxykit.registry import all_providers, load_config

    try:
        configured = load_config()
    except Exception:
        configured = {}
    return {"ok": True, "providers": all_providers(configured)}


@router.post("/api/proxy/generate")
def api_proxy_generate(req: ProxyGenerateReq):
    """通过 proxykit 供应商按国家/TTL 生成代理，并可选直接导入后端代理池。"""
    from proxykit.registry import resolve

    count = max(1, min(int(req.count or 5), 50))
    ttl = max(1, min(int(req.ttl or 30), 120))
    country = (req.country or "US").strip().upper()
    if country == "GLOBAL":
        country = "global"
    try:
        prov = resolve(
            (req.provider or "swiftproxy").strip().lower(),
            template=(req.template or "").strip(),
        )
        specs = prov.generate(
            country=country,
            ttl=ttl,
            count=count,
            sticky=bool(req.sticky),
            state_id=(req.state_id or "").strip() or None,
            city_id=(req.city_id or "").strip() or None,
        )
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, f"proxykit 生成失败: {exc}") from exc

    urls = [s.url for s in specs if getattr(s, "url", "")]
    mode = (req.mode or "append").strip().lower()
    if mode in ("append", "replace") and urls:
        db.replace_proxies(urls, mode=mode)
        # 轮换代理自动标为 dynamic，sticky 标为 static
        ptype = "static" if req.sticky else "dynamic"
        for u in urls:
            db.update_proxy(u, proxy_type=ptype)
    return {
        "ok": True,
        "generated": len(urls),
        "proxies": [s.to_dict(mask=True) for s in specs],
        "items": db.list_proxies(),
        "stats": db.proxy_pool_stats(),
    }


@router.post("/api/proxy/stability")
def api_proxy_stability(req: ProxyStabilityReq):
    """通过 proxykit 探测单条代理是 sticky 固定出口还是每请求轮换出口。"""
    from proxykit import parse_proxy
    from proxykit.check import probe_stability

    raw = (req.proxy or "").strip()
    if not raw:
        raise HTTPException(400, "proxy 不能为空")
    try:
        cfg = parse_proxy(raw)
        if not cfg or not cfg.host:
            raise HTTPException(400, "无效的代理地址")
        url = cfg.url
        if cfg.scheme == "socks5":
            url = "socks5h://" + url.split("://", 1)[1]
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(400, f"无效的代理地址: {exc}") from exc

    samples = max(2, min(int(req.samples or 3), 5))
    timeout = max(3, min(int(req.timeout or 15), 45))
    stable, summary, trail = probe_stability(url, samples=samples, timeout=float(timeout))
    # 顺手根据探测结果建议类型（调用方可选是否应用）
    return {
        "ok": True,
        "stable": bool(stable),
        "suggested_type": "static" if stable else "dynamic",
        "summary": summary,
        "trail": [{"ip": ip, "error": err} for ip, err in trail],
    }


# ──────────────────────── 代理池管理 ────────────────────────
#
# 代理池原来只在前端 localStorage（stores/proxy.js，纯字符串数组），
# 后端拿不到任何元数据 → 既没法限流，也没法在某个代理被风控后自动换走。
# 现在迁到 SQLite（proxy_pool 表），前端改成调这些接口。


class ProxyPoolImportReq(BaseModel):
    text: str = Field("", description="每行一个代理")
    mode: str = Field("replace", description="replace=覆盖（保留已有代理的用量）/ append=追加")


class ProxyPoolUpdateReq(BaseModel):
    proxy: str = Field(..., description="代理原文")
    enabled: Optional[bool] = None
    max_uses: Optional[int] = Field(None, description="成功注册数上限，0=不限")
    note: Optional[str] = None
    # 代理类型：static=固定出口 IP / dynamic=每次请求换 IP。
    # ⚠️ 被 Cloudflare 403 拦时两者的处置完全不同：
    #    static → 这个 IP 已被拉黑，连续被拦达阈值就自动停用
    #    dynamic → 换个出口 IP 可能就通过，不停用只记次数
    proxy_type: Optional[str] = Field(None, description="static / dynamic")


class ProxyPoolResetReq(BaseModel):
    proxy: Optional[str] = Field(None, description="留空=重置全部")


class ProxyIpv6TestReq(BaseModel):
    proxies: list[str] = Field(default_factory=list, description="要测的代理列表")
    timeout: int = Field(10, description="单代理超时秒数")


@router.get("/api/proxy/pool")
def api_proxy_pool():
    return {"ok": True, "items": db.list_proxies(), "stats": db.proxy_pool_stats()}


@router.post("/api/proxy/pool")
def api_proxy_pool_import(req: ProxyPoolImportReq):
    """批量导入代理。replace 只删掉不在新列表里的，已有代理的用量/启用状态保留。"""
    mode = "append" if str(req.mode or "").lower() == "append" else "replace"
    proxies = [p.strip() for p in (req.text or "").splitlines() if p.strip()]
    result = db.replace_proxies(proxies, mode=mode)
    return {"ok": True, **result, "stats": db.proxy_pool_stats()}


@router.delete("/api/proxy/pool")
def api_proxy_pool_clear():
    n = db.clear_proxies()
    return {"ok": True, "removed": n, "items": db.list_proxies(),
            "stats": db.proxy_pool_stats()}


@router.patch("/api/proxy/pool")
def api_proxy_pool_update(req: ProxyPoolUpdateReq):
    """改单个代理的启用状态 / 上限 / 备注 / 类型（静态 or 动态）。"""
    ok = db.update_proxy(
        req.proxy, enabled=req.enabled, max_uses=req.max_uses, note=req.note,
        proxy_type=req.proxy_type,
    )
    if not ok:
        raise HTTPException(404, "代理不存在")
    return {"ok": True, "items": db.list_proxies(), "stats": db.proxy_pool_stats()}


@router.post("/api/proxy/pool/cf_reset")
def api_proxy_pool_cf_reset(req: ProxyPoolResetReq):
    """清零 CF 拦截计数（代理换了 IP / 供应商修了之后手动点一下）。"""
    n = 1 if req.proxy else db.reset_all_proxy_cf_blocked()
    if req.proxy:
        db.reset_proxy_cf_blocked(req.proxy)
    return {"ok": True, "reset": n, "items": db.list_proxies(),
            "stats": db.proxy_pool_stats()}


@router.post("/api/proxy/pool/ipv6_test")
def api_proxy_pool_ipv6_test(req: ProxyIpv6TestReq):
    """检测代理池里哪些代理支持 IPv6 出口。

    为什么需要：IPv6 的地址空间比 IPv4 大几个数量级，同一个 /64 段里的
    "邻居" 少得多 → 被 Cloudflare 按 IP 段批量拉黑的概率低得多。
    实测日志里 7 次 warmup CF 403 全是 IPv4 出口。

    检测方式：走 cloudflare.com/cdn-cgi/trace，它会同时返回 ip 和 ipv6 两个字段
    —— ip 是客户端 IPv4，ipv6 是客户端 IPv6。有 ipv6 字段且非空 → 支持。
    """
    import re as _re
    import time as _t
    from concurrent.futures import ThreadPoolExecutor

    timeout = max(3, min(int(req.timeout or 10), 60))
    proxies = [p.strip() for p in (req.proxies or []) if p and p.strip()]
    if not proxies:
        raise HTTPException(400, "proxies 不能为空")

    def _test_one(proxy: str):
        t0 = _t.perf_counter()
        sess = None
        try:
            sess = create_http_session(proxy=proxy)
            resp = sess.get("https://cloudflare.com/cdn-cgi/trace", timeout=timeout)
            latency = int((_t.perf_counter() - t0) * 1000)
            if resp.status_code != 200:
                return {
                    "ok": False, "ipv6": False, "latency_ms": latency,
                    "error": f"HTTP {resp.status_code}",
                }
            text = resp.text or ""
            ip4 = ""
            ip6 = ""
            m4 = _re.search(r"^ip=(.*)$", text, _re.M)
            m6 = _re.search(r"^ipv6=(.*)$", text, _re.M)
            if m4:
                ip4 = m4.group(1).strip()
            if m6:
                ip6 = m6.group(1).strip()
            # 有非空 ipv6 字段 → 该出口支持 IPv6
            has6 = bool(ip6)
            return {
                "ok": True, "ipv6": has6, "latency_ms": latency,
                "ip": ip4, "ipv6_addr": ip6,
            }
        except Exception as e:  # noqa: BLE001
            latency = int((_t.perf_counter() - t0) * 1000)
            return {
                "ok": False, "ipv6": False, "latency_ms": latency,
                "error": str(e)[:140],
            }
        finally:
            if sess is not None:
                try:
                    sess.close()
                except Exception:
                    pass

    results = {}
    with ThreadPoolExecutor(max_workers=min(10, len(proxies))) as ex:
        for proxy, res in zip(proxies, ex.map(_test_one, proxies)):
            results[proxy] = res
            # 结果落库，前端表格直接展示
            db.set_proxy_ipv6_status(proxy, "ok" if res.get("ipv6") else "fail")
    return {"ok": True, "results": results, "items": db.list_proxies(),
            "stats": db.proxy_pool_stats()}


class ProxyPoolDeleteReq(BaseModel):
    proxy: str = Field(..., description="要删除的代理原文")


@router.post("/api/proxy/pool/delete")
def api_proxy_pool_delete_body(req: ProxyPoolDeleteReq):
    """按 JSON body 删除代理，避免 URL 路径中 `http://` 含斜杠在反代后 404。"""
    ok = db.delete_proxy(req.proxy)
    if not ok:
        raise HTTPException(404, "代理不存在")
    return {"ok": True, "items": db.list_proxies(), "stats": db.proxy_pool_stats()}


@router.delete("/api/proxy/pool/{proxy:path}")
def api_proxy_pool_delete(proxy: str):
    ok = db.delete_proxy(proxy)
    if not ok:
        raise HTTPException(404, "代理不存在")
    return {"ok": True, "items": db.list_proxies(), "stats": db.proxy_pool_stats()}


@router.post("/api/proxy/pool/reset")
def api_proxy_pool_reset(req: ProxyPoolResetReq):
    """重置用量计数（不删代理）。"""
    n = db.reset_proxy_counts(req.proxy)
    return {"ok": True, "reset": n, "items": db.list_proxies(),
            "stats": db.proxy_pool_stats()}

