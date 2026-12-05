from __future__ import annotations

import math
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass
from typing import Any

from chamber_ctl.data.analysis_policy import (
    AnalysisInclusionPolicy,
    AnalysisPolicyEntity,
    AnalysisPolicyField,
)
from chamber_ctl.data.batch_analysis import (
    ConfidenceLevel,
    CoverageStatus,
    EvidenceCoverage,
    EvidenceProvenance,
    EvidenceSourceReference,
    EvidenceValue,
    QualityIssue,
    weakest_confidence,
)
from chamber_ctl.data.batch_time_accounting import (
    BatchPhaseInterval,
    BatchTimeAccounting,
)
from chamber_ctl.data.batch_utilization import (
    EFFICIENCY_UNITS,
    BatchUtilizationRun,
    BatchUtilizationSample,
)
from chamber_ctl.data.run_health import (
    ACQUISITION_DIAGNOSTIC_STREAM,
    CONTROLLER_LIFECYCLE_STREAM,
    LASER_DIAGNOSTIC_STREAM,
    RunHealthEvidence,
    RunHealthInterval,
)
from chamber_ctl.subsystems.batcher import ExecutionMode, ManifestStatus, TargetMode


BATCH_RELIABILITY_SCHEMA_VERSION = 3
COUNT_UNITS = "count"
PER_100_EXPOSURES_UNITS = "per 100 exposures"
PER_100_SAMPLES_UNITS = "per 100 completed samples"
_TERMINAL_RUN_STATUSES = frozenset(("STOPPED", "ABORTED"))
_OPERATOR_ACTIONS = frozenset(
    (
        "command.cancel",
        "command.continue",
        "command.pause",
        "command.resume",
        "command.set_mode",
        "command.update",
    )
)


def _required_text(name: str, value: object, *, maximum: int = 256) -> str:
    if not isinstance(value, str) or not value or value != value.strip() or len(value) > maximum:
        raise ValueError(f"{name} must be non-empty trimmed text of at most {maximum} characters.")
    return value


def _finite_non_negative(name: str, value: object) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(float(value))
        or float(value) < 0
    ):
        raise ValueError(f"{name} must be finite and non-negative.")
    return float(value)


def _evidence_source(event) -> EvidenceSourceReference:
    return EvidenceSourceReference("batch_event", f"{event.stream_id}/{event.event_id}")


def _fact_issues(subject) -> tuple[QualityIssue, ...]:
    return tuple(
        QualityIssue(issue.code, issue.message, subject.source)
        for issue in subject.inclusion_fact.issues
    )


def _unavailable(
    code: str,
    message: str,
    *,
    units: str | None,
    sources: tuple[EvidenceSourceReference, ...] = (),
    issues: tuple[QualityIssue, ...] = (),
) -> EvidenceValue:
    return EvidenceValue(
        value=None,
        confidence=ConfidenceLevel.UNAVAILABLE,
        provenance=None,
        sources=sources,
        issues=(*issues, QualityIssue(code, message)),
        units=units,
    )


def _observed(
    value,
    *,
    units: str | None,
    sources: tuple[EvidenceSourceReference, ...],
    confidence: ConfidenceLevel = ConfidenceLevel.HIGH,
    issues: tuple[QualityIssue, ...] = (),
    coverage: EvidenceCoverage | None = None,
    lower_bound: float | None = None,
    upper_bound: float | None = None,
) -> EvidenceValue:
    return EvidenceValue(
        value=value,
        confidence=confidence,
        provenance=EvidenceProvenance.RECONSTRUCTED,
        sources=sources,
        issues=issues,
        coverage=coverage,
        lower_bound=lower_bound,
        upper_bound=upper_bound,
        units=units,
    )


def _ratio(
    numerator: EvidenceValue,
    denominator: EvidenceValue,
    *,
    scale: float,
    units: str,
    code: str,
    message: str,
) -> EvidenceValue[float]:
    sources = (*numerator.sources, *denominator.sources)
    issues = (*numerator.issues, *denominator.issues)
    if (
        numerator.confidence is ConfidenceLevel.UNAVAILABLE
        or denominator.confidence is ConfidenceLevel.UNAVAILABLE
        or float(denominator.value) <= 0
    ):
        return _unavailable(code, message, units=units, sources=sources, issues=issues)
    return _observed(
        scale * float(numerator.value) / float(denominator.value),
        units=units,
        sources=sources,
        confidence=weakest_confidence(numerator.confidence, denominator.confidence),
        issues=issues,
    )


@dataclass(frozen=True)
class RunAcquisitionQuality:
    captured_pulse_count: EvidenceValue[int]
    inferred_lost_pulse_count: EvidenceValue[int]
    ambiguous_cadence_gap_count: EvidenceValue[int]

    def __post_init__(self) -> None:
        for name in (
            "captured_pulse_count",
            "inferred_lost_pulse_count",
            "ambiguous_cadence_gap_count",
        ):
            evidence = getattr(self, name)
            if not isinstance(evidence, EvidenceValue) or evidence.units != COUNT_UNITS:
                raise ValueError(f"Run acquisition quality {name} must be count evidence.")
            if evidence.confidence is not ConfidenceLevel.UNAVAILABLE and (
                isinstance(evidence.value, bool)
                or not isinstance(evidence.value, int)
                or evidence.value < 0
            ):
                raise ValueError(f"Run acquisition quality {name} must be non-negative.")


@dataclass(frozen=True)
class BatchReliabilityRun:
    utilization: BatchUtilizationRun
    terminal_status: EvidenceValue[str]
    end_reason: EvidenceValue[str]
    health: RunHealthEvidence | None = None
    acquisition_quality: RunAcquisitionQuality | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.utilization, BatchUtilizationRun):
            raise ValueError("Reliability run requires utilization evidence.")
        for name in ("terminal_status", "end_reason"):
            evidence = getattr(self, name)
            if not isinstance(evidence, EvidenceValue) or evidence.units is not None:
                raise ValueError(f"Reliability run {name} must be unitless evidence.")
            if evidence.confidence is not ConfidenceLevel.UNAVAILABLE and not isinstance(
                evidence.value,
                str,
            ):
                raise ValueError(f"Reliability run {name} must contain text when available.")
        if self.health is not None and (
            not isinstance(self.health, RunHealthEvidence)
            or self.health.run_uuid != self.utilization.run_uuid
        ):
            raise ValueError("Reliability run health evidence must belong to the run.")
        if self.acquisition_quality is not None and not isinstance(
            self.acquisition_quality,
            RunAcquisitionQuality,
        ):
            raise ValueError("Reliability run acquisition quality has an unsupported value.")


