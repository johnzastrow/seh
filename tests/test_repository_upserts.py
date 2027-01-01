"""Upserts and lookups for every repository.

SQLite runs for real. PostgreSQL and MariaDB statements are compiled, not executed, which
still catches a conflict target that does not match the model's unique constraint.
"""

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import UniqueConstraint
from sqlalchemy.dialects import mysql, postgresql

from seh.db.models.site import Site
from seh.db.repositories.alert import AlertRepository
from seh.db.repositories.battery import BatteryRepository
from seh.db.repositories.energy import EnergyRepository
from seh.db.repositories.environmental import EnvironmentalBenefitsRepository
from seh.db.repositories.equipment import EquipmentRepository
from seh.db.repositories.inventory import InventoryRepository
from seh.db.repositories.inverter_telemetry import InverterTelemetryRepository
from seh.db.repositories.meter import MeterReadingRepository, MeterRepository
from seh.db.repositories.optimizer_telemetry import OptimizerTelemetryRepository
from seh.db.repositories.power import (
    PowerDetailsRepository,
    PowerFlowRepository,
    PowerRepository,
)
from seh.db.repositories.site import SiteRepository
from seh.db.repositories.sync_metadata import SyncMetadataRepository

T0 = datetime(2026, 6, 1, 12, 0)
SITE = 1


@dataclass
class Case:
    """One repository: a row, its unique key, and a changed value for the second upsert."""

    repo: type
    row: dict
    key: tuple[str, ...]
    change: dict

    @property
    def batch(self) -> bool:
        return hasattr(self.repo, "upsert_batch")

    def upsert(self, repo, row):
        if self.batch:
            return repo.upsert_batch([row])
        if self.repo is SyncMetadataRepository:
            return repo.upsert(**row)
        return repo.upsert(row)


CASES = [
    Case(SiteRepository, {"id": 2, "name": "A"}, ("id",), {"name": "B"}),
    Case(
        AlertRepository,
        {"site_id": SITE, "alert_id": 7, "severity": "LOW"},
        ("site_id", "alert_id"),
        {"severity": "HIGH"},
    ),
    Case(
        BatteryRepository,
        {"site_id": SITE, "serial_number": "B1", "last_state_of_charge": 10.0},
        ("serial_number",),
        {"last_state_of_charge": 90.0},
    ),
    Case(
        EquipmentRepository,
        {"site_id": SITE, "serial_number": "E1", "cpu_version": "1"},
        ("serial_number",),
        {"cpu_version": "2"},
    ),
    Case(
        EnergyRepository,
        {"site_id": SITE, "reading_date": date(2026, 6, 1), "time_unit": "DAY", "energy_wh": 1.0},
        ("site_id", "reading_date", "time_unit"),
        {"energy_wh": 2.0},
    ),
    Case(
        EnvironmentalBenefitsRepository,
        {"site_id": SITE, "co2_saved": 1.0},
        ("site_id",),
        {"co2_saved": 2.0},
    ),
    Case(
        InventoryRepository,
        {"site_id": SITE, "name": "Inv", "serial_number": "I1", "firmware_version": "1"},
        ("site_id", "name", "serial_number"),
        {"firmware_version": "2"},
    ),
    Case(
        InverterTelemetryRepository,
        {"site_id": SITE, "serial_number": "I1", "timestamp": T0, "temperature": 20.0},
        ("site_id", "serial_number", "timestamp"),
        {"temperature": 30.0},
    ),
    Case(
        OptimizerTelemetryRepository,
        {"site_id": SITE, "serial_number": "O1", "timestamp": T0, "dc_power": 100.0},
        ("site_id", "serial_number", "timestamp"),
        {"dc_power": 200.0},
    ),
    Case(
        MeterRepository,
        {"site_id": SITE, "name": "Production", "model": "M1"},
        ("site_id", "name"),
        {"model": "M2"},
    ),
    Case(
        MeterReadingRepository,
        {"meter_id": 1, "timestamp": T0, "power": 1.0},
        ("meter_id", "timestamp"),
        {"power": 2.0},
    ),
    Case(
        PowerRepository,
        {"site_id": SITE, "timestamp": T0, "power_watts": 1.0},
        ("site_id", "timestamp"),
        {"power_watts": 2.0},
    ),
    Case(
        PowerFlowRepository,
        {"site_id": SITE, "timestamp": T0, "pv_power": 1.0, "load_power": 3.0},
        ("site_id", "timestamp"),
        {"pv_power": 2.0},
    ),
    Case(
        PowerDetailsRepository,
        {"site_id": SITE, "timestamp": T0, "production_w": 1.0, "purchased_w": 5.0},
        ("site_id", "timestamp"),
        {"production_w": 2.0},
    ),
    Case(
        SyncMetadataRepository,
        {"site_id": SITE, "data_type": "power", "last_sync_time": T0, "records_synced": 1},
        ("site_id", "data_type"),
        {"records_synced": 2},
    ),
]
by_repo = pytest.mark.parametrize("case", CASES, ids=lambda c: c.repo.__name__)


