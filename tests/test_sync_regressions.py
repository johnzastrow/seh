"""Regression tests for the December 2026 QUARTER_HOUR outage, and orchestrator failure handling.

Background: on 2026-12-29 SolarEdge cut the QUARTER_HOUR request window from 1 week to 12 hours.
Every 15-minute sync began failing with HTTP 400, yet `seh sync` exited 0 and four of the five
affected data types were recorded as "skipped" rather than failed, so the outage went unnoticed
for two days. These tests pin the behaviours that would have caught it.
"""

from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from click.testing import CliRunner
from sqlalchemy import select

import seh.api.client as client_module
import seh.sync.orchestrator as orchestrator_module
from seh.api.client import MAX_WINDOW, SolarEdgeClient
from seh.cli import cli
from seh.db.models import PowerFlow, Site, SyncMetadata
from seh.sync.orchestrator import SyncOrchestrator, SyncResult
from seh.sync.strategies.inverter_telemetry import InverterTelemetrySyncStrategy
from seh.sync.strategies.meter import MeterSyncStrategy
from seh.sync.strategies.power import PowerSyncStrategy
from seh.sync.strategies.power_details import PowerDetailsSyncStrategy
from seh.sync.strategies.storage import StorageSyncStrategy
from seh.utils.exceptions import (
    APIError,
    AuthenticationError,
    ConfigurationError,
    RateLimitError,
)
from tests.test_api_client import FakeAuth
from tests.test_sync_strategies_v2 import SITE_ID, V2_SITE, client_with

# The limit SolarEdge enforces at the time of the outage, independent of MAX_WINDOW in the code.
LIVE_QUARTER_HOUR_LIMIT = timedelta(hours=12)
WINDOW_DETAIL = "resolution=QUARTER_HOUR supports a maximum window of 12 hours"
BATTERY_DEVICES = [{"type": "BATTERY", "serialNumber": "BAT-1", "name": "Battery"}]
METER_DEVICES = [{"type": "METER", "serialNumber": "MTR-1", "name": "Export Meter"}]


def window_error() -> APIError:
    """The error the client raises for the live API's window rejection."""
    return APIError(f"API request failed (HTTP 400) for /x: {WINDOW_DETAIL}", status_code=400)


class LiveLikeApi:
    """MockTransport handler that enforces SolarEdge's window limit like the live API.

    Unlike the scripted `Api` helper, this one answers according to the request, so a client
    that sends an oversized window gets the same HTTP 400 the real service returned.
    """

    def __init__(self, limit: timedelta = LIVE_QUARTER_HOUR_LIMIT) -> None:
        self.limit = limit
        self.requests: list[httpx.Request] = []
        self.rejected = 0
        self.windows: list[timedelta] = []

    @staticmethod
    def _instant(value: str) -> datetime:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        query = parse_qs(urlparse(str(request.url)).query)
        if query.get("resolution") == ["QUARTER_HOUR"]:
            span = self._instant(query["to"][0]) - self._instant(query["from"][0])
            self.windows.append(span)
            if span > self.limit:
                self.rejected += 1
                return httpx.Response(400, json={"title": "Bad request", "detail": WINDOW_DETAIL})
        path = request.url.path
        if path.endswith("/devices"):
            return httpx.Response(200, json=METER_DEVICES + BATTERY_DEVICES)
        if path.endswith("/power"):
            return httpx.Response(200, json={"unit": "W", "values": []})
        for suffix, key in (
            ("/meters/telemetry", "meters"),
            ("/inverters/telemetry", "inverters"),
            ("/storage/telemetry", "storage"),
        ):
            if path.endswith(suffix):
                return httpx.Response(200, json={key: {}})
        return httpx.Response(200, json={})


@pytest.fixture
def site(test_session) -> Site:
    row = Site(id=SITE_ID, name="Old Name")
    test_session.add(row)
    test_session.commit()
    return row


@pytest.fixture
def no_retry_sleep(monkeypatch):
    async def instant(_seconds):
        return None

    monkeypatch.setattr("seh.utils.retry.asyncio.sleep", instant)


