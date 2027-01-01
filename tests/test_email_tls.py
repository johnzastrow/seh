"""SMTP connections must verify the server certificate before sending credentials."""

import smtplib
import ssl
from typing import ClassVar

import pytest

from seh.config.logging import EmailNotifier
from seh.config.settings import Settings


class FakeServer:
    """Records how the notifier talks to the server; optionally rejects its certificate."""

    reject_certificate = False
    context: ssl.SSLContext | None = None
    calls: ClassVar[list[str]] = []

    def __init__(self, host, port, context=None):
        if context is not None:  # implicit TLS: the handshake happens on connect
            self._handshake(context)

    def _handshake(self, context):
        FakeServer.context = context
        if FakeServer.reject_certificate:
            raise ssl.SSLCertVerificationError("certificate verify failed")

    def starttls(self, context=None):
        self._handshake(context)

    def login(self, username, password):
        FakeServer.calls.append("login")

    def sendmail(self, sender, recipients, message):
        FakeServer.calls.append("sendmail")

    def quit(self):
        pass


@pytest.fixture(params=[True, False], ids=["starttls", "ssl"])
def notifier(request, monkeypatch):
    FakeServer.reject_certificate = False
    FakeServer.context = None
    FakeServer.calls = []
    monkeypatch.setattr(smtplib, "SMTP", FakeServer)
    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeServer)
    settings = Settings(
        _env_file=None,
        smtp_enabled=True,
        smtp_use_tls=request.param,
        smtp_username="user",
        smtp_password="test-only",
        smtp_from_email="seh@example.com",
        smtp_to_emails="admin@example.com",
    )
    return EmailNotifier(settings)


def test_certificate_and_hostname_are_verified(notifier):
    assert notifier.send_notification("subject", "body") is True
    assert FakeServer.context is not None
    assert FakeServer.context.verify_mode == ssl.CERT_REQUIRED
    assert FakeServer.context.check_hostname is True
    assert FakeServer.calls == ["login", "sendmail"]


def test_rejected_certificate_sends_no_credentials(notifier):
    FakeServer.reject_certificate = True

    assert notifier.send_notification("subject", "body") is False
    assert FakeServer.calls == []
