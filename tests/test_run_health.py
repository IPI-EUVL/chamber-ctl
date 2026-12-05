from __future__ import annotations

import uuid

from ipi_ecs.subsystems.run_events import RunEventStream, RunEventTimeline

from chamber_ctl.data.batch_analysis import EvidenceSourceReference
from chamber_ctl.data.run_health import reduce_run_health


def _events(stream: RunEventStream, values: tuple[tuple[str, dict, int], ...]):
    return tuple(
        stream.event(
            kind,
            payload,
            producer_unix_ns=monotonic_ns,
            producer_monotonic_ns=monotonic_ns,
            ingest_unix_ns=monotonic_ns,
        )
        for kind, payload, monotonic_ns in values
    )


def test_reducer_reconstructs_run_phases_blockers_finalization_and_laser_health() -> None:
    run_uuid = uuid.uuid4()
    producer = uuid.uuid4()
    lifecycle = RunEventStream(run_uuid, uuid.uuid4(), "controller.lifecycle", producer)
    acquisition = RunEventStream(run_uuid, uuid.uuid4(), "acquisition.diagnostics", producer)
    laser = RunEventStream(run_uuid, uuid.uuid4(), "laser.diagnostics", producer)
    events = (
        *_events(
            lifecycle,
            (
                ("stream.start", {}, 0),
                ("lifecycle.phase", {"phase": "PREINIT"}, 1_000_000_000),
                (
                    "lifecycle.blockers",
                    {
                        "subsystems": [
                            {
                                "subsystem_name": "Laser Sync",
                                "required": True,
                                "state": "pending",
                            }
                        ]
                    },
                    2_000_000_000,
                ),
                (
                    "lifecycle.blockers",
                    {
                        "subsystems": [
                            {
                                "subsystem_name": "Laser Sync",
                                "required": True,
                                "state": "ok",
                            }
                        ]
                    },
                    5_000_000_000,
                ),
                ("lifecycle.phase", {"phase": "RUNNING"}, 6_000_000_000),
                ("stream.end", {"outcome": "STOPPED"}, 10_000_000_000),
            ),
        ),
        *_events(
            acquisition,
            (
                ("stream.start", {}, 0),
                (
                    "acquisition.finalization",
                    {"phase": "draining capture", "detail": "waiting"},
                    10_000_000_000,
                ),
                (
                    "acquisition.finalization",
                    {"phase": "preparing dose analysis", "detail": "calculating"},
                    12_000_000_000,
                ),
                (
                    "acquisition.analysis",
                    {"status": "failed", "stage": "calculation"},
                    13_000_000_000,
                ),
                ("stream.end", {"outcome": "ABORTED"}, 15_000_000_000),
            ),
        ),
        *_events(
            laser,
            (
                ("stream.start", {}, 0),
                (
                    "laser.readiness",
                    {
                        "blockers": ["chopper_off"],
                        "diagnostics": ["chopper_disconnected"],
                    },
                    1_000_000_000,
                ),
                (
                    "laser.readiness",
                    {
                        "blockers": [],
                        "diagnostics": ["chopper_disconnected"],
                    },
                    3_000_000_000,
                ),
                (
                    "laser.readiness",
                    {"blockers": [], "diagnostics": []},
                    5_000_000_000,
                ),
                ("stream.end", {"outcome": "STOPPED"}, 6_000_000_000),
            ),
        ),
    )

    result = reduce_run_health(
        run_uuid,
        RunEventTimeline(events, True, ()),
        EvidenceSourceReference("run_resource", f"{run_uuid}/run_events.ndjson", "a" * 64),
    )

    assert result.complete is True
    assert result.complete_stream_names == (
        "acquisition.diagnostics",
        "controller.lifecycle",
        "laser.diagnostics",
    )
    assert [(item.category, item.duration_ns) for item in result.lifecycle_phase_intervals] == [
        ("PREINIT", 5_000_000_000),
        ("RUNNING", 4_000_000_000),
    ]
    assert [(item.category, item.duration_ns) for item in result.lifecycle_blocker_intervals] == [
        ("Laser Sync:pending", 3_000_000_000)
    ]
    assert [
        (item.category, item.duration_ns)
        for item in result.acquisition_finalization_intervals
    ] == [
        ("draining capture", 2_000_000_000),
        ("preparing dose analysis", 3_000_000_000),
    ]
    assert result.acquisition_failure_counts == (("analysis:calculation", 1),)
    assert [(item.category, item.duration_ns) for item in result.laser_blocker_intervals] == [
        ("chopper_off", 2_000_000_000)
    ]
    assert sum(
        item.duration_ns
        for item in result.laser_diagnostic_intervals
        if item.category == "chopper_disconnected"
    ) == 4_000_000_000
    assert result.laser_diagnostic_occurrence_counts == (("chopper_disconnected", 1),)


def test_reducer_marks_absent_legacy_history_incomplete() -> None:
    run_uuid = uuid.uuid4()

    result = reduce_run_health(
        run_uuid,
        RunEventTimeline((), True, ()),
        EvidenceSourceReference("run_resource", f"{run_uuid}/run_events.ndjson"),
    )

    assert result.source_present is False
    assert result.complete is False
    assert result.complete_stream_names == ()
    assert result.lifecycle_phase_intervals == ()
    assert {issue.code for issue in result.issues} == {"missing_run_event_history"}