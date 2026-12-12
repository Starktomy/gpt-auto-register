"""浏览器指纹随机化（多浏览器家族）。

每次注册调用 generate_fingerprint() 生成一套一致的指纹组合：
  - TLS impersonate（curl_cffi 用）
  - User-Agent
  - sec-ch-ua / sec-ch-ua-platform / sec-ch-ua-mobile（仅 Chrome）
  - 屏幕分辨率
  - Accept-Language
  - browser_type 标识（mac_safari / ios_safari / chrome / firefox）
  - fallback_impersonates 同家族回退列表

所有可用指纹版本统一登记在 _FINGERPRINTS 一张表里（含散装调用点在用的
chrome110/136、safari17_0/15_5），死指纹在 DEAD_IMPERSONATES 黑名单里，
加载期整表过滤 + create_http_session 闸口双重拦截。
"""
from __future__ import annotations

import logging
import random

_logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 死指纹黑名单 —— CF 已拉黑的 curl_cffi impersonate，全应用禁止建会话。
#
# 2026-12-07 实测（chatgpt.com，跨 3 个出口 IP、同代理同导航头）：
#   safari260 / safari260_ios            → 3/3 全 403（只发 __cf_bm，无 oai-did）
#   firefox135 / firefox144 / firefox147  → 3/3 全 403
#   同一出口换活指纹（chrome150 / safari18_0 / firefox133 / safari2601）3/3 全 200
#   —— CF 拦的是 curl_cffi 的 TLS 指纹版本，与出口 IP、请求头无关。
#
# 指纹是轮替着死的：上一轮实测 safari260 死、firefox144 活；这一轮 firefox144
# 也死了。所以黑名单要独立于版本表存在 —— 以后 curl_cffi 升级、版本表翻新，
# 死过的版本加回表里也会在两个闸口被拦下：
#   ① 本文件对版本表的源头过滤（主指纹 / fallback 都取自这些表）；
#   ② regix.http.client.create_http_session 对任何带死指纹的建会话直接抛错
#      （fail fast，别拿着死指纹去烧一整轮登录/OTP）。
# ---------------------------------------------------------------------------
DEAD_IMPERSONATES: frozenset[str] = frozenset({
    "safari260",
    "safari260_ios",
    "firefox135",
    "firefox144",
    "firefox147",
    # 2026-12-12 curl_cffi 0.17.1 实测:7 个出口全 403(同代 153/155/160 活)。
    "firefox154",
})

# 运行期封禁（fingerprint_bans 表同步进来）：warmup 撞 403 自动累积，阈值到了
# 全局封。进程启动时由 storage.fingerprints.sync_bans_to_registry() 装载。
_RUNTIME_BANS: set[str] = set()


def impersonate_is_dead(impersonate: str) -> bool:
    """该 impersonate 是否已被 CF 拉黑（禁止用于任何新会话）。

    两层：静态 DEAD_IMPERSONATES（人工验证的地板）+ 运行期注册表
    （fingerprint_bans 表同步进来的自动封禁，见 storage/fingerprints.py）。
    """
    imp = str(impersonate or "").strip()
    return imp in DEAD_IMPERSONATES or imp in _RUNTIME_BANS


def add_runtime_ban(impersonate: str) -> None:
    """运行期封禁一个指纹（fingerprint_bans 表同步进来）。"""
    imp = str(impersonate or "").strip()
    if imp:
        _RUNTIME_BANS.add(imp)


def remove_runtime_ban(impersonate: str) -> None:
    _RUNTIME_BANS.discard(str(impersonate or "").strip())


def reset_runtime_bans(impersonates) -> None:
    """整体替换运行期封禁集合（进程启动时从 DB 装载）。"""
    _RUNTIME_BANS.clear()
    _RUNTIME_BANS.update(str(i or "").strip() for i in (impersonates or []) if str(i or "").strip())


def runtime_bans() -> frozenset[str]:
    return frozenset(_RUNTIME_BANS)


def filter_alive_impersonates(candidates) -> list[str]:
    """按原顺序剔除死指纹。全灭时返回空列表，由调用方显式兜底。"""
    return [c for c in (candidates or []) if not impersonate_is_dead(c)]


