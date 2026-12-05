from __future__ import annotations

import uuid
from collections import Counter
from dataclasses import dataclass
from typing import Callable

from ipi_ecs.subsystems.run_events import (
    STREAM_END_KIND,
    RunEvent,
    RunEventTimeline,
)

from chamber_ctl.data.batch_analysis import EvidenceSourceReference, QualityIssue


CONTROLLER_LIFECYCLE_STREAM = "controller.lifecycle"
ACQUISITION_DIAGNOSTIC_STREAM = "acquisition.diagnostics"
LASER_DIAGNOSTIC_STREAM = "laser.diagnostics"
LIFECYCLE_PHASE_KIND = "lifecycle.phase"
LIFECYCLE_BLOCKERS_KIND = "lifecycle.blockers"
ACQUISITION_FINALIZATION_KIND = "acquisition.finalization"
LASER_READINESS_KIND = "laser.readiness"


def _required_text(name: str, value: object, *, maximum: int = 256) -> str:
    if not isinstance(value, str) or not value or value != value.strip() or len(value) > maximum:
        raise ValueError(f"{name} must be non-empty trimmed text of at most {maximum} characters.")
    return value


@dataclass(frozen=True)
class RunHealthInterval:
    category: str
    duration_ns: int
    stream_id: uuid.UUID
    start_event_id: uuid.UUID
    end_event_id: uuid.UUID
    sources: tuple[EvidenceSourceReference, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "category", _required_text("Run health category", self.category))
        if isinstance(self.duration_ns, bool) or not isinstance(self.duration_ns, int) or self.duration_ns < 0:
            raise ValueError("Run health interval duration must be a non-negative integer.")
        for name in ("stream_id", "start_event_id", "end_event_id"):
            if not isinstance(getattr(self, name), uuid.UUID):
                raise ValueError(f"Run health interval {name} must be a UUID.")
        sources = tuple(self.sources)
        if not sources or any(not isinstance(source, EvidenceSourceReference) for source in sources):
            raise ValueError("Run health intervals require evidence sources.")
        object.__setattr__(
            self,
            "sources",
            tuple(sorted(set(sources), key=lambda item: (item.kind, item.reference))),
        )


@dataclass(frozen=True)
class RunHealthEvidence:
    run_uuid: uuid.UUID
    source_present: bool
    complete: bool
    stream_names: tuple[str, ...]
    complete_stream_names: tuple[str, ...]
    lifecycle_phase_intervals: tuple[RunHealthInterval, ...]
    lifecycle_blocker_intervals: tuple[RunHealthInterval, ...]
    acquisition_finalization_intervals: tuple[RunHealthInterval, ...]
    laser_blocker_intervals: tuple[RunHealthInterval, ...]
    laser_diagnostic_intervals: tuple[RunHealthInterval, ...]
    acquisition_failure_counts: tuple[tuple[str, int], ...]
    laser_diagnostic_occurrence_counts: tuple[tuple[str, int], ...]
    source: EvidenceSourceReference
    issues: tuple[QualityIssue, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.run_uuid, uuid.UUID):
            raise ValueError("Run health evidence requires a run UUID.")
        if not isinstance(self.source_present, bool) or not isinstance(self.complete, bool):
            raise ValueError("Run health presence and completeness must be boolean.")
        for name in ("stream_names", "complete_stream_names"):
            values = tuple(getattr(self, name))
            if any(not isinstance(value, str) or not value for value in values):
                raise ValueError("Run health stream names must be non-empty text.")
            object.__setattr__(self, name, tuple(sorted(set(values))))
        if set(self.complete_stream_names) - set(self.stream_names):
            raise ValueError("Complete run health streams must be present streams.")
        for name in (
            "lifecycle_phase_intervals",
            "lifecycle_blocker_intervals",
            "acquisition_finalization_intervals",
            "laser_blocker_intervals",
            "laser_diagnostic_intervals",
        ):
            values = tuple(getattr(self, name))
            if any(not isinstance(value, RunHealthInterval) for value in values):
                raise ValueError(f"Run health {name} must contain intervals.")
            object.__setattr__(self, name, values)
        for name in ("acquisition_failure_counts", "laser_diagnostic_occurrence_counts"):
            values = tuple(getattr(self, name))
            if any(
                not isinstance(category, str)
                or not category
                or isinstance(count, bool)
                or not isinstance(count, int)
                or count < 1
                for category, count in values
            ):
                raise ValueError(f"Run health {name} contains an invalid count.")
            object.__setattr__(self, name, tuple(sorted(values)))
        if not isinstance(self.source, EvidenceSourceReference):
            raise ValueError("Run health evidence requires a source reference.")
        issues = tuple(self.issues)
        if any(not isinstance(issue, QualityIssue) for issue in issues):
            raise ValueError("Run health issues must be quality issues.")
        object.__setattr__(
            self,
            "issues",
            tuple(sorted(set(issues), key=lambda item: (item.code, item.message))),
        )


