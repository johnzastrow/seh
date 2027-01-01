"""Command-line interface for SolarEdge Harvest.

SolarEdge Harvest (seh) downloads data from SolarEdge solar monitoring servers
and stores it in a relational database (SQLite, PostgreSQL, or MariaDB).

Environment Variables:
    SEH_OAUTH_CLIENT_ID      OAuth client ID of your developer.solaredge.com app (required)
    SEH_OAUTH_CLIENT_SECRET  OAuth client secret of that app (required)
    SEH_SITE_IDS             Comma-separated site IDs to sync (required)
    SEH_DATABASE_URL     Database connection URL (default: sqlite:///./seh.db)
    SEH_LOG_LEVEL        Logging level: DEBUG, INFO, WARNING, ERROR (default: INFO)
    SEH_LOG_FILE         Log file path (optional, logs to console if not set)

See .env.example for all configuration options.
"""

import asyncio
import csv
import json
import os
from datetime import date, datetime

import click
from rich.console import Console
from rich.table import Table

from seh import __version__

console = Console()


# =============================================================================
# Help text constants
# =============================================================================

MAIN_HELP = """
SolarEdge Harvest - Download SolarEdge monitoring data to a database.

SEH connects to the SolarEdge Monitoring API and downloads site information,
energy production, power readings, equipment data, and more into a local or
remote database for analysis and reporting.

QUICK START:
  1. Create an app with Site Access at https://developer.solaredge.com/
     (redirect URI http://127.0.0.1:8765/callback), then add to .env:
     SEH_OAUTH_CLIENT_ID=...
     SEH_OAUTH_CLIENT_SECRET=...
     SEH_SITE_IDS=1234567

  2. Sign in once (see 'seh auth --help' for headless servers):
     seh auth login

  3. Initialize the database:
     seh init-db

  4. Check API connectivity:
     seh check-api

  5. Sync data from SolarEdge:
     seh sync

EXAMPLES:
  # Basic sync (incremental, all sites)
  seh sync

  # Full sync (ignore last sync time)
  seh sync --full

  # Sync specific sites only
  seh sync --sites 123456,789012

  # Check sync status with diagnostics
  seh status --diagnostics

  # Export energy data to CSV
  seh export energy --start 2024-01-01 --end 2024-12-31

  # Export to Excel format
  seh export energy --format xlsx -o report.xlsx

  # Use a different config file
  seh -c /path/to/config.env sync

CONFIGURATION:
  Configuration is loaded from environment variables with the SEH_ prefix.
  You can use a .env file or set them directly in your environment.

  Required:
    SEH_OAUTH_CLIENT_ID     OAuth client ID (developer.solaredge.com app)
    SEH_OAUTH_CLIENT_SECRET OAuth client secret
    SEH_SITE_IDS            Comma-separated site IDs (V2 cannot list sites)

  Sign-in and API budget:
    SEH_TOKEN_FILE          OAuth token file (default: ~/.config/seh/tokens.json)
    SEH_USAGE_FILE          API credit ledger (default: ~/.config/seh/usage.json)
    SEH_API_MONTHLY_CREDITS Monthly credit budget (default: 2000, Free tier)
    SEH_API_PER_MINUTE_LIMIT  Calls per minute (default: 10, Free tier)

  Database:
    SEH_DATABASE_URL       Connection URL (default: sqlite:///./seh.db)
                           Examples:
                           - postgresql+psycopg://user:pass@host:5432/db
                           - mariadb+mariadbconnector://user:pass@host:3306/db

  Sync options:
    SEH_SKIP_DATA_TYPES    Comma-separated data types to skip (e.g., meter,alert)
                           Run 'seh check-api' to auto-detect unavailable endpoints
    SEH_ENERGY_LOOKBACK_DAYS   Days of energy data for first sync (default: 365)
    SEH_POWER_LOOKBACK_DAYS    Days of power data for first sync (default: 7)
    SEH_POWER_TIME_UNIT        Power data resolution (default: QUARTER_HOUR)
                               Options: QUARTER_HOUR, HOUR, DAY, WEEK, MONTH, YEAR

  Error handling:
    SEH_ERROR_HANDLING     Mode: strict, lenient, skip (default: lenient)
    SEH_MAX_RETRIES        Max API retry attempts (default: 3)

  Email notifications:
    SEH_SMTP_ENABLED       Enable email notifications (default: false)
    SEH_SMTP_HOST          SMTP server hostname
    SEH_SMTP_PORT          SMTP port (default: 587)
    SEH_SMTP_USERNAME      SMTP authentication username
    SEH_SMTP_PASSWORD      SMTP authentication password
    SEH_SMTP_FROM_EMAIL    Sender email address
    SEH_SMTP_TO_EMAILS     Comma-separated recipient email addresses
    SEH_NOTIFY_ON_ERROR    Send email on sync errors (default: true)
    SEH_NOTIFY_ON_SUCCESS  Send email on successful sync (default: false)

SCHEDULING:
  Use cron or systemd timers to run seh on a schedule, as the user who ran
  'seh auth login'. Each sync costs about 8-10 API credits (Free tier: 2000
  per month), so run it at most a few times a day:

    # Once a day
    49 13 * * * cd /path/to/seh && uv run seh sync >> /var/log/seh.log 2>&1

    # Every 6 hours
    0 */6 * * * cd /path/to/seh && uv run seh sync

MORE INFORMATION:
  API Documentation: https://api-docs.solaredge.com/
  GitHub: https://github.com/johnzastrow/seh
  Upgrading from API V1: docs/MIGRATING_TO_API_V2.md
"""

SYNC_HELP = """
Synchronize data from SolarEdge monitoring servers to the database.

By default, performs an incremental sync starting from the last sync timestamp
with a configurable overlap buffer (default: 15 minutes) to catch any delayed data.

EXAMPLES:
  # Incremental sync (default)
  seh sync

  # Full sync - fetch all historical data
  seh sync --full

  # Sync specific sites only
  seh sync --sites 123456,789012

  # Sync a single site
  seh sync --sites 123456

  # Verbose output
  seh sync -v

SYNC BEHAVIOR:
  First sync:
    - Energy data: Last 365 days (configurable via SEH_ENERGY_LOOKBACK_DAYS)
    - Power data: Last 7 days (configurable via SEH_POWER_LOOKBACK_DAYS)
    - Equipment, alerts, environmental: All available data

  Subsequent syncs:
    - Fetches data since last sync time minus overlap buffer
    - Uses upsert (INSERT ON CONFLICT UPDATE) for idempotent updates

DATA TYPES SYNCED:
  - Sites: Installation details, location, timezone
  - Equipment: Inverters, optimizers, gateways
  - Energy: Daily and monthly production (Wh)
  - Power: 15-minute power readings (W)
  - Power Flow: PV, grid, load, storage power snapshots
  - Storage: Battery status and telemetry
  - Meters: Revenue-grade meter data
  - Alerts: System alerts and notifications
  - Environmental: CO2 avoided

API LIMITS (SolarEdge API V2, Free tier):
  - 2000 credits per calendar month (1 credit per request, no overage)
  - 10 requests per minute

  SEH paces requests automatically and keeps a monthly credit count in
  SEH_USAGE_FILE; it stops before the budget is exceeded. A daily
  incremental sync uses about 10 credits. See 'seh status --diagnostics'.
"""

