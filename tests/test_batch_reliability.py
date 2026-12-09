from __future__ import annotations

import json
import uuid

import pytest
from ipi_ecs.subsystems.run_events import RunEventStream, RunEventTimeline

from chamber_ctl.data.analysis_policy import (
    DEFAULT_ANALYSIS_INCLUSION_POLICY,
    AnalysisPolicyField,
    InclusionFactSource,
    ResolvedInclusionFact,
)
from chamber_ctl.data.batch_analysis import (
    ConfidenceLevel,
    EvidenceProvenance,
    EvidenceSourceReference,
    EvidenceValue,
    QualityIssue,
)
from chamber_ctl.data.batch_events import (
    CONTROLLER_ACTION_KIND,
    CONTROLLER_PHASE_KIND,
    COORDINATOR_ASSESSMENT_KIND,
    STREAM_END_KIND,
    STREAM_START_KIND,
    BatchEventStream,
    BatchEventTimeline,
)
from chamber_ctl.data.batch_reliability import (
    COUNT_UNITS,
    BatchReliabilityInput,
    BatchReliabilityMetrics,
    BatchReliabilityRun,
    RunAcquisitionQuality,
    analyze_batch_reliability,
)
from chamber_ctl.data.batch_time_accounting import reduce_batch_time_accounting
from chamber_ctl.data.batch_utilization import (
    DOSE_UNITS,
    TIME_UNITS,
    BatchUtilizationRun,
    BatchUtilizationSample,
)
from chamber_ctl.data.run_health import reduce_run_health
from chamber_ctl.subsystems.batcher import ExecutionMode, ManifestStatus, TargetMode


def _source(reference: str) -> EvidenceSourceReference:
    return EvidenceSourceReference("fixture", reference)


def _number(value: float, units: str) -> EvidenceValue[float]:
    return EvidenceValue(
        value,
        ConfidenceLevel.HIGH,
        EvidenceProvenance.OBSERVED,
        (_source(f"value/{uuid.uuid4()}"),),
        units=units,
    )


def _text(value: str | None, name: str) -> EvidenceValue[str]:
    source = _source(f"run/{uuid.uuid4()}#{name}")
    if value is None:
        return EvidenceValue(
            None,
            ConfidenceLevel.UNAVAILABLE,
            None,
            (source,),
            (QualityIssue(f"missing_{name}", f"Missing {name}.", source),),
        )
    return EvidenceValue(value, ConfidenceLevel.HIGH, EvidenceProvenance.OBSERVED, (source,))


def _fact(value: str) -> ResolvedInclusionFact:
    return ResolvedInclusionFact(
        AnalysisPolicyField.SAMPLE_TYPE,
        value,
        InclusionFactSource.RUN_TAG,
    )


def _run(sample: int, dose: float, status: str, reason: str | None = None) -> BatchReliabilityRun:
    run_uuid = uuid.uuid4()
    return BatchReliabilityRun(
        BatchUtilizationRun(
            run_uuid,
            sample,
            _fact("production"),
            _source(f"run/{run_uuid}#sample_type"),
            _number(dose, DOSE_UNITS),
            _number(60.0, TIME_UNITS),
        ),
        _text(status, "status"),
        _text(reason, "end_reason"),
    )


