from __future__ import annotations

import json
import uuid

from chamber_ctl.data.batch_analysis import ConfidenceLevel, EvidenceProvenance
from chamber_ctl.data.batch_events import (
    CONTROLLER_ACTION_KIND,
    CONTROLLER_PHASE_KIND,
    COORDINATOR_ASSESSMENT_KIND,
    STREAM_END_KIND,
    STREAM_START_KIND,
    BatchEvent,
    BatchEventIssue,
    BatchEventStream,
    BatchEventTimeline,
)
from chamber_ctl.data.batch_time_accounting import (
    BatchTimeAccounting,
    reduce_batch_time_accounting,
)


def _event(
    stream: BatchEventStream,
    kind: str,
    monotonic_ns: int,
    unix_ns: int,
    payload: dict | None = None,
) -> BatchEvent:
    return stream.event(
        kind,
        payload,
        producer_monotonic_ns=monotonic_ns,
        producer_unix_ns=unix_ns,
        ingest_unix_ns=unix_ns + 1,
    )


def _phase(previous_phase: str | None, phase: str) -> dict[str, object]:
    return {
        "previous_phase": previous_phase,
        "phase": phase,
        "message": f"Entered {phase}",
    }


def _assessment(run_uuid: uuid.UUID) -> dict[str, object]:
    return {
        "decision": {
            "kind": "wait_active",
            "message": "Exposure is active.",
            "reason_code": "controller_active",
            "blocking_component": "exposure_controller",
            "run_uuid": str(run_uuid),
            "sample": 2,
            "sample_number": 3,
            "settings": None,
        },
        "progress": [],
    }


def test_reduces_exact_phase_intervals_assessment_and_intervention() -> None:
    batch_uuid = uuid.uuid4()
    session_uuid = uuid.uuid4()
    run_uuid = uuid.uuid4()
    stream = BatchEventStream(batch_uuid, session_uuid)
    events = (
        _event(stream, STREAM_START_KIND, 100, 1_000, {}),
        _event(stream, COORDINATOR_ASSESSMENT_KIND, 110, 1_010, _assessment(run_uuid)),
        _event(stream, CONTROLLER_PHASE_KIND, 120, 1_020, _phase("idle", "wait_active")),
        _event(
            stream,
            CONTROLLER_ACTION_KIND,
            140,
            1_040,
            {"action": "metric.repair", "stage": "result", "ok": True, "error": None},
        ),
        _event(
            stream,
            CONTROLLER_PHASE_KIND,
            170,
            1_070,
            _phase("wait_active", "starting"),
        ),
        _event(
            stream,
            CONTROLLER_PHASE_KIND,
            200,
            1_100,
            _phase("starting", "completed"),
        ),
        _event(stream, STREAM_END_KIND, 240, 1_140, {"outcome": "completed"}),
    )

    result = reduce_batch_time_accounting(BatchEventTimeline(events, True, ()))

    assert result.complete
    assert [interval.phase for interval in result.phase_intervals] == [
        "wait_active",
        "starting",
        "completed",
    ]
    assert [interval.duration_ns for interval in result.phase_intervals] == [50, 30, 40]
    assert result.observed_phase_duration_ns == 120
    assert [interval.duration_ns for interval in result.session_intervals] == [140]
    assert result.observed_controller_duration_ns == 140
    assert result.elapsed_lower_bound_ns == 140
    assert result.elapsed_upper_bound_ns == 140
    first = result.phase_intervals[0]
    assert first.decision_kind == "wait_active"
    assert first.reason_code == "controller_active"
    assert first.blocking_component == "exposure_controller"
    assert first.run_uuid == run_uuid
    assert first.sample == 2
    assert first.confidence is ConfidenceLevel.HIGH
    assert first.provenance is EvidenceProvenance.RECONSTRUCTED
    assert len(result.interventions) == 1
    intervention = result.interventions[0]
    assert intervention.action == "metric.repair"
    assert intervention.stage == "result"
    assert intervention.detail == {"error": None, "ok": True}
    assert intervention.provenance is EvidenceProvenance.OBSERVED

    encoded = result.to_dict()
    json.dumps(encoded, allow_nan=False)
    assert BatchTimeAccounting.from_dict(encoded) == result


