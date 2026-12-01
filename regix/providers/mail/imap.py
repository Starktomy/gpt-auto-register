"""Generic IMAPS/POP3S mailbox provider backed by mailkit.ImapMailbox."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

from mailkit import ImapMailbox, MailError

from .base import ConfigField, MailProvider, MailProviderError, register, validate_email

logger = logging.getLogger(__name__)


@register
class ImapMailProvider(MailProvider):
    """通用密码 IMAP 邮箱池（底层直接委托 mailkit.ImapMailbox）。"""

    kind = "imap"
    display_name = "通用 IMAP 邮箱（mailkit）"
    pooled = True
    ephemeral = False

    line_segments = 3
    import_hint = "每行一个：email----password----imap_host[:port]"
    import_placeholder = "user@example.com----MailPass123----mail.example.com:993"
    config_fields: list[ConfigField] = [
        ConfigField(
            "imap_default_host",
            "默认 IMAP 服务器",
            required=False,
            placeholder="mail.abcgo.top",
            help="导入行省略 host 时回退使用该服务器（默认端口 993）",
        ),
        ConfigField(
            "imap_default_port",
            "默认 IMAP 端口",
            type="number",
            required=False,
            placeholder="993",
            help="默认 993（IMAPS）",
        ),
    ]

    def __init__(self, email: str, password: str, host: str, port: int = 993):
        self.email = email
        self.password = password
        self.host = host
        self.port = int(port or 993)
        self.last_persona = None
        self.catch_all_domain = email.split("@", 1)[1] if "@" in email else ""
        self._dead = False

    @staticmethod
    def _split_host_port(raw: str, default_host: str = "", default_port: int = 993) -> tuple[str, int]:
        text = str(raw or "").strip() or str(default_host or "").strip()
        if not text:
            return "", int(default_port or 993)
        if ":" in text and not text.startswith("["):
            host, _, port_str = text.rpartition(":")
            if port_str.isdigit():
                return host.strip(), int(port_str)
        return text, int(default_port or 993)

    @classmethod
    def from_config(cls, settings: dict, account: Optional[dict] = None):
        if not account:
            raise ValueError("imap provider 需要从号池 claim 到的 account")
        default_host = str(settings.get("imap_default_host") or "").strip()
        try:
            default_port = int(settings.get("imap_default_port") or 993)
        except (TypeError, ValueError):
            default_port = 993
        host, port = cls._split_host_port(
            account.get("relay_url") or "",
            default_host=default_host,
            default_port=default_port,
        )
        if not host:
            raise MailProviderError("缺少 IMAP 服务器地址（请在号池第 3 段或邮箱配置中填写）", fatal=True)
        return cls(
            email=account["email"],
            password=account.get("password") or "",
            host=host,
            port=port,
        )

    @classmethod
    def parse_line(cls, line: str) -> dict:
        parts = [p.strip() for p in line.split("----")]
        if len(parts) not in (2, 3):
            raise ValueError(
                f"需要 2 或 3 段（email----password[----imap_host[:port]]），实际 {len(parts)} 段"
            )
        email, password = parts[0], parts[1]
        host_port = parts[2] if len(parts) == 3 else ""
        validate_email(email)
        if not password:
            raise ValueError("password 为空")
        return {
            "email": email.lower(),
            "password": password,
            "relay_url": host_port,
            "kind": cls.kind,
        }

    @property
    def exhausted(self) -> bool:
        return self._dead

    def mark_dead(self, reason: str = "") -> None:
        logger.warning("[mail] imap %s mark dead: %s", self.email, reason)
        self._dead = True

    def create_mailbox(self) -> str:
        logger.info("[mail] 使用 mailkit IMAP 邮箱: %s (%s:%s)", self.email, self.host, self.port)
        return self.email

    def wait_for_otp(
        self,
        email_addr: str,
        timeout: int = 120,
        issued_after: Optional[float] = None,
        earliest: Optional[float] = None,
    ) -> str:
        issued = (
            datetime.fromtimestamp(issued_after, timezone.utc)
            if issued_after is not None
            else datetime.now(timezone.utc)
        )
        mb = ImapMailbox(self.email, self.password, host=self.host, port=self.port)
        try:
            code = mb.wait_for_code(
                after=issued - timedelta(seconds=5),
                timeout=max(1, int(timeout)),
                senders=("openai.com", "chatgpt.com"),
            )
        except MailError as exc:
            raise MailProviderError(str(exc)) from exc
        if not code:
            raise TimeoutError(f"IMAP OTP timeout ({self.email})")
        return code
