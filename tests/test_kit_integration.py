from datetime import datetime, timedelta, timezone
import mailkit
import pytest

from regix.http import client
from regix.providers.mail import outlook
from regix.providers.mail.base import MailProviderError


@pytest.mark.parametrize("use_cffi", [True, False])
@pytest.mark.parametrize("proxy, expected", [
    ("proxy.example:8080", "http://proxy.example:8080"),
    ("proxy.example:8080:user:p@ss", "http://user:p%40ss@proxy.example:8080"),
    ("socks5://[2001:db8::1]:1080", "socks5h://[2001:db8::1]:1080"),
    ("https://proxy.example:443", "https://proxy.example:443"),
    (None, ""),
])
def test_proxykit_normalizes_session_configuration(monkeypatch, use_cffi, proxy, expected):
    monkeypatch.setattr(client, "_HAS_CFFI", use_cffi)
    monkeypatch.setenv("HTTPS_PROXY", "http://ambient.example:3128")
    session = client.create_http_session(proxy=proxy)
    try:
        assert session.trust_env is False
        expected_proxies = {"http": expected, "https": expected} if expected or use_cffi else {}
        assert session.proxies == expected_proxies
    finally:
        session.close()


def test_invalid_proxy_does_not_echo_credentials():
    with pytest.raises(ValueError, match="^无效的代理地址$"):
        client.create_http_session("http://user:secret@proxy.example:notaport")


def test_outlook_delegates_retrieval_to_mailkit(monkeypatch):
    now = datetime.now(timezone.utc)

    def wait(account, **kwargs):
        assert account == "user@example.com"
        assert kwargs == {
            "client_id": "test-client", "refresh_token": "test-refresh", "password": "test-password",
            "timeout": 30, "after": now - timedelta(seconds=5), "recipient": "alias@example.com",
            "sender_domains": ("openai.com", "chatgpt.com"),
            "excluded_sender_domains": ("tm1.openai.com",), "digits": 6,
        }
        return "482913"

    monkeypatch.setattr(mailkit, "wait_for_outlook_code", wait)
    provider = outlook.OutlookMailProvider("user@example.com", "test-password", "test-client", "test-refresh")
    assert provider.wait_for_otp("alias@example.com", timeout=30, issued_after=now.timestamp()) == "482913"


@pytest.mark.parametrize("error, expected", [
    (mailkit.OutlookAuthError("outlook refresh failed"), MailProviderError),
    (TimeoutError("outlook OTP timeout"), TimeoutError),
])
def test_outlook_preserves_provider_error_contract(monkeypatch, error, expected):
    def wait(*args, **kwargs):
        raise error

    monkeypatch.setattr(mailkit, "wait_for_outlook_code", wait)
    provider = outlook.OutlookMailProvider("user@example.com", "test-password", "", "")
    with pytest.raises(expected, match=str(error)):
        provider.wait_for_otp("user@example.com")
