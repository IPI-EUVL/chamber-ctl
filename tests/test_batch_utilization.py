from __future__ import annotations

import json
import uuid

import pytest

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
    CONTROLLER_PHASE_KIND,
    STREAM_END_KIND,
    STREAM_START_KIND,
    BatchEventStream,
    BatchEventTimeline,
)
from chamber_ctl.data.batch_time_accounting import reduce_batch_time_accounting
from chamber_ctl.data.batch_utilization import (
    DOSE_UNITS,
    TIME_UNITS,
    BatchUtilizationMetrics,
    BatchUtilizationRun,
    BatchUtilizationSample,
    analyze_batch_utilization,
)
from chamber_ctl.data.reference_rate import REFERENCE_RATE_UNITS
from chamber_ctl.subsystems.batcher import TargetMode


def _source(reference: str) -> EvidenceSourceReference:
    return EvidenceSourceReference("fixture", reference)


def _evidence(
    value: float,
    units: str,
    reference: str,
    *,
    confidence: ConfidenceLevel = ConfidenceLevel.HIGH,
    provenance: EvidenceProvenance = EvidenceProvenance.RECONSTRUCTED,
) -> EvidenceValue[float]:
    return EvidenceValue(value, confidence, provenance, (_source(reference),), units=units)


def _unavailable(units: str, reference: str) -> EvidenceValue[float]:
    return EvidenceValue(
        None,
        ConfidenceLevel.UNAVAILABLE,
        None,
        (_source(reference),),
        (QualityIssue("missing", "Fixture evidence is missing."),),
        units=units,
    )


def _fact(sample_type: str | None) -> ResolvedInclusionFact:
    return ResolvedInclusionFact(
        AnalysisPolicyField.SAMPLE_TYPE,
        sample_type,
        InclusionFactSource.UNKNOWN if sample_type is None else InclusionFactSource.RUN_CONFIG,
    )


def _sample(sample: int, target: float, sample_type: str = "production") -> BatchUtilizationSample:
    return BatchUtilizationSample(
        sample,
        TargetMode.DOSE,
        target,
        _fact(sample_type),
        _source(f"manifest#sample-{sample}"),
    )


def _run(
    sample: int,
    dose: float | EvidenceValue[float],
    runtime: float | EvidenceValue[float],
    sample_type: str = "production",
) -> BatchUtilizationRun:
    run_uuid = uuid.uuid4()
    return BatchUtilizationRun(
        run_uuid,
        sample,
        _fact(sample_type),
        _source(f"run/{run_uuid}#sample_type"),
        dose if isinstance(dose, EvidenceValue) else _evidence(dose, DOSE_UNITS, f"run/{run_uuid}#dose"),
        (
            runtime
            if isinstance(runtime, EvidenceValue)
            else _evidence(runtime, TIME_UNITS, f"run/{run_uuid}#runtime")
        ),
    )


def _accounting(
    batch_uuid: uuid.UUID,
    spans_seconds: tuple[tuple[float, float], ...] = ((0.0, 1_200.0),),
):
    events = []
    for index, (start_seconds, end_seconds) in enumerate(spans_seconds):
        stream = BatchEventStream(batch_uuid, uuid.uuid4())
        base_monotonic_ns = 10_000_000_000
        start_unix_ns = int(start_seconds * 1_000_000_000)
        end_unix_ns = int(end_seconds * 1_000_000_000)
        events.extend(
            (
                stream.event(
                    STREAM_START_KIND,
                    {},
                    producer_unix_ns=start_unix_ns,
                    producer_monotonic_ns=base_monotonic_ns,
                    ingest_unix_ns=start_unix_ns,
                ),
                stream.event(
                    CONTROLLER_PHASE_KIND,
                    {"previous_phase": "idle", "phase": f"active_{index}", "message": "Active"},
                    producer_unix_ns=start_unix_ns + 1,
                    producer_monotonic_ns=base_monotonic_ns + 1,
                    ingest_unix_ns=start_unix_ns + 1,
                ),
                stream.event(
                    STREAM_END_KIND,
                    {"outcome": "completed"},
                    producer_unix_ns=end_unix_ns,
                    producer_monotonic_ns=base_monotonic_ns + end_unix_ns - start_unix_ns,
                    ingest_unix_ns=end_unix_ns,
                ),
            )
        )
    return reduce_batch_time_accounting(BatchEventTimeline(tuple(events), True, ()))


def _rate(value: float = 15.0) -> EvidenceValue[float]:
    return _evidence(value, REFERENCE_RATE_UNITS, "batch-event/reference-rate")


def test_computes_both_kpis_and_caps_retry_overshoot_credit() -> None:
    batch_uuid = uuid.uuid4()
    samples = (_sample(0, 100.0), _sample(1, 80.0))
    runs = (
        _run(0, 80.0, 300.0),
        _run(0, 50.0, 300.0),
        _run(1, 30.0, 300.0),
    )

    result = analyze_batch_utilization(
        batch_uuid,
        samples,
        runs,
        _rate(),
        _accounting(batch_uuid),
        DEFAULT_ANALYSIS_INCLUSION_POLICY,
    )

    assert result.default_visible
    assert not result.mixed_inclusion_cohort
    assert result.measured_dose_mj_cm2.value == 160.0
    assert result.transmitting_seconds.value == 900.0
    assert result.exposure_rate_efficiency_percent.value == pytest.approx(160 / 225 * 100)
    assert result.credited_dose_mj_cm2.value == 130.0
    assert result.activation_to_terminal_seconds.value == 1_200.0
    assert result.whole_batch_throughput_efficiency_percent.value == pytest.approx(130 / 300 * 100)
    assert result.whole_batch_throughput_efficiency_percent.lower_bound == pytest.approx(130 / 300 * 100)
    assert result.whole_batch_throughput_efficiency_percent.upper_bound == pytest.approx(130 / 300 * 100)

    serialized = result.to_dict()
    json.dumps(serialized, allow_nan=False)
    assert BatchUtilizationMetrics.from_dict(serialized) == result


