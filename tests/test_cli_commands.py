"""init-db, status and export commands, run against a real SQLite file."""

import csv
import json
import sqlite3
from datetime import date, datetime

import openpyxl
import pytest
from click.testing import CliRunner
from rich.console import Console

import seh.api.client as client_module
import seh.cli as cli_module
from seh.cli import cli
from seh.config.settings import Settings
from seh.db.engine import create_engine, create_tables, get_session
from seh.db.models.energy import EnergyReading
from seh.db.models.environmental import EnvironmentalBenefits
from seh.db.models.equipment import Equipment
from seh.db.models.inventory import InventoryItem
from seh.db.models.inverter_telemetry import InverterTelemetry
from seh.db.models.power import PowerReading
from seh.db.models.site import Site
from seh.db.models.sync_metadata import SyncMetadata


class OfflineClient:
    """The commands under test must not call the API."""

    def __init__(self, settings):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SEH_OAUTH_CLIENT_ID", "id")
    monkeypatch.setenv("SEH_OAUTH_CLIENT_SECRET", "test-only")
    monkeypatch.setenv("SEH_SITE_IDS", "1")
    monkeypatch.setenv("SEH_LOG_LEVEL", "INFO")
    monkeypatch.setenv("SEH_DATABASE_URL", f"sqlite:///{tmp_path}/seh.db")
    monkeypatch.delenv("SEH_LOG_FILE", raising=False)
    monkeypatch.setattr(client_module, "SolarEdgeClient", OfflineClient)
    monkeypatch.setattr(cli_module, "console", Console(width=200))  # no wrapped output
    return tmp_path


@pytest.fixture
def engine(env):
    settings = Settings(
        oauth_client_id="id",
        oauth_client_secret="test-only",
        site_ids="1",
        database_url=f"sqlite:///{env}/seh.db",
    )
    engine = create_engine(settings)
    create_tables(engine)
    yield engine
    engine.dispose()


@pytest.fixture
def data(engine):
    """Two sites with a few rows of every exported kind."""
    with get_session(engine) as s:
        s.add_all([Site(id=1, name="Home", city="Portland"), Site(id=2, name="Cabin")])
        s.flush()
        for site in (1, 2):
            for day in (1, 2, 3):
                when = datetime(2026, 6, day, 12)
                s.add_all(
                    [
                        EnergyReading(
                            site_id=site,
                            reading_date=date(2026, 6, day),
                            time_unit="DAY",
                            energy_wh=day * 1500.0,
                        ),
                        PowerReading(site_id=site, timestamp=when, power_watts=day * 1000.0),
                        InverterTelemetry(
                            site_id=site,
                            serial_number=f"INV{site}",
                            timestamp=when,
                            temperature=20.5,
                        ),
                    ]
                )
            s.add(Equipment(site_id=site, serial_number=f"INV{site}", name="Inverter"))
            s.add(InventoryItem(site_id=site, name="Inverter", serial_number=f"INV{site}"))
            s.add(EnvironmentalBenefits(site_id=site, co2_saved=12.5, co2_units="kg"))
        s.add(PowerReading(site_id=1, timestamp=datetime(2026, 6, 4), power_watts=None))
    return engine


def run(*args):
    return CliRunner().invoke(cli, list(args))


def export(*args):
    """Run an export to CSV and return its rows."""
    result = run("export", *args, "-o", "out.csv")
    assert result.exit_code == 0, result.output
    with open("out.csv", newline="") as fh:
        return list(csv.DictReader(fh))


class TestInitDb:
    def test_creates_tables_and_views_and_can_be_repeated(self, env):
        for _ in range(2):
            result = run("init-db")
            assert result.exit_code == 0, result.output
        with sqlite3.connect(env / "seh.db") as db:
            kinds = dict(db.execute("SELECT name, type FROM sqlite_master"))
        assert kinds["seh_sites"] == "table"
        assert kinds["v_seh_site_summary"] == "view"

    def test_failure_exits_1(self, env, monkeypatch):
        monkeypatch.setenv("SEH_DATABASE_URL", f"sqlite:///{env}/no-such-folder/seh.db")
        result = run("init-db")
        assert result.exit_code == 1
        assert "Failed to initialize database" in result.output

    @pytest.mark.xfail(strict=True, reason="init-db logs the full database URL, password included")
    def test_database_password_is_not_printed_or_logged(self, env, monkeypatch):
        monkeypatch.setenv("SEH_DATABASE_URL", "postgresql+psycopg://user:not-real@db/seh")
        logged = []

        class Logger:
            def info(self, event, **fields):
                logged.append(str(fields))

            error = info

        monkeypatch.setattr("seh.config.logging.get_logger", lambda name=None: Logger())
        monkeypatch.setattr("seh.db.engine.create_engine", lambda settings: None)
        monkeypatch.setattr("seh.db.engine.create_tables", lambda engine: None)
        monkeypatch.setattr("seh.db.views.create_views", lambda engine: None)
        result = run("init-db")
        assert result.exit_code == 0, result.output
        assert logged
        assert "not-real" not in result.output + "".join(logged)


