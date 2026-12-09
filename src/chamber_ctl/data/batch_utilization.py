from __future__ import annotations

import math
import uuid
from dataclasses import dataclass

from chamber_ctl.data.analysis_policy import (
    AnalysisInclusionPolicy,
    AnalysisPolicyEntity,
    AnalysisPolicyField,
    ResolvedInclusionFact,
)
from chamber_ctl.data.batch_analysis import (
    ConfidenceLevel,
    CoverageStatus,
    EvidenceCoverage,
    EvidenceProvenance,
    EvidenceSourceReference,
    EvidenceValue,
    QualityIssue,
    cap_confidence,
    weakest_confidence,
)
from chamber_ctl.data.batch_time_accounting import BatchTimeAccounting
from chamber_ctl.data.reference_rate import REFERENCE_RATE_UNITS
from chamber_ctl.subsystems.batcher import TargetMode


BATCH_UTILIZATION_SCHEMA_VERSION = 1
DOSE_UNITS = "mJ/cm2"
TIME_UNITS = "s"
EFFICIENCY_UNITS = "%"


def _finite_non_negative(name: str, value: object) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(float(value))
        or float(value) < 0
    ):
        raise ValueError(f"{name} must be finite and non-negative.")
    return float(value)


def _required_text(name: str, value: object, *, maximum: int = 256) -> str:
    if not isinstance(value, str) or not value or value != value.strip() or len(value) > maximum:
        raise ValueError(f"{name} must be non-empty trimmed text of at most {maximum} characters.")
    return value


def _validate_numeric_evidence(
    name: str,
    value: EvidenceValue[float],
    units: str,
    *,
    positive: bool = False,
) -> None:
    if not isinstance(value, EvidenceValue):
        raise ValueError(f"{name} must be an evidence value.")
    if value.units != units:
        raise ValueError(f"{name} units must be {units}.")
    if value.confidence is ConfidenceLevel.UNAVAILABLE:
        return
    number = _finite_non_negative(name, value.value)
    if positive and number <= 0:
        raise ValueError(f"{name} must be positive when available.")


def _validate_fact(fact: ResolvedInclusionFact) -> None:
    if not isinstance(fact, ResolvedInclusionFact):
        raise ValueError("Utilization inclusion facts must be resolved inclusion facts.")
    if fact.field is not AnalysisPolicyField.SAMPLE_TYPE:
        raise ValueError("Utilization inclusion facts must resolve sample_type.")


@dataclass(frozen=True)
class BatchUtilizationSample:
    sample: int
    mode: TargetMode
    target: float
    inclusion_fact: ResolvedInclusionFact
    source: EvidenceSourceReference

    def __post_init__(self) -> None:
        if isinstance(self.sample, bool) or not isinstance(self.sample, int) or not 0 <= self.sample < 12:
            raise ValueError("Utilization sample must be a zero-based index from 0 through 11.")
        try:
            mode = TargetMode(self.mode)
        except (TypeError, ValueError) as exc:
            raise ValueError("Utilization sample has an unsupported target mode.") from exc
        object.__setattr__(self, "mode", mode)
        target = _finite_non_negative("Utilization sample target", self.target)
        if mode is TargetMode.TIME and target == 0:
            raise ValueError("Time-target utilization samples require a positive target.")
        object.__setattr__(self, "target", target)
        _validate_fact(self.inclusion_fact)
        if not isinstance(self.source, EvidenceSourceReference):
            raise ValueError("Utilization sample source must be an evidence source reference.")


@dataclass(frozen=True)
class BatchUtilizationRun:
    run_uuid: uuid.UUID
    sample: int
    inclusion_fact: ResolvedInclusionFact
    inclusion_source: EvidenceSourceReference
    measured_dose_mj_cm2: EvidenceValue[float]
    transmitting_seconds: EvidenceValue[float]

    def __post_init__(self) -> None:
        if not isinstance(self.run_uuid, uuid.UUID):
            raise ValueError("Utilization run ID must be a UUID.")
        if isinstance(self.sample, bool) or not isinstance(self.sample, int) or not 0 <= self.sample < 12:
            raise ValueError("Utilization run sample must be a zero-based index from 0 through 11.")
        _validate_fact(self.inclusion_fact)
        if not isinstance(self.inclusion_source, EvidenceSourceReference):
            raise ValueError("Run inclusion source must be an evidence source reference.")
        _validate_numeric_evidence("Run measured dose", self.measured_dose_mj_cm2, DOSE_UNITS)
        _validate_numeric_evidence("Run transmitting time", self.transmitting_seconds, TIME_UNITS)