@dataclass(frozen=True)
class BatchReliabilityInput:
    batch_uuid: uuid.UUID
    manifest_status: ManifestStatus
    execution_mode: ExecutionMode
    samples: tuple[BatchUtilizationSample, ...]
    runs: tuple[BatchReliabilityRun, ...]
    time_accounting: BatchTimeAccounting
    coordinator_config: EvidenceValue[dict[str, Any]]
    source: EvidenceSourceReference

    def __post_init__(self) -> None:
        if not isinstance(self.batch_uuid, uuid.UUID):
            raise ValueError("Reliability input requires a batch UUID.")
        try:
            object.__setattr__(self, "manifest_status", ManifestStatus(self.manifest_status))
            object.__setattr__(self, "execution_mode", ExecutionMode(self.execution_mode))
        except (TypeError, ValueError) as exc:
            raise ValueError("Reliability input has an unsupported manifest status or mode.") from exc
        samples = tuple(self.samples)
        runs = tuple(self.runs)
        if any(not isinstance(sample, BatchUtilizationSample) for sample in samples):
            raise ValueError("Reliability input samples contain an unsupported value.")
        if any(not isinstance(run, BatchReliabilityRun) for run in runs):
            raise ValueError("Reliability input runs contain an unsupported value.")
        if len({sample.sample for sample in samples}) != len(samples):
            raise ValueError("Reliability input samples must be unique.")
        if len({run.utilization.run_uuid for run in runs}) != len(runs):
            raise ValueError("Reliability input run IDs must be unique.")
        if {run.utilization.sample for run in runs} - {sample.sample for sample in samples}:
            raise ValueError("Reliability runs reference unplanned samples.")
        object.__setattr__(self, "samples", samples)
        object.__setattr__(self, "runs", runs)
        if (
            not isinstance(self.time_accounting, BatchTimeAccounting)
            or self.time_accounting.batch_uuid != self.batch_uuid
        ):
            raise ValueError("Reliability time accounting must belong to the input batch.")
        if not isinstance(self.coordinator_config, EvidenceValue) or self.coordinator_config.units is not None:
            raise ValueError("Reliability coordinator config must be unitless evidence.")
        if self.coordinator_config.confidence is not ConfidenceLevel.UNAVAILABLE and not isinstance(
            self.coordinator_config.value,
            dict,
        ):
            raise ValueError("Reliability coordinator config must contain an object when available.")
        if not isinstance(self.source, EvidenceSourceReference):
            raise ValueError("Reliability input source must be an evidence source reference.")


@dataclass(frozen=True)
class DurationDistribution:
    category: str
    interval_count: int
    total_seconds: float
    mean_seconds: float
    p50_seconds: float
    p95_seconds: float
    confidence: ConfidenceLevel
    provenance: EvidenceProvenance
    sources: tuple[EvidenceSourceReference, ...]
    coverage: EvidenceCoverage
    issues: tuple[QualityIssue, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "category", _required_text("Duration category", self.category))
        if isinstance(self.interval_count, bool) or not isinstance(self.interval_count, int) or self.interval_count < 1:
            raise ValueError("Duration distributions require at least one interval.")
        for name in ("total_seconds", "mean_seconds", "p50_seconds", "p95_seconds"):
            object.__setattr__(self, name, _finite_non_negative(name, getattr(self, name)))
        try:
            confidence = ConfidenceLevel(self.confidence)
            provenance = EvidenceProvenance(self.provenance)
        except (TypeError, ValueError) as exc:
            raise ValueError("Duration distribution has unsupported evidence metadata.") from exc
        if confidence is ConfidenceLevel.UNAVAILABLE:
            raise ValueError("A duration distribution must contain available evidence.")
        object.__setattr__(self, "confidence", confidence)
        object.__setattr__(self, "provenance", provenance)
        sources = tuple(self.sources)
        issues = tuple(self.issues)
        if not sources or any(not isinstance(source, EvidenceSourceReference) for source in sources):
            raise ValueError("Duration distributions require evidence sources.")
        if any(not isinstance(issue, QualityIssue) for issue in issues):
            raise ValueError("Duration distribution issues must be quality issues.")
        if not isinstance(self.coverage, EvidenceCoverage):
            raise ValueError("Duration distributions require evidence coverage.")
        object.__setattr__(self, "sources", tuple(sorted(set(sources), key=lambda item: (item.kind, item.reference))))
        object.__setattr__(self, "issues", tuple(sorted(set(issues), key=lambda item: (item.code, item.message))))

    def to_dict(self) -> dict[str, object]:
        return {
            "category": self.category,
            "interval_count": self.interval_count,
            "total_seconds": self.total_seconds,
            "mean_seconds": self.mean_seconds,
            "p50_seconds": self.p50_seconds,
            "p95_seconds": self.p95_seconds,
            "confidence": self.confidence.value,
            "provenance": self.provenance.value,
            "sources": [source.to_dict() for source in self.sources],
            "coverage": self.coverage.to_dict(),
            "issues": [issue.to_dict() for issue in self.issues],
        }

    @classmethod
    def from_dict(cls, value: object) -> "DurationDistribution":
        expected = {
            "category",
            "interval_count",
            "total_seconds",
            "mean_seconds",
            "p50_seconds",
            "p95_seconds",
            "confidence",
            "provenance",
            "sources",
            "coverage",
            "issues",
        }
        if not isinstance(value, dict) or set(value) != expected:
            raise ValueError("Duration distribution contains unknown or missing fields.")
        if not isinstance(value["sources"], list) or not isinstance(value["issues"], list):
            raise ValueError("Duration distribution sources and issues must be lists.")
        return cls(
            category=value["category"],
            interval_count=value["interval_count"],
            total_seconds=value["total_seconds"],
            mean_seconds=value["mean_seconds"],
            p50_seconds=value["p50_seconds"],
            p95_seconds=value["p95_seconds"],
            confidence=value["confidence"],
            provenance=value["provenance"],
            sources=tuple(EvidenceSourceReference.from_dict(item) for item in value["sources"]),
            coverage=EvidenceCoverage.from_dict(value["coverage"]),
            issues=tuple(QualityIssue.from_dict(item) for item in value["issues"]),
        )