def live_client(test_settings, api: LiveLikeApi) -> SolarEdgeClient:
    # The Free-tier cap of 10 requests a minute would make a 14-window lookback wait a minute.
    test_settings.api_per_minute_limit = 10_000
    return SolarEdgeClient(
        test_settings, token_manager=FakeAuth(), transport=httpx.MockTransport(api)
    )


# --- the request window limit, end to end -------------------------------------------------


class TestQuarterHourWindowLimit:
    """Each 15-minute strategy must stay within the live limit on a full lookback sync."""

    def test_code_limit_is_not_above_the_live_limit(self):
        assert MAX_WINDOW["QUARTER_HOUR"] <= LIVE_QUARTER_HOUR_LIMIT

    @pytest.mark.parametrize(
        "strategy_class",
        [
            PowerSyncStrategy,
            PowerDetailsSyncStrategy,
            MeterSyncStrategy,
            InverterTelemetrySyncStrategy,
        ],
        ids=["power", "power_details", "meter", "inverter_telemetry"],
    )
    async def test_full_sync_never_exceeds_the_limit(
        self, strategy_class, test_session, test_settings, site, no_retry_sleep
    ):
        api = LiveLikeApi()
        async with live_client(test_settings, api) as client:
            await strategy_class(client, test_session, test_settings).sync(SITE_ID, full=True)

        assert api.windows, "strategy made no QUARTER_HOUR request"
        assert api.rejected == 0, f"{api.rejected} request(s) exceeded {api.limit}"
        assert max(api.windows) <= LIVE_QUARTER_HOUR_LIMIT
        assert len(api.windows) >= 2, "a multi-day lookback must be split into several windows"

    async def test_storage_sync_never_exceeds_the_limit(
        self, test_session, test_settings, site, no_retry_sleep
    ):
        api = LiveLikeApi()
        async with live_client(test_settings, api) as client:
            await StorageSyncStrategy(client, test_session, test_settings).sync(SITE_ID)

        assert api.rejected == 0
        # One day at 12 hours a window: two full windows plus the remainder left by flooring
        # the start to a 15-minute boundary.
        assert len(api.windows) >= 2
        assert max(api.windows) <= LIVE_QUARTER_HOUR_LIMIT

    async def test_incremental_catch_up_after_outage_is_split(
        self, test_session, test_settings, site, no_retry_sleep
    ):
        """Two days of missed data (the real gap) must be fetched in limit-sized windows."""
        api = LiveLikeApi()
        strategy_client = client_with(get_power=[], get_power_flow={})
        strategy = PowerSyncStrategy(strategy_client, test_session, test_settings)
        strategy.update_sync_metadata(SITE_ID, datetime.now() - timedelta(days=2), 0)

        async with live_client(test_settings, api) as client:
            await PowerSyncStrategy(client, test_session, test_settings).sync(SITE_ID)

        assert api.rejected == 0
        assert len(api.windows) >= 4  # 48 hours plus overlap at 12 hours a window


# --- how a window rejection is reported ------------------------------------------------------