def _health(run_uuid: uuid.UUID, *, acquisition_failure: bool):
    producer = uuid.uuid4()
    lifecycle = RunEventStream(run_uuid, uuid.uuid4(), "controller.lifecycle", producer)
    acquisition = RunEventStream(run_uuid, uuid.uuid4(), "acquisition.diagnostics", producer)
    laser = RunEventStream(run_uuid, uuid.uuid4(), "laser.diagnostics", producer)

    def event(stream, kind: str, payload: dict, timestamp_ns: int):
        return stream.event(
            kind,
            payload,
            producer_unix_ns=timestamp_ns,
            producer_monotonic_ns=timestamp_ns,
            ingest_unix_ns=timestamp_ns,
        )

    events = [
        event(lifecycle, "stream.start", {}, 0),
        event(lifecycle, "lifecycle.phase", {"phase": "PREINIT"}, 1_000_000_000),
        event(lifecycle, "stream.end", {"outcome": "STOPPED"}, 5_000_000_000),
        event(acquisition, "stream.start", {}, 0),
        event(
            acquisition,
            "acquisition.finalization",
            {"phase": "draining capture", "detail": "waiting"},
            10_000_000_000,
        ),
    ]
    if acquisition_failure:
        events.append(
            event(
                acquisition,
                "acquisition.analysis",
                {"status": "failed", "stage": "calculation"},
                11_000_000_000,
            )
        )
    events.extend(
        (
            event(acquisition, "stream.end", {"outcome": "STOPPED"}, 12_000_000_000),
            event(laser, "stream.start", {}, 0),
            event(
                laser,
                "laser.readiness",
                {"blockers": [], "diagnostics": ["chopper_disconnected"]},
                1_000_000_000,
            ),
            event(
                laser,
                "laser.readiness",
                {"blockers": [], "diagnostics": ["chopper_disconnected"]},
                2_000_000_000,
            ),
            event(
                laser,
                "laser.readiness",
                {"blockers": [], "diagnostics": []},
                3_000_000_000,
            ),
            event(laser, "stream.end", {"outcome": "STOPPED"}, 4_000_000_000),
        )
    )
    return reduce_run_health(
        run_uuid,
        RunEventTimeline(tuple(events), True, ()),
        _source(f"run/{run_uuid}/run_events.ndjson"),
    )


def _quality(captured: int, lost: int, ambiguous: int) -> RunAcquisitionQuality:
    source = _source(f"cadence/{uuid.uuid4()}")
    return RunAcquisitionQuality(
        EvidenceValue(
            captured,
            ConfidenceLevel.HIGH,
            EvidenceProvenance.RECONSTRUCTED,
            (source,),
            units=COUNT_UNITS,
        ),
        EvidenceValue(
            lost,
            ConfidenceLevel.LOW if ambiguous else ConfidenceLevel.MEDIUM,
            EvidenceProvenance.RECONSTRUCTED,
            (source,),
            units=COUNT_UNITS,
        ),
        EvidenceValue(
            ambiguous,
            ConfidenceLevel.HIGH,
            EvidenceProvenance.RECONSTRUCTED,
            (source,),
            units=COUNT_UNITS,
        ),
    )


def _assessment(
    run_uuid: uuid.UUID | None,
    sample: int | None,
    blocker: str | None,
    *,
    kind: str = "wait_active",
    reason: str = "run_active",
) -> dict:
    return {
        "decision": {
            "kind": kind,
            "message": "Waiting",
            "reason_code": reason,
            "blocking_component": blocker,
            "run_uuid": None if run_uuid is None else str(run_uuid),
            "sample": sample,
            "sample_number": None if sample is None else sample + 1,
            "settings": None,
        },
        "progress": [],
    }


def _accounting(batch_uuid: uuid.UUID, run_uuid: uuid.UUID):
    stream = BatchEventStream(batch_uuid, uuid.uuid4())
    events = (
        stream.event(
            STREAM_START_KIND,
            {},
            producer_unix_ns=1_000,
            producer_monotonic_ns=100,
            ingest_unix_ns=1_000,
        ),
        stream.event(
            COORDINATOR_ASSESSMENT_KIND,
            _assessment(run_uuid, 0, "active_run"),
            producer_unix_ns=1_010,
            producer_monotonic_ns=110,
            ingest_unix_ns=1_010,
        ),
        stream.event(
            CONTROLLER_PHASE_KIND,
            {"previous_phase": "idle", "phase": "wait_active", "message": "Waiting"},
            producer_unix_ns=1_020,
            producer_monotonic_ns=120,
            ingest_unix_ns=1_020,
        ),
        stream.event(
            CONTROLLER_ACTION_KIND,
            {"action": "metric.repair", "stage": "start", "run_uuid": str(run_uuid)},
            producer_unix_ns=1_030,
            producer_monotonic_ns=130,
            ingest_unix_ns=1_030,
        ),
        stream.event(
            COORDINATOR_ASSESSMENT_KIND,
            _assessment(None, None, None, kind="complete", reason="plan_complete"),
            producer_unix_ns=61_019_999_999,
            producer_monotonic_ns=60_000_000_119,
            ingest_unix_ns=61_019_999_999,
        ),
        stream.event(
            CONTROLLER_PHASE_KIND,
            {"previous_phase": "wait_active", "phase": "completed", "message": "Done"},
            producer_unix_ns=61_020_000_000,
            producer_monotonic_ns=60_000_000_120,
            ingest_unix_ns=61_020_000_000,
        ),
        stream.event(
            STREAM_END_KIND,
            {"outcome": "completed"},
            producer_unix_ns=91_020_000_000,
            producer_monotonic_ns=90_000_000_120,
            ingest_unix_ns=91_020_000_000,
        ),
    )
    return reduce_batch_time_accounting(BatchEventTimeline(events, True, ()))


