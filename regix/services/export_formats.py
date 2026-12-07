"""批量导出格式注册表。

**以后要加导出格式，只改这一个文件**：往 `FORMATS` 里加一条就行。
后端路由、前端下拉框都是照着这张表自动长出来的，一行都不用动。

两种 mode：
  - `text`     一行一条记录，前端弹窗预览 + 复制 + 下载（`render` 逐行）
  - `download` 整份文档，前端拿到直接下载、不弹预览（`render_all` 返回 bytes）

约定（主人定的）：
- **不跳行**。勾了几个号就出几行，字段为空就留空，
  分隔符照样保留（`邮箱----`），方便主人自己在文本里对齐、补齐。
- 行序 = 「注册结果」表格里的顺序（created_at 倒序），好核对。

注：`cpa_json` / `sub2api_json` 文件导出（`mode="download"`）：
  - `cpa_json`：单号导出 `{email}.json`（CPA 8 字段格式），多号自动打包为 `cpa_json.zip`；
  - `sub2api_json`：导出 `sub2api-data` v1 格式 JSON，直供 Sub2API 导入。
  - ⚠️ 库里存的 access_token 是注册流程末尾覆盖成的 **ChatGPT 网页 NextAuth 风格**，
    CPA / Sub2API 调上游不认（401 invalidated oauth token）。导出前必须先用
    refresh_token 换成 Codex 风格 token —— 和自动推送（`exporter.run_exports`）同一条
    链路：刷新后把**轮换出的新 refresh_token 立刻落库**（旧 RT 当场作废）。
    刷不出来的号跳过并在响应 `skipped` 里说明，不再拿网页风格 token 凑数。
"""
from __future__ import annotations

import io
import json
import logging
import re
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Optional

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ExportFormat:
    id: str                                       # 前端 command 用的唯一标识
    label: str                                    # 下拉菜单里显示的名字
    filename: str                                 # 下载的文件名
    mode: str = "text"                            # "text" | "download"
    mime: str = "text/plain; charset=utf-8"
    render: Optional[Callable[[dict], str]] = None          # mode=text：一行记录 -> 一行文本
    render_all: Optional[Callable[[list], bytes]] = None    # mode=download：整批 -> 文件字节
    note: str = ""                                # 下拉菜单里的灰色小字说明


def _s(row: dict, key: str) -> str:
    """取字段并转成干净字符串（None / 非 str 都兜住）。"""
    v = row.get(key)
    if v is None:
        return ""
    return str(v).strip()


# ──────────────────────── 注册表 ────────────────────────


FORMATS: list[ExportFormat] = [
    ExportFormat(
        id="at",
        label="access_token",
        filename="AT.txt",
        render=lambda r: _s(r, "access_token"),
    ),
    ExportFormat(
        id="email_pw",
        label="邮箱----密码",
        filename="账号密码.txt",
        render=lambda r: f'{_s(r, "email")}----{_s(r, "password")}',
    ),
    # 2FA secret 只在绑定那一刻下发一次、服务端取不回，丢了这个号就永久锁死，
    # 所以必须有能把它带出去的导出格式。没绑 2FA 的号照约定留空、分隔符保留。
    ExportFormat(
        id="email_pw_2fa",
        label="邮箱----密码----2FA",
        filename="账号密码2FA.txt",
        render=lambda r: (
            f'{_s(r, "email")}----{_s(r, "password")}----{_s(r, "totp_secret")}'
        ),
        note="secret 仅下发一次，取不回，务必留存",
    ),
    # 比上面那条多一段中转取件链接。
    # ⚠️ relay_url 不在 registered 表里，是 db.list_registered_full /
    #    list_registered_by_emails 从号池表（outlook_accounts）LEFT JOIN 带出来的。
    #    所以：① 只有 icloud_relay 这类「一号一条取件链接」的号有值；
    #          ② 号池那行被删掉了就是空 —— 照约定留空、分隔符保留，不跳行。
    #    链接里嵌着 token，等于这个邮箱的收件权限，导出来的文件请当密码保管。
    ExportFormat(
        id="email_pw_2fa_relay",
        label="邮箱----密码----2FA----取件url",
        filename="账号密码2FA取件url.txt",
        render=lambda r: (
            f'{_s(r, "email")}----{_s(r, "password")}----'
            f'{_s(r, "totp_secret")}----{_s(r, "relay_url")}'
        ),
        note="取件链接含 token，等同收件权限，妥善保管",
    ),
    # 直供 chatgpt2api 的「导入 Access Token」。chatgpt2api 那边解析
    # 「access_token----代理」，带代理的账号走账号级代理（优先级最高）。
    # 为什么要带代理：注册时用哪个 IP，就让这个号在 chatgpt2api 里也用哪个 IP ——
    # 注册和使用 IP 不一致本身就可能被 OpenAI 的风控盯上。
    # 没配代理的号留空（照约定"不跳行、分隔符保留"）。
    ExportFormat(
        id="at_proxy",
        label="access_token----代理",
        filename="AT_代理.txt",
        render=lambda r: f'{_s(r, "access_token")}----{_s(r, "proxy")}',
        note="直供 chatgpt2api 导入，让注册与使用同一个 IP",
    ),
    # /api/auth/session 的完整响应 JSON 原文，**一行一个账号**。
    #
    # 为什么单独导一份：这个 JSON 里同时有 accessToken / sessionToken /
    # expires / user.id / user.groups 等 —— 比拆开的几列信息全，
    # 拿去做账号归档、批量分析、或者喂给别的工具都方便。
    #
    # ⚠️ 它是**紧凑单行 JSON**（存的时候就是紧凑格式），所以一行一个不会串行，
    #    可以直接按行 split 解析。
    # ⚠️ 含 accessToken / sessionToken —— 等同凭证全集，文件请当密码保管。
    ExportFormat(
        id="session_json",
        label="原始 session JSON（一行一个）",
        filename="session_json.txt",
        render=lambda r: _s(r, "session_json"),
        note="session 接口完整响应，含 token 与 expires，务必妥善保管",
    ),
    ExportFormat(
        id="cpa_json",
        label="CPA JSON",
        filename="cpa_json.zip",
        mode="download",
        mime="application/json; charset=utf-8",
        render_all=lambda rows: render_cpa_download(rows)[0],
        note="导出前自动用 refresh_token 换 Codex token（新 RT 落库），单号 .json / 多号 .zip，直供 CLIProxyAPI 导入",
    ),
    ExportFormat(
        id="sub2api_json",
        label="Sub2API JSON",
        filename="sub2api_data.json",
        mode="download",
        mime="application/json; charset=utf-8",
        render_all=lambda rows: render_sub2api_download(rows)[0],
        note="导出前自动用 refresh_token 换 Codex token（新 RT 落库），sub2api-data v1 格式，直供 Sub2API 导入",
    ),
]