@dataclass(frozen=True)
class BatchReliabilityMetrics:
    policy_id: str
    policy_version: int
    policy_hash: str
    batch_ids: tuple[uuid.UUID, ...]
    included_batch_ids: tuple[uuid.UUID, ...]
    excluded_batch_ids: tuple[uuid.UUID, ...]
    mixed_batch_ids: tuple[uuid.UUID, ...]
    exposure_attempt_count: EvidenceValue[int]
    aborted_exposure_count: EvidenceValue[int]
    abort_rate_percent: EvidenceValue[float]
    abort_cause_counts: EvidenceValue[dict[str, int]]
    completed_sample_count: EvidenceValue[int]
    first_pass_sample_count: EvidenceValue[int]
    first_pass_yield_percent: EvidenceValue[float]
    retry_attempt_count: EvidenceValue[int]
    retry_attempts_per_100_samples: EvidenceValue[float]
    terminal_batch_count: EvidenceValue[int]
    autonomous_completion_count: EvidenceValue[int]
    autonomous_completion_rate_percent: EvidenceValue[float]
    operator_intervention_count: EvidenceValue[int]
    operator_interventions_per_100_exposures: EvidenceValue[float]
    metric_repair_attempt_count: EvidenceValue[int]
    metric_repairs_per_100_exposures: EvidenceValue[float]
    controller_restart_count: EvidenceValue[int]
    run_health_stream_coverage: EvidenceValue[dict[str, dict[str, int]]]
    acquisition_failure_counts: EvidenceValue[dict[str, int]]
    laser_diagnostic_occurrence_counts: EvidenceValue[dict[str, int]]
    captured_pulse_count: EvidenceValue[int]
    inferred_lost_pulse_count: EvidenceValue[int]
    ambiguous_cadence_gap_count: EvidenceValue[int]
    pulse_capture_efficiency_percent: EvidenceValue[float]
    phase_durations: tuple[DurationDistribution, ...]
    controller_blocker_durations: tuple[DurationDistribution, ...]
    run_lifecycle_phase_durations: tuple[DurationDistribution, ...]
    run_lifecycle_blocker_durations: tuple[DurationDistribution, ...]
    acquisition_finalization_durations: tuple[DurationDistribution, ...]
    laser_blocker_durations: tuple[DurationDistribution, ...]
    laser_diagnostic_durations: tuple[DurationDistribution, ...]
    issues: tuple[QualityIssue, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "policy_id", _required_text("policy_id", self.policy_id, maximum=128))
        if isinstance(self.policy_version, bool) or not isinstance(self.policy_version, int) or self.policy_version < 1:
            raise ValueError("Reliability policy_version must be a positive integer.")
        if (
            not isinstance(self.policy_hash, str)
            or len(self.policy_hash) != 64
            or any(character not in "0123456789abcdef" for character in self.policy_hash)
        ):
            raise ValueError("Reliability policy_hash must be a lowercase SHA-256 digest.")
        for name in ("batch_ids", "included_batch_ids", "excluded_batch_ids", "mixed_batch_ids"):
            values = tuple(getattr(self, name))
            if any(not isinstance(value, uuid.UUID) for value in values):
                raise ValueError(f"{name} must contain UUIDs.")
            object.__setattr__(self, name, tuple(sorted(set(values), key=str)))
        for name in (
            "exposure_attempt_count",
            "aborted_exposure_count",
            "abort_rate_percent",
            "abort_cause_counts",
            "completed_sample_count",
            "first_pass_sample_count",
            "first_pass_yield_percent",
            "retry_attempt_count",
            "retry_attempts_per_100_samples",
            "terminal_batch_count",
            "autonomous_completion_count",
            "autonomous_completion_rate_percent",
            "operator_intervention_count",
            "operator_interventions_per_100_exposures",
            "metric_repair_attempt_count",
            "metric_repairs_per_100_exposures",
            "controller_restart_count",
            "run_health_stream_coverage",
            "acquisition_failure_counts",
            "laser_diagnostic_occurrence_counts",
            "captured_pulse_count",
            "inferred_lost_pulse_count",
            "ambiguous_cadence_gap_count",
            "pulse_capture_efficiency_percent",
        ):
            if not isinstance(getattr(self, name), EvidenceValue):
                raise ValueError(f"{name} must be an evidence value.")
        for name in (
            "phase_durations",
            "controller_blocker_durations",
            "run_lifecycle_phase_durations",
            "run_lifecycle_blocker_durations",
            "acquisition_finalization_durations",
            "laser_blocker_durations",
            "laser_diagnostic_durations",
        ):
            values = tuple(getattr(self, name))
            if any(not isinstance(value, DurationDistribution) for value in values):
                raise ValueError(f"{name} must contain duration distributions.")
            object.__setattr__(self, name, tuple(sorted(values, key=lambda item: item.category)))
        issues = tuple(self.issues)
        if any(not isinstance(issue, QualityIssue) for issue in issues):
            raise ValueError("Reliability issues must be quality issues.")
        object.__setattr__(self, "issues", tuple(sorted(set(issues), key=lambda item: (item.code, item.message))))

    def to_dict(self) -> dict[str, object]:
        values = {
            name: getattr(self, name).to_dict()
            for name in (
                "exposure_attempt_count",
                "aborted_exposure_count",
                "abort_rate_percent",
                "abort_cause_counts",
                "completed_sample_count",
                "first_pass_sample_count",
                "first_pass_yield_percent",
                "retry_attempt_count",
                "retry_attempts_per_100_samples",
                "terminal_batch_count",
                "autonomous_completion_count",
                "autonomous_completion_rate_percent",
                "operator_intervention_count",
                "operator_interventions_per_100_exposures",
                "metric_repair_attempt_count",
                "metric_repairs_per_100_exposures",
                "controller_restart_count",
                "run_health_stream_coverage",
                "acquisition_failure_counts",
                "laser_diagnostic_occurrence_counts",
                "captured_pulse_count",
                "inferred_lost_pulse_count",
                "ambiguous_cadence_gap_count",
                "pulse_capture_efficiency_percent",
            )
        }
        return {
            "schema_version": BATCH_RELIABILITY_SCHEMA_VERSION,
            "policy_id": self.policy_id,
            "policy_version": self.policy_version,
            "policy_hash": self.policy_hash,
            "batch_ids": [str(value) for value in self.batch_ids],
            "included_batch_ids": [str(value) for value in self.included_batch_ids],
            "excluded_batch_ids": [str(value) for value in self.excluded_batch_ids],
            "mixed_batch_ids": [str(value) for value in self.mixed_batch_ids],
            **values,
            "phase_durations": [value.to_dict() for value in self.phase_durations],
            "controller_blocker_durations": [
                value.to_dict() for value in self.controller_blocker_durations
            ],
            "run_lifecycle_phase_durations": [
                value.to_dict() for value in self.run_lifecycle_phase_durations
            ],
            "run_lifecycle_blocker_durations": [
                value.to_dict() for value in self.run_lifecycle_blocker_durations
            ],
            "acquisition_finalization_durations": [
                value.to_dict() for value in self.acquisition_finalization_durations
            ],
            "laser_blocker_durations": [
                value.to_dict() for value in self.laser_blocker_durations
            ],
            "laser_diagnostic_durations": [
                value.to_dict() for value in self.laser_diagnostic_durations
            ],
            "issues": [issue.to_dict() for issue in self.issues],
        }

    @classmethod
    def from_dict(cls, value: object) -> "BatchReliabilityMetrics":
        evidence_names = (
            "exposure_attempt_count",
            "aborted_exposure_count",
            "abort_rate_percent",
            "abort_cause_counts",
            "completed_sample_count",
            "first_pass_sample_count",
            "first_pass_yield_percent",
            "retry_attempt_count",
            "retry_attempts_per_100_samples",
            "terminal_batch_count",
            "autonomous_completion_count",
            "autonomous_completion_rate_percent",
            "operator_intervention_count",
            "operator_interventions_per_100_exposures",
            "metric_repair_attempt_count",
            "metric_repairs_per_100_exposures",
            "controller_restart_count",
            "run_health_stream_coverage",
            "acquisition_failure_counts",
            "laser_diagnostic_occurrence_counts",
            "captured_pulse_count",
            "inferred_lost_pulse_count",
            "ambiguous_cadence_gap_count",
            "pulse_capture_efficiency_percent",
        )
        expected = {
            "schema_version",
            "policy_id",
            "policy_version",
            "policy_hash",
            "batch_ids",
            "included_batch_ids",
            "excluded_batch_ids",
            "mixed_batch_ids",
            *evidence_names,
            "phase_durations",
            "controller_blocker_durations",
            "run_lifecycle_phase_durations",
            "run_lifecycle_blocker_durations",
            "acquisition_finalization_durations",
            "laser_blocker_durations",
            "laser_diagnostic_durations",
            "issues",
        }
        if not isinstance(value, dict) or set(value) != expected:
            raise ValueError("Batch reliability metrics contain unknown or missing fields.")
        if value["schema_version"] != BATCH_RELIABILITY_SCHEMA_VERSION:
            raise ValueError("Unsupported batch reliability schema version.")
        for name in (
            "batch_ids",
            "included_batch_ids",
            "excluded_batch_ids",
            "mixed_batch_ids",
            "phase_durations",
            "controller_blocker_durations",
            "run_lifecycle_phase_durations",
            "run_lifecycle_blocker_durations",
            "acquisition_finalization_durations",
            "laser_blocker_durations",
            "laser_diagnostic_durations",
            "issues",
        ):
            if not isinstance(value[name], list):
                raise ValueError(f"Batch reliability field {name} must be a list.")
        evidence = {name: EvidenceValue.from_dict(value[name]) for name in evidence_names}
        return cls(
            policy_id=value["policy_id"],
            policy_version=value["policy_version"],
            policy_hash=value["policy_hash"],
            batch_ids=tuple(uuid.UUID(str(item)) for item in value["batch_ids"]),
            included_batch_ids=tuple(uuid.UUID(str(item)) for item in value["included_batch_ids"]),
            excluded_batch_ids=tuple(uuid.UUID(str(item)) for item in value["excluded_batch_ids"]),
            mixed_batch_ids=tuple(uuid.UUID(str(item)) for item in value["mixed_batch_ids"]),
            **evidence,
            phase_durations=tuple(DurationDistribution.from_dict(item) for item in value["phase_durations"]),
            controller_blocker_durations=tuple(
                DurationDistribution.from_dict(item)
                for item in value["controller_blocker_durations"]
            ),
            run_lifecycle_phase_durations=tuple(
                DurationDistribution.from_dict(item)
                for item in value["run_lifecycle_phase_durations"]
            ),
            run_lifecycle_blocker_durations=tuple(
                DurationDistribution.from_dict(item)
                for item in value["run_lifecycle_blocker_durations"]
            ),
            acquisition_finalization_durations=tuple(
                DurationDistribution.from_dict(item)
                for item in value["acquisition_finalization_durations"]
            ),
            laser_blocker_durations=tuple(
                DurationDistribution.from_dict(item)
                for item in value["laser_blocker_durations"]
            ),
            laser_diagnostic_durations=tuple(
                DurationDistribution.from_dict(item)
                for item in value["laser_diagnostic_durations"]
            ),
            issues=tuple(QualityIssue.from_dict(item) for item in value["issues"]),
        )