STATUS_HELP = """
Show synchronization status for all sites in the database.

Displays the last sync time, last data timestamp, and record counts
for each data type per site. Use --diagnostics for additional
system health information.

EXAMPLES:
  # Basic status
  seh status

  # Full diagnostics (API health, DB status, rate limits)
  seh status --diagnostics

  # Status for specific sites only
  seh status --sites 123456,789012

OUTPUT COLUMNS:
  Data Type    - Type of data (energy, power, equipment, etc.)
  Last Sync    - Timestamp of last successful sync
  Last Data    - Timestamp of most recent data record
  Records      - Total number of records in database
  Status       - Success, Error, or Partial
"""

AUTH_HELP = """
Sign in to SolarEdge (Monitoring API V2, OAuth Site Access).

SolarEdge API V2 uses OAuth instead of a static API key. Sign in once with
'seh auth login'; seh then refreshes its token automatically on every run.
Tokens are stored in SEH_TOKEN_FILE (default ~/.config/seh/tokens.json) with
owner-only permissions.

SETUP:
  1. Create an app at https://developer.solaredge.com/ with Site Access and the
     redirect URI http://127.0.0.1:8765/callback
  2. Put its credentials and your site ID in .env:
       SEH_OAUTH_CLIENT_ID=...
       SEH_OAUTH_CLIENT_SECRET=...
       SEH_SITE_IDS=1234567
  3. Run: seh auth login

HEADLESS SERVERS:
  The sign-in page redirects your browser to 127.0.0.1:8765, i.e. the machine the
  browser runs on. To sign in on a server without a browser, forward the port
  from your desktop first and keep the session open:

    ssh -L 8765:127.0.0.1:8765 user@server
    seh auth login            (on the server, then open the printed URL locally)

  Or use 'seh auth login --paste' and paste the address of the page the browser
  lands on (it will fail to load; that is expected).

Signing in again is only needed if seh does not run for 30 days or the 24-month
grant expires.
"""


API_HELP = """
Low-level access to the SolarEdge Monitoring API V2, for diagnostics.

Uses seh's own sign-in, rate limiting, and monthly credit count. Each request
costs 1 API credit. Run it where seh normally syncs, because a sign-in must
only be used on one machine.
"""

API_GET_HELP = """
Fetch one V2 resource and print the raw JSON response.

PATH is relative to the V2 base URL. "{site}" in PATH is replaced with --site
(default: the first ID in SEH_SITE_IDS). Time ranges are not split, so stay
within SolarEdge's limits (QUARTER_HOUR 12 hours, HOUR 24 hours, DAY 1 month)
and give from/to as UTC instants.

The JSON goes to stdout (or --output); status messages go to stderr, so the
output can be piped, for example into jq.

EXAMPLES:

\b
  seh api get /sites/{site}
  seh api get /sites/{site}/alerts -p alerts-in-page=100
  seh api get /sites/{site}/storage/telemetry -p resolution=HOUR \\
      -p from=2026-10-12T00:00:00Z -p to=2026-10-12T12:00:00Z
  seh api get /sites/{site}/devices -p types=BATTERY -p types=METER -o devices.json
"""


EXPORT_HELP = """
Export data from the database to files for external analysis.

Supports CSV, JSON, Excel (.xlsx), and SQL dump formats.
Data can be filtered by site, date range, and other criteria.

EXAMPLES:
  # Export all sites to CSV
  seh export sites

  # Export energy data with date range
  seh export energy --start 2024-01-01 --end 2024-12-31

  # Export to JSON format
  seh export energy --format json -o energy.json

  # Export to Excel
  seh export energy --format xlsx -o report.xlsx

  # Filter by site
  seh export power --sites 123456 --start 2024-06-01

  # SQL dump of entire database
  seh export dump -o backup.sql

AVAILABLE EXPORTS:
  sites        - Site information (ID, name, location, peak power)
  energy       - Energy production readings (Wh, kWh)
  power        - Power readings (W, kW)
  equipment    - Inverters, optimizers, gateways
  telemetry    - Detailed inverter telemetry
  inventory    - Full equipment inventory
  environmental - CO2 savings, tree equivalents
  dump         - Full SQL database dump
"""


def get_event_loop() -> asyncio.AbstractEventLoop:
    """Get or create an event loop."""
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.new_event_loop()


def run_async(coro):
    """Run an async coroutine."""
    loop = get_event_loop()
    return loop.run_until_complete(coro)


def load_settings(config_path: str | None = None):
    """Load and validate settings.

    Args:
        config_path: Optional path to .env file.

    Returns:
        Validated Settings object.
    """
    # Clear cached settings so a changed environment or file is picked up
    from seh.config.settings import get_settings

    get_settings.cache_clear()

    try:
        from seh.config.logging import configure_logging

        settings = get_settings(config_path)
        configure_logging(settings)
        return settings
    except Exception as e:
        console.print(f"[red]Configuration error:[/red] {e}")
        console.print(
            "\n[yellow]Hint:[/yellow] Set SEH_OAUTH_CLIENT_ID, SEH_OAUTH_CLIENT_SECRET and "
            "SEH_SITE_IDS in .env, then run 'seh auth login'."
        )
        console.print("See .env.example for all available options.")
        raise SystemExit(1) from None


def parse_site_ids(sites_str: str | None) -> list[int] | None:
    """Parse comma-separated site IDs.

    Args:
        sites_str: Comma-separated site IDs or None.

    Returns:
        List of site IDs or None.
    """
    if not sites_str:
        return None
    try:
        return [int(s.strip()) for s in sites_str.split(",") if s.strip()]
    except ValueError:
        console.print("[red]Invalid site IDs format. Use comma-separated numbers.[/red]")
        raise SystemExit(1) from None


@click.group(help=MAIN_HELP)
@click.option(
    "--config",
    "-c",
    type=click.Path(exists=True),
    help="Path to a .env configuration file (default: .env in the current directory). Environment variables still take precedence.",
)
@click.option(
    "--verbose",
    "-v",
    is_flag=True,
    help="Enable verbose output (sets log level to DEBUG).",
)
@click.version_option(version=__version__, prog_name="seh")
@click.pass_context
def cli(ctx: click.Context, config: str | None, verbose: bool) -> None:
    """SolarEdge Harvest - Download SolarEdge data to a database."""
    ctx.ensure_object(dict)
    ctx.obj["config_path"] = config
    ctx.obj["verbose"] = verbose

    if verbose:
        os.environ["SEH_LOG_LEVEL"] = "DEBUG"


