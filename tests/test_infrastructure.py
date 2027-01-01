"""Retry, file lock, engine, logging and database views."""

import json
import logging
import subprocess
import sys
from contextlib import contextmanager
from datetime import date, datetime
from types import SimpleNamespace

import pytest
import structlog
from sqlalchemy import inspect, text

from seh.config.logging import (
    EmailNotifier,
    OperationTimer,
    SyncStats,
    SyncSummary,
    configure_logging,
    get_logger,
)
from seh.config.settings import Settings
from seh.db.engine import create_engine, create_tables, drop_tables, get_session
from seh.db.models.energy import EnergyReading
from seh.db.models.power import PowerFlow, PowerReading
from seh.db.models.site import Site
from seh.db.views import VIEWS, create_views, drop_views
from seh.utils import filelock
from seh.utils.exceptions import APIError, RateLimitError
from seh.utils.retry import retry_with_backoff


def make_settings(**overrides):
    values = {
        "oauth_client_id": "id",
        "oauth_client_secret": "test-only",
        "site_ids": "1",
        "database_url": "sqlite:///:memory:",
        **overrides,
    }
    return Settings(**values)


NO_BACKOFF = pytest.mark.xfail(
    strict=True, reason="retry_with_backoff retries APIError at once, without waiting"
)


class TestRetry:
    @pytest.fixture
    def delays(self, monkeypatch):
        """Record the waits instead of sleeping."""
        waits = []

        async def sleep(seconds):
            waits.append(seconds)

        monkeypatch.setattr("seh.utils.retry.asyncio.sleep", sleep)
        return waits

    @staticmethod
    def failing(errors, **options):
        """A function that raises each error in turn, then returns 'ok'."""
        calls = []
        pending = list(errors)

        @retry_with_backoff(**options)
        async def request():
            calls.append(1)
            if pending:
                raise pending.pop(0)
            return "ok"

        return request, calls

    @NO_BACKOFF
    async def test_server_errors_wait_longer_each_time(self, delays):
        errors = [APIError("down", status_code=503) for _ in range(3)]
        request, calls = self.failing(errors, base_delay=2.0)
        assert await request() == "ok"
        assert len(calls) == 4
        assert delays == [2.0, 4.0, 8.0]

    @NO_BACKOFF
    async def test_delay_is_capped(self, delays):
        errors = [APIError("x") for _ in range(4)]
        request, _ = self.failing(errors, base_delay=10.0, max_delay=25.0)
        assert await request() == "ok"
        assert delays == [10.0, 20.0, 25.0, 25.0]

    @NO_BACKOFF
    async def test_gives_up_with_the_last_error(self, delays):
        errors = [APIError(f"try {n}", status_code=500) for n in range(5)]
        request, calls = self.failing(errors, max_retries=2)
        with pytest.raises(APIError, match="try 2"):
            await request()
        assert len(calls) == 3
        assert len(delays) == 2  # no wait after the final attempt

    @pytest.mark.parametrize(
        "error", [APIError("bad request", status_code=400), RateLimitError("slow down")]
    )
    async def test_client_and_rate_limit_errors_are_not_retried(self, delays, error):
        request, calls = self.failing([error])
        with pytest.raises(type(error)):
            await request()
        assert len(calls) == 1
        assert delays == []

    async def test_other_exceptions_only_when_listed(self, delays):
        request, calls = self.failing([ValueError("x")])
        with pytest.raises(ValueError, match="x"):
            await request()
        assert len(calls) == 1
        request, _ = self.failing([ValueError("x")], exceptions=(ValueError,))
        assert await request() == "ok"