def _safe_filename_stem(email: str, idx: int) -> str:
    stem = re.sub(r"[^A-Za-z0-9._@+-]+", "_", str(email or "").strip())
    return stem or f"account_{idx}"


def _refresh_rows_to_codex(rows: list) -> tuple[list[dict], list[dict]]:
    """把库存行刷成 Codex 风格 token，返回 (可用行, 跳过明细)。

    库存的 access_token 不能直接给 CPA / Sub2API：注册流程末尾会被覆盖成
    网页风格，且随时可能已被上游吊销。这里统一走 `token_ops.
    refresh_and_store_tokens`（带号上挂的代理）拿现发的 token，轮换出的新 RT
    **立刻落库**（旧 RT 当场作废，不落库号就废了）。

    刷新失败 / 缺 RT 的号跳过并在 skipped 里说明原因 —— 拿库存 token 凑数
    只会把 401 转嫁给面板。没有「库存 AT 看起来还新鲜就用它」的兜底：web 风
    格和 Codex 风格的 AT 在 claim 层面无法可靠区分（aud / client_id / scp 都
    一样），唯一能保证可用的是刷新端点现发的那张。
    """
    from regix.services.token_ops import refresh_and_store_tokens

    ready: list[dict] = []
    skipped: list[dict] = []
    for idx, row in enumerate(rows or [], start=1):
        if not isinstance(row, dict):
            skipped.append({"email": "", "reason": f"第 {idx} 行数据异常"})
            continue
        email = _s(row, "email") or f"account_{idx}"
        rt = _s(row, "refresh_token")

        if not rt:
            skipped.append({
                "email": email,
                "reason": "缺 refresh_token，无法刷新 Codex token（请先重登该账号）",
            })
            continue

        # get_registered / list_registered 都暴露顶层 proxy（2026-12-07 统一）
        proxy = _s(row, "proxy")
        try:
            fresh = refresh_and_store_tokens(email, rt, proxy=proxy)
        except Exception as exc:
            skipped.append({"email": email, "reason": f"Codex token 刷新失败: {exc}"})
            continue

        ready.append({
            **row,
            "access_token": fresh["access_token"],
            "refresh_token": fresh["refresh_token"],
            "id_token": fresh["id_token"] or _s(row, "id_token"),
        })
    return ready, skipped


def _skip_reason_summary(skipped: list[dict], limit: int = 3) -> str:
    shown = "; ".join(f"{s.get('email') or '?'}: {s.get('reason')}" for s in skipped[:limit])
    extra = f"（另有 {len(skipped) - limit} 个）" if len(skipped) > limit else ""
    return shown + extra