# ---------------------------------------------------------------------------
# 统一指纹表 —— 全应用唯一的 impersonate 版本登记处
#
# 以前是四张异构表（_SAFARI_VERSIONS / _IOS_SAFARI_VERSIONS / _CHROME_VERSIONS /
# _FIREFOX_VERSIONS，各一套 schema）外加散装硬编码（chrome110 写死在 payment /
# codex_token / plan_check / two_factor，chrome136 写死在 password_change，
# safari17_0 / safari15_5 写死在 auth_flow 兜底）—— 加一个版本要改五处，
# 黑名单要滤四张表。现在全部归到这一张表里，散装调用点保留字符串但享受同一套
# 黑名单闸口（create_http_session）。
#
# schema（家族无关字段统一命名；家族特有字段按需携带、缺省即不发送）：
#   browser_type   mac_safari / ios_safari / chrome / firefox
#   impersonate   curl_cffi 的 TLS 目标名（全表唯一键）
#   ver           UA 里的版本号：Safari→Version/、Chrome→Chrome/、
#                 Firefox→rv: 与 Firefox/
#   webkit_ver    Safari 家族的 AppleWebKit 版本
#   os_versions   Safari 家族的 OS 版本池（mac 冻结 10_15_7；ios 18_x）
#   sec_ch_ua     Chrome 的 sec-ch-ua 预存值。⚠️ GREASE 品牌顺序随版本变化，
#                 不能自己拼 —— 146/150 沿用登记值，110/136 取自 curl_cffi
#                 实发头（本地回显抓包）。110/136 不带 full_version_list
#                 （curl_cffi 实发也没有），保持真实 Chrome 的行为。
#
# 存活纪律：新指纹必须先过 chatgpt.com 实测（多出口、判据是 oai-did 不只是
# HTTP 200）才能进表；死掉的换成活版本并登记进 DEAD_IMPERSONATES。
# 表在模块加载时整表过一遍黑名单 —— 以后 curl_cffi 升级把死版本带回来也
# 进不了候选池；create_http_session 是第二道闸。
# ---------------------------------------------------------------------------
_FINGERPRINTS: list[dict] = [
    # ── macOS Safari（Apple 从 macOS 11 起冻结 UA 里的版本号 → 恒为 10_15_7）──
    # safari260（26.0）已被 CF 拉黑（黑名单），同代活指纹是 safari2601（26.0.1）。
    {"browser_type": "mac_safari", "impersonate": "safari15_5", "ver": "15.5",
     "webkit_ver": "605.1.15", "os_versions": ["10_15_7"]},
    {"browser_type": "mac_safari", "impersonate": "safari17_0", "ver": "17.0",
     "webkit_ver": "605.1.15", "os_versions": ["10_15_7"]},
    {"browser_type": "mac_safari", "impersonate": "safari18_0", "ver": "18.0",
     "webkit_ver": "605.1.15", "os_versions": ["10_15_7"]},
    {"browser_type": "mac_safari", "impersonate": "safari2601", "ver": "26.0.1",
     "webkit_ver": "605.1.15", "os_versions": ["10_15_7"]},   # macOS Tahoe
    {"browser_type": "mac_safari", "impersonate": "safari270", "ver": "27.0",
     "webkit_ver": "605.1.15", "os_versions": ["10_15_7"]},   # 0.17.1 实测 3/3
    # ── iOS Safari ──
    # ⚠️ curl_cffi 命名规则是「无下划线的版本号」：safari18_4_ios 不存在，正确
    #    写法是 safari184_ios。写错的话 curl_cffi 直接抛 not supported，整轮全废。
    # safari260_ios 已进黑名单（CF 拉黑，且 curl_cffi 没有 2601 的 iOS 对应版）。
    {"browser_type": "ios_safari", "impersonate": "safari18_0_ios", "ver": "18.0",
     "webkit_ver": "605.1.15", "os_versions": ["18_0", "18_1", "18_1_1"]},
    {"browser_type": "ios_safari", "impersonate": "safari184_ios", "ver": "18.4",
     "webkit_ver": "605.1.15", "os_versions": ["18_4", "18_4_1"]},
    # safari270 / safari270_ios:curl_cffi 0.17.1,2026-12-12 实测 3/3。
    # iOS 27 的 OS 版本池保守只列 .0/.1 —— 宁少勿错,错了 UA 反而离群。
    {"browser_type": "ios_safari", "impersonate": "safari270_ios", "ver": "27.0",
     "webkit_ver": "605.1.15", "os_versions": ["27_0", "27_1"]},
    # ── Chrome (Windows) ──
    # chrome110 已除名(2023 年化石,真实用户几乎不存在;curl_cffi 0.17.1 带
    # 了 142-154 新版本,2026-12-12 多出口实测 3/3 全过)。145 实测 7 出口 1 次
    # 403(边际),不进表 —— 136-154 之间覆盖已够密。
    {"browser_type": "chrome", "impersonate": "chrome136", "ver": "136.0.0.0",
     "sec_ch_ua": '"Chromium";v="136", "Google Chrome";v="136", "Not.A/Brand";v="99"'},
    {"browser_type": "chrome", "impersonate": "chrome146", "ver": "146.0.0.0",
     "sec_ch_ua": '"Chromium";v="146", "Not-A.Brand";v="24", "Google Chrome";v="146"',
     "sec_ch_ua_full_version_list": '"Chromium";v="146.0.0.0", "Not-A.Brand";v="24.0.0.0", "Google Chrome";v="146.0.0.0"'},
    {"browser_type": "chrome", "impersonate": "chrome150", "ver": "150.0.0.0",
     "sec_ch_ua": '"Not;A=Brand";v="8", "Chromium";v="150", "Google Chrome";v="150"',
     "sec_ch_ua_full_version_list": '"Not;A=Brand";v="8.0.0.0", "Chromium";v="150.0.0.0", "Google Chrome";v="150.0.0.0"'},
    # 以下三条来自 curl_cffi 0.17.1(2026-12-12 实测入表)。
    {"browser_type": "chrome", "impersonate": "chrome151", "ver": "151.0.0.0",
     "sec_ch_ua": '"Chromium";v="151", "Not;A=Brand";v="8", "Google Chrome";v="151"',
     "sec_ch_ua_full_version_list": '"Chromium";v="151.0.0.0", "Not;A=Brand";v="8.0.0.0", "Google Chrome";v="151.0.0.0"'},
    {"browser_type": "chrome", "impersonate": "chrome152", "ver": "152.0.0.0",
     "sec_ch_ua": '"Chromium";v="152", "Not;A=Brand";v="8", "Google Chrome";v="152"',
     "sec_ch_ua_full_version_list": '"Chromium";v="152.0.0.0", "Not;A=Brand";v="8.0.0.0", "Google Chrome";v="152.0.0.0"'},
    {"browser_type": "chrome", "impersonate": "chrome154", "ver": "154.0.0.0",
     "sec_ch_ua": '"Chromium";v="154", "Not;A=Brand";v="8", "Google Chrome";v="154"',
     "sec_ch_ua_full_version_list": '"Chromium";v="154.0.0.0", "Not;A=Brand";v="8.0.0.0", "Google Chrome";v="154.0.0.0"'},
    # ── Firefox (Windows) ──
    # 2026-12-07 时家族只剩 133 独苗（135/144/147 全灭）;curl_cffi 0.17.1 带了
    # 153-160 新版本,2026-12-12 多出口实测:153/155/160 全活(154 全 403 进黑名单)。
    # 家族重新有候选可换,单条时期的「同指纹换出口」兜底不再是常态。
    {"browser_type": "firefox", "impersonate": "firefox133", "ver": "133.0"},
    {"browser_type": "firefox", "impersonate": "firefox153", "ver": "153.0"},
    {"browser_type": "firefox", "impersonate": "firefox155", "ver": "155.0"},
    {"browser_type": "firefox", "impersonate": "firefox160", "ver": "160.0"},
]