@dataclass(frozen=True)
class BatchUtilizationMetrics:
    batch_uuid: uuid.UUID
    policy_id: str
    policy_version: int
    policy_hash: str
    default_visible: bool
    mixed_inclusion_cohort: bool
    included_samples: tuple[int, ...]
    excluded_samples: tuple[int, ...]
    included_run_ids: tuple[uuid.UUID, ...]
    excluded_run_ids: tuple[uuid.UUID, ...]
    reference_rate_mj_cm2_min: EvidenceValue[float]
    measured_dose_mj_cm2: EvidenceValue[float]
    transmitting_seconds: EvidenceValue[float]
    exposure_rate_efficiency_percent: EvidenceValue[float]
    credited_dose_mj_cm2: EvidenceValue[float]
    activation_to_terminal_seconds: EvidenceValue[float]
    whole_batch_throughput_efficiency_percent: EvidenceValue[float]
    issues: tuple[QualityIssue, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.batch_uuid, uuid.UUID):
            raise ValueError("Batch utilization metrics require a batch UUID.")
        object.__setattr__(self, "policy_id", _required_text("policy_id", self.policy_id, maximum=128))
        if isinstance(self.policy_version, bool) or not isinstance(self.policy_version, int) or self.policy_version < 1:
            raise ValueError("Batch utilization policy_version must be a positive integer.")
        if (
            not isinstance(self.policy_hash, str)
            or len(self.policy_hash) != 64
            or any(character not in "0123456789abcdef" for character in self.policy_hash)
        ):
            raise ValueError("Batch utilization policy_hash must be a lowercase SHA-256 digest.")
        if not isinstance(self.default_visible, bool) or not isinstance(self.mixed_inclusion_cohort, bool):
            raise ValueError("Batch utilization visibility fields must be boolean.")
        included_samples = tuple(self.included_samples)
        excluded_samples = tuple(self.excluded_samples)
        if any(isinstance(sample, bool) or not isinstance(sample, int) or not 0 <= sample < 12 for sample in (*included_samples, *excluded_samples)):
            raise ValueError("Batch utilization sample identities must be zero-based indices.")
        if set(included_samples) & set(excluded_samples):
            raise ValueError("A sample cannot be both included and excluded.")
        object.__setattr__(self, "included_samples", tuple(sorted(set(included_samples))))
        object.__setattr__(self, "excluded_samples", tuple(sorted(set(excluded_samples))))
        included_run_ids = tuple(self.included_run_ids)
        excluded_run_ids = tuple(self.excluded_run_ids)
        if any(not isinstance(run_id, uuid.UUID) for run_id in (*included_run_ids, *excluded_run_ids)):
            raise ValueError("Batch utilization run identities must be UUIDs.")
        if set(included_run_ids) & set(excluded_run_ids):
            raise ValueError("A run cannot be both included and excluded.")
        object.__setattr__(self, "included_run_ids", tuple(sorted(set(included_run_ids), key=str)))
        object.__setattr__(self, "excluded_run_ids", tuple(sorted(set(excluded_run_ids), key=str)))
        for name, units in (
            ("reference_rate_mj_cm2_min", REFERENCE_RATE_UNITS),
            ("measured_dose_mj_cm2", DOSE_UNITS),
            ("transmitting_seconds", TIME_UNITS),
            ("exposure_rate_efficiency_percent", EFFICIENCY_UNITS),
            ("credited_dose_mj_cm2", DOSE_UNITS),
            ("activation_to_terminal_seconds", TIME_UNITS),
            ("whole_batch_throughput_efficiency_percent", EFFICIENCY_UNITS),
        ):
            _validate_numeric_evidence(name, getattr(self, name), units)
        issues = tuple(self.issues)
        if any(not isinstance(issue, QualityIssue) for issue in issues):
            raise ValueError("Batch utilization issues must be quality issues.")
        object.__setattr__(self, "issues", _sorted_issues(issues))

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": BATCH_UTILIZATION_SCHEMA_VERSION,
            "batch_uuid": str(self.batch_uuid),
            "policy_id": self.policy_id,
            "policy_version": self.policy_version,
            "policy_hash": self.policy_hash,
            "default_visible": self.default_visible,
            "mixed_inclusion_cohort": self.mixed_inclusion_cohort,
            "included_sample_count": len(self.included_samples),
            "excluded_sample_count": len(self.excluded_samples),
            "included_run_count": len(self.included_run_ids),
            "excluded_run_count": len(self.excluded_run_ids),
            "included_samples": list(self.included_samples),
            "excluded_samples": list(self.excluded_samples),
            "included_run_ids": [str(run_id) for run_id in self.included_run_ids],
            "excluded_run_ids": [str(run_id) for run_id in self.excluded_run_ids],
            "reference_rate_mj_cm2_min": self.reference_rate_mj_cm2_min.to_dict(),
            "measured_dose_mj_cm2": self.measured_dose_mj_cm2.to_dict(),
            "transmitting_seconds": self.transmitting_seconds.to_dict(),
            "exposure_rate_efficiency_percent": self.exposure_rate_efficiency_percent.to_dict(),
            "credited_dose_mj_cm2": self.credited_dose_mj_cm2.to_dict(),
            "activation_to_terminal_seconds": self.activation_to_terminal_seconds.to_dict(),
            "whole_batch_throughput_efficiency_percent": (
                self.whole_batch_throughput_efficiency_percent.to_dict()
            ),
            "issues": [issue.to_dict() for issue in self.issues],
        }

    @classmethod
    def from_dict(cls, value: object) -> "BatchUtilizationMetrics":
        expected = {
            "schema_version",
            "batch_uuid",
            "policy_id",
            "policy_version",
            "policy_hash",
            "default_visible",
            "mixed_inclusion_cohort",
            "included_sample_count",
            "excluded_sample_count",
            "included_run_count",
            "excluded_run_count",
            "included_samples",
            "excluded_samples",
            "included_run_ids",
            "excluded_run_ids",
            "reference_rate_mj_cm2_min",
            "measured_dose_mj_cm2",
            "transmitting_seconds",
            "exposure_rate_efficiency_percent",
            "credited_dose_mj_cm2",
            "activation_to_terminal_seconds",
            "whole_batch_throughput_efficiency_percent",
            "issues",
        }
        if not isinstance(value, dict) or set(value) != expected:
            raise ValueError("Batch utilization metrics contain unknown or missing fields.")
        if value["schema_version"] != BATCH_UTILIZATION_SCHEMA_VERSION:
            raise ValueError("Unsupported batch utilization schema version.")
        for name in (
            "included_samples",
            "excluded_samples",
            "included_run_ids",
            "excluded_run_ids",
            "issues",
        ):
            if not isinstance(value[name], list):
                raise ValueError(f"Batch utilization {name} must be a list.")
        result = cls(
            batch_uuid=uuid.UUID(str(value["batch_uuid"])),
            policy_id=value["policy_id"],
            policy_version=value["policy_version"],
            policy_hash=value["policy_hash"],
            default_visible=value["default_visible"],
            mixed_inclusion_cohort=value["mixed_inclusion_cohort"],
            included_samples=tuple(value["included_samples"]),
            excluded_samples=tuple(value["excluded_samples"]),
            included_run_ids=tuple(uuid.UUID(str(item)) for item in value["included_run_ids"]),
            excluded_run_ids=tuple(uuid.UUID(str(item)) for item in value["excluded_run_ids"]),
            reference_rate_mj_cm2_min=EvidenceValue.from_dict(
                value["reference_rate_mj_cm2_min"]
            ),
            measured_dose_mj_cm2=EvidenceValue.from_dict(value["measured_dose_mj_cm2"]),
            transmitting_seconds=EvidenceValue.from_dict(value["transmitting_seconds"]),
            exposure_rate_efficiency_percent=EvidenceValue.from_dict(
                value["exposure_rate_efficiency_percent"]
            ),
            credited_dose_mj_cm2=EvidenceValue.from_dict(value["credited_dose_mj_cm2"]),
            activation_to_terminal_seconds=EvidenceValue.from_dict(
                value["activation_to_terminal_seconds"]
            ),
            whole_batch_throughput_efficiency_percent=EvidenceValue.from_dict(
                value["whole_batch_throughput_efficiency_percent"]
            ),
            issues=tuple(QualityIssue.from_dict(item) for item in value["issues"]),
        )
        for count_name, items in (
            ("included_sample_count", result.included_samples),
            ("excluded_sample_count", result.excluded_samples),
            ("included_run_count", result.included_run_ids),
            ("excluded_run_count", result.excluded_run_ids),
        ):
            if value[count_name] != len(items):
                raise ValueError(f"Batch utilization {count_name} is inconsistent.")
        return result


