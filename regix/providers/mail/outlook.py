"""Regix account-pool adapter for mailkit's Outlook retrieval."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

import mailkit

from .base import ConfigField, MailProvider, MailProviderError, register, validate_email

logger = logging.getLogger(__name__)


@register
class OutlookMailProvider(MailProvider):
    kind = "outlook"
    display_name = "Outlook 接码池"
    pooled = True
    ephemeral = False

    line_segments = 4
    import_hint = "每行一个：email----password----client_id----refresh_token"
    import_placeholder = "xxx@hotmail.com----Pass123----9e5f94bc-xxxx----M.C5xx_xxx"
    config_fields: list[ConfigField] = []

    def __init__(self, email: str, password: str, client_id: str, refresh_token: str,
                 mailbox_email: str = ""):
        self.email = email
        self.password = password
        self.client_id = client_id
        self.refresh_token = refresh_token
        # 别名支持：email 是**注册地址**（可以是别名），mailbox_email 是真正收信的
        # 父邮箱。mailkit 认证用 mailbox_email，OTP 按 recipient 过滤到注册地址
        # —— Outlook.com 的别名邮件本来就落进父邮箱（2026-12-08 实测）。
        self.mailbox_email = (mailbox_email or email).strip().lower()
        self.last_persona = None
        self.catch_all_domain = email.split("@", 1)[1]
        self._dead = False
        self._allow_tm1 = False

    @classmethod
    def from_config(cls, settings: dict, account: Optional[dict] = None):
        if not account:
            raise ValueError("outlook provider 需要从号池 claim 到的 account")
        return cls(
            email=account["email"],
            password=account.get("password", ""),
            client_id=account["client_id"],
            refresh_token=account["refresh_token"],
            mailbox_email=str(account.get("mailbox_email") or ""),
        )

    @classmethod
    def parse_line(cls, line: str) -> dict:
        parts = line.split("----")
        if len(parts) not in (4, 6):
            raise ValueError(
                f"需要 4 段（email----password----client_id----refresh_token）"
                f"或 6 段（含辅邮），实际 {len(parts)} 段"
            )
        email, password, client_id, refresh = (p.strip() for p in parts[:4])
        validate_email(email)
        if not client_id:
            raise ValueError("client_id 为空")
        if len(refresh) < 20:
            raise ValueError(f"refresh_token 太短（{len(refresh)} 字符，至少 20）")
        out = {
            "email": email.lower(), "password": password, "client_id": client_id,
            "refresh_token": refresh, "kind": cls.kind,
        }
        if len(parts) == 6:
            aux_email, aux_pwd = parts[4].strip(), parts[5].strip()
            if aux_email and aux_pwd:
                out["relay_url"] = f"{aux_email}----{aux_pwd}"
        return out

    @property
    def exhausted(self) -> bool:
        return self._dead

    def mark_dead(self, reason: str = "") -> None:
        logger.warning("[mail] outlook %s mark dead: %s", self.email, reason)
        self._dead = True

    def create_mailbox(self) -> str:
        logger.info("[mail] 使用 outlook 账号: %s", self.email)
        return self.email

    def wait_for_otp(
        self,
        email_addr: str,
        timeout: int = 120,
        issued_after: Optional[float] = None,
        earliest: Optional[float] = None,
    ) -> str:
        # The Outlook flow uses a strict send window, not the old-code fallback.
        issued = (datetime.fromtimestamp(issued_after, timezone.utc)
                  if issued_after is not None else datetime.now(timezone.utc))
        excluded = () if getattr(self, "_allow_tm1", False) else ("tm1.openai.com",)
        try:
            return mailkit.wait_for_outlook_code(
                self.mailbox_email, client_id=self.client_id, refresh_token=self.refresh_token,
                password=self.password, timeout=max(1, int(timeout)),
                after=issued - timedelta(seconds=5), recipient=email_addr,
                sender_domains=("openai.com", "chatgpt.com"),
                excluded_sender_domains=excluded, digits=6,
            )
        except mailkit.MailError as exc:
            raise MailProviderError(str(exc)) from exc