class TestWindowRejectionIsNotHidden:
    async def test_power_records_an_error_and_raises(self, test_session, test_settings, site):
        client = client_with(get_power=window_error(), get_power_flow={})

        with pytest.raises(APIError, match="maximum window"):
            await PowerSyncStrategy(client, test_session, test_settings).sync(SITE_ID, full=True)

        row = test_session.scalars(
            select(SyncMetadata).where(SyncMetadata.data_type == "power")
        ).one()
        assert row.status == "error"
        assert "maximum window" in row.error_message

    @pytest.mark.parametrize(
        ("strategy_class", "method", "devices"),
        [
            (PowerDetailsSyncStrategy, "get_meters_telemetry", None),
            (MeterSyncStrategy, "get_meters_telemetry", METER_DEVICES),
            (InverterTelemetrySyncStrategy, "get_inverters_telemetry", None),
            (StorageSyncStrategy, "get_storage_telemetry", BATTERY_DEVICES),
        ],
        ids=["power_details", "meter", "inverter_telemetry", "storage"],
    )
    async def test_window_rejection_is_an_error_not_a_skip(
        self, strategy_class, method, devices, test_session, test_settings, site
    ):
        methods = {method: window_error()}
        if devices is not None:
            methods["get_devices"] = devices
        client = client_with(**methods)

        with pytest.raises(APIError, match="maximum window"):
            await strategy_class(client, test_session, test_settings).sync(SITE_ID, full=True)

    async def test_genuinely_unavailable_400_is_still_skipped(
        self, test_session, test_settings, site
    ):
        """Guards the skip behaviour that must survive any fix: a site without the data."""
        client = client_with(
            get_meters_telemetry=APIError("No meters for this site", status_code=400)
        )

        count = await PowerDetailsSyncStrategy(client, test_session, test_settings).sync(
            SITE_ID, full=True
        )

        assert count == 0
        row = test_session.scalars(
            select(SyncMetadata).where(SyncMetadata.data_type == "power_details")
        ).one()
        assert row.status == "skipped"


# --- the sync command's exit status ------------------------------------------------------------


class FakeSolarEdgeClient:
    def __init__(self, settings):
        self.settings = settings

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None


def fake_orchestrator(result: SyncResult | Exception):
    class FakeOrchestrator:
        def __init__(self, client, engine, settings):
            pass

        async def sync_site(self, site_id, full=False):
            if isinstance(result, Exception):
                raise result
            return result

    return FakeOrchestrator