def _event_source(event: RunEvent, journal_source: EvidenceSourceReference) -> EvidenceSourceReference:
    return EvidenceSourceReference(
        "run_event",
        f"{event.run_id}/{event.stream_name}/{event.event_id}",
        journal_source.content_sha256,
    )


def _issue(
    code: str,
    message: str,
    event: RunEvent | None,
    journal_source: EvidenceSourceReference,
) -> QualityIssue:
    return QualityIssue(
        code,
        message,
        journal_source if event is None else _event_source(event, journal_source),
    )


def _phase_categories(event: RunEvent) -> tuple[str, ...]:
    return (_required_text("Lifecycle phase", event.payload.get("phase")),)


def _lifecycle_blocker_categories(event: RunEvent) -> tuple[str, ...]:
    subsystems = event.payload.get("subsystems")
    if not isinstance(subsystems, list):
        raise ValueError("Lifecycle blockers must contain a subsystem list.")
    categories = []
    for subsystem in subsystems:
        if not isinstance(subsystem, dict):
            raise ValueError("Lifecycle blocker subsystem must be an object.")
        if subsystem.get("required") is not True:
            continue
        state = _required_text("Lifecycle blocker state", subsystem.get("state"))
        if state == "ok":
            continue
        name = _required_text("Lifecycle blocker subsystem name", subsystem.get("subsystem_name"))
        categories.append(f"{name}:{state}")
    return tuple(sorted(set(categories)))


def _finalization_categories(event: RunEvent) -> tuple[str, ...]:
    return (_required_text("Acquisition finalization phase", event.payload.get("phase")),)


def _text_list(event: RunEvent, key: str) -> tuple[str, ...]:
    values = event.payload.get(key)
    if not isinstance(values, list):
        raise ValueError(f"Laser readiness {key} must be a list.")
    return tuple(sorted({_required_text(f"Laser readiness {key} item", value) for value in values}))


def _reduce_state_intervals(
    events: tuple[RunEvent, ...],
    *,
    state_kind: str,
    boundary_kinds: frozenset[str],
    categories: Callable[[RunEvent], tuple[str, ...]],
    dimension: str,
    journal_source: EvidenceSourceReference,
) -> tuple[tuple[RunHealthInterval, ...], Counter[str], tuple[QualityIssue, ...]]:
    intervals: list[RunHealthInterval] = []
    occurrences: Counter[str] = Counter()
    issues: list[QualityIssue] = []
    active: dict[str, RunEvent] = {}
    previous_categories: set[str] = set()
    for event in events:
        if event.kind != state_kind and event.kind not in boundary_kinds:
            continue
        if event.producer_monotonic_ns is None:
            issues.append(
                _issue(
                    f"missing_{dimension}_monotonic_timestamp",
                    f"{dimension.replace('_', ' ').title()} event has no producer monotonic timestamp.",
                    event,
                    journal_source,
                )
            )
            active.clear()
            previous_categories.clear()
            continue
        for category, start in active.items():
            if start.producer_monotonic_ns is None:
                continue
            duration_ns = event.producer_monotonic_ns - start.producer_monotonic_ns
            if duration_ns < 0:
                issues.append(
                    _issue(
                        f"invalid_{dimension}_duration",
                        f"{dimension.replace('_', ' ').title()} timestamps move backwards.",
                        event,
                        journal_source,
                    )
                )
                continue
            intervals.append(
                RunHealthInterval(
                    category,
                    duration_ns,
                    event.stream_id,
                    start.event_id,
                    event.event_id,
                    (
                        _event_source(start, journal_source),
                        _event_source(event, journal_source),
                    ),
                )
            )
        active = {}
        if event.kind in boundary_kinds:
            previous_categories.clear()
            continue
        try:
            current_categories = set(categories(event))
        except ValueError as exc:
            issues.append(
                _issue(
                    f"invalid_{dimension}_event",
                    str(exc),
                    event,
                    journal_source,
                )
            )
            previous_categories.clear()
            continue
        for category in current_categories - previous_categories:
            occurrences[category] += 1
        active = {category: event for category in current_categories}
        previous_categories = current_categories
    if active:
        issues.append(
            _issue(
                f"open_{dimension}_interval",
                f"{dimension.replace('_', ' ').title()} history ends with an open interval.",
                next(iter(active.values())),
                journal_source,
            )
        )
    return tuple(intervals), occurrences, tuple(issues)