# curl_cffi 0.17.1 新增的 mac chrome(151/152_macos)不进表:本表 Chrome 专指
# Windows 形态(_gen_chrome 造 Win UA),Apple 身份由 mac_safari 家族覆盖。

# ── 源头闸口：整表过黑名单，之后主指纹与 fallback 都只从 FINGERPRINTS 出 ──
FINGERPRINTS: list[dict] = [e for e in _FINGERPRINTS if not impersonate_is_dead(e["impersonate"])]

# impersonate → 表项映射（TLS 旋转换 UA / client hints 用，见文件末尾两个函数）
_ALL_IMPERSONATES: dict[str, dict] = {e["impersonate"]: e for e in FINGERPRINTS}


def _family(browser_type: str) -> list[dict]:
    """按家族取活指纹子集。

    FINGERPRINTS 在加载期已滤过静态黑名单；这里再按**当前**黑名单滤一道 ——
    运行期封禁（fingerprint_bans）进来之后，抽取和换挡立刻绕开它，不用等重启。
    """
    return [
        e for e in FINGERPRINTS
        if e["browser_type"] == browser_type and not impersonate_is_dead(e["impersonate"])
    ]


def pick_impersonate(family: str, *, prefer: str = "") -> str:
    """按家族从统一指纹表挑一条活指纹；prefer 指定历史首选，活着就沿用。

    singleton 请求（支付链接 / 卡库支付 / 计划检查 / token 刷新 / 2FA /
    导出上传）以前把版本号写死在调用点 —— chrome110 今天活，CF 拉黑它之后
    这些链路一起死，得人肉改十几处。改走统一表后行为不变（prefer 活着就
    还是它），prefer 死了自动落到家族第一条活指纹，调用方一行不用动。

    家族整族死绝时退到全表第一条活指纹（总比拿空串建裸会话强）；
    全表死绝（所有家族被拉黑）直接抛错 —— 那是配置灾难，要炸得响。
    """
    pool = [e for e in _family(family) if not impersonate_is_dead(e["impersonate"])]
    if not pool:
        pool = [e for e in FINGERPRINTS if not impersonate_is_dead(e["impersonate"])]
    if not pool:
        raise RuntimeError(
            "统一指纹表为空 —— 所有家族指纹均被拉黑，"
            "请更新 regix/fingerprint/generator.py 的版本表"
        )
    if prefer and not impersonate_is_dead(prefer) and any(e["impersonate"] == prefer for e in pool):
        return prefer
    return pool[0]["impersonate"]

_MAC_SCREENS = [
    "1440x900",
    "1512x982",
    "1728x1117",
    "2560x1440",
    "1920x1080",
]

# ---------------------------------------------------------------------------
# iOS Safari（版本登记见顶部统一指纹表）
# ---------------------------------------------------------------------------
_IPHONE_SCREENS = [
    "390x844",   # iPhone 13 / 14
    "393x852",   # iPhone 14 Pro / 15
    "428x926",   # iPhone 13 Pro Max / 14 Plus
    "430x932",   # iPhone 14 Pro Max / 15 Plus
]

# ---------------------------------------------------------------------------
# Chrome (Windows)（版本登记见顶部统一指纹表）
# ---------------------------------------------------------------------------
_WIN_SCREENS = [
    "1920x1080",
    "1366x768",
    "2560x1440",
    "1536x864",
    "1440x900",
]