@pytest.fixture
def sync_env(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SEH_OAUTH_CLIENT_ID", "id")
    monkeypatch.setenv("SEH_OAUTH_CLIENT_SECRET", "secret")
    monkeypatch.setenv("SEH_SITE_IDS", "4242")
    monkeypatch.setenv("SEH_DATABASE_URL", "sqlite:///:memory:")
    monkeypatch.delenv("SEH_LOG_FILE", raising=False)
    monkeypatch.delenv("SEH_SKIP_DATA_TYPES", raising=False)
    monkeypatch.setattr(client_module, "SolarEdgeClient", FakeSolarEdgeClient)


def site_result(success: bool, errors: dict[str, str] | None = None) -> SyncResult:
    return SyncResult(
        site_id=4242,
        site_name="Home",
        success=success,
        records_synced={"power": 10},
        errors=errors or {},
        duration_seconds=1.0,
    )


class TestSyncCommandExitStatus:
    def test_clean_sync_exits_zero(self, sync_env, monkeypatch):
        monkeypatch.setattr(
            orchestrator_module, "SyncOrchestrator", fake_orchestrator(site_result(True))
        )

        result = CliRunner().invoke(cli, ["sync"])

        assert result.exit_code == 0, result.output
        assert "1/1 sites synced" in result.output

    def test_raised_error_exits_nonzero(self, sync_env, monkeypatch):
        monkeypatch.setattr(
            orchestrator_module,
            "SyncOrchestrator",
            fake_orchestrator(AuthenticationError("Run 'seh auth login'")),
        )

        result = CliRunner().invoke(cli, ["sync"])

        assert result.exit_code == 1
        assert "Sync failed" in result.output

    def test_failed_site_is_reported_in_the_output(self, sync_env, monkeypatch):
        failed = site_result(False, {"power": WINDOW_DETAIL})
        monkeypatch.setattr(orchestrator_module, "SyncOrchestrator", fake_orchestrator(failed))

        result = CliRunner().invoke(cli, ["sync"])

        assert "Failed" in result.output
        assert "0/1 sites synced" in result.output
        assert "power" in result.output and "maximum window" in result.output

    def test_failed_site_exits_nonzero(self, sync_env, monkeypatch):
        failed = site_result(False, {"power": WINDOW_DETAIL})
        monkeypatch.setattr(orchestrator_module, "SyncOrchestrator", fake_orchestrator(failed))

        result = CliRunner().invoke(cli, ["sync"])

        assert result.exit_code != 0


# --- orchestrator failure handling -------------------------------------------------------------


@pytest.fixture
def two_sites(test_settings):
    test_settings.site_ids = "12345,67890"
    return test_settings


def only(settings, *types: str):
    """Run just these data types."""
    settings.skip_data_types = ",".join(sorted(settings.VALID_DATA_TYPES - set(types)))
    return settings


def site_payload(site_id: int) -> dict:
    return {**V2_SITE, "siteId": site_id, "name": f"Site {site_id}"}


class TestOrchestratorFailureHandling:
    async def test_one_failing_site_does_not_hide_the_other(self, test_engine, two_sites):
        settings = only(two_sites, "site", "environmental")
        client = client_with()

        async def site(site_id):
            return site_payload(site_id)

        async def environmental(site_id):
            if site_id == 67890:
                raise APIError("Server error", status_code=500)
            return {}

        client.get_site.side_effect = site
        client.get_environmental_benefits.side_effect = environmental

        summary = await SyncOrchestrator(client, test_engine, settings).sync_all()

        assert (summary.total_sites, summary.successful_sites, summary.failed_sites) == (2, 1, 1)
        by_site = {r.site_id: r for r in summary.results}
        assert by_site[12345].success
        assert not by_site[67890].success
        assert "environmental" in by_site[67890].errors

    async def test_total_records_sums_all_sites(self, test_engine, two_sites):
        settings = only(two_sites, "site")
        client = client_with(get_site=V2_SITE)

        summary = await SyncOrchestrator(client, test_engine, settings).sync_all()

        assert summary.total_records == sum(sum(r.records_synced.values()) for r in summary.results)
        assert summary.total_records == 2

    async def test_strict_mode_aborts_on_first_error(self, test_engine, test_settings):
        settings = only(test_settings, "site", "environmental", "alert")
        settings.error_handling = "strict"
        client = client_with(
            get_site=V2_SITE,
            get_environmental_benefits=APIError("Server error", status_code=500),
            get_alerts=[],
        )

        with pytest.raises(APIError):
            await SyncOrchestrator(client, test_engine, settings).sync_site(SITE_ID)

        client.get_alerts.assert_not_called()  # later strategies never ran

    async def test_skip_mode_records_errors_and_continues(self, test_engine, test_settings):
        settings = only(test_settings, "site", "environmental", "alert")
        settings.error_handling = "skip"
        client = client_with(
            get_site=V2_SITE,
            get_environmental_benefits=APIError("Server error", status_code=500),
            get_alerts=[],
        )

        result = await SyncOrchestrator(client, test_engine, settings).sync_site(SITE_ID)

        assert not result.success
        assert result.errors["environmental"] == "Server error"
        assert result.records_synced["environmental"] == 0
        client.get_alerts.assert_awaited_once()

    @pytest.mark.parametrize(
        "fatal",
        [
            RateLimitError("API credit budget exhausted"),
            ConfigurationError("bad configuration"),
            AuthenticationError("sign in again"),
        ],
        ids=["rate_limit", "configuration", "authentication"],
    )
    async def test_fatal_errors_stop_the_sync_in_every_mode(
        self, fatal, test_engine, test_settings
    ):
        for mode in ("strict", "lenient", "skip"):
            settings = only(test_settings, "site", "environmental", "alert")
            settings.error_handling = mode
            client = client_with(get_site=V2_SITE, get_environmental_benefits=fatal, get_alerts=[])

            with pytest.raises(type(fatal)):
                await SyncOrchestrator(client, test_engine, settings).sync_site(SITE_ID)

            client.get_alerts.assert_not_called()

    async def test_fatal_error_stops_before_the_next_site(self, test_engine, two_sites):
        settings = only(two_sites, "site")
        client = client_with(get_site=RateLimitError("API credit budget exhausted"))

        with pytest.raises(RateLimitError):
            await SyncOrchestrator(client, test_engine, settings).sync_all()

        assert client.get_site.await_count == 1  # the second site was never attempted

    async def test_unexpected_site_error_is_recorded_in_lenient_mode(
        self, test_engine, two_sites, monkeypatch
    ):
        settings = only(two_sites, "site")
        orchestrator = SyncOrchestrator(client_with(get_site=V2_SITE), test_engine, settings)
        real = orchestrator.sync_site

        async def flaky(site_id, full=False):
            if site_id == 67890:
                raise RuntimeError("database is locked")
            return await real(site_id, full=full)

        monkeypatch.setattr(orchestrator, "sync_site", flaky)

        summary = await orchestrator.sync_all()

        failed = [r for r in summary.results if not r.success]
        assert len(failed) == 1
        assert failed[0].site_id == 67890
        assert failed[0].errors == {"sync": "database is locked"}
        assert summary.successful_sites == 1

    async def test_unexpected_site_error_propagates_in_strict_mode(
        self, test_engine, two_sites, monkeypatch
    ):
        settings = only(two_sites, "site")
        settings.error_handling = "strict"
        orchestrator = SyncOrchestrator(client_with(get_site=V2_SITE), test_engine, settings)

        async def broken(site_id, full=False):
            raise RuntimeError("database is locked")

        monkeypatch.setattr(orchestrator, "sync_site", broken)

        with pytest.raises(RuntimeError, match="database is locked"):
            await orchestrator.sync_all()

    async def test_missing_site_ids_is_a_configuration_error(self, test_engine, test_settings):
        test_settings.site_ids = None

        with pytest.raises(ConfigurationError, match="SEH_SITE_IDS"):
            await SyncOrchestrator(client_with(), test_engine, test_settings).sync_all()

    async def test_site_name_is_none_when_the_site_was_never_stored(
        self, test_engine, test_settings
    ):
        settings = only(test_settings, "environmental")
        client = client_with(get_environmental_benefits={})

        result = await SyncOrchestrator(client, test_engine, settings).sync_site(SITE_ID)

        assert result.site_name is None


class TestOrchestratorReporting:
    async def test_get_sites_delegates_to_the_client(self, test_engine, test_settings):
        client = client_with(get_sites=[site_payload(SITE_ID)])

        sites = await SyncOrchestrator(client, test_engine, test_settings).get_sites()

        assert sites == [site_payload(SITE_ID)]

    async def test_sync_status_lists_each_data_type_after_a_sync(self, test_engine, test_settings):
        settings = only(test_settings, "site", "environmental")
        client = client_with(
            get_site=V2_SITE,
            get_environmental_benefits=APIError("Server error", status_code=500),
        )
        orchestrator = SyncOrchestrator(client, test_engine, settings)
        await orchestrator.sync_site(SITE_ID)

        (status,) = orchestrator.get_sync_status()

        assert status["site_id"] == SITE_ID
        assert status["site_name"] == "Test Site"
        assert set(status["data_types"]) >= {"site"}
        assert status["data_types"]["site"]["status"] == "success"

    def test_sync_status_is_empty_before_any_sync(self, test_engine, test_settings):
        assert SyncOrchestrator(client_with(), test_engine, test_settings).get_sync_status() == []


class TestPowerFlowIsOptional:
    async def test_403_on_this_plan_is_not_a_failure(self, test_session, test_settings, site):
        """power-flow has returned 403 since 2026-10-26 on this plan; power must still sync."""
        client = client_with(
            get_power=[{"timestamp": "2026-10-12T12:15:00-04:00", "value": 1.0}],
            get_power_flow=APIError("Tier does not permit access", status_code=403),
        )

        count = await PowerSyncStrategy(client, test_session, test_settings).sync(
            SITE_ID, full=True
        )

        assert count == 1
        assert test_session.scalars(select(PowerFlow)).first() is None
        row = test_session.scalars(
            select(SyncMetadata).where(SyncMetadata.data_type == "power")
        ).one()
        assert row.status == "success"