@pytest.fixture
def session(test_session):
    test_session.add(Site(id=SITE, name="Home"))
    test_session.flush()
    MeterRepository(test_session).upsert({"site_id": SITE, "name": "Consumption", "model": "M0"})
    return test_session


@by_repo
def test_second_upsert_updates_the_same_row(session, case):
    repo = case.repo(session)
    before = len(repo.get_all())
    case.upsert(repo, case.row)
    case.upsert(repo, {**case.row, **case.change})
    session.expire_all()

    rows = [r for r in repo.get_all() if all(getattr(r, k) == case.row[k] for k in case.key)]
    assert len(rows) == 1
    assert len(repo.get_all()) == before + 1
    for column, value in {**case.row, **case.change}.items():
        assert getattr(rows[0], column) == value


@by_repo
def test_a_different_key_adds_a_row(session, case):
    repo = case.repo(session)
    before = len(repo.get_all())
    other = dict(case.row)
    last = case.key[-1]
    if last == "site_id":  # one row per site: a new key needs another site
        session.add(Site(id=99, name="Other"))
        session.flush()
        other[last] = 99
    elif last == "time_unit":
        other[last] = "MONTH"
    elif isinstance(other[last], datetime):
        other[last] += timedelta(minutes=15)
    elif isinstance(other[last], int):
        other[last] += 1
    else:
        other[last] += "-2"
    case.upsert(repo, case.row)
    case.upsert(repo, other)
    assert len(repo.get_all()) == before + 2


@pytest.mark.parametrize("case", [c for c in CASES if c.batch], ids=lambda c: c.repo.__name__)
def test_empty_batch_does_nothing(session, case):
    assert case.repo(session).upsert_batch([]) == 0


class RecordingSession:
    """Stands in for a session bound to another database; keeps the statements."""

    def __init__(self, dialect_name):
        self.bind = SimpleNamespace(dialect=SimpleNamespace(name=dialect_name))
        self.statements = []

    def execute(self, statement):
        self.statements.append(statement)

    def flush(self):
        pass

    def scalar(self, statement):
        return None

    def get(self, model, key):
        return None


def unique_columns(table, name):
    for constraint in table.constraints:
        if isinstance(constraint, UniqueConstraint) and constraint.name == name:
            return tuple(c.name for c in constraint.columns)
    return None


@by_repo
def test_postgresql_conflict_target_matches_the_model(case):
    session = RecordingSession("postgresql")
    case.upsert(case.repo(session), case.row)
    (statement,) = session.statements
    sql = str(statement.compile(dialect=postgresql.dialect()))
    table = case.repo.model.__table__

    target = sql.split("ON CONFLICT", 1)[1].split("DO UPDATE", 1)[0].strip()
    if target.startswith("ON CONSTRAINT"):
        columns = unique_columns(table, target.removeprefix("ON CONSTRAINT").strip())
        assert columns == case.key
    else:
        assert tuple(c.strip() for c in target.strip("()").split(",")) == case.key
        assert all(table.c[k].unique or table.c[k].primary_key for k in case.key)
    updated = sql.split("DO UPDATE SET", 1)[1]
    assert next(iter(case.change)) in updated


@by_repo
@pytest.mark.parametrize("dialect_name", ["mysql", "mariadb"])
def test_mariadb_upsert_updates_on_duplicate_key(case, dialect_name):
    session = RecordingSession(dialect_name)
    case.upsert(case.repo(session), case.row)
    (statement,) = session.statements
    sql = str(statement.compile(dialect=mysql.dialect()))
    updated = [part.split("=")[0].strip() for part in sql.split("KEY UPDATE", 1)[1].split(",")]
    assert next(iter(case.change)) in updated
    # Key columns identify the row, so an update must leave them alone.
    assert not set(case.key) & set(updated)