def _source_sort_key(source: EvidenceSourceReference) -> tuple[str, str, str]:
    return (source.kind, source.reference, source.content_sha256 or "")


def _issue_sort_key(issue: QualityIssue) -> tuple[str, str, str, str]:
    source = issue.source
    return (
        issue.code,
        issue.message,
        "" if source is None else source.kind,
        "" if source is None else source.reference,
    )


def _sorted_sources(sources: tuple[EvidenceSourceReference, ...]) -> tuple[EvidenceSourceReference, ...]:
    return tuple(sorted(set(sources), key=_source_sort_key))


def _sorted_issues(issues: tuple[QualityIssue, ...]) -> tuple[QualityIssue, ...]:
    return tuple(sorted(set(issues), key=_issue_sort_key))


def _unavailable(
    code: str,
    message: str,
    *,
    units: str,
    sources: tuple[EvidenceSourceReference, ...] = (),
    issues: tuple[QualityIssue, ...] = (),
    coverage: EvidenceCoverage | None = None,
) -> EvidenceValue[float]:
    return EvidenceValue(
        value=None,
        confidence=ConfidenceLevel.UNAVAILABLE,
        provenance=None,
        sources=_sorted_sources(sources),
        issues=_sorted_issues((*issues, QualityIssue(code, message))),
        coverage=coverage,
        units=units,
    )