def render_cpa_download(rows: list[dict]) -> tuple[bytes, str, str, int, list[dict]]:
    """Build CPA auth JSON file (1 account) or ZIP archive (2+ accounts).

    返回 (bytes, filename, mime, count, skipped)。导出前先把行刷成 Codex 风格
    token（见 `_refresh_rows_to_codex`），刷不动的号进 skipped。
    """
    from regix.services.exporter import build_cpa_token_json

    ready, skipped = _refresh_rows_to_codex(rows)

    items: list[tuple[str, dict]] = []
    for idx, row in enumerate(ready, start=1):
        try:
            payload = build_cpa_token_json(row)
        except RuntimeError as exc:
            skipped.append({"email": _s(row, "email") or f"account_{idx}", "reason": str(exc)})
            continue
        email = _s(row, "email") or f"account_{idx}"
        items.append((email, payload))

    if not items:
        raise ValueError(
            "没有可导出的账号（导出前需用 refresh_token 刷成 Codex token）: "
            + _skip_reason_summary(skipped)
        )

    if len(items) == 1:
        email, payload = items[0]
        blob = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        return blob, f"{_safe_filename_stem(email, 1)}.json", "application/json; charset=utf-8", 1, skipped

    buf = io.BytesIO()
    used_names: dict[str, int] = {}
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for idx, (email, payload) in enumerate(items, start=1):
            stem = _safe_filename_stem(email, idx)
            count = used_names.get(stem, 0) + 1
            used_names[stem] = count
            name = f"{stem}.json" if count == 1 else f"{stem}_{count}.json"
            zf.writestr(name, json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"))
    return buf.getvalue(), "cpa_json.zip", "application/zip", len(items), skipped


def render_sub2api_download(rows: list[dict]) -> tuple[bytes, str, str, int, list[dict]]:
    """Build Sub2API ``sub2api-data`` v1 JSON payload for one or more accounts.

    返回 (bytes, filename, mime, count, skipped)。导出前先把行刷成 Codex 风格
    token（见 `_refresh_rows_to_codex`），刷不动的号进 skipped。
    """
    from regix.services.exporter import _parse_group_ids, build_sub2api_payload
    from regix.storage import facade as db

    ready, skipped = _refresh_rows_to_codex(rows)

    try:
        sub2_cfg = db.get_export_internal_config().get("sub2api") or {}
        group_ids = _parse_group_ids(sub2_cfg.get("sub2api_group_ids"))
    except Exception:
        group_ids = [2]

    accounts: list[dict] = []
    for row in ready:
        try:
            item = build_sub2api_payload(row, group_ids)
        except RuntimeError as exc:
            skipped.append({"email": _s(row, "email") or "?", "reason": str(exc)})
            continue
        creds = item.get("credentials")
        if isinstance(creds, dict):
            creds.setdefault("token_type", "Bearer")
        item.setdefault("rate_multiplier", 1)
        accounts.append(item)

    if not accounts:
        raise ValueError(
            "没有可导出的账号（导出前需用 refresh_token 刷成 Codex token）: "
            + _skip_reason_summary(skipped)
        )

    doc = {
        "type": "sub2api-data",
        "version": 1,
        "exported_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "proxies": [],
        "accounts": accounts,
    }
    filename = (
        f"{_safe_filename_stem(str(accounts[0].get('name') or ''), 1)}_sub2api.json"
        if len(accounts) == 1
        else "sub2api_data.json"
    )
    blob = json.dumps(doc, ensure_ascii=False, indent=2).encode("utf-8")
    return blob, filename, "application/json; charset=utf-8", len(accounts), skipped

_BY_ID = {f.id: f for f in FORMATS}


def list_formats() -> list[dict]:
    """给前端的精简清单（不含 render 函数）。"""
    return [
        {
            "id": f.id,
            "label": f.label,
            "filename": f.filename,
            "mode": f.mode,
            "mime": f.mime,
            "note": f.note,
        }
        for f in FORMATS
    ]


def get_format(fmt_id: str) -> Optional[ExportFormat]:
    return _BY_ID.get((fmt_id or "").strip())


def render_text(rows: list, fmt: "ExportFormat | str") -> str:
    """mode=text：一行一条记录。

    单条渲染炸了不整体失败 —— 那一行留空，其余照常导出。
    """
    f = get_format(fmt) if isinstance(fmt, str) else fmt
    if f is None:
        raise KeyError(f"未知导出格式: {fmt}")
    if not f.render:
        raise RuntimeError(f"格式 {f.id} 不是文本格式")

    lines = []
    for r in rows or []:
        try:
            lines.append(f.render(r))
        except Exception:
            lines.append("")
    return "\n".join(lines)


def render_download(rows: list, fmt: "ExportFormat | str") -> tuple[bytes, str, str, int, list[dict]]:
    """mode=download：返回 (bytes, filename, mime, count, skipped)。"""
    f = get_format(fmt) if isinstance(fmt, str) else fmt
    if f is None:
        raise KeyError(f"未知导出格式: {fmt}")
    if f.id == "cpa_json":
        return render_cpa_download(rows or [])
    if f.id == "sub2api_json":
        return render_sub2api_download(rows or [])
    if not f.render_all:
        raise RuntimeError(f"格式 {f.id} 不是下载格式")
    data = rows or []
    return f.render_all(data), f.filename, f.mime, len(data), []


def render_bytes(rows: list, fmt: "ExportFormat | str") -> bytes:
    """mode=download：整份文件字节。"""
    return render_download(rows, fmt)[0]


# 兼容旧调用名
def render(rows: list, fmt: "ExportFormat | str") -> str:
    return render_text(rows, fmt)
