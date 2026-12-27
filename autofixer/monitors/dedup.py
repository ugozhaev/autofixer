"""SQLite-backed fingerprint deduplication and error-storm circuit breaker."""
from datetime import datetime, timedelta, timezone
import time
from typing import Callable, Literal

from ..core.models import ErrorEvent, MonitorConfig
from ..observability.store import StateStore

DedupAction = Literal["create", "suppress", "storm_tripped"]


class ErrorDeduplicator:
    def __init__(self, store: StateStore, *, clock: Callable[[], float] = time.time):
        self.store = store
        self.clock = clock

    def evaluate(self, project_id: str, config: MonitorConfig, event: ErrorEvent) -> DedupAction:
        now = self.clock()
        existing = self.store.get_fingerprint(event.fingerprint)
        if existing is not None:
            if existing["status"] in ("ticketed", "pending_confirm", "suppressed") and float(existing["cooldown_until"]) > now:
                self.store.upsert_fingerprint(
                    fingerprint=event.fingerprint,
                    project_id=project_id,
                    monitor_name=config.name,
                    count_delta=event.count,
                    cooldown_until=float(existing["cooldown_until"]),
                    status=existing["status"],
                )
                return "suppress"

        # Storm protection: count new unique fingerprints in the last hour
        hour_ago = datetime.fromtimestamp(now - 3600, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        recent_unique = self.store.count_recent_fingerprints(project_id, hour_ago)
        if recent_unique >= config.storm_limit_per_hour:
            return "storm_tripped"

        return "create"

    def record_created(
        self,
        project_id: str,
        config: MonitorConfig,
        event: ErrorEvent,
        *,
        status: str,
        ticket_key: str = "",
    ) -> None:
        cooldown_until = self.clock() + config.dedup_cooldown_s
        self.store.upsert_fingerprint(
            fingerprint=event.fingerprint,
            project_id=project_id,
            monitor_name=config.name,
            count_delta=event.count,
            cooldown_until=cooldown_until,
            status=status,
            ticket_key=ticket_key,
        )