# ---------------------------------------------------------------------------
# Firefox (Windows)（版本登记见顶部统一指纹表）
# ---------------------------------------------------------------------------
# 国家 → 时区/语言画像（IP 地理联动优化）
# ---------------------------------------------------------------------------
_COUNTRY_PROFILES = {
    # 亚洲
    "JP": {
        "timezones": [("Asia/Tokyo", 1.0)],
        "languages": ["ja-JP", "ja", "en-US", "en", "zh-CN"],
    },
    "CN": {
        "timezones": [("Asia/Shanghai", 1.0)],
        "languages": ["zh-CN", "zh", "en-US", "en"],
    },
    "HK": {
        "timezones": [("Asia/Hong_Kong", 1.0)],
        "languages": ["zh-HK", "zh-CN", "zh", "en-US", "en"],
    },
    "TW": {
        "timezones": [("Asia/Taipei", 1.0)],
        "languages": ["zh-TW", "zh", "en-US", "en", "ja"],
    },
    "KR": {
        "timezones": [("Asia/Seoul", 1.0)],
        "languages": ["ko-KR", "ko", "en-US", "en", "ja"],
    },
    "SG": {
        "timezones": [("Asia/Singapore", 1.0)],
        "languages": ["zh-CN", "zh", "en-US", "en", "ms-MY", "ms"],
    },
    "MY": {
        "timezones": [("Asia/Kuala_Lumpur", 1.0)],
        "languages": ["ms-MY", "ms", "zh-CN", "zh", "en-US", "en"],
    },
    "TH": {
        "timezones": [("Asia/Bangkok", 1.0)],
        "languages": ["th-TH", "th", "en-US", "en"],
    },
    "VN": {
        "timezones": [("Asia/Ho_Chi_Minh", 1.0)],
        "languages": ["vi-VN", "vi", "en-US", "en"],
    },
    "IN": {
        "timezones": [("Asia/Kolkata", 1.0)],
        "languages": ["en-IN", "en-US", "en", "hi-IN", "hi"],
    },
    "ID": {
        "timezones": [("Asia/Jakarta", 1.0)],
        "languages": ["id-ID", "id", "en-US", "en"],
    },
    "PH": {
        "timezones": [("Asia/Manila", 1.0)],
        "languages": ["en-US", "en", "tl-PH", "tl"],
    },
    "PK": {
        "timezones": [("Asia/Karachi", 1.0)],
        "languages": ["en-US", "en", "ur-PK", "ur"],
    },
    "BD": {
        "timezones": [("Asia/Dhaka", 1.0)],
        "languages": ["bn-BD", "bn", "en-US", "en"],
    },
    "IL": {
        "timezones": [("Asia/Jerusalem", 1.0)],
        "languages": ["he-IL", "he", "en-US", "en", "ar"],
    },
    "TR": {
        "timezones": [("Europe/Istanbul", 1.0)],
        "languages": ["tr-TR", "tr", "en-US", "en"],
    },
    "SA": {
        "timezones": [("Asia/Riyadh", 1.0)],
        "languages": ["ar-SA", "ar", "en-US", "en"],
    },
    "AE": {
        "timezones": [("Asia/Dubai", 1.0)],
        "languages": ["ar-AE", "ar", "en-US", "en"],
    },
    # 北美
    "US": {
        "timezones": [
            ("America/New_York", 0.4),      # 东部（数据中心多）
            ("America/Los_Angeles", 0.3),   # 西部
            ("America/Chicago", 0.2),       # 中部
            ("America/Denver", 0.1),        # 山地
        ],
        "languages": ["en-US", "en", "es-US", "es", "zh-CN"],
    },
    "CA": {
        "timezones": [
            ("America/Toronto", 0.6),       # 东部（安大略）
            ("America/Vancouver", 0.3),     # 西部（BC）
            ("America/Edmonton", 0.1),      # 山地（阿尔伯塔）
        ],
        "languages": ["en-CA", "en-US", "en", "fr-CA", "fr"],
    },
    "MX": {
        "timezones": [("America/Mexico_City", 1.0)],
        "languages": ["es-MX", "es", "en-US", "en"],
    },
    # 南美
    "BR": {
        "timezones": [
            ("America/Sao_Paulo", 0.7),
            ("America/Manaus", 0.2),
            ("America/Fortaleza", 0.1),
        ],
        "languages": ["pt-BR", "pt", "en-US", "en", "es"],
    },
    "AR": {
        "timezones": [("America/Argentina/Buenos_Aires", 1.0)],
        "languages": ["es-AR", "es", "en-US", "en"],
    },
    "CL": {
        "timezones": [("America/Santiago", 1.0)],
        "languages": ["es-CL", "es", "en-US", "en"],
    },
    "CO": {
        "timezones": [("America/Bogota", 1.0)],
        "languages": ["es-CO", "es", "en-US", "en"],
    },
    # 欧洲
    "GB": {
        "timezones": [("Europe/London", 1.0)],
        "languages": ["en-GB", "en-US", "en", "fr", "de"],
    },
    "DE": {
        "timezones": [("Europe/Berlin", 1.0)],
        "languages": ["de-DE", "de", "en-US", "en", "fr"],
    },
    "FR": {
        "timezones": [("Europe/Paris", 1.0)],
        "languages": ["fr-FR", "fr", "en-US", "en", "de"],
    },
    "IT": {
        "timezones": [("Europe/Rome", 1.0)],
        "languages": ["it-IT", "it", "en-US", "en", "fr"],
    },
    "ES": {
        "timezones": [("Europe/Madrid", 1.0)],
        "languages": ["es-ES", "es", "en-US", "en", "fr"],
    },
    "NL": {
        "timezones": [("Europe/Amsterdam", 1.0)],
        "languages": ["nl-NL", "nl", "en-US", "en", "de"],
    },
    "BE": {
        "timezones": [("Europe/Brussels", 1.0)],
        "languages": ["nl-BE", "fr-BE", "nl", "fr", "en-US", "en"],
    },
    "CH": {
        "timezones": [("Europe/Zurich", 1.0)],
        "languages": ["de-CH", "fr-CH", "de", "fr", "it", "en-US", "en"],
    },
    "SE": {
        "timezones": [("Europe/Stockholm", 1.0)],
        "languages": ["sv-SE", "sv", "en-US", "en"],
    },
    "NO": {
        "timezones": [("Europe/Oslo", 1.0)],
        "languages": ["nb-NO", "nb", "en-US", "en"],
    },
    "DK": {
        "timezones": [("Europe/Copenhagen", 1.0)],
        "languages": ["da-DK", "da", "en-US", "en"],
    },
    "FI": {
        "timezones": [("Europe/Helsinki", 1.0)],
        "languages": ["fi-FI", "fi", "sv", "en-US", "en"],
    },
    "PL": {
        "timezones": [("Europe/Warsaw", 1.0)],
        "languages": ["pl-PL", "pl", "en-US", "en"],
    },
    "RU": {
        "timezones": [
            ("Europe/Moscow", 0.7),         # 莫斯科（MSK，主要数据中心）
            ("Asia/Yekaterinburg", 0.15),   # 叶卡捷琳堡（+5）
            ("Asia/Novosibirsk", 0.15),     # 新西伯利亚（+7）
        ],
        "languages": ["ru-RU", "ru", "en-US", "en"],
    },
    "UA": {
        "timezones": [("Europe/Kiev", 1.0)],
        "languages": ["uk-UA", "uk", "ru", "en-US", "en"],
    },
    "CZ": {
        "timezones": [("Europe/Prague", 1.0)],
        "languages": ["cs-CZ", "cs", "en-US", "en", "de"],
    },
    "AT": {
        "timezones": [("Europe/Vienna", 1.0)],
        "languages": ["de-AT", "de", "en-US", "en"],
    },
    "GR": {
        "timezones": [("Europe/Athens", 1.0)],
        "languages": ["el-GR", "el", "en-US", "en"],
    },
    "PT": {
        "timezones": [("Europe/Lisbon", 1.0)],
        "languages": ["pt-PT", "pt", "en-US", "en", "es"],
    },
    # 大洋洲
    "AU": {
        "timezones": [
            ("Australia/Sydney", 0.5),      # 悉尼（NSW，数据中心多）
            ("Australia/Melbourne", 0.3),   # 墨尔本（VIC）
            ("Australia/Brisbane", 0.2),    # 布里斯班（QLD）
        ],
        "languages": ["en-AU", "en-US", "en", "zh-CN", "zh"],
    },
    "NZ": {
        "timezones": [("Pacific/Auckland", 1.0)],
        "languages": ["en-NZ", "en-US", "en"],
    },
    # 非洲
    "ZA": {
        "timezones": [("Africa/Johannesburg", 1.0)],
        "languages": ["en-ZA", "en-US", "en", "af"],
    },
    "EG": {
        "timezones": [("Africa/Cairo", 1.0)],
        "languages": ["ar-EG", "ar", "en-US", "en"],
    },
    "NG": {
        "timezones": [("Africa/Lagos", 1.0)],
        "languages": ["en-NG", "en-US", "en"],
    },
    "KE": {
        "timezones": [("Africa/Nairobi", 1.0)],
        "languages": ["sw-KE", "sw", "en-US", "en"],
    },
}