def _combined_provenance(values: tuple[EvidenceValue[float], ...]) -> EvidenceProvenance:
    provenances = {value.provenance for value in values}
    if EvidenceProvenance.LEGACY_INFERRED in provenances:
        return EvidenceProvenance.LEGACY_INFERRED
    return EvidenceProvenance.RECONSTRUCTED


def _combined_confidence(
    values: tuple[EvidenceValue[float], ...],
    maximum: ConfidenceLevel,
) -> ConfidenceLevel:
    confidence = weakest_confidence(*(value.confidence for value in values))
    confidence = cap_confidence(confidence, maximum)
    if any(value.provenance is EvidenceProvenance.LEGACY_INFERRED for value in values):
        confidence = cap_confidence(confidence, ConfidenceLevel.LOW)
    return confidence


def _sum_evidence(
    values: tuple[EvidenceValue[float], ...],
    *,
    name: str,
    units: str,
    confidence_cap: ConfidenceLevel,
    empty_sources: tuple[EvidenceSourceReference, ...] = (),
) -> EvidenceValue[float]:
    coverage = EvidenceCoverage(
        CoverageStatus.COMPLETE if values and all(value.value is not None for value in values) else CoverageStatus.PARTIAL,
        observed_count=sum(value.value is not None for value in values),
        expected_count=len(values),
    )
    if not values:
        return _unavailable(
            "empty_included_cohort",
            f"{name} is unavailable because the included run cohort is empty.",
            units=units,
            sources=empty_sources,
            coverage=coverage,
        )
    sources = _sorted_sources(tuple(source for value in values for source in value.sources))
    issues = _sorted_issues(tuple(issue for value in values for issue in value.issues))
    unavailable_count = sum(value.confidence is ConfidenceLevel.UNAVAILABLE for value in values)
    if unavailable_count:
        return _unavailable(
            "incomplete_run_metrics",
            f"{name} is unavailable because {unavailable_count} included run(s) lack evidence.",
            units=units,
            sources=sources,
            issues=issues,
            coverage=coverage,
        )
    total = sum(float(value.value) for value in values)
    return EvidenceValue(
        value=total,
        confidence=_combined_confidence(values, confidence_cap),
        provenance=_combined_provenance(values),
        sources=sources,
        issues=issues,
        coverage=coverage,
        units=units,
    )