@cli.command(help="""
Initialize the database schema and views.

Creates all required tables and views in the configured database.
Safe to run multiple times - uses IF NOT EXISTS semantics.

EXAMPLES:
  # Initialize with default SQLite database
  seh init-db

  # Initialize PostgreSQL database
  SEH_DATABASE_URL="postgresql+psycopg://user:pass@localhost/seh" seh init-db

  # Initialize MariaDB database
  SEH_DATABASE_URL="mariadb+mariadbconnector://user:pass@localhost/seh" seh init-db

TABLES CREATED:
  seh_sites              - Site information
  seh_equipment          - Inverters, optimizers, gateways
  seh_batteries          - Storage units
  seh_energy_readings    - Daily/monthly energy production
  seh_power_readings     - 15-minute power data
  seh_power_flows        - PV, grid, load, storage snapshots
  seh_meters             - Meter devices
  seh_meter_readings     - Meter time-series data
  seh_alerts             - System alerts
  seh_environmental_benefits - CO2 savings
  seh_inventory          - Equipment inventory
  seh_inverter_telemetry - Detailed inverter data
  seh_optimizer_telemetry - Detailed optimizer data
  seh_sync_metadata      - Sync tracking

VIEWS CREATED:
  v_seh_site_summary     - Site overview
  v_seh_daily_energy     - Daily energy with kWh conversion
  v_seh_latest_power     - Most recent power per site
  v_seh_power_flow_current - Current power flow status
  v_seh_sync_status      - Sync status overview
  v_seh_equipment_list   - Equipment with site names
  v_seh_battery_status   - Battery status overview
  v_seh_energy_monthly   - Monthly energy aggregation
""")
@click.pass_context
def init_db(ctx: click.Context) -> None:
    """Initialize the database schema and views."""
    from seh.config.logging import get_logger
    from seh.db.engine import create_engine, create_tables
    from seh.db.views import create_views

    settings = load_settings(ctx.obj.get("config_path"))
    logger = get_logger(__name__)

    console.print("[bold]Initializing database...[/bold]")
    console.print(f"  Database: {settings.database_url.split('@')[-1] if '@' in settings.database_url else settings.database_url}")

    try:
        engine = create_engine(settings)
        create_tables(engine)
        console.print("  [green]Tables created[/green]")

        create_views(engine)
        console.print("  [green]Views created[/green]")

        console.print("\n[green]Database initialized successfully![/green]")
        logger.info("Database initialized", url=settings.database_url)
    except Exception as e:
        console.print(f"\n[red]Failed to initialize database:[/red] {e}")
        logger.error("Database initialization failed", error=str(e))
        raise SystemExit(1) from None


@cli.command(help="""
Check API connectivity and list available sites.

Verifies your SolarEdge sign-in and shows the sites configured in SEH_SITE_IDS.
Use this command to verify configuration before running sync.

By default, also probes all API endpoints to detect which ones are available
for your account (about 10 API credits). Endpoints that return errors (400, 403, etc.) can be
automatically excluded from future syncs to prevent log pollution.

EXAMPLES:
  # Basic API check with endpoint probing
  seh check-api

  # Skip endpoint probing
  seh check-api --no-probe

  # Probe and auto-update .env without prompting
  seh check-api --update-config

  # With custom config file
  seh -c production.env check-api

OUTPUT:
  Displays:
  - Available sites table (ID, name, status, peak power, last update)
  - Endpoint availability table showing which data types work/fail
  - Option to exclude failing endpoints from future syncs

TROUBLESHOOTING:
  "Not signed in" / "rejected"  - Run 'seh auth login'
  "HTTP 403"                    - Your API plan or sign-in does not cover this data
  "No sites configured"         - Set SEH_SITE_IDS
""")
@click.option(
    "--probe/--no-probe",
    default=True,
    help="Probe API endpoints to detect availability (default: enabled).",
)
@click.option(
    "--update-config",
    is_flag=True,
    help="Automatically update .env with exclusions (no prompt).",
)
@click.pass_context
def check_api(ctx: click.Context, probe: bool, update_config: bool) -> None:
    """Check API connectivity and list available sites."""
    from datetime import timedelta

    from seh.api.client import SolarEdgeClient
    from seh.config.logging import get_logger
    from seh.config.settings import update_env_file
    from seh.utils.exceptions import APIError

    settings = load_settings(ctx.obj.get("config_path"))
    logger = get_logger(__name__)

    console.print("[bold]Checking SolarEdge API connection...[/bold]")

    async def _check():
        async with SolarEdgeClient(settings) as client:
            sites = await client.get_sites()
            return client, sites

    async def _probe_endpoints(client: SolarEdgeClient, site_id: int) -> dict[str, dict]:
        """Probe each V2 endpoint once for a site (about 10 API credits).

        Returns:
            Dict mapping data_type to {status: str, code: int|None, notes: str}
        """
        from datetime import datetime

        results: dict[str, dict] = {}
        now = datetime.now()
        hour_ago = now - timedelta(hours=1)

        async def attempt(data_type: str, call, describe=lambda _r: "") -> None:
            try:
                response = await call()
                results[data_type] = {"status": "ok", "code": None, "notes": describe(response)}
            except APIError as e:
                results[data_type] = {"status": "error", "code": e.status_code, "notes": str(e)[:50]}

        def count_of(kind: str, label: str, plural: str):
            def describe(devices: list[dict]) -> str:
                n = sum(1 for d in devices if d.get("type") == kind)
                return f"{n} {label}(s)" if n else f"No {plural}"

            return describe

        await attempt("site", lambda: client.get_site(site_id))
        await attempt("equipment", lambda: client.get_devices(site_id), count_of("INVERTER", "inverter", "inverters"))
        await attempt(
            "inventory",
            lambda: client.get_devices(site_id),
            lambda devices: f"{len(devices)} device(s)",
        )
        await attempt("energy", lambda: client.get_energy(site_id, now.date(), now))
        await attempt(
            "power",
            lambda: client.get_power(site_id, hour_ago, now),
        )
        await attempt("power_details", lambda: client.get_meters_telemetry(site_id, hour_ago, now))
        await attempt("meter", lambda: client.get_devices(site_id), count_of("METER", "meter", "meters"))
        await attempt("storage", lambda: client.get_devices(site_id), count_of("BATTERY", "battery", "batteries"))
        await attempt("environmental", lambda: client.get_environmental_benefits(site_id))
        await attempt(
            "alert",
            lambda: client.get_alerts(site_id),
            lambda alerts: f"{len(alerts)} alert(s)" if alerts else "No alerts",
        )
        await attempt(
            "inverter_telemetry",
            lambda: client.get_inverters_telemetry(site_id, hour_ago, now),
            lambda inverters: f"{len(inverters)} inverter(s) reporting",
        )
        results["optimizer_telemetry"] = {
            "status": "error",
            "code": None,
            "notes": "Not available in API V2",
        }

        return results

    try:
        _, sites = run_async(_check())

        if not sites:
            console.print("[yellow]No sites configured (set SEH_SITE_IDS).[/yellow]")
            return

        # Display sites table
        table = Table(title="Available Sites")
        table.add_column("ID", style="cyan")
        table.add_column("Name", style="green")
        table.add_column("Status")
        table.add_column("Peak Power (kW)")
        table.add_column("Last Update")

        for site in sites:
            peak_power = site.get("peakPower")
            peak_str = f"{peak_power:.2f}" if peak_power else "-"

            last_update = site.get("lastUpdateTime")
            if last_update:
                try:
                    dt = datetime.fromisoformat(last_update.replace("Z", "+00:00"))
                    last_str = dt.strftime("%Y-%m-%d %H:%M")
                except (ValueError, AttributeError):
                    last_str = last_update
            else:
                last_str = "-"

            table.add_row(
                str(site.get("siteId")),
                site.get("name", "Unknown"),
                (site.get("activationStatus") or "-").title(),
                peak_str,
                last_str,
            )

        console.print(table)
        console.print(f"\n[green]Found {len(sites)} site(s)[/green]")

        # Endpoint probing
        if probe:
            first_site = sites[0]
            site_id = first_site.get("siteId")
            site_name = first_site.get("name", "Unknown")

            console.print(f"\n[bold]Probing API endpoints for site {site_id} ({site_name})...[/bold]")

            async def _do_probe():
                async with SolarEdgeClient(settings) as probe_client:
                    return await _probe_endpoints(probe_client, site_id)

            probe_results = run_async(_do_probe())

            # Display probe results
            probe_table = Table(title="Endpoint Availability")
            probe_table.add_column("Data Type", style="cyan")
            probe_table.add_column("Status")
            probe_table.add_column("Notes")

            failed_types: list[str] = []
            data_type_order = [
                "site", "equipment", "energy", "power", "power_details", "storage",
                "meter", "environmental", "alert", "inventory",
                "inverter_telemetry", "optimizer_telemetry",
            ]

            for data_type in data_type_order:
                result = probe_results.get(data_type, {})
                status = result.get("status", "unknown")
                code = result.get("code")
                notes = result.get("notes", "")

                if status == "ok":
                    status_str = "[green]OK[/green]"
                else:
                    status_str = f"[red]{code or 'Error'}[/red]"
                    failed_types.append(data_type)

                probe_table.add_row(data_type, status_str, notes[:40] if notes else "")

            console.print(probe_table)

            # Handle failures
            if failed_types:
                console.print(f"\n[yellow]Warning:[/yellow] {len(failed_types)} endpoint(s) unavailable: {', '.join(failed_types)}")

                # Check current skip list
                current_skip = settings.get_skip_data_types_list() or []
                env_path = ctx.obj.get("config_path") or ".env"
                new_skips = [t for t in failed_types if t not in current_skip]

                if new_skips:
                    all_skips = sorted(set(current_skip + new_skips))
                    skip_value = ",".join(all_skips)

                    if update_config:
                        # Auto-update without prompting
                        update_env_file("SEH_SKIP_DATA_TYPES", skip_value, env_path)
                        console.print(f"\n[green]Updated {env_path} with:[/green] SEH_SKIP_DATA_TYPES={skip_value}")
                    else:
                        # Prompt user
                        console.print("\nWould you like to exclude these from future syncs?")
                        console.print(f"This will set: SEH_SKIP_DATA_TYPES={skip_value}")
                        response = click.prompt(f"Update {env_path}?", type=click.Choice(["y", "n"], case_sensitive=False), default="y")

                        if response.lower() == "y":
                            update_env_file("SEH_SKIP_DATA_TYPES", skip_value, env_path)
                            console.print(f"\n[green]Updated {env_path} with:[/green] SEH_SKIP_DATA_TYPES={skip_value}")
                        else:
                            console.print(f"\n[yellow]Skipped {env_path} update[/yellow]")

                    console.print("\n[dim]Tip: Run 'seh check-api' again after SolarEdge plan changes to reassess.[/dim]")
                else:
                    console.print("\n[dim]All failing endpoints already in skip list.[/dim]")
            else:
                console.print("\n[green]All endpoints available![/green]")

        logger.info("API check successful", sites=len(sites))

    except Exception as e:
        console.print(f"[red]API check failed:[/red] {e}")
        logger.error("API check failed", error=str(e))
        raise SystemExit(1) from None