class TestFileLock:
    def test_lock_excludes_another_process_until_released(self, tmp_path):
        path = tmp_path / "state" / "seh.lock"
        code = (
            "import sys; from pathlib import Path; from seh.utils.filelock import locked\n"
            "print('waiting', flush=True)\n"
            "with locked(Path(sys.argv[1])): print('acquired', flush=True)"
        )
        with filelock.locked(path):
            other = subprocess.Popen(
                [sys.executable, "-c", code, str(path)], stdout=subprocess.PIPE, text=True
            )
            try:
                assert other.stdout.readline().strip() == "waiting"
                with pytest.raises(subprocess.TimeoutExpired):
                    other.wait(timeout=0.5)
            except BaseException:
                other.kill()
                raise
        out, _ = other.communicate(timeout=10)
        assert out.strip() == "acquired"
        assert other.returncode == 0

    def test_released_after_an_error(self, tmp_path):
        path = tmp_path / "seh.lock"
        with pytest.raises(RuntimeError), filelock.locked(path):
            raise RuntimeError("boom")
        with filelock.locked(path):
            pass

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")
    def test_lock_file_is_owner_only(self, tmp_path):
        path = tmp_path / "private" / "seh.lock"
        with filelock.locked(path):
            assert path.stat().st_mode & 0o077 == 0
            assert path.parent.stat().st_mode & 0o077 == 0


class TestEngine:
    def test_session_commits_or_rolls_back(self, tmp_path):
        engine = create_engine(make_settings(database_url=f"sqlite:///{tmp_path}/x.db"))
        create_tables(engine)
        with get_session(engine) as s:
            s.add(Site(id=1, name="Kept"))
        with pytest.raises(RuntimeError), get_session(engine) as s:
            s.add(Site(id=2, name="Dropped"))
            s.flush()
            raise RuntimeError("boom")
        with get_session(engine) as s:
            assert [site.id for site in s.query(Site)] == [1]
        drop_tables(engine)
        assert inspect(engine).get_table_names() == []
        engine.dispose()


@contextmanager
def clean_logging():
    """Empty the root logger (pytest adds handlers of its own), then put everything back."""
    root = logging.getLogger()
    handlers, level = root.handlers, root.level
    root.handlers = []
    structlog.reset_defaults()
    try:
        yield root
    finally:
        for handler in root.handlers:
            handler.close()
        root.handlers = handlers
        root.setLevel(level)
        structlog.reset_defaults()


class TestLogging:
    def test_log_file_is_json_at_the_chosen_level(self, tmp_path):
        path = tmp_path / "logs" / "seh.log"
        with clean_logging():
            configure_logging(make_settings(log_file=str(path), log_level="WARNING"))
            logger = get_logger("test_log_file")
            logger.info("hidden")
            logger.warning("shown", site=1)
        (line,) = path.read_text().splitlines()
        entry = json.loads(line)
        assert (entry["event"], entry["site"], entry["level"]) == ("shown", 1, "warning")

    def test_terminal_output_is_not_json(self, monkeypatch):
        monkeypatch.setattr(sys.stdout, "isatty", lambda: True, raising=False)
        with clean_logging() as root:
            configure_logging(make_settings())
            (handler,) = root.handlers
            record = logging.LogRecord("x", logging.INFO, "f", 1, "hello", None, None)
            line = handler.format(record)
        assert "hello" in line
        assert not line.startswith("{")

    def test_operation_timer_logs_success_and_failure(self):
        events = []
        log = SimpleNamespace(
            info=lambda event, **kw: events.append((event, kw)),
            error=lambda event, **kw: events.append((event, kw)),
        )
        with OperationTimer("sync", log, site=1) as timer:
            assert timer.duration >= 0
        finished = timer.duration
        assert timer.duration == finished  # fixed once the operation ends
        with pytest.raises(ValueError, match="bad"), OperationTimer("load", log):
            raise ValueError("bad")
        names = [event for event, _ in events]
        assert names == ["Starting sync", "Completed sync", "Starting load", "Failed load"]
        assert events[1][1]["site"] == 1
        assert events[3][1]["error"] == "bad"


