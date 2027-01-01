"""Base sync strategy."""

from abc import ABC, abstractmethod
from datetime import datetime, timedelta

import structlog
from sqlalchemy.orm import Session

from seh.api.client import SolarEdgeClient
from seh.config.settings import Settings
from seh.db.repositories.sync_metadata import SyncMetadataRepository
from seh.utils.exceptions import APIError

logger = structlog.get_logger(__name__)


def is_window_rejection(error: Exception) -> bool:
    """True if SolarEdge rejected the request's time window (HTTP 400, "maximum window of ...").

    Unlike a 400 for a data type the site does not have, this is a fault in the request and
    must be reported as a failure.
    """
    return (
        isinstance(error, APIError)
        and error.status_code == 400
        and "maximum window" in str(error).lower()
    )


class BaseSyncStrategy(ABC):
    """Base class for data type sync strategies."""

    data_type: str

    def __init__(
        self,
        client: SolarEdgeClient,
        session: Session,
        settings: Settings,
    ) -> None:
        """Initialize the sync strategy.

        Args:
            client: SolarEdge API client.
            session: Database session.
            settings: Application settings.
        """
        self.client = client
        self.session = session
        self.settings = settings
        self.sync_metadata_repo = SyncMetadataRepository(session)

    def get_last_sync(self, site_id: int) -> datetime | None:
        """Get the last sync timestamp for a site.

        Args:
            site_id: Site ID.

        Returns:
            Last sync timestamp or None if never synced.
        """
        metadata = self.sync_metadata_repo.get_by_site_and_type(site_id, self.data_type)
        if metadata and metadata.last_data_timestamp:
            return metadata.last_data_timestamp
        return None

    def get_start_time(self, site_id: int, lookback_days: int) -> datetime:
        """Get the start time for syncing data.

        Args:
            site_id: Site ID.
            lookback_days: Days to look back for initial sync.

        Returns:
            Start time for sync.
        """
        last_sync = self.get_last_sync(site_id)
        if last_sync:
            # Apply overlap buffer for incremental sync
            return last_sync - timedelta(minutes=self.settings.sync_overlap_minutes)
        else:
            # Initial sync with lookback
            return datetime.now() - timedelta(days=lookback_days)

    def update_sync_metadata(
        self,
        site_id: int,
        last_data_timestamp: datetime | None,
        records_synced: int,
        status: str = "success",
        error_message: str | None = None,
    ) -> None:
        """Update sync metadata after sync completes.

        Args:
            site_id: Site ID.
            last_data_timestamp: Timestamp of latest data synced.
            records_synced: Number of records synced.
            status: Sync status.
            error_message: Error message if failed.
        """
        if last_data_timestamp is None:
            # Never erase the high-water mark: after an error or an empty fetch the next
            # incremental sync must resume where data ends, not re-fetch the full lookback
            # (which would spend API credits on data already stored).
            last_data_timestamp = self.get_last_sync(site_id)

        self.sync_metadata_repo.upsert(
            site_id=site_id,
            data_type=self.data_type,
            last_sync_time=datetime.now(),
            last_data_timestamp=last_data_timestamp,
            records_synced=records_synced,
            status=status,
            error_message=error_message,
        )

    def skip_if_unavailable(self, site_id: int, error: Exception) -> bool:
        """Record a skip for endpoints this site or API plan does not offer.

        SolarEdge answers 403 for endpoints outside the account's API tier and 400/404 for
        data a site does not have. A 400 rejecting the request window is not such a case and
        is never skipped. Returns True if the error was handled as a skip.
        """
        if isinstance(error, APIError) and error.status_code in (400, 403, 404):
            if is_window_rejection(error):
                # A request we sent was too large. The data exists; skipping it would hide a
                # broken sync behind a "skipped" status (the December 2026 outage).
                return False
            logger.info(
                "Data type not available for site",
                site_id=site_id,
                data_type=self.data_type,
                status_code=error.status_code,
            )
            self.update_sync_metadata(site_id, None, 0, "skipped", str(error)[:500])
            return True
        return False

    @abstractmethod
    async def sync(self, site_id: int, full: bool = False) -> int:
        """Sync data for a site.

        Args:
            site_id: Site ID.
            full: If True, perform full sync ignoring last sync time.

        Returns:
            Number of records synced.
        """
        pass
