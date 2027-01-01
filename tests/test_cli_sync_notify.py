"""`seh sync` must pass per-site errors to the email notifier."""

import pytest
from click.testing import CliRunner

from seh.cli import cli
from seh.config.logging import EmailNotifier
from seh.config.settings import get_settings
from seh.sync.orchestrator import SyncOrchestrator, SyncResult


@pytest.fixture
def sent(monkeypatch, tmp_path):
    """Run in an empty directory with test settings; capture outgoing mail."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SEH_DATABASE_URL", f"sqlite:///{tmp_path}/test.db")
    monkeypatch.setenv("SEH_NOTIFY_ON_ERROR", "true")
    monkeypatch.setenv("SEH_NOTIFY_ON_SUCCESS", "false")

    get_settings.cache_clear()
    monkeypatch.setenv("SEH_OAUTH_CLIENT_ID", "id")
    monkeypatch.setenv("SEH_OAUTH_CLIENT_SECRET", "test-only")
    messages: list[dict] = []

    def capture(self, subject, body, html_body=None):
        messages.append({"subject": subject, "body": body, "html": html_body})
        return True

    monkeypatch.setattr(EmailNotifier, "send_notification", capture)
    return messages


def run_sync(monkeypatch, records, errors):
    async def sync_site(self, site_id, full=False):
        return SyncResult(
            site_id=site_id,
            site_name="Home",
            success=not errors,
            records_synced=records,
            errors=errors,
            duration_seconds=0.1,
        )

    monkeypatch.setattr(SyncOrchestrator, "sync_site", sync_site)
    return CliRunner().invoke(cli, ["sync", "--sites", "1"])


def test_failed_data_type_sends_error_mail(monkeypatch, sent):
    result = run_sync(monkeypatch, {"energy": 5, "power": 0}, {"power": "HTTP <400> & more"})

    assert result.exit_code == 1
    assert len(sent) == 1
    assert sent[0]["subject"] == "[SEH] Sync FAILED - 1 sites, 5 records"
    assert "[power (site 1)] HTTP <400> & more" in sent[0]["body"]
    assert "HTTP &lt;400&gt; &amp; more" in sent[0]["html"]
    assert "<400>" not in sent[0]["html"]


def test_site_level_error_without_record_count_sends_mail(monkeypatch, sent):
    result = run_sync(monkeypatch, {}, {"sync": "boom"})

    assert result.exit_code == 1
    assert len(sent) == 1
    assert "[sync (site 1)] boom" in sent[0]["body"]


def test_successful_sync_sends_nothing_by_default(monkeypatch, sent):
    result = run_sync(monkeypatch, {"energy": 5}, {})

    assert result.exit_code == 0
    assert sent == []


def test_notify_on_error_false_suppresses_mail(monkeypatch, sent):
    monkeypatch.setenv("SEH_NOTIFY_ON_ERROR", "false")

    result = run_sync(monkeypatch, {"power": 0}, {"power": "boom"})

    assert result.exit_code == 1
    assert sent == []


@pytest.mark.parametrize(("setting", "expected_mails"), [("true", 1), ("false", 0)])
def test_crash_mail_follows_notify_on_error(monkeypatch, sent, setting, expected_mails):
    monkeypatch.setenv("SEH_NOTIFY_ON_ERROR", setting)

    async def crash(self, site_id, full=False):
        raise RuntimeError("boom")

    monkeypatch.setattr(SyncOrchestrator, "sync_site", crash)
    result = CliRunner().invoke(cli, ["sync", "--sites", "1"])

    assert result.exit_code == 1
    assert "Sync failed" in result.output
    assert len(sent) == expected_mails