def _acquisition_failure_counts(events: tuple[RunEvent, ...]) -> tuple[Counter[str], tuple[QualityIssue, ...]]:
    counts: Counter[str] = Counter()
    issues: list[QualityIssue] = []
    for event in events:
        payload = event.payload
        status = payload.get("status")
        category = None
        if event.kind == "acquisition.artifact_import" and status == "failed":
            category = "artifact_import"
        elif event.kind == "acquisition.analysis" and status == "failed":
            stage = payload.get("stage")
            category = f"analysis:{stage}" if isinstance(stage, str) and stage else "analysis:unknown"
        elif event.kind == "acquisition.product" and status == "failed":
            product = payload.get("product")
            category = f"product:{product}" if isinstance(product, str) and product else "product:unknown"
        elif event.kind == "acquisition.spool_release" and status == "failed":
            category = "spool_release"
        elif event.kind == "acquisition.stream_close" and status == "delivery_deferred":
            category = "event_stream_delivery"
        elif event.kind == ACQUISITION_FINALIZATION_KIND and payload.get("phase") == "deferred":
            category = "finalization_deferred"
        if category is not None:
            counts[category] += 1
    return counts, tuple(issues)


def reduce_run_health(
    run_uuid: uuid.UUID,
    timeline: RunEventTimeline,
    source: EvidenceSourceReference,
) -> RunHealthEvidence:
    if not isinstance(run_uuid, uuid.UUID):
        raise ValueError("Run health reduction requires a run UUID.")
    if not isinstance(timeline, RunEventTimeline):
        raise ValueError("Run health reduction requires a run event timeline.")
    if not isinstance(source, EvidenceSourceReference):
        raise ValueError("Run health reduction requires an evidence source.")
    if any(event.run_id != run_uuid for event in timeline.events):
        raise ValueError("Run event timeline contains events for another run.")

    issues = [
        QualityIssue(issue.code, issue.message, source)
        for issue in timeline.issues
    ]
    if not timeline.events:
        issues.append(
            _issue(
                "missing_run_event_history",
                "Run has no persisted event history.",
                None,
                source,
            )
        )

    stream_events: dict[uuid.UUID, list[RunEvent]] = {}
    for event in timeline.events:
        stream_events.setdefault(event.stream_id, []).append(event)

    lifecycle_phases: list[RunHealthInterval] = []
    lifecycle_blockers: list[RunHealthInterval] = []
    acquisition_finalization: list[RunHealthInterval] = []
    laser_blockers: list[RunHealthInterval] = []
    laser_diagnostics: list[RunHealthInterval] = []
    acquisition_failures: Counter[str] = Counter()
    laser_occurrences: Counter[str] = Counter()
    global_timeline_issue = any(issue.stream_id is None for issue in timeline.issues)
    incomplete_stream_ids = {
        issue.stream_id
        for issue in timeline.issues
        if issue.stream_id is not None
    }
    stream_completeness: dict[str, bool] = {}
    for values in stream_events.values():
        events = tuple(sorted(values, key=lambda event: event.sequence))
        stream_name = events[0].stream_name
        stream_complete = not global_timeline_issue and events[0].stream_id not in incomplete_stream_ids
        if any(event.stream_name != stream_name for event in events):
            issues.append(
                _issue(
                    "conflicting_run_event_stream_name",
                    "One run event stream ID has multiple stream names.",
                    events[0],
                    source,
                )
            )
            stream_completeness[stream_name] = False
            continue
        if stream_name == CONTROLLER_LIFECYCLE_STREAM:
            reduced, _occurrences, reduced_issues = _reduce_state_intervals(
                events,
                state_kind=LIFECYCLE_PHASE_KIND,
                boundary_kinds=frozenset((STREAM_END_KIND,)),
                categories=_phase_categories,
                dimension="lifecycle_phase",
                journal_source=source,
            )
            lifecycle_phases.extend(reduced)
            issues.extend(reduced_issues)
            stream_complete = stream_complete and not reduced_issues
            reduced, _occurrences, reduced_issues = _reduce_state_intervals(
                events,
                state_kind=LIFECYCLE_BLOCKERS_KIND,
                boundary_kinds=frozenset((LIFECYCLE_PHASE_KIND, STREAM_END_KIND)),
                categories=_lifecycle_blocker_categories,
                dimension="lifecycle_blocker",
                journal_source=source,
            )
            lifecycle_blockers.extend(reduced)
            issues.extend(reduced_issues)
            stream_complete = stream_complete and not reduced_issues
        elif stream_name == ACQUISITION_DIAGNOSTIC_STREAM:
            reduced, _occurrences, reduced_issues = _reduce_state_intervals(
                events,
                state_kind=ACQUISITION_FINALIZATION_KIND,
                boundary_kinds=frozenset((STREAM_END_KIND,)),
                categories=_finalization_categories,
                dimension="acquisition_finalization",
                journal_source=source,
            )
            acquisition_finalization.extend(reduced)
            issues.extend(reduced_issues)
            stream_complete = stream_complete and not reduced_issues
            counts, count_issues = _acquisition_failure_counts(events)
            acquisition_failures.update(counts)
            issues.extend(count_issues)
            stream_complete = stream_complete and not count_issues
        elif stream_name == LASER_DIAGNOSTIC_STREAM:
            reduced, _occurrences, reduced_issues = _reduce_state_intervals(
                events,
                state_kind=LASER_READINESS_KIND,
                boundary_kinds=frozenset((STREAM_END_KIND,)),
                categories=lambda event: _text_list(event, "blockers"),
                dimension="laser_blocker",
                journal_source=source,
            )
            laser_blockers.extend(reduced)
            issues.extend(reduced_issues)
            stream_complete = stream_complete and not reduced_issues
            reduced, occurrences, reduced_issues = _reduce_state_intervals(
                events,
                state_kind=LASER_READINESS_KIND,
                boundary_kinds=frozenset((STREAM_END_KIND,)),
                categories=lambda event: _text_list(event, "diagnostics"),
                dimension="laser_diagnostic",
                journal_source=source,
            )
            laser_diagnostics.extend(reduced)
            laser_occurrences.update(occurrences)
            issues.extend(reduced_issues)
            stream_complete = stream_complete and not reduced_issues
        stream_completeness[stream_name] = stream_completeness.get(stream_name, True) and stream_complete

    stream_names = tuple(sorted({event.stream_name for event in timeline.events}))
    return RunHealthEvidence(
        run_uuid=run_uuid,
        source_present=bool(timeline.events),
        complete=timeline.complete and bool(timeline.events) and not issues,
        stream_names=stream_names,
        complete_stream_names=tuple(
            name for name, complete in stream_completeness.items() if complete
        ),
        lifecycle_phase_intervals=tuple(lifecycle_phases),
        lifecycle_blocker_intervals=tuple(lifecycle_blockers),
        acquisition_finalization_intervals=tuple(acquisition_finalization),
        laser_blocker_intervals=tuple(laser_blockers),
        laser_diagnostic_intervals=tuple(laser_diagnostics),
        acquisition_failure_counts=tuple(acquisition_failures.items()),
        laser_diagnostic_occurrence_counts=tuple(laser_occurrences.items()),
        source=source,
        issues=tuple(issues),
    )