def _percentile(values: list[float], quantile: float) -> float:
    ordered = sorted(values)
    position = (len(ordered) - 1) * quantile
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return ordered[lower]
    weight = position - lower
    return ordered[lower] * (1.0 - weight) + ordered[upper] * weight


def _accounting_issues(accounting: BatchTimeAccounting) -> tuple[QualityIssue, ...]:
    return tuple(
        QualityIssue(
            issue.code,
            issue.message,
            None
            if issue.stream_id is None
            else EvidenceSourceReference(
                "batch_event",
                f"{issue.stream_id}/{issue.event_id or 'stream'}",
            ),
        )
        for issue in accounting.issues
    )


def _duration_distributions(
    intervals_by_category: dict[str, list[BatchPhaseInterval]],
    incomplete_categories: set[str],
    issues_by_category: dict[str, list[QualityIssue]],
) -> tuple[DurationDistribution, ...]:
    results = []
    for category, intervals in intervals_by_category.items():
        seconds = [interval.duration_ns / 1_000_000_000.0 for interval in intervals]
        partial = category in incomplete_categories
        results.append(
            DurationDistribution(
                category=category,
                interval_count=len(intervals),
                total_seconds=sum(seconds),
                mean_seconds=sum(seconds) / len(seconds),
                p50_seconds=_percentile(seconds, 0.5),
                p95_seconds=_percentile(seconds, 0.95),
                confidence=ConfidenceLevel.MEDIUM if partial else ConfidenceLevel.HIGH,
                provenance=EvidenceProvenance.RECONSTRUCTED,
                sources=tuple(
                    source
                    for interval in intervals
                    for source in (
                        EvidenceSourceReference(
                            "batch_event",
                            f"{interval.stream_id}/{interval.start_event_id}",
                        ),
                        EvidenceSourceReference(
                            "batch_event",
                            f"{interval.stream_id}/{interval.end_event_id}",
                        ),
                    )
                ),
                coverage=EvidenceCoverage(
                    CoverageStatus.PARTIAL if partial else CoverageStatus.COMPLETE,
                    observed_count=len(intervals),
                    expected_count=None,
                ),
                issues=tuple(issues_by_category[category]),
            )
        )
    return tuple(results)


def _health_stream_issues(
    runs: list[tuple[BatchReliabilityInput, BatchReliabilityRun]],
    stream_name: str,
) -> tuple[QualityIssue, ...]:
    issues = []
    code_name = stream_name.replace(".", "_")
    for _batch, run in runs:
        health = run.health
        if health is None or stream_name not in health.stream_names:
            issues.append(
                QualityIssue(
                    f"missing_{code_name}_history",
                    f"Run {run.utilization.run_uuid} has no {stream_name} event stream.",
                    run.utilization.inclusion_source,
                )
            )
        elif stream_name not in health.complete_stream_names:
            issues.extend(health.issues)
            issues.append(
                QualityIssue(
                    f"incomplete_{code_name}_history",
                    f"Run {run.utilization.run_uuid} has incomplete {stream_name} event history.",
                    health.source,
                )
            )
    return tuple(issues)