def _batch() -> BatchReliabilityInput:
    batch_uuid = uuid.uuid4()
    first = _run(0, 100.0, "STOPPED", "target reached")
    failed = _run(1, 40.0, "ABORTED", "laser interlock")
    retry = _run(1, 60.0, "STOPPED", "target reached")
    samples = (
        BatchUtilizationSample(0, TargetMode.DOSE, 100.0, _fact("production"), _source("sample/0")),
        BatchUtilizationSample(1, TargetMode.DOSE, 100.0, _fact("production"), _source("sample/1")),
    )
    config = EvidenceValue(
        {"dose_tolerance_mj_cm2": 1.0, "time_tolerance_seconds": 5.0},
        ConfidenceLevel.HIGH,
        EvidenceProvenance.OBSERVED,
        (_source("coordinator-config"),),
    )
    return BatchReliabilityInput(
        batch_uuid,
        ManifestStatus.COMPLETED,
        ExecutionMode.AUTOMATIC,
        samples,
        (first, failed, retry),
        _accounting(batch_uuid, first.utilization.run_uuid),
        config,
        _source("manifest"),
    )


def test_reliability_aggregates_observed_outcomes_actions_and_durations() -> None:
    batch = _batch()

    result = analyze_batch_reliability((batch,), DEFAULT_ANALYSIS_INCLUSION_POLICY)

    assert result.exposure_attempt_count.value == 3
    assert result.aborted_exposure_count.value == 1
    assert result.abort_rate_percent.value == pytest.approx(100.0 / 3.0)
    assert result.abort_cause_counts.value == {"laser interlock": 1}
    assert result.completed_sample_count.value == 2
    assert result.first_pass_sample_count.value == 1
    assert result.first_pass_yield_percent.value == 50.0
    assert result.retry_attempt_count.value == 1
    assert result.retry_attempts_per_100_samples.value == 50.0
    assert result.terminal_batch_count.value == 1
    assert result.autonomous_completion_count.value == 1
    assert result.autonomous_completion_rate_percent.value == 100.0
    assert result.operator_intervention_count.value == 0
    assert result.metric_repair_attempt_count.value == 1
    assert result.metric_repairs_per_100_exposures.value == pytest.approx(100.0 / 3.0)
    assert result.controller_restart_count.value == 0
    assert [(item.category, item.total_seconds) for item in result.phase_durations] == [
        ("completed", 30.0),
        ("wait_active", 60.0),
    ]
    assert result.controller_blocker_durations[0].category == "active_run"
    assert result.controller_blocker_durations[0].p95_seconds == 60.0

    encoded = result.to_dict()
    json.dumps(encoded, allow_nan=False)
    assert BatchReliabilityMetrics.from_dict(encoded) == result