class TestTimeSeriesLookups:
    """Date filters and 'latest' for the time-series repositories."""

    @pytest.mark.parametrize("repo_class", [PowerRepository, PowerFlowRepository])
    def test_power_range_is_inclusive_and_sorted(self, session, repo_class):
        repo = repo_class(session)
        value = "power_watts" if repo_class is PowerRepository else "pv_power"
        for hour in (3, 1, 2, 0):
            row = {"site_id": SITE, "timestamp": T0 + timedelta(hours=hour), value: float(hour)}
            repo.add(repo_class.model(**row))
        found = repo.get_by_site_id(SITE, T0 + timedelta(hours=1), T0 + timedelta(hours=2))
        assert [getattr(r, value) for r in found] == [1.0, 2.0]
        assert len(repo.get_by_site_id(SITE)) == 4
        assert getattr(repo.get_latest(SITE), value) == 3.0
        assert repo.get_latest(404) is None

    def test_meter_readings(self, session):
        meter = MeterRepository(session).get_by_name(SITE, "Consumption")
        assert MeterRepository(session).get_by_site_id(SITE) == [meter]
        repo = MeterReadingRepository(session)
        repo.upsert_batch(
            [
                {"meter_id": meter.id, "timestamp": T0 + timedelta(hours=h), "power": float(h)}
                for h in (2, 0, 1)
            ]
        )
        found = repo.get_by_meter_id(meter.id, T0 + timedelta(hours=1), T0 + timedelta(hours=2))
        assert [r.power for r in found] == [1.0, 2.0]
        assert repo.get_latest(meter.id).power == 2.0
        assert repo.get_latest(404) is None

    def test_energy_latest_is_per_time_unit(self, session):
        repo = EnergyRepository(session)
        repo.upsert_batch(
            [
                {"site_id": SITE, "reading_date": date(2026, 6, d), "time_unit": u, "energy_wh": e}
                for d, u, e in [(1, "DAY", 1.0), (2, "DAY", 2.0), (3, "MONTH", 99.0)]
            ]
        )
        assert repo.get_latest(SITE).energy_wh == 2.0
        assert repo.get_latest(SITE, "MONTH").energy_wh == 99.0
        assert repo.get_latest(404) is None

    @pytest.mark.parametrize(
        "repo_class", [InverterTelemetryRepository, OptimizerTelemetryRepository]
    )
    def test_telemetry_is_filtered_by_serial(self, session, repo_class):
        repo = repo_class(session)
        for serial, hour in [("A", 0), ("A", 1), ("B", 2)]:
            repo.upsert(
                {
                    "site_id": SITE,
                    "serial_number": serial,
                    "timestamp": T0 + timedelta(hours=hour),
                    "temperature": float(hour),
                }
            )
        assert len(repo.get_by_site_id(SITE)) == 3
        assert [r.temperature for r in repo.get_by_site_id(SITE, "A")] == [1.0, 0.0]
        assert repo.get_latest(SITE, "A").temperature == 1.0
        assert repo.get_latest(SITE, "missing") is None


class TestBaseRepository:
    def test_add_add_all_and_delete(self, test_session):
        repo = SiteRepository(test_session)
        first = repo.add(Site(id=1, name="One"))
        repo.add_all([Site(id=2, name="Two"), Site(id=3, name="Three")])
        assert sorted(repo.get_all_site_ids()) == [1, 2, 3]
        repo.delete(first)
        assert sorted(repo.get_all_site_ids()) == [2, 3]
        assert repo.get_by_id(1) is None


def test_sites_list_their_own_records_only(session):
    session.add(Site(id=50, name="Other"))
    session.flush()
    for site, n in [(SITE, 1), (50, 2)]:
        AlertRepository(session).upsert({"site_id": site, "alert_id": n, "severity": "LOW"})
        BatteryRepository(session).upsert(
            {"site_id": site, "serial_number": f"B{n}", "model": "M"}
        )
        InventoryRepository(session).upsert(
            {"site_id": site, "name": "Inv", "serial_number": f"I{n}", "model": "M"}
        )
        SyncMetadataRepository(session).upsert(site, "power", T0)
    assert [a.alert_id for a in AlertRepository(session).get_by_site_id(50)] == [2]
    assert [b.serial_number for b in BatteryRepository(session).get_by_site_id(50)] == ["B2"]
    assert [i.serial_number for i in InventoryRepository(session).get_by_site_id(50)] == ["I2"]
    assert [m.site_id for m in SyncMetadataRepository(session).get_by_site(50)] == [50]