# =============================================================================
# Authentication (OAuth2 Site Access)
# =============================================================================


def _fail(message: str) -> None:
    console.print(f"[red]{message}[/red]")
    raise SystemExit(1)


def _browser_available() -> bool:
    """False on headless Linux/BSD, where opening a browser cannot work."""
    import sys

    if sys.platform.startswith(("linux", "freebsd", "openbsd")):
        return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
    return True


@cli.group(help=AUTH_HELP)
def auth() -> None:
    """Sign in to SolarEdge."""


@auth.command(
    "login",
    help="Sign in to SolarEdge and store OAuth tokens. See 'seh auth --help' for headless use.",
)
@click.option("--paste", is_flag=True, help="Paste the redirect URL instead of using the local listener.")
@click.option("--no-browser", is_flag=True, help="Print the sign-in URL without opening a browser.")
@click.option(
    "--timeout",
    type=click.IntRange(30, 1800),
    default=300,
    show_default=True,
    help="Seconds to wait for the sign-in redirect.",
)
@click.pass_context
def auth_login(ctx: click.Context, paste: bool, no_browser: bool, timeout: int) -> None:
    """Interactive OAuth sign-in."""
    import threading
    import webbrowser

    from seh.api.auth import OAuthTokenManager
    from seh.api.oauth_login import (
        CallbackResult,
        LoginRequest,
        build_authorize_url,
        ensure_port_free,
        parse_redirect_url,
        validate_callback,
        wait_for_callback,
    )
    from seh.utils.exceptions import SEHError

    settings = load_settings(ctx.obj.get("config_path"))
    try:
        site_ids = settings.require_site_ids()
        request = LoginRequest.new()
        url = build_authorize_url(settings, request)

        def validate(query: dict[str, str]) -> CallbackResult:
            return validate_callback(query, request, site_ids)

        if not paste:
            ensure_port_free(settings.oauth_redirect_port)

        console.print(
            "[bold]Sign in to SolarEdge[/bold] and approve access for site(s) "
            f"{', '.join(map(str, site_ids))}:\n"
        )
        console.print(url, soft_wrap=True)
        console.print()

        open_browser = not no_browser and _browser_available()
        if paste:
            if open_browser:
                webbrowser.open(url)
            console.print(
                "After approving, the browser lands on a page that fails to load. "
                "Copy that page's full address."
            )
            # Hidden: the pasted address contains the authorization code.
            pasted = click.prompt("Paste the address", hide_input=True)
            result = validate(parse_redirect_url(pasted))
        else:
            if not open_browser:
                port = settings.oauth_redirect_port
                console.print(
                    "[yellow]No browser on this machine.[/yellow] Open the URL above on your "
                    "desktop. If this is a remote server, first run on your desktop:\n"
                    f"  ssh -L {port}:127.0.0.1:{port} <user>@<this-server>\n"
                )
            ready = threading.Event()
            holder: dict[str, object] = {}

            def listen() -> None:
                try:
                    holder["result"] = wait_for_callback(
                        settings.oauth_redirect_port, timeout, validate, ready
                    )
                except Exception as exc:  # re-raised in the main thread
                    holder["error"] = exc

            thread = threading.Thread(target=listen, daemon=True)
            thread.start()
            ready.wait(5)
            if open_browser:
                webbrowser.open(url)
            console.print(
                f"Waiting up to {timeout}s for the sign-in redirect on "
                f"{settings.oauth_redirect_uri} ..."
            )
            thread.join()
            if "error" in holder:
                raise holder["error"]  # type: ignore[misc]
            result = holder["result"]  # type: ignore[assignment]

        manager = OAuthTokenManager(settings)
        tokens = run_async(
            manager.exchange_code(result.code, request.code_verifier, result.site_id)
        )
    except SEHError as exc:
        _fail(str(exc))
        return

    console.print(f"\n[green]Signed in[/green] for site {tokens.site_id}.")
    console.print(f"  Token file: {settings.token_path}")
    console.print(
        f"  Access token valid until: {tokens.expires_at.astimezone():%Y-%m-%d %H:%M %Z}"
    )


