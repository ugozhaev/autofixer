"""Log/error monitor intake pipeline: sanitize -> deduplicate -> storm check -> ticket or confirm."""
from dataclasses import dataclass
from typing import Any
from uuid import NAMESPACE_URL, uuid4, uuid5

from ..core.models import MonitorConfig, ProjectProfile
from ..observability.journal import EventJournal
from ..observability.store import StateStore
from ..trackers.base import TrackerAdapter
from ..triage.formalizer import TicketFormalizer
from .base import LogMonitorSource
from .dedup import ErrorDeduplicator


@dataclass(frozen=True)
class MonitorRunSummary:
    created_tickets: tuple[str, ...]
    proposed_approvals: tuple[str, ...]
    suppressed: int
    storm_tripped: bool


class MonitorIntakePipeline:
    def __init__(
        self,
        *,
        store: StateStore,
        journal: EventJournal,
        dedup: ErrorDeduplicator | None = None,
        formalizer: TicketFormalizer | None = None,
    ):
        self.store = store
        self.journal = journal
        self.dedup = dedup or ErrorDeduplicator(store)
        self.formalizer = formalizer or TicketFormalizer()

    def process_monitor(
        self,
        profile: ProjectProfile,
        config: MonitorConfig,
        source: LogMonitorSource,
        tracker: TrackerAdapter,
    ) -> MonitorRunSummary:
        events = source.fetch_errors(config)
        created: list[str] = []
        approvals: list[str] = []
        suppressed = 0
        storm_tripped = False

        for ev in events:
            action = self.dedup.evaluate(profile.id, config, ev)
            if action == "suppress":
                suppressed += 1
                continue
            if action == "storm_tripped":
                storm_tripped = True
                self.journal.emit(
                    str(uuid4()),
                    "monitor_storm",
                    "paused",
                    {"monitor": config.name, "limit": config.storm_limit_per_hour},
                    project_id=profile.id,
                )
                break

            draft = self.formalizer.from_error_event(profile, ev)
            if config.intake_mode == "auto" and not profile.autonomy.approve_monitors:
                task = tracker.create_task(
                    title=draft.title,
                    description=draft.description,
                    labels=draft.labels,
                    task_type="Bug",
                )
                self.dedup.record_created(profile.id, config, ev, status="ticketed", ticket_key=task.key)
                self.journal.emit(
                    str(uuid4()),
                    "monitor_ticket",
                    "confirmed",
                    {"monitor": config.name, "fingerprint": ev.fingerprint, "ticket_key": task.key},
                    project_id=profile.id,
                    task_key=task.key,
                )
                created.append(task.key)
            else:
                approval_id = str(uuid5(NAMESPACE_URL, f"monitor/{profile.id}/{ev.fingerprint}"))
                self.store.create_approval(
                    approval_id,
                    run_id=approval_id,
                    project_id=profile.id,
                    kind="monitor_ticket",
                    payload={
                        "monitor": config.name,
                        "fingerprint": ev.fingerprint,
                        "title": draft.title,
                        "description": draft.description,
                    },
                )
                self.dedup.record_created(profile.id, config, ev, status="pending_confirm")
                self.journal.emit(
                    str(uuid4()),
                    "monitor_propose",
                    "paused",
                    {"monitor": config.name, "fingerprint": ev.fingerprint, "approval_id": approval_id},
                    project_id=profile.id,
                )
                approvals.append(approval_id)

        return MonitorRunSummary(
            created_tickets=tuple(created),
            proposed_approvals=tuple(approvals),
            suppressed=suppressed,
            storm_tripped=storm_tripped,
        )