class TestStatus:
    def test_empty_database(self, engine):
        result = run("status")
        assert result.exit_code == 0
        assert "No sites found" in result.output

    def test_shows_each_data_type_and_filters_sites(self, data):
        when = datetime(2026, 6, 3, 13, 45)
        with get_session(data) as s:
            for kind, state, count in [("power", "success", 42), ("meter", "error", None)]:
                s.add(
                    SyncMetadata(
                        site_id=1,
                        data_type=kind,
                        last_sync_time=when,
                        status=state,
                        records_synced=count,
                    )
                )
        result = run("status", "--sites", "1")
        assert result.exit_code == 0, result.output
        assert "Site 1: Home" in result.output
        assert "Cabin" not in result.output
        power = next(line for line in result.output.splitlines() if "power" in line)
        assert "2026-06-03 13:45" in power
        assert "42" in power
        assert "Success" in power
        assert "Error" in next(line for line in result.output.splitlines() if "meter" in line)
        assert "No sync data available" in run("status", "--sites", "2").output

    def test_diagnostics_show_settings(self, data, monkeypatch):
        monkeypatch.setenv("SEH_SMTP_ENABLED", "true")
        monkeypatch.setenv("SEH_SMTP_HOST", "mail.example")
        result = run("status", "--diagnostics")
        assert result.exit_code == 0, result.output
        assert "Database: SQLite" in result.output
        assert "SMTP Host: mail.example" in result.output
        assert "Email Notifications: Disabled" not in result.output

    def test_missing_tables_exit_1(self, env):
        result = run("status")
        assert result.exit_code == 1
        assert "Failed to get status" in result.output


class TestExport:
    def test_energy_filters_by_site_and_inclusive_dates(self, data):
        rows = export("energy", "--sites", "1", "--start", "2026-06-02", "--end", "2026-06-03")
        assert [(r["site_id"], r["reading_date"]) for r in rows] == [
            ("1", "2026-06-02"),
            ("1", "2026-06-03"),
        ]
        assert rows[0]["energy_kwh"] == "3.0"
        assert rows[0]["site_name"] == "Home"

    def test_power_filters_by_time_and_keeps_missing_values_blank(self, data):
        rows = export("power", "--sites", "1", "--start", "2026-06-03", "--end", "2026-06-04")
        assert [r["power_kw"] for r in rows] == ["3.0", ""]

    def test_telemetry_filters_by_serial_and_time(self, data):
        where = ("--sites", "1,2", "--serial", "INV2")
        when = ("--start", "2026-06-01", "--end", "2026-06-02 12:00:00")
        rows = export("telemetry", *where, *when)
        assert [r["serial_number"] for r in rows] == ["INV2", "INV2"]

    @pytest.mark.parametrize("kind", ["equipment", "inventory", "environmental"])
    def test_simple_exports_filter_by_site(self, data, kind):
        assert len(export(kind)) == 2
        assert [r["site_name"] for r in export(kind, "--sites", "2")] == ["Cabin"]

    def test_sites(self, data):
        assert [(r["name"], r["city"]) for r in export("sites")] == [
            ("Home", "Portland"),
            ("Cabin", ""),
        ]

    def test_json_has_iso_dates(self, data):
        assert run("export", "energy", "-f", "json", "-o", "e.json").exit_code == 0
        with open("e.json") as fh:
            rows = json.load(fh)
        assert len(rows) == 6
        assert rows[0]["reading_date"] == "2026-06-01"

    def test_xlsx_has_header_and_rows(self, data):
        assert run("export", "power", "-s", "2", "-f", "xlsx", "-o", "p.xlsx").exit_code == 0
        sheet = openpyxl.load_workbook("p.xlsx").active
        assert sheet.title == "power"
        assert sheet.max_row == 4
        assert sheet["A1"].value == "site_id"

    def test_default_file_name(self, data, env):
        assert run("export", "sites").exit_code == 0
        assert len(list(env.glob("seh_sites_*.csv"))) == 1

    def test_no_rows_writes_no_file(self, data, env):
        result = run("export", "energy", "--sites", "404", "-o", "none.csv")
        assert result.exit_code == 0
        assert "No data to export" in result.output
        assert not (env / "none.csv").exists()

    def test_bad_site_ids_exit_1(self, data):
        result = run("export", "energy", "--sites", "one")
        assert result.exit_code == 1
        assert "Invalid site IDs" in result.output


class TestDump:
    def test_default_name_and_error(self, env, monkeypatch):
        from seh.db import dump

        calls = []
        monkeypatch.setattr(dump, "dump_database", lambda url, output: calls.append(output))
        result = run("export", "dump")
        assert result.exit_code == 0, result.output
        assert calls[0].startswith("seh_dump_")

        def fail(url, output):
            raise dump.DumpError("tool missing")

        monkeypatch.setattr(dump, "dump_database", fail)
        result = run("export", "dump", "-o", "x.sql")
        assert result.exit_code == 1
        assert "tool missing" in result.output


def test_configuration_error_gives_a_hint(env, monkeypatch):
    monkeypatch.setenv("SEH_LOG_LEVEL", "NOT-A-LEVEL")
    result = run("status")
    assert result.exit_code == 1
    assert "Configuration error" in result.output
    assert "seh auth login" in result.output