@auth.command("status", help="Show whether seh is signed in (uses no API credits).")
@click.option(
    "--refresh",
    is_flag=True,
    help="Also refresh the access token now, to prove the stored sign-in still works.",
)
@click.pass_context
def auth_status(ctx: click.Context, refresh: bool) -> None:
    """Show sign-in state without revealing tokens."""
    from datetime import UTC

    from seh.api.auth import OAuthTokenManager
    from seh.utils.exceptions import SEHError

    settings = load_settings(ctx.obj.get("config_path"))
    manager = OAuthTokenManager(settings)
    try:
        tokens = manager.store.load()
        if tokens is None:
            _fail(f"Not signed in (no token file at {settings.token_path}). Run 'seh auth login'.")
            return
        if refresh:
            run_async(manager.handle_unauthorized(tokens.access_token.get_secret_value()))
            tokens = manager.store.load() or tokens
    except SEHError as exc:
        _fail(str(exc))
        return

    now = datetime.now(UTC)
    state = "valid" if tokens.expires_at > now else "expired (renewed automatically on next use)"
    console.print("[green]Signed in[/green]")
    console.print(f"  Site: {tokens.site_id}")
    console.print(f"  Token file: {settings.token_path}")
    console.print(f"  Last refreshed: {tokens.obtained_at.astimezone():%Y-%m-%d %H:%M %Z}")
    console.print(
        f"  Access token: {state}, expires {tokens.expires_at.astimezone():%Y-%m-%d %H:%M %Z}"
    )
    if refresh:
        console.print("  [green]Refresh succeeded.[/green]")


@auth.command("logout", help="Revoke the stored sign-in at SolarEdge and delete the token file.")
@click.option("--yes", "-y", is_flag=True, help="Do not ask for confirmation.")
@click.pass_context
def auth_logout(ctx: click.Context, yes: bool) -> None:
    """Revoke and delete stored tokens."""
    from seh.api.auth import OAuthTokenManager
    from seh.utils.exceptions import SEHError

    settings = load_settings(ctx.obj.get("config_path"))
    if not yes:
        click.confirm("Sign out? Syncs will fail until you run 'seh auth login' again", abort=True)
    try:
        revoked = run_async(OAuthTokenManager(settings).revoke())
    except SEHError as exc:
        _fail(str(exc))
        return
    if revoked:
        console.print("[green]Signed out.[/green] SolarEdge revoked the token; local file deleted.")
    else:
        console.print(
            "[yellow]Local token file deleted, but SolarEdge did not confirm revocation.[/yellow] "
            "You can also remove access in your SolarEdge account."
        )


# =============================================================================
# Raw API access (diagnostics)
# =============================================================================


@cli.group(help=API_HELP)
def api() -> None:
    """Low-level SolarEdge API access."""


@api.command("get", help=API_GET_HELP)
@click.argument("path")
@click.option(
    "--param",
    "-p",
    "params",
    multiple=True,
    metavar="KEY=VALUE",
    help="Query parameter (repeatable; repeat a key to send it several times).",
)
@click.option("--site", type=int, help="Site ID for {site} in PATH (default: first SEH_SITE_IDS).")
@click.option(
    "--output",
    "-o",
    type=click.Path(dir_okay=False),
    help="Write the JSON to this file (created readable only by you) instead of stdout.",
)
@click.pass_context
def api_get(
    ctx: click.Context, path: str, params: tuple[str, ...], site: int | None, output: str | None
) -> None:
    """Print the raw JSON of one V2 request."""
    from seh.api.client import SolarEdgeClient, validate_raw_path
    from seh.utils.exceptions import APIError, SEHError

    settings = load_settings(ctx.obj.get("config_path"))
    err = Console(stderr=True)

    query: list[tuple[str, str]] = []
    for item in params:
        key, sep, value = item.partition("=")
        if not sep or not key:
            err.print(f"[red]Invalid --param {item!r}: use KEY=VALUE.[/red]")
            raise SystemExit(2)
        query.append((key, value))

    try:
        if "{site}" in path:
            path = path.replace("{site}", str(site or settings.require_site_ids()[0]))
        path = validate_raw_path(path)

        async def _get():
            async with SolarEdgeClient(settings) as client:
                data = await client.get_raw(path, query)
                return data, client.credits_used()

        data, usage = run_async(_get())
    except ValueError as e:
        err.print(f"[red]{e}[/red]")
        raise SystemExit(2) from None
    except APIError as e:
        err.print(f"[red]Request failed:[/red] {e}")
        raise SystemExit(1) from None
    except SEHError as e:
        err.print(f"[red]{e}[/red]")
        raise SystemExit(1) from None

    text = json.dumps(data, indent=2, ensure_ascii=False)
    if output:
        fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
        err.print(f"[green]Wrote {output}[/green]")
    else:
        click.echo(text)
    if usage:
        err.print(f"[dim]1 API credit used ({usage[1]} this month, {usage[0]}).[/dim]")


@cli.command(help=SYNC_HELP)
@click.option("--full", is_flag=True, help="Perform full sync (ignore last sync time).")
@click.option(
    "--sites",
    "-s",
    "sites_str",
    type=str,
    help="Comma-separated site IDs to sync (syncs all if not specified).",
)
@click.option(
    "--verbose",
    "-v",
    is_flag=True,
    help="Enable verbose output.",
)
@click.pass_context
def sync(ctx: click.Context, full: bool, sites_str: str | None, verbose: bool) -> None:
    """Synchronize data from SolarEdge to the database."""
    from seh.api.client import SolarEdgeClient
    from seh.config.logging import EmailNotifier, SyncStats, SyncSummary, get_logger
    from seh.db.engine import create_engine, create_tables
    from seh.sync.orchestrator import SyncOrchestrator

    if verbose:
        os.environ["SEH_LOG_LEVEL"] = "DEBUG"

    settings = load_settings(ctx.obj.get("config_path"))
    logger = get_logger(__name__)
    notifier = EmailNotifier(settings)

    # Parse site IDs from command line or settings
    site_ids = parse_site_ids(sites_str) or settings.get_site_ids_list()

    mode = "full" if full else "incremental"
    sites_info = f" (sites: {','.join(map(str, site_ids))})" if site_ids else " (all sites)"
    console.print(f"[bold]Starting {mode} sync{sites_info}...[/bold]")

    sync_summary = SyncSummary()

    async def _sync():
        engine = create_engine(settings)
        create_tables(engine)  # Ensure tables exist

        async with SolarEdgeClient(settings) as client:
            orchestrator = SyncOrchestrator(client, engine, settings)

            if site_ids:
                results = []
                for sid in site_ids:
                    result = await orchestrator.sync_site(sid, full=full)
                    results.append(result)
                return results
            else:
                summary = await orchestrator.sync_all(full=full)
                return summary.results

    try:
        results = run_async(_sync())

        # Display results
        table = Table(title="Sync Results")
        table.add_column("Site ID", style="cyan")
        table.add_column("Name")
        table.add_column("Status")
        table.add_column("Records")
        table.add_column("Duration")

        total_records = 0
        success_count = 0

        for result in results:
            status = "[green]Success[/green]" if result.success else "[red]Failed[/red]"
            records = sum(result.records_synced.values())
            total_records += records

            if result.success:
                success_count += 1

            # The notifier decides success or failure from these per-operation stats.
            # A site-level failure has an error with no record count, hence the union.
            for data_type in {**result.records_synced, **result.errors}:
                stats = SyncStats(
                    data_type=data_type,
                    site_id=result.site_id,
                    records_processed=result.records_synced.get(data_type, 0),
                )
                if data_type in result.errors:
                    stats.add_error(result.errors[data_type])
                sync_summary.add_stats(stats)

            table.add_row(
                str(result.site_id),
                result.site_name or "Unknown",
                status,
                str(records),
                f"{result.duration_seconds:.1f}s",
            )

        sync_summary.sites_processed = len(results)
        sync_summary.finish()

        console.print(table)
        console.print(f"\n[bold]Summary:[/bold] {success_count}/{len(results)} sites synced, {total_records} total records")

        # Show errors if any
        for result in results:
            if result.errors:
                console.print(f"\n[red]Errors for site {result.site_id}:[/red]")
                for data_type, error in result.errors.items():
                    console.print(f"  - {data_type}: {error}")

        logger.info(
            "Sync complete",
            mode=mode,
            sites=len(results),
            successful=success_count,
            records=total_records,
        )

        # Send email notification if configured
        notifier.notify_sync_complete(sync_summary)

    except Exception as e:
        console.print(f"[red]Sync failed:[/red] {e}")
        logger.error("Sync failed", error=str(e))
        if settings.notify_on_error:
            notifier.send_notification(
                subject="[SEH] Sync FAILED",
                body=f"SolarEdge Harvest sync failed on {mode} run.\n\nError: {e}",
            )
        raise SystemExit(1) from None

    # A site with errors is a failed sync: exit non-zero so cron and monitoring see it.
    if success_count < len(results):
        raise SystemExit(1)