# 兜底策略（未知国家）
_DEFAULT_COUNTRY_PROFILE = {
    "timezones": [("UTC", 1.0)],
    "languages": ["en-US", "en"],
}

# ---------------------------------------------------------------------------
# 共享（旧的固定语言列表，保留兼容性）
# ---------------------------------------------------------------------------
_LANGUAGES = [
    ("en-US", "en-US,en;q=0.9"),
    ("en-US", "en-US,en;q=0.9,zh-CN;q=0.8,zh;q=0.7"),
    ("en-GB", "en-GB,en;q=0.9,en-US;q=0.8"),
    ("en-US", "en-US,en;q=0.9,ja;q=0.8"),
]

_BROWSER_WEIGHTS = [
    # 家族抽取权重（意图配比）。黑名单可能把某家族整族滤空 —— 加载期把空
    # 家族从可抽取集合里剔除并留日志，别让每次登录都炸 IndexError。
    #
    # firefox 只降到 10 而不是砍掉：它目前仅 firefox133 一条活（2026-12-07
    # 实测，135/144/147 全灭、curl_cffi 泛型 firefox 也是死 147 TLS），单候选
    # 意味着家族内无可换指纹 —— 但它是 chrome/safari 之外唯一的第三引擎逃生
    # 门（CF 杀指纹是一波一波的，别在它瘦的时候把门拆了）。133 哪天死了走
    # 黑名单 → 家族自动剔除的路径，一行代码都不用改。
    ("mac_safari", 35),
    ("ios_safari", 15),
    ("chrome",     40),
    ("firefox",    10),
]
for _bt, _ in _BROWSER_WEIGHTS:
    if not _family(_bt):
        _logger.warning("[fingerprint] %s 家族经黑名单过滤后已无活指纹，不参与抽取", _bt)

_BROWSER_TYPES = [t for t, _ in _BROWSER_WEIGHTS if _family(t)]
_WEIGHTS = [w for t, w in _BROWSER_WEIGHTS if _family(t)]