def _health_stream_coverage(
    runs: list[tuple[BatchReliabilityInput, BatchReliabilityRun]],
    policy_source: EvidenceSourceReference,
) -> EvidenceValue[dict[str, dict[str, int]]]:
    expected = len(runs)
    values = {}
    sources = []
    issues = []
    for stream_name in (
        CONTROLLER_LIFECYCLE_STREAM,
        ACQUISITION_DIAGNOSTIC_STREAM,
        LASER_DIAGNOSTIC_STREAM,
    ):
        present = sum(
            run.health is not None and stream_name in run.health.stream_names
            for _batch, run in runs
        )
        complete = sum(
            run.health is not None and stream_name in run.health.complete_stream_names
            for _batch, run in runs
        )
        values[stream_name] = {
            "expected_run_count": expected,
            "present_run_count": present,
            "complete_run_count": complete,
        }
        issues.extend(_health_stream_issues(runs, stream_name))
    sources.extend(
        run.health.source if run.health is not None else run.utilization.inclusion_source
        for _batch, run in runs
    )
    return _observed(
        values,
        units=None,
        sources=tuple(sources) or (policy_source,),
        confidence=ConfidenceLevel.HIGH if not issues else ConfidenceLevel.MEDIUM,
        issues=tuple(issues),
        coverage=EvidenceCoverage(
            CoverageStatus.COMPLETE if not issues else CoverageStatus.PARTIAL,
            observed_count=sum(value["complete_run_count"] for value in values.values()),
            expected_count=expected * len(values),
        ),
    )


def _health_counts(
    runs: list[tuple[BatchReliabilityInput, BatchReliabilityRun]],
    *,
    stream_name: str,
    attribute: str,
    policy_source: EvidenceSourceReference,
) -> EvidenceValue[dict[str, int]]:
    issues = _health_stream_issues(runs, stream_name)
    sources = tuple(
        run.health.source if run.health is not None else run.utilization.inclusion_source
        for _batch, run in runs
    ) or (policy_source,)
    if issues:
        return _unavailable(
            f"{stream_name.replace('.', '_')}_counts_unavailable",
            f"Complete {stream_name} history is required for exact categorical counts.",
            units=None,
            sources=sources,
            issues=issues,
        )
    counts = Counter()
    for _batch, run in runs:
        if run.health is not None:
            counts.update(dict(getattr(run.health, attribute)))
    return _observed(
        dict(sorted(counts.items())),
        units=None,
        sources=sources,
    )


def _health_duration_distributions(
    runs: list[tuple[BatchReliabilityInput, BatchReliabilityRun]],
    *,
    stream_name: str,
    attribute: str,
) -> tuple[DurationDistribution, ...]:
    intervals_by_category: dict[str, list[RunHealthInterval]] = defaultdict(list)
    for _batch, run in runs:
        if run.health is None:
            continue
        for interval in getattr(run.health, attribute):
            intervals_by_category[interval.category].append(interval)
    issues = _health_stream_issues(runs, stream_name)
    complete_count = sum(
        run.health is not None and stream_name in run.health.complete_stream_names
        for _batch, run in runs
    )
    expected_count = len(runs)
    partial = complete_count != expected_count
    results = []
    for category, intervals in intervals_by_category.items():
        seconds = [interval.duration_ns / 1_000_000_000.0 for interval in intervals]
        results.append(
            DurationDistribution(
                category=category,
                interval_count=len(intervals),
                total_seconds=sum(seconds),
                mean_seconds=sum(seconds) / len(seconds),
                p50_seconds=_percentile(seconds, 0.5),
                p95_seconds=_percentile(seconds, 0.95),
                confidence=ConfidenceLevel.MEDIUM if partial else ConfidenceLevel.HIGH,
                provenance=EvidenceProvenance.RECONSTRUCTED,
                sources=tuple(source for interval in intervals for source in interval.sources),
                coverage=EvidenceCoverage(
                    CoverageStatus.PARTIAL if partial else CoverageStatus.COMPLETE,
                    observed_count=complete_count,
                    expected_count=expected_count,
                ),
                issues=issues,
            )
        )
    return tuple(results)


def _acquisition_quality_total(
    runs: list[tuple[BatchReliabilityInput, BatchReliabilityRun]],
    *,
    attribute: str,
    policy_source: EvidenceSourceReference,
) -> EvidenceValue[int]:
    values = []
    sources = []
    issues = []
    for _batch, run in runs:
        quality = run.acquisition_quality
        if quality is None:
            issues.append(
                QualityIssue(
                    "missing_capture_cadence_graph",
                    f"Run {run.utilization.run_uuid} has no persisted capture cadence graph.",
                    run.utilization.inclusion_source,
                )
            )
            continue
        evidence = getattr(quality, attribute)
        sources.extend(evidence.sources)
        issues.extend(evidence.issues)
        if evidence.confidence is ConfidenceLevel.UNAVAILABLE:
            continue
        values.append(evidence)
    if len(values) != len(runs):
        return _unavailable(
            f"{attribute}_unavailable",
            "Complete persisted cadence evidence is required for every included exposure.",
            units=COUNT_UNITS,
            sources=tuple(sources) or (policy_source,),
            issues=tuple(issues),
        )
    confidence = (
        weakest_confidence(*(value.confidence for value in values))
        if values
        else ConfidenceLevel.HIGH
    )
    return _observed(
        sum(int(value.value) for value in values),
        units=COUNT_UNITS,
        sources=tuple(sources) or (policy_source,),
        confidence=confidence,
        issues=tuple(issues),
        coverage=EvidenceCoverage(
            CoverageStatus.COMPLETE,
            observed_count=len(values),
            expected_count=len(runs),
        ),
    )


def _pulse_capture_efficiency(
    captured: EvidenceValue[int],
    inferred_lost: EvidenceValue[int],
) -> EvidenceValue[float]:
    sources = (*captured.sources, *inferred_lost.sources)
    issues = (*captured.issues, *inferred_lost.issues)
    if (
        captured.confidence is ConfidenceLevel.UNAVAILABLE
        or inferred_lost.confidence is ConfidenceLevel.UNAVAILABLE
    ):
        return _unavailable(
            "pulse_capture_efficiency_unavailable",
            "Pulse capture efficiency requires complete captured and inferred-loss evidence.",
            units=EFFICIENCY_UNITS,
            sources=sources,
            issues=issues,
        )
    denominator = int(captured.value) + int(inferred_lost.value)
    if denominator <= 0:
        return _unavailable(
            "pulse_capture_efficiency_undefined",
            "Pulse capture efficiency requires at least one captured or inferred-lost pulse.",
            units=EFFICIENCY_UNITS,
            sources=sources,
            issues=issues,
        )
    return _observed(
        100.0 * int(captured.value) / denominator,
        units=EFFICIENCY_UNITS,
        sources=sources,
        confidence=weakest_confidence(captured.confidence, inferred_lost.confidence),
        issues=issues,
    )


def _coordinator_tolerances(batch: BatchReliabilityInput) -> tuple[float, float] | None:
    evidence = batch.coordinator_config
    if evidence.confidence is ConfidenceLevel.UNAVAILABLE:
        return None
    value = evidence.value
    try:
        dose = _finite_non_negative("dose_tolerance_mj_cm2", value["dose_tolerance_mj_cm2"])
        runtime = _finite_non_negative("time_tolerance_seconds", value["time_tolerance_seconds"])
    except (KeyError, TypeError, ValueError):
        return None
    return dose, runtime