def test_mixed_test_batch_filters_run_kpi_and_withholds_whole_batch_kpi() -> None:
    batch_uuid = uuid.uuid4()
    included_run = _run(0, 75.0, 300.0)
    excluded_run = _run(1, 200.0, 600.0, "  TeSt ")

    result = analyze_batch_utilization(
        batch_uuid,
        (_sample(0, 100.0), _sample(1, 200.0, "TEST")),
        (included_run, excluded_run),
        _rate(),
        _accounting(batch_uuid),
        DEFAULT_ANALYSIS_INCLUSION_POLICY,
    )

    assert result.default_visible
    assert result.mixed_inclusion_cohort
    assert result.included_samples == (0,)
    assert result.excluded_samples == (1,)
    assert result.included_run_ids == (included_run.run_uuid,)
    assert result.excluded_run_ids == (excluded_run.run_uuid,)
    assert result.measured_dose_mj_cm2.value == 75.0
    assert result.transmitting_seconds.value == 300.0
    assert result.exposure_rate_efficiency_percent.value == 100.0
    assert result.whole_batch_throughput_efficiency_percent.confidence is ConfidenceLevel.UNAVAILABLE
    assert "mixed_inclusion_cohort" in {
        issue.code for issue in result.whole_batch_throughput_efficiency_percent.issues
    }


def test_all_test_batch_is_hidden_and_has_no_default_kpis() -> None:
    batch_uuid = uuid.uuid4()
    run = _run(0, 50.0, 200.0, "test")

    result = analyze_batch_utilization(
        batch_uuid,
        (_sample(0, 50.0, "TEST"),),
        (run,),
        _rate(),
        _accounting(batch_uuid),
        DEFAULT_ANALYSIS_INCLUSION_POLICY,
    )

    assert not result.default_visible
    assert not result.mixed_inclusion_cohort
    assert result.included_samples == ()
    assert result.included_run_ids == ()
    assert result.exposure_rate_efficiency_percent.confidence is ConfidenceLevel.UNAVAILABLE
    assert result.whole_batch_throughput_efficiency_percent.confidence is ConfidenceLevel.UNAVAILABLE
    assert {issue.code for issue in result.issues} == {"all_samples_excluded"}


def test_time_target_keeps_exposure_efficiency_but_withholds_dose_throughput() -> None:
    batch_uuid = uuid.uuid4()
    sample = BatchUtilizationSample(
        0,
        TargetMode.TIME,
        60.0,
        _fact("production"),
        _source("manifest#sample-0"),
    )

    result = analyze_batch_utilization(
        batch_uuid,
        (sample,),
        (_run(0, 15.0, 60.0),),
        _rate(),
        _accounting(batch_uuid),
        DEFAULT_ANALYSIS_INCLUSION_POLICY,
    )

    assert result.exposure_rate_efficiency_percent.value == 100.0
    assert result.credited_dose_mj_cm2.confidence is ConfidenceLevel.UNAVAILABLE
    assert result.whole_batch_throughput_efficiency_percent.confidence is ConfidenceLevel.UNAVAILABLE
    assert "time_targets_not_dose_creditable" in {
        issue.code for issue in result.whole_batch_throughput_efficiency_percent.issues
    }


def test_missing_run_metric_does_not_silently_shrink_denominators() -> None:
    batch_uuid = uuid.uuid4()
    run = _run(0, _unavailable(DOSE_UNITS, "run/missing-dose"), 60.0)

    result = analyze_batch_utilization(
        batch_uuid,
        (_sample(0, 20.0),),
        (run,),
        _rate(),
        _accounting(batch_uuid),
        DEFAULT_ANALYSIS_INCLUSION_POLICY,
    )

    assert result.measured_dose_mj_cm2.confidence is ConfidenceLevel.UNAVAILABLE
    assert result.exposure_rate_efficiency_percent.confidence is ConfidenceLevel.UNAVAILABLE
    assert result.credited_dose_mj_cm2.confidence is ConfidenceLevel.UNAVAILABLE
    assert result.whole_batch_throughput_efficiency_percent.confidence is ConfidenceLevel.UNAVAILABLE


def test_restart_gap_produces_conservative_throughput_value_and_bounds() -> None:
    batch_uuid = uuid.uuid4()

    result = analyze_batch_utilization(
        batch_uuid,
        (_sample(0, 150.0),),
        (_run(0, 150.0, 600.0),),
        _rate(),
        _accounting(batch_uuid, ((0.0, 600.0), (900.0, 1_200.0))),
        DEFAULT_ANALYSIS_INCLUSION_POLICY,
    )

    elapsed = result.activation_to_terminal_seconds
    assert elapsed.value == 1_200.0
    assert elapsed.lower_bound == 900.0
    assert elapsed.upper_bound == 1_200.0
    assert elapsed.confidence is ConfidenceLevel.MEDIUM
    throughput = result.whole_batch_throughput_efficiency_percent
    assert throughput.value == 50.0
    assert throughput.lower_bound == 50.0
    assert throughput.upper_bound == pytest.approx(66.6666666667)
    assert throughput.confidence is ConfidenceLevel.MEDIUM