# ---------------------------------------------------------------------------
# 硬件 / navigator 一致性画像（按浏览器家族绑定）
#
# 关键点：navigator.platform / vendor / deviceMemory 在不同引擎行为不同——
#   - vendor:       Safari/iOS="Apple Computer, Inc."，Chrome="Google Inc."，
#                   Firefox=""（空串，不是 undefined）
#   - deviceMemory: 仅 Chromium 暴露且 spec 封顶 8；Safari/Firefox 为 None(undefined)
#   - platform:     mac_safari=MacIntel, ios_safari=iPhone, chrome/firefox=Win32
#   - maxTouchPoints: 只有 iOS 触摸屏=5，其余=0
#   - devicePixelRatio: Retina=2.0/3.0，Windows 常见 1.0/1.25/1.5
# 这些值在一次注册内必须**固定**（真实浏览器同会话不会变），故在
# generate_fingerprint() 里用同一个 RNG 一次性定死，写进指纹 dict。
# ---------------------------------------------------------------------------
_HARDWARE_PROFILES = {
    "mac_safari": {
        "navigator_platform": "MacIntel",
        "navigator_vendor": "Apple Computer, Inc.",
        "hardware_concurrency": [8, 10, 12, 16],
        "device_memory": [None],          # Safari 不暴露 deviceMemory
        "max_touch_points": [0],
        "device_pixel_ratio": [2.0],      # Retina 必定 2.0
    },
    "ios_safari": {
        "navigator_platform": "iPhone",
        "navigator_vendor": "Apple Computer, Inc.",
        "hardware_concurrency": [4, 6],   # A15/A16/A17
        "device_memory": [None],          # iOS Safari 不暴露
        "max_touch_points": [5],          # 触摸屏
        "device_pixel_ratio": [2.0, 3.0],
    },
    "chrome": {
        "navigator_platform": "Win32",
        "navigator_vendor": "Google Inc.",
        "hardware_concurrency": [4, 6, 8, 12, 16, 24],
        "device_memory": [4, 8],          # spec 封顶 8
        "max_touch_points": [0],
        "device_pixel_ratio": [1.0, 1.25, 1.5],
    },
    "firefox": {
        "navigator_platform": "Win32",
        "navigator_vendor": "",           # Firefox navigator.vendor 为空串
        "hardware_concurrency": [4, 6, 8, 12, 16],
        "device_memory": [None],          # Firefox 不暴露 deviceMemory
        "max_touch_points": [0],
        "device_pixel_ratio": [1.0, 1.5],
    },
}


def _apply_hardware(fp: dict, r: random.Random) -> None:
    """按 browser_type 从画像池抽一套一致的硬件参数写进指纹 dict。"""
    prof = _HARDWARE_PROFILES.get(fp["browser_type"], _HARDWARE_PROFILES["chrome"])
    fp["navigator_platform"] = prof["navigator_platform"]
    fp["navigator_vendor"] = prof["navigator_vendor"]
    fp["hardware_concurrency"] = r.choice(prof["hardware_concurrency"])
    fp["device_memory"] = r.choice(prof["device_memory"])
    fp["max_touch_points"] = r.choice(prof["max_touch_points"])
    fp["device_pixel_ratio"] = r.choice(prof["device_pixel_ratio"])


# ---------------------------------------------------------------------------
# 指纹生成
# ---------------------------------------------------------------------------

def _gen_mac_safari(r: random.Random) -> dict:
    pool = _family("mac_safari")
    safari = r.choice(pool)
    macos_ver = r.choice(safari["os_versions"])
    others = [e["impersonate"] for e in pool if e["impersonate"] != safari["impersonate"]]
    return {
        "browser_type": "mac_safari",
        "impersonate": safari["impersonate"],
        "fallback_impersonates": [safari["impersonate"]] + r.sample(others, min(2, len(others))),
        "user_agent": (
            f"Mozilla/5.0 (Macintosh; Intel Mac OS X {macos_ver}) "
            f"AppleWebKit/{safari['webkit_ver']} (KHTML, like Gecko) "
            f"Version/{safari['ver']} Safari/{safari['webkit_ver']}"
        ),
        "sec_ch_ua": "",
        "sec_ch_ua_platform": "",
        "sec_ch_ua_mobile": "",
        "screen": r.choice(_MAC_SCREENS),
    }


def _gen_ios_safari(r: random.Random) -> dict:
    pool = _family("ios_safari")
    safari = r.choice(pool)
    ios_ver = r.choice(safari["os_versions"])
    others = [e["impersonate"] for e in pool if e["impersonate"] != safari["impersonate"]]
    fallbacks = [safari["impersonate"]] + others
    return {
        "browser_type": "ios_safari",
        "impersonate": safari["impersonate"],
        "fallback_impersonates": fallbacks,
        "user_agent": (
            f"Mozilla/5.0 (iPhone; CPU iPhone OS {ios_ver} like Mac OS X) "
            f"AppleWebKit/{safari['webkit_ver']} (KHTML, like Gecko) "
            f"Version/{safari['ver']} Mobile/15E148 Safari/604.1"
        ),
        "sec_ch_ua": "",
        "sec_ch_ua_platform": "",
        "sec_ch_ua_mobile": "",
        "screen": r.choice(_IPHONE_SCREENS),
    }