def _derived_ratio(
    numerator: EvidenceValue[float],
    denominator: EvidenceValue[float],
    *,
    code: str,
    message: str,
    confidence_cap: ConfidenceLevel,
    lower_bound: float | None = None,
    upper_bound: float | None = None,
) -> EvidenceValue[float]:
    dependencies = (numerator, denominator)
    sources = _sorted_sources(tuple(source for value in dependencies for source in value.sources))
    issues = _sorted_issues(tuple(issue for value in dependencies for issue in value.issues))
    if any(value.confidence is ConfidenceLevel.UNAVAILABLE for value in dependencies):
        return _unavailable(
            code,
            message,
            units=EFFICIENCY_UNITS,
            sources=sources,
            issues=issues,
        )
    denominator_value = float(denominator.value)
    if denominator_value <= 0:
        return _unavailable(
            "zero_efficiency_denominator",
            "Efficiency is unavailable because its denominator is zero.",
            units=EFFICIENCY_UNITS,
            sources=sources,
            issues=issues,
        )
    value = 100.0 * float(numerator.value) / denominator_value
    return EvidenceValue(
        value=value,
        confidence=_combined_confidence(dependencies, confidence_cap),
        provenance=_combined_provenance(dependencies),
        sources=sources,
        issues=issues,
        lower_bound=lower_bound,
        upper_bound=upper_bound,
        units=EFFICIENCY_UNITS,
    )


def _fact_issues(
    fact: ResolvedInclusionFact,
    source: EvidenceSourceReference,
) -> tuple[QualityIssue, ...]:
    return tuple(QualityIssue(issue.code, issue.message, source) for issue in fact.issues)


def _time_accounting_issues(accounting: BatchTimeAccounting) -> tuple[QualityIssue, ...]:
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


def _time_accounting_sources(
    accounting: BatchTimeAccounting,
) -> tuple[EvidenceSourceReference, ...]:
    sources = []
    for interval in accounting.session_intervals:
        sources.extend(
            (
                EvidenceSourceReference(
                    "batch_event",
                    f"{interval.stream_id}/{interval.start_event_id}",
                ),
                EvidenceSourceReference(
                    "batch_event",
                    f"{interval.stream_id}/{interval.end_event_id}",
                ),
            )
        )
    for gap in accounting.recovery_gaps:
        sources.extend(
            (
                EvidenceSourceReference(
                    "batch_event",
                    f"{gap.previous_stream_id}/{gap.previous_event_id}",
                ),
                EvidenceSourceReference(
                    "batch_event",
                    f"{gap.next_stream_id}/{gap.next_event_id}",
                ),
            )
        )
    return _sorted_sources(tuple(sources))


def _elapsed_seconds(accounting: BatchTimeAccounting) -> EvidenceValue[float]:
    sources = _time_accounting_sources(accounting)
    issues = _time_accounting_issues(accounting)
    if (
        not accounting.resource_present
        or not accounting.source_complete
        or not accounting.session_intervals
        or len(accounting.session_intervals) != accounting.source_stream_count
    ):
        return _unavailable(
            "incomplete_batch_elapsed_time",
            "Activation-to-terminal time requires a complete start/end span for every controller session.",
            units=TIME_UNITS,
            sources=sources,
            issues=issues,
        )
    upper_ns = accounting.elapsed_upper_bound_ns
    if upper_ns is None:
        return _unavailable(
            "unbounded_recovery_time",
            "Activation-to-terminal time has no finite upper bound across controller sessions.",
            units=TIME_UNITS,
            sources=sources,
            issues=issues,
        )
    lower_seconds = accounting.elapsed_lower_bound_ns / 1_000_000_000.0
    upper_seconds = upper_ns / 1_000_000_000.0
    return EvidenceValue(
        value=upper_seconds,
        confidence=(
            ConfidenceLevel.HIGH if lower_seconds == upper_seconds else ConfidenceLevel.MEDIUM
        ),
        provenance=EvidenceProvenance.RECONSTRUCTED,
        sources=sources,
        issues=issues,
        coverage=EvidenceCoverage(
            CoverageStatus.COMPLETE,
            observed_count=len(accounting.session_intervals),
            expected_count=accounting.source_stream_count,
        ),
        lower_bound=lower_seconds,
        upper_bound=upper_seconds,
        units=TIME_UNITS,
    )