def test_does_not_measure_across_controller_sessions_and_preserves_recovery_bound() -> None:
    batch_uuid = uuid.uuid4()
    first_stream = BatchEventStream(batch_uuid, uuid.uuid4())
    second_stream = BatchEventStream(batch_uuid, uuid.uuid4())
    first_events = (
        _event(first_stream, STREAM_START_KIND, 100, 1_000),
        _event(first_stream, CONTROLLER_PHASE_KIND, 120, 1_020, _phase("idle", "running")),
        _event(first_stream, STREAM_END_KIND, 160, 1_060),
    )
    second_events = (
        _event(second_stream, STREAM_START_KIND, 5, 1_600),
        _event(second_stream, CONTROLLER_PHASE_KIND, 10, 1_610, _phase("idle", "waiting")),
        _event(second_stream, STREAM_END_KIND, 30, 1_630),
    )

    result = reduce_batch_time_accounting(
        BatchEventTimeline(first_events + second_events, True, ())
    )

    assert result.complete
    assert [interval.duration_ns for interval in result.phase_intervals] == [40, 20]
    assert result.observed_phase_duration_ns == 60
    assert [interval.duration_ns for interval in result.session_intervals] == [60, 25]
    assert result.observed_controller_duration_ns == 85
    assert len(result.recovery_gaps) == 1
    gap = result.recovery_gaps[0]
    assert gap.previous_event_id == first_events[-1].event_id
    assert gap.next_event_id == second_events[0].event_id
    assert gap.lower_bound_ns == 0
    assert gap.upper_bound_ns == 540
    assert gap.confidence is ConfidenceLevel.MEDIUM
    assert gap.provenance is EvidenceProvenance.RECONSTRUCTED
    assert result.elapsed_lower_bound_ns == 85
    assert result.elapsed_upper_bound_ns == 625


def test_incomplete_stream_keeps_closed_intervals_and_reports_open_phase() -> None:
    batch_uuid = uuid.uuid4()
    stream = BatchEventStream(batch_uuid, uuid.uuid4())
    events = (
        _event(stream, STREAM_START_KIND, 10, 100),
        _event(stream, CONTROLLER_PHASE_KIND, 20, 110, _phase("idle", "first")),
        _event(stream, CONTROLLER_PHASE_KIND, 45, 135, _phase("first", "second")),
    )
    source_issue = BatchEventIssue(
        "stream_end",
        "Batch event stream has 0 end records.",
        stream.stream_id,
        stream.controller_session_uuid,
    )

    result = reduce_batch_time_accounting(BatchEventTimeline(events, False, (source_issue,)))

    assert not result.complete
    assert [interval.phase for interval in result.phase_intervals] == ["first"]
    assert result.session_intervals == ()
    assert result.phase_intervals[0].duration_ns == 25
    assert {issue.code for issue in result.issues} == {"stream_end", "open_phase_interval"}


def test_monotonic_regression_omits_only_the_invalid_interval() -> None:
    batch_uuid = uuid.uuid4()
    stream = BatchEventStream(batch_uuid, uuid.uuid4())
    events = (
        _event(stream, STREAM_START_KIND, 100, 1_000),
        _event(stream, CONTROLLER_PHASE_KIND, 200, 1_100, _phase("idle", "first")),
        _event(stream, CONTROLLER_PHASE_KIND, 150, 1_200, _phase("first", "second")),
        _event(stream, STREAM_END_KIND, 250, 1_300),
    )

    result = reduce_batch_time_accounting(BatchEventTimeline(events, True, ()))

    assert not result.complete
    assert [interval.phase for interval in result.phase_intervals] == ["second"]
    assert [interval.duration_ns for interval in result.session_intervals] == [150]
    assert result.phase_intervals[0].duration_ns == 100
    assert [issue.code for issue in result.issues] == ["monotonic_clock_regression"]


def test_wall_clock_regression_makes_only_recovery_upper_bound_unavailable() -> None:
    batch_uuid = uuid.uuid4()
    first_stream = BatchEventStream(batch_uuid, uuid.uuid4())
    second_stream = BatchEventStream(batch_uuid, uuid.uuid4())
    events = (
        _event(first_stream, STREAM_START_KIND, 10, 1_000),
        _event(first_stream, CONTROLLER_PHASE_KIND, 20, 1_010, _phase("idle", "first")),
        _event(first_stream, STREAM_END_KIND, 30, 1_020),
        _event(second_stream, STREAM_START_KIND, 5, 900),
        _event(second_stream, CONTROLLER_PHASE_KIND, 10, 910, _phase("idle", "second")),
        _event(second_stream, STREAM_END_KIND, 20, 920),
    )

    result = reduce_batch_time_accounting(BatchEventTimeline(events, True, ()))

    assert not result.complete
    gap = result.recovery_gaps[0]
    assert gap.lower_bound_ns == 0
    assert gap.upper_bound_ns is None
    assert gap.confidence is ConfidenceLevel.UNAVAILABLE
    assert gap.provenance is None
    assert result.elapsed_lower_bound_ns == 35
    assert result.elapsed_upper_bound_ns is None
    assert [issue.code for issue in result.issues] == ["wall_clock_regression"]