def _gen_chrome(r: random.Random) -> dict:
    pool = _family("chrome")
    chrome = r.choice(pool)
    others = [e["impersonate"] for e in pool if e["impersonate"] != chrome["impersonate"]]
    # sec-ch-ua 直接用预存值（品牌顺序随版本变化，不能自己拼）
    sec_ch_ua = chrome["sec_ch_ua"]
    sec_ch_ua_full_version_list = chrome.get("sec_ch_ua_full_version_list", "")
    # Windows 10 22H2(19045) / Windows 11 (UA 里说 10.0 但 CH 可报 15)
    win_platform_versions = ["10.0.19045", "15.0.0"]
    platform_version = r.choice(win_platform_versions)

    return {
        "browser_type": "chrome",
        "impersonate": chrome["impersonate"],
        "fallback_impersonates": [chrome["impersonate"]] + r.sample(others, min(2, len(others))),
        "user_agent": (
            f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            f"AppleWebKit/537.36 (KHTML, like Gecko) "
            f"Chrome/{chrome['ver']} Safari/537.36"
        ),
        "sec_ch_ua": sec_ch_ua,
        "sec_ch_ua_platform": '"Windows"',
        "sec_ch_ua_mobile": "?0",
        "sec_ch_ua_full_version_list": sec_ch_ua_full_version_list,
        "sec_ch_ua_arch": '"x86"',
        "sec_ch_ua_bitness": '"64"',
        "sec_ch_ua_model": '""',
        "sec_ch_ua_platform_version": f'"{platform_version}"',
        "screen": r.choice(_WIN_SCREENS),
    }


def _gen_firefox(r: random.Random) -> dict:
    pool = _family("firefox")
    ff = r.choice(pool)
    others = [e["impersonate"] for e in pool if e["impersonate"] != ff["impersonate"]]
    fallbacks = [ff["impersonate"]] + others
    return {
        "browser_type": "firefox",
        "impersonate": ff["impersonate"],
        "fallback_impersonates": fallbacks,
        "user_agent": (
            f"Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:{ff['ver']}) "
            f"Gecko/20100101 Firefox/{ff['ver']}"
        ),
        "sec_ch_ua": "",
        "sec_ch_ua_platform": "",
        "sec_ch_ua_mobile": "",
        "screen": r.choice(_WIN_SCREENS),
    }


_GENERATORS = {
    "mac_safari": _gen_mac_safari,
    "ios_safari": _gen_ios_safari,
    "chrome": _gen_chrome,
    "firefox": _gen_firefox,
}


def generate_fingerprint(rng: random.Random | None = None, country_code: str = "") -> dict:
    """生成一套一致的浏览器指纹。

    参数:
        rng: 随机数生成器（传入可保证会话内一致性）
        country_code: IP 地理国家码（如 JP/US/DE），用于时区/语言联动优化

    返回 dict:
        browser_type: str     — 浏览器家族
        impersonate: str      — curl_cffi TLS 指纹名
        fallback_impersonates: list[str] — 同家族回退 impersonate 列表
        user_agent: str       — 完整 UA 字符串
        sec_ch_ua: str        — Client Hints（仅 Chrome 非空）
        sec_ch_ua_platform: str
        sec_ch_ua_mobile: str
        sec_ch_ua_full_version_list: str — 完整版本号列表（仅 Chrome）
        sec_ch_ua_arch: str              — CPU 架构（仅 Chrome）
        sec_ch_ua_bitness: str           — 位数（仅 Chrome）
        sec_ch_ua_model: str             — 设备型号（仅 Chrome，桌面为空串）
        sec_ch_ua_platform_version: str  — OS 版本号（仅 Chrome）
        screen: str           — 屏幕分辨率 (WxH)
        lang: str             — 主语言
        lang_full: str        — 完整 Accept-Language
        timezone: str         — IANA 时区名（如 Asia/Tokyo）
        navigator_platform: str  — navigator.platform（MacIntel/iPhone/Win32）
        navigator_vendor: str    — navigator.vendor（按引擎；Firefox 为空串）
        hardware_concurrency: int — CPU 逻辑核心数
        device_memory: int|None   — navigator.deviceMemory（仅 Chromium 有值）
        max_touch_points: int     — navigator.maxTouchPoints（iOS=5）
        device_pixel_ratio: float — window.devicePixelRatio
    """
    r = rng or random
    # 家族在调用时实时算(2026-12-12 修复):_BROWSER_TYPES 是模块加载时的
    # 快照 —— firefox133 运行期被封后快照过期,抽到 firefox 就
    # random.choice(空池) 崩,注册链直接炸(实网 2 个号这么失败的)。
    alive = [(t, w) for t, w in _BROWSER_WEIGHTS if _family(t)]
    if not alive:
        raise RuntimeError(
            "没有活的浏览器指纹家族 —— 全部被拉黑,"
            "请更新 regix/fingerprint/generator.py 的版本表"
        )
    browser_type = r.choices(
        [t for t, _ in alive], weights=[w for _, w in alive], k=1
    )[0]
    fp = _GENERATORS[browser_type](r)

    # IP 地理联动：按国家码选择时区/语言
    country_code = (country_code or "").strip().upper()
    profile = _COUNTRY_PROFILES.get(country_code, _DEFAULT_COUNTRY_PROFILE)

    # 加权随机选择时区
    tz_choices = profile["timezones"]
    tz_list = [tz for tz, _ in tz_choices]
    tz_weights = [w for _, w in tz_choices]
    timezone = r.choices(tz_list, weights=tz_weights, k=1)[0]

    # 多语言优化：从池中随机选 3~5 个，保证第一语言是主语言
    lang_pool = profile["languages"].copy()
    # 目标 3~5 个语言；语言池不足 3 个时按池长度取（避免 randint 下界>上界）
    lo = min(3, len(lang_pool))
    hi = min(5, len(lang_pool))
    num_langs = r.randint(lo, hi)
    primary_lang = lang_pool[0]  # 主语言固定第一位
    other_langs = lang_pool[1:]
    r.shuffle(other_langs)  # 其他语言随机打乱
    selected = [primary_lang] + other_langs[:num_langs - 1]

    # 构建 Accept-Language header（带 q 值权重递减）
    # 真实浏览器格式：主语言无 q，第一个副语言 q=0.9，之后 0.8/0.7…
    lang_parts = []
    for i, lang in enumerate(selected):
        if i == 0:
            lang_parts.append(lang)
        else:
            q = round(1.0 - i * 0.1, 1)  # i=1→0.9, i=2→0.8, ...
            lang_parts.append(f"{lang};q={q}")
    lang_full = ",".join(lang_parts)

    fp["lang"] = primary_lang
    fp["lang_full"] = lang_full
    fp["timezone"] = timezone
    _apply_hardware(fp, r)

    # 非 Chrome 家族补齐空值键（保证调用方统一取值不报 KeyError）
    if browser_type != "chrome":
        fp.setdefault("sec_ch_ua_full_version_list", "")
        fp.setdefault("sec_ch_ua_arch", "")
        fp.setdefault("sec_ch_ua_bitness", "")
        fp.setdefault("sec_ch_ua_model", "")
        fp.setdefault("sec_ch_ua_platform_version", "")

    return fp