def analyze_batch_utilization(
    batch_uuid: uuid.UUID,
    samples: tuple[BatchUtilizationSample, ...],
    runs: tuple[BatchUtilizationRun, ...],
    reference_rate_mj_cm2_min: EvidenceValue[float],
    time_accounting: BatchTimeAccounting,
    inclusion_policy: AnalysisInclusionPolicy,
) -> BatchUtilizationMetrics:
    if not isinstance(batch_uuid, uuid.UUID):
        raise ValueError("Batch utilization analysis requires a batch UUID.")
    if not isinstance(inclusion_policy, AnalysisInclusionPolicy):
        raise ValueError("Batch utilization analysis requires an inclusion policy.")
    if not isinstance(time_accounting, BatchTimeAccounting) or time_accounting.batch_uuid != batch_uuid:
        raise ValueError("Batch utilization time accounting must belong to the analyzed batch.")
    _validate_numeric_evidence(
        "Reference rate",
        reference_rate_mj_cm2_min,
        REFERENCE_RATE_UNITS,
        positive=True,
    )
    samples = tuple(samples)
    runs = tuple(runs)
    if any(not isinstance(sample, BatchUtilizationSample) for sample in samples):
        raise ValueError("Batch utilization samples contain an unsupported value.")
    if any(not isinstance(run, BatchUtilizationRun) for run in runs):
        raise ValueError("Batch utilization runs contain an unsupported value.")
    samples_by_id = {sample.sample: sample for sample in samples}
    if len(samples_by_id) != len(samples):
        raise ValueError("Batch utilization samples must be unique.")
    if len({run.run_uuid for run in runs}) != len(runs):
        raise ValueError("Batch utilization run IDs must be unique.")
    unknown_samples = sorted({run.sample for run in runs} - samples_by_id.keys())
    if unknown_samples:
        raise ValueError(
            f"Batch utilization runs reference unplanned samples: {', '.join(str(item) for item in unknown_samples)}."
        )

    policy_source = EvidenceSourceReference(
        "analysis_policy",
        f"{inclusion_policy.policy_id}@{inclusion_policy.version}",
        inclusion_policy.policy_hash,
    )
    sample_decisions = {
        sample.sample: inclusion_policy.evaluate(
            AnalysisPolicyEntity.RUN,
            {AnalysisPolicyField.SAMPLE_TYPE.value: sample.inclusion_fact.value},
        )
        for sample in samples
    }
    run_decisions = {
        run.run_uuid: inclusion_policy.evaluate(
            AnalysisPolicyEntity.RUN,
            {AnalysisPolicyField.SAMPLE_TYPE.value: run.inclusion_fact.value},
        )
        for run in runs
    }
    included_samples = tuple(
        sample.sample for sample in samples if sample_decisions[sample.sample].included
    )
    excluded_samples = tuple(
        sample.sample for sample in samples if not sample_decisions[sample.sample].included
    )
    included_runs = tuple(run for run in runs if run_decisions[run.run_uuid].included)
    excluded_runs = tuple(run for run in runs if not run_decisions[run.run_uuid].included)
    subject_count = len(samples) + len(runs)
    included_subject_count = len(included_samples) + len(included_runs)
    excluded_subject_count = len(excluded_samples) + len(excluded_runs)
    all_excluded = subject_count > 0 and included_subject_count == 0
    mixed_cohort = included_subject_count > 0 and excluded_subject_count > 0

    fact_issues = tuple(
        issue
        for sample in samples
        for issue in _fact_issues(sample.inclusion_fact, sample.source)
    ) + tuple(
        issue
        for run in runs
        for issue in _fact_issues(run.inclusion_fact, run.inclusion_source)
    )
    cohort_confidence = ConfidenceLevel.MEDIUM if fact_issues else ConfidenceLevel.HIGH

    included_doses = tuple(run.measured_dose_mj_cm2 for run in included_runs)
    included_times = tuple(run.transmitting_seconds for run in included_runs)
    measured_dose = _sum_evidence(
        included_doses,
        name="Measured dose",
        units=DOSE_UNITS,
        confidence_cap=cohort_confidence,
        empty_sources=(policy_source,),
    )
    transmitting_seconds = _sum_evidence(
        included_times,
        name="Transmitting time",
        units=TIME_UNITS,
        confidence_cap=cohort_confidence,
        empty_sources=(policy_source,),
    )

    rate_capacity_sources = _sorted_sources(
        (*reference_rate_mj_cm2_min.sources, *transmitting_seconds.sources)
    )
    rate_capacity_issues = _sorted_issues(
        (*reference_rate_mj_cm2_min.issues, *transmitting_seconds.issues)
    )
    if (
        reference_rate_mj_cm2_min.confidence is ConfidenceLevel.UNAVAILABLE
        or transmitting_seconds.confidence is ConfidenceLevel.UNAVAILABLE
    ):
        transmitting_capacity = _unavailable(
            "exposure_capacity_unavailable",
            "Theoretical transmitting capacity requires reference-rate and runtime evidence.",
            units=DOSE_UNITS,
            sources=rate_capacity_sources,
            issues=rate_capacity_issues,
        )
    else:
        dependencies = (reference_rate_mj_cm2_min, transmitting_seconds)
        transmitting_capacity = EvidenceValue(
            value=(
                float(reference_rate_mj_cm2_min.value)
                * float(transmitting_seconds.value)
                / 60.0
            ),
            confidence=_combined_confidence(dependencies, cohort_confidence),
            provenance=_combined_provenance(dependencies),
            sources=rate_capacity_sources,
            issues=rate_capacity_issues,
            units=DOSE_UNITS,
        )
    exposure_efficiency = _derived_ratio(
        measured_dose,
        transmitting_capacity,
        code="exposure_rate_efficiency_unavailable",
        message="Exposure-rate efficiency requires complete dose, runtime, and reference-rate evidence.",
        confidence_cap=cohort_confidence,
    )

    included_sample_set = set(included_samples)
    included_runs_by_sample = {
        sample_id: tuple(run for run in included_runs if run.sample == sample_id)
        for sample_id in included_sample_set
    }
    time_target_samples = tuple(
        sample.sample
        for sample in samples
        if sample.sample in included_sample_set and sample.mode is TargetMode.TIME
    )
    credit_issues: list[QualityIssue] = list(fact_issues)
    credit_sources = [policy_source]
    credit_values: list[float] = []
    credit_dependencies: list[EvidenceValue[float]] = []
    missing_credit_evidence = False
    for sample in samples:
        if sample.sample not in included_sample_set or sample.mode is not TargetMode.DOSE:
            continue
        credit_sources.append(sample.source)
        sample_runs = included_runs_by_sample[sample.sample]
        if not sample_runs:
            credit_values.append(0.0)
            continue
        sample_dose = _sum_evidence(
            tuple(run.measured_dose_mj_cm2 for run in sample_runs),
            name=f"Sample {sample.sample} measured dose",
            units=DOSE_UNITS,
            confidence_cap=cohort_confidence,
        )
        credit_sources.extend(sample_dose.sources)
        credit_issues.extend(sample_dose.issues)
        if sample_dose.confidence is ConfidenceLevel.UNAVAILABLE:
            missing_credit_evidence = True
            continue
        credit_dependencies.append(sample_dose)
        credit_values.append(min(sample.target, float(sample_dose.value)))

    if all_excluded:
        credited_dose = _unavailable(
            "all_samples_excluded",
            "Credited dose is unavailable because every sample and run is excluded by policy.",
            units=DOSE_UNITS,
            sources=(policy_source,),
            issues=tuple(credit_issues),
        )
    elif time_target_samples:
        credited_dose = _unavailable(
            "time_targets_not_dose_creditable",
            "Dose credit is undefined for included time-target samples.",
            units=DOSE_UNITS,
            sources=tuple(credit_sources),
            issues=tuple(credit_issues),
        )
    elif missing_credit_evidence:
        credited_dose = _unavailable(
            "incomplete_credit_evidence",
            "Credited dose requires measured dose for every included attempt.",
            units=DOSE_UNITS,
            sources=tuple(credit_sources),
            issues=tuple(credit_issues),
        )
    else:
        dependencies = tuple(credit_dependencies)
        credited_dose = EvidenceValue(
            value=sum(credit_values),
            confidence=(
                cohort_confidence
                if not dependencies
                else _combined_confidence(dependencies, cohort_confidence)
            ),
            provenance=(
                EvidenceProvenance.RECONSTRUCTED
                if not dependencies
                else _combined_provenance(dependencies)
            ),
            sources=_sorted_sources(tuple(credit_sources)),
            issues=_sorted_issues(tuple(credit_issues)),
            coverage=EvidenceCoverage(
                CoverageStatus.COMPLETE,
                observed_count=len(included_sample_set),
                expected_count=len(included_sample_set),
            ),
            units=DOSE_UNITS,
        )

    elapsed_seconds = _elapsed_seconds(time_accounting)
    throughput_blockers: list[QualityIssue] = []
    if all_excluded:
        throughput_blockers.append(
            QualityIssue(
                "all_samples_excluded",
                "Whole-batch throughput is unavailable because all records are excluded by policy.",
                policy_source,
            )
        )
    if mixed_cohort:
        throughput_blockers.append(
            QualityIssue(
                "mixed_inclusion_cohort",
                "Whole-batch throughput is withheld because elapsed overhead cannot be split between included and excluded work.",
                policy_source,
            )
        )
    if time_target_samples:
        throughput_blockers.append(
            QualityIssue(
                "time_targets_not_dose_creditable",
                "Whole-batch dose throughput is undefined for included time-target samples.",
            )
        )

    capacity_dependencies = (reference_rate_mj_cm2_min, elapsed_seconds)
    capacity_sources = _sorted_sources(
        tuple(source for value in capacity_dependencies for source in value.sources)
    )
    capacity_issues = _sorted_issues(
        tuple(issue for value in capacity_dependencies for issue in value.issues)
    )
    if throughput_blockers:
        throughput_efficiency = _unavailable(
            throughput_blockers[0].code,
            throughput_blockers[0].message,
            units=EFFICIENCY_UNITS,
            sources=_sorted_sources((*capacity_sources, *credited_dose.sources)),
            issues=_sorted_issues(
                (*capacity_issues, *credited_dose.issues, *tuple(throughput_blockers[1:]))
            ),
        )
    elif (
        credited_dose.confidence is ConfidenceLevel.UNAVAILABLE
        or any(value.confidence is ConfidenceLevel.UNAVAILABLE for value in capacity_dependencies)
    ):
        throughput_efficiency = _unavailable(
            "whole_batch_throughput_unavailable",
            "Whole-batch throughput requires credited dose, elapsed time, and reference-rate evidence.",
            units=EFFICIENCY_UNITS,
            sources=_sorted_sources((*capacity_sources, *credited_dose.sources)),
            issues=_sorted_issues((*capacity_issues, *credited_dose.issues)),
        )
    else:
        elapsed_upper_seconds = float(elapsed_seconds.value)
        elapsed_lower_seconds = elapsed_seconds.lower_bound
        reference_rate = float(reference_rate_mj_cm2_min.value)
        capacity = EvidenceValue(
            value=reference_rate * elapsed_upper_seconds / 60.0,
            confidence=_combined_confidence(capacity_dependencies, cohort_confidence),
            provenance=_combined_provenance(capacity_dependencies),
            sources=capacity_sources,
            issues=capacity_issues,
            units=DOSE_UNITS,
        )
        credited_value = float(credited_dose.value)
        lower_efficiency = (
            0.0
            if credited_value == 0.0
            else 100.0 * credited_value / float(capacity.value)
        )
        if credited_value == 0.0:
            upper_efficiency = 0.0
        elif elapsed_lower_seconds is None or elapsed_lower_seconds <= 0:
            upper_efficiency = None
        else:
            upper_efficiency = 100.0 * credited_value / (
                reference_rate * elapsed_lower_seconds / 60.0
            )
        throughput_efficiency = _derived_ratio(
            credited_dose,
            capacity,
            code="whole_batch_throughput_unavailable",
            message="Whole-batch throughput requires credited dose, elapsed time, and reference-rate evidence.",
            confidence_cap=cohort_confidence,
            lower_bound=lower_efficiency,
            upper_bound=upper_efficiency,
        )

    top_level_issues = list(fact_issues)
    if mixed_cohort:
        top_level_issues.append(
            QualityIssue(
                "mixed_inclusion_cohort",
                "The batch contains both included and excluded records.",
                policy_source,
            )
        )
    if all_excluded:
        top_level_issues.append(
            QualityIssue(
                "all_samples_excluded",
                "The batch is hidden by default because every record is excluded by policy.",
                policy_source,
            )
        )

    return BatchUtilizationMetrics(
        batch_uuid=batch_uuid,
        policy_id=inclusion_policy.policy_id,
        policy_version=inclusion_policy.version,
        policy_hash=inclusion_policy.policy_hash,
        default_visible=not all_excluded,
        mixed_inclusion_cohort=mixed_cohort,
        included_samples=included_samples,
        excluded_samples=excluded_samples,
        included_run_ids=tuple(run.run_uuid for run in included_runs),
        excluded_run_ids=tuple(run.run_uuid for run in excluded_runs),
        reference_rate_mj_cm2_min=reference_rate_mj_cm2_min,
        measured_dose_mj_cm2=measured_dose,
        transmitting_seconds=transmitting_seconds,
        exposure_rate_efficiency_percent=exposure_efficiency,
        credited_dose_mj_cm2=credited_dose,
        activation_to_terminal_seconds=elapsed_seconds,
        whole_batch_throughput_efficiency_percent=throughput_efficiency,
        issues=tuple(top_level_issues),
    )