@cli.command(help=STATUS_HELP)
@click.option(
    "--diagnostics",
    "-d",
    is_flag=True,
    help="Show full diagnostics (API health, DB status, rate limits).",
)
@click.option(
    "--sites",
    "-s",
    "sites_str",
    type=str,
    help="Comma-separated site IDs to show status for.",
)
@click.pass_context
def status(ctx: click.Context, diagnostics: bool, sites_str: str | None) -> None:
    """Show sync status for all sites."""
    from seh.api.client import SolarEdgeClient
    from seh.config.logging import get_logger
    from seh.db.engine import create_engine

    settings = load_settings(ctx.obj.get("config_path"))
    logger = get_logger(__name__)

    site_ids = parse_site_ids(sites_str)

    console.print("[bold]Sync Status[/bold]")

    # Show diagnostics if requested
    if diagnostics:
        console.print("\n[bold cyan]System Diagnostics[/bold cyan]")

        # Database status
        db_type = "SQLite" if "sqlite" in settings.database_url else \
                  "PostgreSQL" if "postgresql" in settings.database_url else \
                  "MariaDB" if "mariadb" in settings.database_url else "Unknown"
        console.print(f"  Database: {db_type}")
        console.print(f"  Connection: {settings.database_url.split('@')[-1] if '@' in settings.database_url else settings.database_url}")

        # API configuration
        console.print(f"\n  API Base URL: {settings.api_base_url}")
        console.print(f"  Max Concurrent: {settings.api_max_concurrent}")
        console.print(f"  Rate Limit: {settings.api_per_minute_limit} calls/minute")
        console.print(f"  Monthly Credit Budget: {settings.api_monthly_credits}")
        try:
            from seh.api.rate_limiter import CreditLedger

            month, used = CreditLedger(settings.usage_path, settings.api_monthly_credits).usage()
            console.print(f"  Credits Used ({month}): {used}")
        except OSError as e:
            console.print(f"  Credits Used: unavailable ({e})")
        console.print(f"  Request Timeout: {settings.api_timeout}s")

        # Sync configuration
        console.print(f"\n  Energy Lookback: {settings.energy_lookback_days} days")
        console.print(f"  Power Lookback: {settings.power_lookback_days} days")
        console.print(f"  Power Granularity: {settings.power_time_unit}")
        console.print(f"  Overlap Buffer: {settings.sync_overlap_minutes} minutes")
        console.print(f"  Error Handling: {settings.error_handling}")

        # Email configuration
        if settings.smtp_enabled:
            console.print("\n  Email Notifications: Enabled")
            console.print(f"  SMTP Host: {settings.smtp_host}:{settings.smtp_port}")
            console.print(f"  Notify on Error: {settings.notify_on_error}")
            console.print(f"  Notify on Success: {settings.notify_on_success}")
        else:
            console.print("\n  Email Notifications: Disabled")

        console.print("")

    try:
        engine = create_engine(settings)

        async def _status():
            async with SolarEdgeClient(settings) as client:
                from seh.sync.orchestrator import SyncOrchestrator
                orchestrator = SyncOrchestrator(client, engine, settings)
                return orchestrator.get_sync_status()

        statuses = run_async(_status())

        if not statuses:
            console.print("[yellow]No sites found in database. Run 'seh sync' first.[/yellow]")
            return

        # Filter by site IDs if specified
        if site_ids:
            statuses = [s for s in statuses if s.get("site_id") in site_ids]

        for site_status in statuses:
            console.print(f"\n[bold cyan]Site {site_status['site_id']}: {site_status['site_name']}[/bold cyan]")

            table = Table()
            table.add_column("Data Type")
            table.add_column("Last Sync")
            table.add_column("Last Data")
            table.add_column("Records")
            table.add_column("Status")

            data_types = site_status.get("data_types", {})
            if not data_types:
                console.print("  No sync data available")
                continue

            for data_type, info in data_types.items():
                last_sync = info.get("last_sync")
                last_data = info.get("last_data")
                records = info.get("records")
                sync_status = info.get("status", "unknown")

                last_sync_str = last_sync.strftime("%Y-%m-%d %H:%M") if last_sync else "-"
                last_data_str = last_data.strftime("%Y-%m-%d %H:%M") if last_data else "-"
                records_str = str(records) if records is not None else "-"

                if sync_status == "success":
                    status_str = "[green]Success[/green]"
                elif sync_status == "error":
                    status_str = "[red]Error[/red]"
                else:
                    status_str = sync_status

                table.add_row(data_type, last_sync_str, last_data_str, records_str, status_str)

            console.print(table)

        logger.info("Status displayed", sites=len(statuses))

    except Exception as e:
        console.print(f"[red]Failed to get status:[/red] {e}")
        logger.error("Status check failed", error=str(e))
        raise SystemExit(1) from None


@cli.group(help=EXPORT_HELP)
@click.pass_context
def export(ctx: click.Context) -> None:
    """Export data to CSV, JSON, Excel, or SQL dump files."""
    pass


def write_output(data: list[dict], output: str | None, format: str, name: str) -> None:
    """Write data to file or stdout.

    Args:
        data: List of dictionaries to export.
        output: Output file path or None for auto-generated.
        format: Output format (csv, json, or xlsx).
        name: Data name for auto-generated filename.
    """
    if not data:
        console.print("[yellow]No data to export.[/yellow]")
        return

    # Generate filename if not provided
    if output is None:
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        output = f"seh_{name}_{timestamp}.{format}"

    # Convert datetime objects to strings for JSON/CSV
    for row in data:
        for key, value in row.items():
            if isinstance(value, (datetime, date)):
                row[key] = value.isoformat()

    if format == "json":
        with open(output, "w") as f:
            json.dump(data, f, indent=2, default=str)
    elif format == "xlsx":
        try:
            import openpyxl
        except ImportError:
            console.print("[red]Excel export requires openpyxl. Install with:[/red]")
            console.print("  uv pip install openpyxl")
            raise SystemExit(1) from None

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = name

        # Write headers
        if data:
            headers = list(data[0].keys())
            ws.append(headers)

            # Write data rows
            for row in data:
                ws.append([row.get(h) for h in headers])

        wb.save(output)
    else:  # csv
        if data:
            with open(output, "w", newline="") as f:
                writer = csv.DictWriter(f, fieldnames=data[0].keys())
                writer.writeheader()
                writer.writerows(data)

    console.print(f"[green]Exported {len(data)} records to {output}[/green]")