# ---------------------------------------------------------------------------
# impersonate → UA 映射（TLS 旋转用）
# 表项结构见顶部统一指纹表；_ALL_IMPERSONATES 在那里构建。
# ---------------------------------------------------------------------------


def fingerprint_for_impersonate(impersonate: str, current_fp: dict) -> dict:
    """把指纹里**随 impersonate 版本变化**的字段同步到新版本，其余原样保留。

    TLS 旋转（_rotate_impersonate_session）换 impersonate 时，光换 UA 是不够的：
    _common_headers / _navigation_headers 的 sec-ch-ua* 全从指纹取，不同步就会出现
    「UA 说 Chrome/136、sec-ch-ua 说 v=146」，连 not_a_brand 都对不上
    （136:"Not.A/Brand";v="99" / 142:"Not/A)Brand";v="8" / 146:"Not?A_Brand";v="99"），
    是 CF 一抓一个准的自相矛盾特征。

    只动版本相关字段（sec_ch_ua / full_version_list / user_agent），
    屏幕、语言、时区、硬件等会话级属性保持不变 —— 那些跟浏览器版本无关，
    换了反而破坏"同一台机器"的一致性。

    未知 impersonate 或非 Chrome 家族：Safari/Firefox 本就不发 client hints
    （sec_ch_ua 为空串），无需同步，原样返回副本。
    """
    entry = _ALL_IMPERSONATES.get(impersonate)
    fp = dict(current_fp or {})
    if not entry:
        return fp

    t = entry["browser_type"]
    fp["impersonate"] = impersonate
    fp["browser_type"] = t
    fp["user_agent"] = ua_for_impersonate(impersonate, fp.get("user_agent", ""))

    if t == "chrome":
        fp["sec_ch_ua"] = entry["sec_ch_ua"]
        fp["sec_ch_ua_full_version_list"] = entry.get("sec_ch_ua_full_version_list", "")
        # platform/mobile/arch/bitness/model/platform_version 只跟设备走，
        # 不随 Chrome 版本变，沿用原指纹即可（缺失时给桌面 Windows 默认值）
        fp.setdefault("sec_ch_ua_platform", '"Windows"')
        fp.setdefault("sec_ch_ua_mobile", "?0")
        fp.setdefault("sec_ch_ua_arch", '"x86"')
        fp.setdefault("sec_ch_ua_bitness", '"64"')
        fp.setdefault("sec_ch_ua_model", '""')
        fp.setdefault("sec_ch_ua_platform_version", '"10.0.19045"')
    else:
        # 非 Chromium：一个 client hint 都不发（真实浏览器行为）
        fp["sec_ch_ua"] = ""
        fp["sec_ch_ua_platform"] = ""
        fp["sec_ch_ua_mobile"] = ""
        fp["sec_ch_ua_full_version_list"] = ""
        fp["sec_ch_ua_arch"] = ""
        fp["sec_ch_ua_bitness"] = ""
        fp["sec_ch_ua_model"] = ""
        fp["sec_ch_ua_platform_version"] = ""
    return fp


def ua_for_impersonate(impersonate: str, current_ua: str) -> str:
    """根据 impersonate 名生成匹配的 UA。"""
    entry = _ALL_IMPERSONATES.get(impersonate)
    if not entry:
        return current_ua

    t = entry["browser_type"]

    if t == "mac_safari":
        macos_ver = random.choice(entry["os_versions"])
        return (
            f"Mozilla/5.0 (Macintosh; Intel Mac OS X {macos_ver}) "
            f"AppleWebKit/{entry['webkit_ver']} (KHTML, like Gecko) "
            f"Version/{entry['ver']} Safari/{entry['webkit_ver']}"
        )
    elif t == "ios_safari":
        ios_ver = random.choice(entry["os_versions"])
        return (
            f"Mozilla/5.0 (iPhone; CPU iPhone OS {ios_ver} like Mac OS X) "
            f"AppleWebKit/{entry['webkit_ver']} (KHTML, like Gecko) "
            f"Version/{entry['ver']} Mobile/15E148 Safari/604.1"
        )
    elif t == "chrome":
        return (
            f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            f"AppleWebKit/537.36 (KHTML, like Gecko) "
            f"Chrome/{entry['ver']} Safari/537.36"
        )
    elif t == "firefox":
        return (
            f"Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:{entry['ver']}) "
            f"Gecko/20100101 Firefox/{entry['ver']}"
        )
    return current_ua