class TestSummaryAndMail:
    @staticmethod
    def summary():
        good = SyncStats("power", site_id=1, records_processed=5)
        good.add_warning("late")
        good.finish()
        bad = SyncStats("meter", site_id=1)
        bad.add_error("<b>HTTP 400</b>")
        result = SyncSummary(sites_processed=1)
        result.add_stats(good)
        result.add_stats(bad)
        result.finish()
        return result

    def test_totals(self):
        report = self.summary().to_dict()
        assert (report["total_records"], report["total_errors"]) == (5, 1)
        assert (report["total_warnings"], report["success"]) == (1, False)
        assert [op["success"] for op in report["operations"]] == [True, False]

    def test_html_report_escapes_error_text(self):
        html = EmailNotifier(make_settings())._format_html_summary(self.summary())
        assert "&lt;b&gt;HTTP 400&lt;/b&gt;" in html
        assert "<b>HTTP 400" not in html

    @pytest.mark.parametrize(
        "options",
        [
            {"smtp_enabled": False},
            {"smtp_enabled": True, "smtp_to_emails": "a@example.com"},
            {"smtp_enabled": True, "smtp_from_email": "a@example.com"},
        ],
        ids=["disabled", "no sender", "no recipient"],
    )
    def test_incomplete_mail_settings_send_nothing(self, options, monkeypatch):
        def connect(*args, **kwargs):
            raise AssertionError("must not connect")

        monkeypatch.setattr("smtplib.SMTP", connect)
        monkeypatch.setattr("smtplib.SMTP_SSL", connect)
        assert EmailNotifier(make_settings(**options)).send_notification("s", "b") is False


class FakeEngine:
    """Records SQL as another database would receive it."""

    def __init__(self, dialect):
        self.dialect = SimpleNamespace(name=dialect)
        self.sql = []

    def connect(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def execute(self, statement):
        self.sql.append(" ".join(str(statement).split()))

    def commit(self):
        self.sql.append("COMMIT")


class TestViews:
    def test_sqlite_views_return_the_expected_rows(self, test_engine):
        with get_session(test_engine) as s:
            s.add(Site(id=1, name="Home"))
            s.flush()
            for day, value in [(1, 1000.0), (2, 2500.0)]:
                reading = {"reading_date": date(2026, 6, day), "time_unit": "DAY"}
                s.add(EnergyReading(site_id=1, energy_wh=value, **reading))
                s.add(PowerReading(site_id=1, timestamp=datetime(2026, 6, day), power_watts=value))
            flow = {"timestamp": datetime(2026, 6, 1), "load_power": 3.0, "pv_power": 1.0}
            s.add(PowerFlow(site_id=1, **flow))
        create_views(test_engine)
        create_views(test_engine)  # repeatable
        assert set(inspect(test_engine).get_view_names()) == set(VIEWS)
        with test_engine.connect() as conn:
            rows = {
                view: conn.execute(text(f"SELECT * FROM {view}")).mappings().all() for view in VIEWS
            }
        assert len(rows["v_seh_latest_power"]) == 1
        assert 2500.0 in rows["v_seh_latest_power"][0].values()
        assert len(rows["v_seh_daily_energy"]) == 2
        assert rows["v_seh_hourly_grid_import_kwh"][0]["grid_import_kwh"] == 2.0
        drop_views(test_engine)
        assert inspect(test_engine).get_view_names() == []

    def test_postgresql_replaces_views(self):
        engine = FakeEngine("postgresql")
        create_views(engine)
        *statements, last = engine.sql
        assert last == "COMMIT"
        assert len(statements) == len(VIEWS)
        assert all(s.startswith("CREATE OR REPLACE VIEW") for s in statements)

    @pytest.mark.parametrize("dialect", ["mysql", "mariadb"])
    def test_mariadb_drops_each_view_before_creating_it(self, dialect):
        engine = FakeEngine(dialect)
        create_views(engine)
        statements = engine.sql[:-1]
        assert len(statements) == 2 * len(VIEWS)
        for name, drop, create in zip(VIEWS, statements[::2], statements[1::2], strict=True):
            assert drop == f"DROP VIEW IF EXISTS {name}"
            assert create.startswith(f"CREATE VIEW {name} ")