@export.command("sites", help="""
Export site information to a file.

EXAMPLES:
  seh export sites                    # CSV to auto-named file
  seh export sites -f json            # JSON format
  seh export sites -f xlsx -o sites.xlsx  # Excel format
""")
@click.option("--format", "-f", type=click.Choice(["csv", "json", "xlsx"]), default="csv", help="Output format.")
@click.option("--output", "-o", type=click.Path(), help="Output file path.")
@click.pass_context
def export_sites(ctx: click.Context, format: str, output: str | None) -> None:
    """Export site information."""
    from seh.db.engine import create_engine, get_session
    from seh.db.repositories.site import SiteRepository

    settings = load_settings(ctx.obj.get("config_path"))
    engine = create_engine(settings)

    with get_session(engine) as session:
        repo = SiteRepository(session)
        sites = repo.get_all()

        data = []
        for site in sites:
            data.append({
                "id": site.id,
                "name": site.name,
                "status": site.status,
                "peak_power": site.peak_power,
                "city": site.city,
                "state": site.state,
                "country": site.country,
                "timezone": site.timezone,
                "installation_date": site.installation_date,
                "last_update_time": site.last_update_time,
                "primary_module_manufacturer": site.primary_module_manufacturer,
                "primary_module_model": site.primary_module_model,
            })

        write_output(data, output, format, "sites")


@export.command("energy", help="""
Export energy production readings.

Exports daily or monthly energy readings in Wh and kWh.

EXAMPLES:
  # All energy data
  seh export energy

  # Specific date range
  seh export energy --start 2024-01-01 --end 2024-12-31

  # Specific site to Excel
  seh export energy --sites 123456 -f xlsx -o energy_report.xlsx
""")
@click.option("--format", "-f", type=click.Choice(["csv", "json", "xlsx"]), default="csv", help="Output format.")
@click.option("--output", "-o", type=click.Path(), help="Output file path.")
@click.option("--sites", "-s", "sites_str", type=str, help="Comma-separated site IDs.")
@click.option("--start", type=click.DateTime(), help="Start date (YYYY-MM-DD).")
@click.option("--end", type=click.DateTime(), help="End date (YYYY-MM-DD).")
@click.pass_context
def export_energy(ctx: click.Context, format: str, output: str | None, sites_str: str | None, start: datetime | None, end: datetime | None) -> None:
    """Export energy readings."""
    from sqlalchemy import select

    from seh.db.engine import create_engine, get_session
    from seh.db.models.energy import EnergyReading
    from seh.db.models.site import Site

    settings = load_settings(ctx.obj.get("config_path"))
    engine = create_engine(settings)
    site_ids = parse_site_ids(sites_str)

    with get_session(engine) as session:
        stmt = select(EnergyReading, Site.name).join(Site)

        if site_ids:
            stmt = stmt.where(EnergyReading.site_id.in_(site_ids))
        if start:
            stmt = stmt.where(EnergyReading.reading_date >= start.date())
        if end:
            stmt = stmt.where(EnergyReading.reading_date <= end.date())

        stmt = stmt.order_by(EnergyReading.site_id, EnergyReading.reading_date)
        results = session.execute(stmt).all()

        data = []
        for reading, site_name in results:
            data.append({
                "site_id": reading.site_id,
                "site_name": site_name,
                "reading_date": reading.reading_date,
                "time_unit": reading.time_unit,
                "energy_wh": reading.energy_wh,
                "energy_kwh": round(reading.energy_wh / 1000, 2) if reading.energy_wh else None,
            })

        write_output(data, output, format, "energy")


@export.command("power", help="""
Export power readings.

Exports 15-minute power readings in W and kW.

EXAMPLES:
  # All power data
  seh export power

  # Specific date range
  seh export power --start 2024-06-01 --end 2024-06-30

  # Specific site
  seh export power --sites 123456
""")
@click.option("--format", "-f", type=click.Choice(["csv", "json", "xlsx"]), default="csv", help="Output format.")
@click.option("--output", "-o", type=click.Path(), help="Output file path.")
@click.option("--sites", "-s", "sites_str", type=str, help="Comma-separated site IDs.")
@click.option("--start", type=click.DateTime(), help="Start datetime (YYYY-MM-DD HH:MM:SS).")
@click.option("--end", type=click.DateTime(), help="End datetime (YYYY-MM-DD HH:MM:SS).")
@click.pass_context
def export_power(ctx: click.Context, format: str, output: str | None, sites_str: str | None, start: datetime | None, end: datetime | None) -> None:
    """Export power readings."""
    from sqlalchemy import select

    from seh.db.engine import create_engine, get_session
    from seh.db.models.power import PowerReading
    from seh.db.models.site import Site

    settings = load_settings(ctx.obj.get("config_path"))
    engine = create_engine(settings)
    site_ids = parse_site_ids(sites_str)

    with get_session(engine) as session:
        stmt = select(PowerReading, Site.name).join(Site)

        if site_ids:
            stmt = stmt.where(PowerReading.site_id.in_(site_ids))
        if start:
            stmt = stmt.where(PowerReading.timestamp >= start)
        if end:
            stmt = stmt.where(PowerReading.timestamp <= end)

        stmt = stmt.order_by(PowerReading.site_id, PowerReading.timestamp)
        results = session.execute(stmt).all()

        data = []
        for reading, site_name in results:
            data.append({
                "site_id": reading.site_id,
                "site_name": site_name,
                "timestamp": reading.timestamp,
                "power_watts": reading.power_watts,
                "power_kw": round(reading.power_watts / 1000, 2) if reading.power_watts else None,
            })

        write_output(data, output, format, "power")


@export.command("equipment", help="""
Export equipment list (inverters, optimizers, gateways).

EXAMPLES:
  seh export equipment
  seh export equipment --sites 123456 -f xlsx
""")
@click.option("--format", "-f", type=click.Choice(["csv", "json", "xlsx"]), default="csv", help="Output format.")
@click.option("--output", "-o", type=click.Path(), help="Output file path.")
@click.option("--sites", "-s", "sites_str", type=str, help="Comma-separated site IDs.")
@click.pass_context
def export_equipment(ctx: click.Context, format: str, output: str | None, sites_str: str | None) -> None:
    """Export equipment list."""
    from sqlalchemy import select

    from seh.db.engine import create_engine, get_session
    from seh.db.models.equipment import Equipment
    from seh.db.models.site import Site

    settings = load_settings(ctx.obj.get("config_path"))
    engine = create_engine(settings)
    site_ids = parse_site_ids(sites_str)

    with get_session(engine) as session:
        stmt = select(Equipment, Site.name).join(Site)

        if site_ids:
            stmt = stmt.where(Equipment.site_id.in_(site_ids))

        stmt = stmt.order_by(Equipment.site_id, Equipment.equipment_type, Equipment.name)
        results = session.execute(stmt).all()

        data = []
        for equip, site_name in results:
            data.append({
                "site_id": equip.site_id,
                "site_name": site_name,
                "serial_number": equip.serial_number,
                "name": equip.name,
                "manufacturer": equip.manufacturer,
                "model": equip.model,
                "equipment_type": equip.equipment_type,
                "cpu_version": equip.cpu_version,
                "connected_optimizers": equip.connected_optimizers,
                "last_report_date": equip.last_report_date,
            })

        write_output(data, output, format, "equipment")