def _status(run: BatchReliabilityRun) -> str | None:
    evidence = run.terminal_status
    if evidence.confidence is ConfidenceLevel.UNAVAILABLE:
        return None
    status = str(evidence.value).strip().upper()
    return status if status in _TERMINAL_RUN_STATUSES else None


def analyze_batch_reliability(
    batches: tuple[BatchReliabilityInput, ...],
    inclusion_policy: AnalysisInclusionPolicy,
) -> BatchReliabilityMetrics:
    if not isinstance(inclusion_policy, AnalysisInclusionPolicy):
        raise ValueError("Batch reliability analysis requires an inclusion policy.")
    batches = tuple(batches)
    if any(not isinstance(batch, BatchReliabilityInput) for batch in batches):
        raise ValueError("Batch reliability inputs contain an unsupported value.")
    if len({batch.batch_uuid for batch in batches}) != len(batches):
        raise ValueError("Batch reliability inputs must have unique batch UUIDs.")

    policy_source = EvidenceSourceReference(
        "analysis_policy",
        f"{inclusion_policy.policy_id}@{inclusion_policy.version}",
        inclusion_policy.policy_hash,
    )
    included_runs: list[tuple[BatchReliabilityInput, BatchReliabilityRun]] = []
    sample_groups: list[
        tuple[BatchReliabilityInput, BatchUtilizationSample, tuple[BatchReliabilityRun, ...]]
    ] = []
    whole_batches: list[BatchReliabilityInput] = []
    excluded_batch_ids = []
    mixed_batch_ids = []
    fact_issues: list[QualityIssue] = []
    top_level_issues: list[QualityIssue] = []
    for batch in batches:
        sample_decisions = {
            sample.sample: inclusion_policy.evaluate(
                AnalysisPolicyEntity.RUN,
                {AnalysisPolicyField.SAMPLE_TYPE.value: sample.inclusion_fact.value},
            )
            for sample in batch.samples
        }
        run_decisions = {
            run.utilization.run_uuid: inclusion_policy.evaluate(
                AnalysisPolicyEntity.RUN,
                {AnalysisPolicyField.SAMPLE_TYPE.value: run.utilization.inclusion_fact.value},
            )
            for run in batch.runs
        }
        for sample in batch.samples:
            fact_issues.extend(_fact_issues(sample))
        for run in batch.runs:
            fact_issues.extend(
                QualityIssue(issue.code, issue.message, run.utilization.inclusion_source)
                for issue in run.utilization.inclusion_fact.issues
            )
        selected_samples = tuple(
            sample for sample in batch.samples if sample_decisions[sample.sample].included
        )
        selected_runs = tuple(
            run for run in batch.runs if run_decisions[run.utilization.run_uuid].included
        )
        included_runs.extend((batch, run) for run in selected_runs)
        for sample in selected_samples:
            sample_groups.append(
                (
                    batch,
                    sample,
                    tuple(run for run in selected_runs if run.utilization.sample == sample.sample),
                )
            )
        included_count = len(selected_samples) + len(selected_runs)
        excluded_count = len(batch.samples) + len(batch.runs) - included_count
        if included_count == 0 and excluded_count > 0:
            excluded_batch_ids.append(batch.batch_uuid)
        elif included_count > 0 and excluded_count > 0:
            mixed_batch_ids.append(batch.batch_uuid)
            top_level_issues.append(
                QualityIssue(
                    "mixed_inclusion_cohort",
                    f"Batch {batch.batch_uuid} has indivisible batch-wide reliability metrics.",
                    policy_source,
                )
            )
        elif included_count > 0:
            whole_batches.append(batch)

    cohort_confidence = ConfidenceLevel.MEDIUM if fact_issues else ConfidenceLevel.HIGH
    run_sources = tuple(
        source
        for _batch, run in included_runs
        for source in (
            run.utilization.inclusion_source,
            *run.terminal_status.sources,
        )
    ) or (policy_source,)
    exposure_count = _observed(
        len(included_runs),
        units=COUNT_UNITS,
        sources=run_sources,
        confidence=cohort_confidence,
        issues=tuple(fact_issues),
        coverage=EvidenceCoverage(
            CoverageStatus.COMPLETE,
            observed_count=len(included_runs),
            expected_count=len(included_runs),
        ),
    )

    status_issues = [
        issue
        for _batch, run in included_runs
        for issue in run.terminal_status.issues
    ]
    invalid_status_runs = [run for _batch, run in included_runs if _status(run) is None]
    if invalid_status_runs:
        aborted_count = _unavailable(
            "terminal_status_incomplete",
            "Abort metrics require a recognized terminal status for every included exposure.",
            units=COUNT_UNITS,
            sources=run_sources,
            issues=tuple(status_issues),
        )
        abort_causes = _unavailable(
            "terminal_status_incomplete",
            "Abort-cause counts require a recognized terminal status for every included exposure.",
            units=None,
            sources=run_sources,
            issues=tuple(status_issues),
        )
    else:
        aborted_runs = [run for _batch, run in included_runs if _status(run) == "ABORTED"]
        reason_issues = []
        causes = Counter()
        for run in aborted_runs:
            if run.end_reason.confidence is ConfidenceLevel.UNAVAILABLE:
                causes["unknown"] += 1
                reason_issues.extend(run.end_reason.issues)
            else:
                reason = str(run.end_reason.value).strip()
                causes[reason or "unknown"] += 1
        abort_confidence = weakest_confidence(
            cohort_confidence,
            *(run.terminal_status.confidence for _batch, run in included_runs),
        ) if included_runs else cohort_confidence
        if reason_issues:
            abort_confidence = weakest_confidence(abort_confidence, ConfidenceLevel.MEDIUM)
        aborted_count = _observed(
            len(aborted_runs),
            units=COUNT_UNITS,
            sources=run_sources,
            confidence=abort_confidence,
            issues=tuple(status_issues),
        )
        abort_causes = _observed(
            dict(sorted(causes.items())),
            units=None,
            sources=run_sources,
            confidence=abort_confidence,
            issues=tuple(reason_issues),
        )
    abort_rate = _ratio(
        aborted_count,
        exposure_count,
        scale=100.0,
        units=EFFICIENCY_UNITS,
        code="abort_rate_unavailable",
        message="Abort rate requires included exposures with complete terminal status evidence.",
    )

    completed_samples = 0
    first_pass_samples = 0
    retry_attempts = 0
    sample_evidence_incomplete = False
    sample_sources: list[EvidenceSourceReference] = [policy_source]
    sample_issues: list[QualityIssue] = []
    for batch, sample, runs in sample_groups:
        if sample.mode is TargetMode.DOSE and sample.target == 0:
            continue
        sample_sources.append(sample.source)
        tolerances = _coordinator_tolerances(batch)
        if tolerances is None:
            sample_evidence_incomplete = True
            sample_issues.extend(batch.coordinator_config.issues)
            continue
        metric_evidence = tuple(
            (
                run.utilization.measured_dose_mj_cm2
                if sample.mode is TargetMode.DOSE
                else run.utilization.transmitting_seconds
            )
            for run in runs
        )
        statuses = tuple(_status(run) for run in runs)
        sample_sources.extend(source for value in metric_evidence for source in value.sources)
        sample_sources.extend(source for run in runs for source in run.terminal_status.sources)
        unavailable_values = tuple(
            value for value in metric_evidence if value.confidence is ConfidenceLevel.UNAVAILABLE
        )
        if unavailable_values or any(status is None for status in statuses):
            sample_evidence_incomplete = True
            sample_issues.extend(issue for value in unavailable_values for issue in value.issues)
            sample_issues.extend(
                issue
                for run, status in zip(runs, statuses)
                if status is None
                for issue in run.terminal_status.issues
            )
            continue
        tolerance = tolerances[0] if sample.mode is TargetMode.DOSE else tolerances[1]
        actual = sum(float(value.value) for value in metric_evidence)
        completed = bool(runs) and "STOPPED" in statuses and actual >= max(0.0, sample.target - tolerance)
        if not completed:
            continue
        completed_samples += 1
        retry_attempts += max(0, len(runs) - 1)
        if len(runs) == 1 and statuses[0] == "STOPPED":
            first_pass_samples += 1

    if sample_evidence_incomplete:
        completed_sample_count = _unavailable(
            "sample_outcome_incomplete",
            "Sample reliability requires target, tolerance, metric, and terminal-status evidence.",
            units=COUNT_UNITS,
            sources=tuple(sample_sources),
            issues=tuple(sample_issues),
        )
        first_pass_count = _unavailable(
            "sample_outcome_incomplete",
            "First-pass yield requires complete sample outcome evidence.",
            units=COUNT_UNITS,
            sources=tuple(sample_sources),
            issues=tuple(sample_issues),
        )
        retry_count = _unavailable(
            "sample_outcome_incomplete",
            "Retry burden requires complete sample outcome evidence.",
            units=COUNT_UNITS,
            sources=tuple(sample_sources),
            issues=tuple(sample_issues),
        )
    else:
        completed_sample_count = _observed(
            completed_samples,
            units=COUNT_UNITS,
            sources=tuple(sample_sources),
            confidence=cohort_confidence,
            issues=tuple(sample_issues),
        )
        first_pass_count = _observed(
            first_pass_samples,
            units=COUNT_UNITS,
            sources=tuple(sample_sources),
            confidence=cohort_confidence,
            issues=tuple(sample_issues),
        )
        retry_count = _observed(
            retry_attempts,
            units=COUNT_UNITS,
            sources=tuple(sample_sources),
            confidence=cohort_confidence,
            issues=tuple(sample_issues),
        )
    first_pass_yield = _ratio(
        first_pass_count,
        completed_sample_count,
        scale=100.0,
        units=EFFICIENCY_UNITS,
        code="first_pass_yield_unavailable",
        message="First-pass yield requires at least one completed sample with complete evidence.",
    )
    retry_rate = _ratio(
        retry_count,
        completed_sample_count,
        scale=100.0,
        units=PER_100_SAMPLES_UNITS,
        code="retry_burden_unavailable",
        message="Retry burden requires at least one completed sample with complete evidence.",
    )

    batch_sources = tuple(batch.source for batch in whole_batches) or (policy_source,)
    terminal_batches = [
        batch
        for batch in whole_batches
        if batch.manifest_status in (ManifestStatus.COMPLETED, ManifestStatus.CANCELLED)
    ]
    terminal_sources = tuple(batch.source for batch in terminal_batches) or (policy_source,)
    terminal_count = _observed(
        len(terminal_batches),
        units=COUNT_UNITS,
        sources=terminal_sources,
        confidence=cohort_confidence,
    )
    incomplete_accounting = [batch for batch in whole_batches if not batch.time_accounting.complete]
    event_issues = tuple(
        issue
        for batch in incomplete_accounting
        for issue in _accounting_issues(batch.time_accounting)
    )
    whole_run_count = sum(len(batch.runs) for batch in whole_batches)
    whole_run_evidence = _observed(
        whole_run_count,
        units=COUNT_UNITS,
        sources=batch_sources,
        confidence=cohort_confidence,
    )
    if incomplete_accounting:
        operator_count = _unavailable(
            "incomplete_intervention_history",
            "Operator intervention counts require complete batch event histories.",
            units=COUNT_UNITS,
            sources=batch_sources,
            issues=event_issues,
        )
        repair_count = _unavailable(
            "incomplete_repair_history",
            "Metric-repair counts require complete batch event histories.",
            units=COUNT_UNITS,
            sources=batch_sources,
            issues=event_issues,
        )
        autonomous_count = _unavailable(
            "incomplete_autonomy_history",
            "Autonomous completion requires complete batch event histories.",
            units=COUNT_UNITS,
            sources=batch_sources,
            issues=event_issues,
        )
    else:
        operator_actions = [
            intervention
            for batch in whole_batches
            for intervention in batch.time_accounting.interventions
            if intervention.action in _OPERATOR_ACTIONS
            and intervention.stage == "result"
            and intervention.detail.get("ok") is True
        ]
        repair_actions = [
            intervention
            for batch in whole_batches
            for intervention in batch.time_accounting.interventions
            if intervention.action == "metric.repair" and intervention.stage == "start"
        ]
        action_sources = tuple(_evidence_source(action) for action in operator_actions)
        repair_sources = tuple(_evidence_source(action) for action in repair_actions)
        operator_count = _observed(
            len(operator_actions),
            units=COUNT_UNITS,
            sources=(*batch_sources, *action_sources),
            confidence=cohort_confidence,
        )
        repair_count = _observed(
            len(repair_actions),
            units=COUNT_UNITS,
            sources=(*batch_sources, *repair_sources),
            confidence=cohort_confidence,
        )
        autonomous = 0
        for batch in terminal_batches:
            batch_operator_actions = [
                intervention
                for intervention in batch.time_accounting.interventions
                if intervention.action in _OPERATOR_ACTIONS
                and intervention.stage == "result"
                and intervention.detail.get("ok") is True
            ]
            disqualifying_phase = any(
                interval.phase in {"error", "error_paused", "failure_paused", "restart_paused"}
                for interval in batch.time_accounting.phase_intervals
            )
            if (
                batch.manifest_status is ManifestStatus.COMPLETED
                and batch.execution_mode is ExecutionMode.AUTOMATIC
                and batch.time_accounting.source_stream_count == 1
                and not batch_operator_actions
                and not disqualifying_phase
            ):
                autonomous += 1
        autonomous_count = _observed(
            autonomous,
            units=COUNT_UNITS,
            sources=terminal_sources,
            confidence=cohort_confidence,
        )

    autonomous_rate = _ratio(
        autonomous_count,
        terminal_count,
        scale=100.0,
        units=EFFICIENCY_UNITS,
        code="autonomous_completion_rate_unavailable",
        message="Autonomous completion rate requires complete event history for terminal batches.",
    )
    intervention_rate = _ratio(
        operator_count,
        whole_run_evidence,
        scale=100.0,
        units=PER_100_EXPOSURES_UNITS,
        code="operator_intervention_rate_unavailable",
        message="Operator interventions per 100 exposures require complete event history and exposures.",
    )
    repair_rate = _ratio(
        repair_count,
        whole_run_evidence,
        scale=100.0,
        units=PER_100_EXPOSURES_UNITS,
        code="metric_repair_rate_unavailable",
        message="Metric repairs per 100 exposures require complete event history and exposures.",
    )

    restart_issues = tuple(
        issue
        for batch in whole_batches
        if batch.time_accounting.source_stream_count == 0
        for issue in _accounting_issues(batch.time_accounting)
    )
    if any(batch.time_accounting.source_stream_count == 0 for batch in whole_batches):
        restart_count = _unavailable(
            "controller_restart_history_missing",
            "Controller restart counts require at least one observed event stream per batch.",
            units=COUNT_UNITS,
            sources=batch_sources,
            issues=restart_issues,
        )
    else:
        restart_value = sum(
            max(0, batch.time_accounting.source_stream_count - 1)
            for batch in whole_batches
        )
        restart_partial = any(not batch.time_accounting.source_complete for batch in whole_batches)
        restart_count = _observed(
            restart_value,
            units=COUNT_UNITS,
            sources=batch_sources,
            confidence=ConfidenceLevel.MEDIUM if restart_partial else cohort_confidence,
            issues=event_issues if restart_partial else (),
            lower_bound=float(restart_value) if restart_partial else None,
        )

    phase_intervals: dict[str, list[BatchPhaseInterval]] = defaultdict(list)
    blocker_intervals: dict[str, list[BatchPhaseInterval]] = defaultdict(list)
    incomplete_phases: set[str] = set()
    incomplete_blockers: set[str] = set()
    phase_issues: dict[str, list[QualityIssue]] = defaultdict(list)
    blocker_issues: dict[str, list[QualityIssue]] = defaultdict(list)
    for batch in whole_batches:
        accounting_issues = _accounting_issues(batch.time_accounting)
        for interval in batch.time_accounting.phase_intervals:
            phase_intervals[interval.phase].append(interval)
            if interval.blocking_component is not None:
                blocker_intervals[interval.blocking_component].append(interval)
            if not batch.time_accounting.complete:
                incomplete_phases.add(interval.phase)
                phase_issues[interval.phase].extend(accounting_issues)
                if interval.blocking_component is not None:
                    incomplete_blockers.add(interval.blocking_component)
                    blocker_issues[interval.blocking_component].extend(accounting_issues)

    captured_pulses = _acquisition_quality_total(
        included_runs,
        attribute="captured_pulse_count",
        policy_source=policy_source,
    )
    inferred_lost_pulses = _acquisition_quality_total(
        included_runs,
        attribute="inferred_lost_pulse_count",
        policy_source=policy_source,
    )
    ambiguous_cadence_gaps = _acquisition_quality_total(
        included_runs,
        attribute="ambiguous_cadence_gap_count",
        policy_source=policy_source,
    )

    return BatchReliabilityMetrics(
        policy_id=inclusion_policy.policy_id,
        policy_version=inclusion_policy.version,
        policy_hash=inclusion_policy.policy_hash,
        batch_ids=tuple(batch.batch_uuid for batch in batches),
        included_batch_ids=tuple(batch.batch_uuid for batch in whole_batches),
        excluded_batch_ids=tuple(excluded_batch_ids),
        mixed_batch_ids=tuple(mixed_batch_ids),
        exposure_attempt_count=exposure_count,
        aborted_exposure_count=aborted_count,
        abort_rate_percent=abort_rate,
        abort_cause_counts=abort_causes,
        completed_sample_count=completed_sample_count,
        first_pass_sample_count=first_pass_count,
        first_pass_yield_percent=first_pass_yield,
        retry_attempt_count=retry_count,
        retry_attempts_per_100_samples=retry_rate,
        terminal_batch_count=terminal_count,
        autonomous_completion_count=autonomous_count,
        autonomous_completion_rate_percent=autonomous_rate,
        operator_intervention_count=operator_count,
        operator_interventions_per_100_exposures=intervention_rate,
        metric_repair_attempt_count=repair_count,
        metric_repairs_per_100_exposures=repair_rate,
        controller_restart_count=restart_count,
        run_health_stream_coverage=_health_stream_coverage(included_runs, policy_source),
        acquisition_failure_counts=_health_counts(
            included_runs,
            stream_name=ACQUISITION_DIAGNOSTIC_STREAM,
            attribute="acquisition_failure_counts",
            policy_source=policy_source,
        ),
        laser_diagnostic_occurrence_counts=_health_counts(
            included_runs,
            stream_name=LASER_DIAGNOSTIC_STREAM,
            attribute="laser_diagnostic_occurrence_counts",
            policy_source=policy_source,
        ),
        captured_pulse_count=captured_pulses,
        inferred_lost_pulse_count=inferred_lost_pulses,
        ambiguous_cadence_gap_count=ambiguous_cadence_gaps,
        pulse_capture_efficiency_percent=_pulse_capture_efficiency(
            captured_pulses,
            inferred_lost_pulses,
        ),
        phase_durations=_duration_distributions(
            phase_intervals,
            incomplete_phases,
            phase_issues,
        ),
        controller_blocker_durations=_duration_distributions(
            blocker_intervals,
            incomplete_blockers,
            blocker_issues,
        ),
        run_lifecycle_phase_durations=_health_duration_distributions(
            included_runs,
            stream_name=CONTROLLER_LIFECYCLE_STREAM,
            attribute="lifecycle_phase_intervals",
        ),
        run_lifecycle_blocker_durations=_health_duration_distributions(
            included_runs,
            stream_name=CONTROLLER_LIFECYCLE_STREAM,
            attribute="lifecycle_blocker_intervals",
        ),
        acquisition_finalization_durations=_health_duration_distributions(
            included_runs,
            stream_name=ACQUISITION_DIAGNOSTIC_STREAM,
            attribute="acquisition_finalization_intervals",
        ),
        laser_blocker_durations=_health_duration_distributions(
            included_runs,
            stream_name=LASER_DIAGNOSTIC_STREAM,
            attribute="laser_blocker_intervals",
        ),
        laser_diagnostic_durations=_health_duration_distributions(
            included_runs,
            stream_name=LASER_DIAGNOSTIC_STREAM,
            attribute="laser_diagnostic_intervals",
        ),
        issues=tuple((*fact_issues, *top_level_issues)),
    )