def test_missing_terminal_status_never_reduces_abort_or_sample_denominators() -> None:
    batch = _batch()
    bad_run = BatchReliabilityRun(
        batch.runs[0].utilization,
        _text(None, "status"),
        _text(None, "end_reason"),
    )
    batch = BatchReliabilityInput(
        batch.batch_uuid,
        batch.manifest_status,
        batch.execution_mode,
        batch.samples,
        (bad_run, *batch.runs[1:]),
        batch.time_accounting,
        batch.coordinator_config,
        batch.source,
    )

    result = analyze_batch_reliability((batch,), DEFAULT_ANALYSIS_INCLUSION_POLICY)

    assert result.exposure_attempt_count.value == 3
    assert result.aborted_exposure_count.confidence is ConfidenceLevel.UNAVAILABLE
    assert result.abort_rate_percent.confidence is ConfidenceLevel.UNAVAILABLE
    assert result.completed_sample_count.confidence is ConfidenceLevel.UNAVAILABLE
    assert result.first_pass_yield_percent.confidence is ConfidenceLevel.UNAVAILABLE


def test_complete_run_health_streams_produce_exact_counts_and_durations() -> None:
    batch = _batch()
    runs = tuple(
        BatchReliabilityRun(
            run.utilization,
            run.terminal_status,
            run.end_reason,
            _health(run.utilization.run_uuid, acquisition_failure=index == 1),
            _quality(100, index, 1 if index == 2 else 0),
        )
        for index, run in enumerate(batch.runs)
    )
    batch = BatchReliabilityInput(
        batch.batch_uuid,
        batch.manifest_status,
        batch.execution_mode,
        batch.samples,
        runs,
        batch.time_accounting,
        batch.coordinator_config,
        batch.source,
    )

    result = analyze_batch_reliability((batch,), DEFAULT_ANALYSIS_INCLUSION_POLICY)

    assert result.run_health_stream_coverage.confidence is ConfidenceLevel.HIGH
    assert result.run_health_stream_coverage.value == {
        "controller.lifecycle": {
            "expected_run_count": 3,
            "present_run_count": 3,
            "complete_run_count": 3,
        },
        "acquisition.diagnostics": {
            "expected_run_count": 3,
            "present_run_count": 3,
            "complete_run_count": 3,
        },
        "laser.diagnostics": {
            "expected_run_count": 3,
            "present_run_count": 3,
            "complete_run_count": 3,
        },
    }
    assert result.acquisition_failure_counts.value == {"analysis:calculation": 1}
    assert result.laser_diagnostic_occurrence_counts.value == {
        "chopper_disconnected": 3
    }
    assert result.run_lifecycle_phase_durations[0].category == "PREINIT"
    assert result.run_lifecycle_phase_durations[0].total_seconds == 12.0
    assert result.acquisition_finalization_durations[0].total_seconds == 6.0
    assert result.laser_diagnostic_durations[0].total_seconds == 6.0
    assert result.captured_pulse_count.value == 300
    assert result.inferred_lost_pulse_count.value == 3
    assert result.inferred_lost_pulse_count.confidence is ConfidenceLevel.LOW
    assert result.ambiguous_cadence_gap_count.value == 1
    assert result.pulse_capture_efficiency_percent.value == pytest.approx(100.0 * 300 / 303)
    assert result.pulse_capture_efficiency_percent.confidence is ConfidenceLevel.LOW


def test_mixed_test_batch_keeps_run_metrics_but_withholds_indivisible_batch_metrics() -> None:
    batch = _batch()
    test_sample = BatchUtilizationSample(
        1,
        TargetMode.DOSE,
        100.0,
        _fact("TEST"),
        _source("sample/1"),
    )
    mixed = BatchReliabilityInput(
        batch.batch_uuid,
        batch.manifest_status,
        batch.execution_mode,
        (batch.samples[0], test_sample),
        batch.runs,
        batch.time_accounting,
        batch.coordinator_config,
        batch.source,
    )

    result = analyze_batch_reliability((mixed,), DEFAULT_ANALYSIS_INCLUSION_POLICY)

    assert result.mixed_batch_ids == (batch.batch_uuid,)
    assert result.exposure_attempt_count.value == 3
    assert result.terminal_batch_count.value == 0
    assert result.autonomous_completion_rate_percent.confidence is ConfidenceLevel.UNAVAILABLE
    assert result.operator_interventions_per_100_exposures.confidence is ConfidenceLevel.UNAVAILABLE
    assert result.phase_durations == ()
    assert "mixed_inclusion_cohort" in {issue.code for issue in result.issues}