@export.command("telemetry", help="""
Export inverter telemetry data.

EXAMPLES:
  seh export telemetry --sites 123456 --start 2024-06-01
  seh export telemetry --serial INV123456 -f xlsx
""")
@click.option("--format", "-f", type=click.Choice(["csv", "json", "xlsx"]), default="csv", help="Output format.")
@click.option("--output", "-o", type=click.Path(), help="Output file path.")
@click.option("--sites", "-s", "sites_str", type=str, help="Comma-separated site IDs.")
@click.option("--serial", type=str, help="Filter by inverter serial number.")
@click.option("--start", type=click.DateTime(), help="Start datetime (YYYY-MM-DD HH:MM:SS).")
@click.option("--end", type=click.DateTime(), help="End datetime (YYYY-MM-DD HH:MM:SS).")
@click.pass_context
def export_telemetry(ctx: click.Context, format: str, output: str | None, sites_str: str | None, serial: str | None, start: datetime | None, end: datetime | None) -> None:
    """Export inverter telemetry data."""
    from sqlalchemy import select

    from seh.db.engine import create_engine, get_session
    from seh.db.models.inverter_telemetry import InverterTelemetry
    from seh.db.models.site import Site

    settings = load_settings(ctx.obj.get("config_path"))
    engine = create_engine(settings)
    site_ids = parse_site_ids(sites_str)

    with get_session(engine) as session:
        stmt = select(InverterTelemetry, Site.name).join(Site)

        if site_ids:
            stmt = stmt.where(InverterTelemetry.site_id.in_(site_ids))
        if serial:
            stmt = stmt.where(InverterTelemetry.serial_number == serial)
        if start:
            stmt = stmt.where(InverterTelemetry.timestamp >= start)
        if end:
            stmt = stmt.where(InverterTelemetry.timestamp <= end)

        stmt = stmt.order_by(InverterTelemetry.site_id, InverterTelemetry.serial_number, InverterTelemetry.timestamp)
        results = session.execute(stmt).all()

        data = []
        for telem, site_name in results:
            data.append({
                "site_id": telem.site_id,
                "site_name": site_name,
                "serial_number": telem.serial_number,
                "timestamp": telem.timestamp,
                "total_active_power": telem.total_active_power,
                "total_energy": telem.total_energy,
                "temperature": telem.temperature,
                "inverter_mode": telem.inverter_mode,
                "ac_voltage": telem.ac_voltage,
                "ac_current": telem.ac_current,
                "ac_frequency": telem.ac_frequency,
                "power_limit": telem.power_limit,
            })

        write_output(data, output, format, "telemetry")


@export.command("inventory", help="""
Export equipment inventory items.

EXAMPLES:
  seh export inventory
  seh export inventory --sites 123456
""")
@click.option("--format", "-f", type=click.Choice(["csv", "json", "xlsx"]), default="csv", help="Output format.")
@click.option("--output", "-o", type=click.Path(), help="Output file path.")
@click.option("--sites", "-s", "sites_str", type=str, help="Comma-separated site IDs.")
@click.pass_context
def export_inventory(ctx: click.Context, format: str, output: str | None, sites_str: str | None) -> None:
    """Export inventory items."""
    from sqlalchemy import select

    from seh.db.engine import create_engine, get_session
    from seh.db.models.inventory import InventoryItem
    from seh.db.models.site import Site

    settings = load_settings(ctx.obj.get("config_path"))
    engine = create_engine(settings)
    site_ids = parse_site_ids(sites_str)

    with get_session(engine) as session:
        stmt = select(InventoryItem, Site.name).join(Site)

        if site_ids:
            stmt = stmt.where(InventoryItem.site_id.in_(site_ids))

        stmt = stmt.order_by(InventoryItem.site_id, InventoryItem.category, InventoryItem.name)
        results = session.execute(stmt).all()

        data = []
        for item, site_name in results:
            data.append({
                "site_id": item.site_id,
                "site_name": site_name,
                "name": item.name,
                "category": item.category,
                "manufacturer": item.manufacturer,
                "model": item.model,
                "serial_number": item.serial_number,
                "firmware_version": item.firmware_version,
            })

        write_output(data, output, format, "inventory")


@export.command("environmental", help="""
Export environmental benefits data (CO2 savings, tree equivalents).

EXAMPLES:
  seh export environmental
  seh export environmental -f xlsx -o environmental_report.xlsx
""")
@click.option("--format", "-f", type=click.Choice(["csv", "json", "xlsx"]), default="csv", help="Output format.")
@click.option("--output", "-o", type=click.Path(), help="Output file path.")
@click.option("--sites", "-s", "sites_str", type=str, help="Comma-separated site IDs.")
@click.pass_context
def export_environmental(ctx: click.Context, format: str, output: str | None, sites_str: str | None) -> None:
    """Export environmental benefits."""
    from sqlalchemy import select

    from seh.db.engine import create_engine, get_session
    from seh.db.models.environmental import EnvironmentalBenefits
    from seh.db.models.site import Site

    settings = load_settings(ctx.obj.get("config_path"))
    engine = create_engine(settings)
    site_ids = parse_site_ids(sites_str)

    with get_session(engine) as session:
        stmt = select(EnvironmentalBenefits, Site.name).join(Site)

        if site_ids:
            stmt = stmt.where(EnvironmentalBenefits.site_id.in_(site_ids))

        stmt = stmt.order_by(EnvironmentalBenefits.site_id)
        results = session.execute(stmt).all()

        data = []
        for env, site_name in results:
            data.append({
                "site_id": env.site_id,
                "site_name": site_name,
                "co2_saved": env.co2_saved,
                "so2_saved": env.so2_saved,
                "nox_saved": env.nox_saved,
                "co2_units": env.co2_units,
                "trees_planted": env.trees_planted,
                "light_bulbs": env.light_bulbs,
            })

        write_output(data, output, format, "environmental")


@export.command("dump", help="""
Export database to SQL dump file.

Creates a SQL dump that can be used to restore the database.
Supports SQLite, PostgreSQL, and MariaDB.

EXAMPLES:
  seh export dump                     # Auto-named file
  seh export dump -o backup.sql       # Specific filename

NOTE: For large databases, this may take some time and
produce large files. The dump file is created readable only by you,
and the database password is never put on the command line.
""")
@click.option("--output", "-o", type=click.Path(), help="Output file path.")
@click.pass_context
def export_dump(ctx: click.Context, output: str | None) -> None:
    """Export database to SQL dump."""
    from seh.db.dump import DumpError, dump_database

    settings = load_settings(ctx.obj.get("config_path"))

    if output is None:
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        output = f"seh_dump_{timestamp}.sql"

    try:
        dump_database(settings.database_url, output)
    except DumpError as e:
        console.print(f"[red]Dump failed:[/red] {e}")
        raise SystemExit(1) from None

    console.print(f"[green]Database exported to {output}[/green] (readable only by you)")

if __name__ == "__main__":
    cli()
