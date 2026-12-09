from __future__ import annotations

import hashlib
import json
import math
import os
import time
import uuid
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from ipi_ecs.db.db_library import Library
from ipi_ecs.subsystems.experiment_controller import RunState

from chamber_ctl.data.batch_analysis import (
    ConfidenceLevel,
    CoverageStatus,
    EvidenceCoverage,
    EvidenceProvenance,
    EvidenceSourceReference,
    EvidenceValue,
    QualityIssue,
)
from chamber_ctl.data.analysis_policy import (
    DEFAULT_ANALYSIS_INCLUSION_POLICY,
    AnalysisInclusionPolicy,
    AnalysisPolicyEntity,
    AnalysisPolicyField,
)
from chamber_ctl.data.batch_reliability import (
    COUNT_UNITS,
    PER_100_EXPOSURES_UNITS,
    PER_100_SAMPLES_UNITS,
    BatchReliabilityMetrics,
)
from chamber_ctl.data.batch_utilization import DOSE_UNITS, EFFICIENCY_UNITS, TIME_UNITS
from chamber_ctl.data.run_health import (
    ACQUISITION_DIAGNOSTIC_STREAM,
    CONTROLLER_LIFECYCLE_STREAM,
    LASER_DIAGNOSTIC_STREAM,
)


LEGACY_BATCH_MIGRATION_SCHEMA_VERSION = 1
LEGACY_BATCH_INFERENCE_NAMESPACE = uuid.uuid5(
    uuid.NAMESPACE_URL,
    "ipi-euv/chamber-ctl/legacy-batch-inference",
)
WALL_CLOCK_UNITS = "wall-clock seconds"


def _required_text(name: str, value: object, *, maximum: int = 256) -> str:
    if not isinstance(value, str) or not value or value != value.strip() or len(value) > maximum:
        raise ValueError(f"{name} must be non-empty trimmed text of at most {maximum} characters.")
    return value


def _sha256(path: Path) -> str | None:
    try:
        digest = hashlib.sha256()
        with path.open("rb") as resource:
            for chunk in iter(lambda: resource.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None


def _canonical_hash(value: object) -> str:
    payload = json.dumps(
        value,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _normalize(value: object) -> str:
    return " ".join(str(value or "").split()).casefold()


def _finite_non_negative(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return None
    return numeric if math.isfinite(numeric) and numeric >= 0 else None


def _sample_index(value: object) -> int | None:
    numeric = _finite_non_negative(value)
    if numeric is None or not numeric.is_integer() or int(numeric) >= 12:
        return None
    return int(numeric)


def _unavailable(
    code: str,
    message: str,
    *,
    units: str | None = None,
    sources: tuple[EvidenceSourceReference, ...] = (),
    issues: tuple[QualityIssue, ...] = (),
) -> EvidenceValue:
    return EvidenceValue(
        None,
        ConfidenceLevel.UNAVAILABLE,
        None,
        sources,
        (*issues, QualityIssue(code, message)),
        units=units,
    )


def _observed(
    value,
    source: EvidenceSourceReference,
    *,
    units: str | None = None,
    confidence: ConfidenceLevel = ConfidenceLevel.HIGH,
    issues: tuple[QualityIssue, ...] = (),
) -> EvidenceValue:
    return EvidenceValue(
        value,
        confidence,
        EvidenceProvenance.OBSERVED,
        (source,),
        issues,
        units=units,
    )


@dataclass(frozen=True)
class LegacyBatchInferencePolicy:
    policy_id: str = "legacy-contiguous-run-signature"
    version: int = 1
    max_gap_seconds: int = 30 * 60
    max_cohort_span_seconds: int = 6 * 60 * 60
    minimum_cohort_runs: int = 2

    def __post_init__(self) -> None:
        object.__setattr__(self, "policy_id", _required_text("Legacy policy ID", self.policy_id, maximum=128))
        for name in ("version", "max_gap_seconds", "max_cohort_span_seconds", "minimum_cohort_runs"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"Legacy policy {name} must be a positive integer.")
        if self.max_cohort_span_seconds < self.max_gap_seconds:
            raise ValueError("Legacy maximum cohort span cannot be shorter than its maximum gap.")
        if self.minimum_cohort_runs < 2:
            raise ValueError("Legacy inferred cohorts must require at least two runs.")

    def to_dict(self, *, include_hash: bool = True) -> dict[str, object]:
        value = {
            "policy_id": self.policy_id,
            "version": self.version,
            "max_gap_seconds": self.max_gap_seconds,
            "max_cohort_span_seconds": self.max_cohort_span_seconds,
            "minimum_cohort_runs": self.minimum_cohort_runs,
            "required_signature_fields": ["operator", "label"],
            "signature_fields": [
                "operator",
                "label",
                "sample_type",
                "zr_filter",
                "base_pressure",
                "operating_pressure",
                "flow_sccm",
            ],
            "contiguous_exposure_records_required": True,
        }
        if include_hash:
            value["policy_hash"] = self.policy_hash
        return value

    @property
    def policy_hash(self) -> str:
        return _canonical_hash(self.to_dict(include_hash=False))

    @classmethod
    def from_dict(cls, value: object) -> "LegacyBatchInferencePolicy":
        expected = {
            "policy_id",
            "version",
            "max_gap_seconds",
            "max_cohort_span_seconds",
            "minimum_cohort_runs",
            "required_signature_fields",
            "signature_fields",
            "contiguous_exposure_records_required",
            "policy_hash",
        }
        if not isinstance(value, dict) or set(value) != expected:
            raise ValueError("Legacy inference policy contains unknown or missing fields.")
        policy = cls(
            policy_id=value["policy_id"],
            version=value["version"],
            max_gap_seconds=value["max_gap_seconds"],
            max_cohort_span_seconds=value["max_cohort_span_seconds"],
            minimum_cohort_runs=value["minimum_cohort_runs"],
        )
        if value != policy.to_dict():
            raise ValueError("Legacy inference policy content or hash does not match.")
        return policy


DEFAULT_LEGACY_BATCH_INFERENCE_POLICY = LegacyBatchInferencePolicy()


@dataclass(frozen=True)
class LegacyRunEvidence:
    entry_id: uuid.UUID
    run_uuid: EvidenceValue[str]
    created_unix_seconds: EvidenceValue[int]
    terminal_end_unix_seconds: EvidenceValue[float]
    terminal_status: EvidenceValue[str]
    end_reason: EvidenceValue[str]
    operator: EvidenceValue[str]
    label: EvidenceValue[str]
    sample_index: EvidenceValue[int]
    sample_type: EvidenceValue[str]
    target_mode: EvidenceValue[str]
    target: EvidenceValue[float]
    measured_dose_mj_cm2: EvidenceValue[float]
    runtime_seconds: EvidenceValue[float]
    wall_clock_elapsed_seconds: EvidenceValue[float]
    batch_membership: EvidenceValue[str]
    grouping_signature: dict[str, str]
    grouping_sources: tuple[EvidenceSourceReference, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.entry_id, uuid.UUID):
            raise ValueError("Legacy run evidence requires an entry UUID.")
        for name in (
            "run_uuid",
            "created_unix_seconds",
            "terminal_end_unix_seconds",
            "terminal_status",
            "end_reason",
            "operator",
            "label",
            "sample_index",
            "sample_type",
            "target_mode",
            "target",
            "measured_dose_mj_cm2",
            "runtime_seconds",
            "wall_clock_elapsed_seconds",
            "batch_membership",
        ):
            if not isinstance(getattr(self, name), EvidenceValue):
                raise ValueError(f"Legacy run {name} must be evidence.")
        if not isinstance(self.grouping_signature, dict) or any(
            not isinstance(key, str) or not isinstance(value, str)
            for key, value in self.grouping_signature.items()
        ):
            raise ValueError("Legacy grouping signature must contain text fields.")
        sources = tuple(self.grouping_sources)
        if any(not isinstance(source, EvidenceSourceReference) for source in sources):
            raise ValueError("Legacy grouping sources must be evidence references.")
        object.__setattr__(self, "grouping_sources", tuple(sorted(set(sources), key=lambda item: (item.kind, item.reference))))

    @property
    def created(self) -> int:
        return int(self.created_unix_seconds.value)

    @property
    def has_authoritative_batch(self) -> bool:
        return (
            self.batch_membership.confidence is not ConfidenceLevel.UNAVAILABLE
            and self.batch_membership.provenance is EvidenceProvenance.OBSERVED
        )

    @property
    def eligible_signature(self) -> bool:
        return bool(self.grouping_signature["operator"] and self.grouping_signature["label"])

    def to_dict(self) -> dict[str, object]:
        return {
            "entry_id": str(self.entry_id),
            "run_uuid": self.run_uuid.to_dict(),
            "created_unix_seconds": self.created_unix_seconds.to_dict(),
            "terminal_end_unix_seconds": self.terminal_end_unix_seconds.to_dict(),
            "terminal_status": self.terminal_status.to_dict(),
            "end_reason": self.end_reason.to_dict(),
            "operator": self.operator.to_dict(),
            "label": self.label.to_dict(),
            "sample_index": self.sample_index.to_dict(),
            "sample_type": self.sample_type.to_dict(),
            "target_mode": self.target_mode.to_dict(),
            "target": self.target.to_dict(),
            "measured_dose_mj_cm2": self.measured_dose_mj_cm2.to_dict(),
            "runtime_seconds": self.runtime_seconds.to_dict(),
            "wall_clock_elapsed_seconds": self.wall_clock_elapsed_seconds.to_dict(),
            "batch_membership": self.batch_membership.to_dict(),
            "grouping_signature": dict(sorted(self.grouping_signature.items())),
            "grouping_sources": [source.to_dict() for source in self.grouping_sources],
        }

    @classmethod
    def from_dict(cls, value: object) -> "LegacyRunEvidence":
        evidence_names = (
            "run_uuid",
            "created_unix_seconds",
            "terminal_end_unix_seconds",
            "terminal_status",
            "end_reason",
            "operator",
            "label",
            "sample_index",
            "sample_type",
            "target_mode",
            "target",
            "measured_dose_mj_cm2",
            "runtime_seconds",
            "wall_clock_elapsed_seconds",
            "batch_membership",
        )
        expected = {
            "entry_id",
            *evidence_names,
            "grouping_signature",
            "grouping_sources",
        }
        if not isinstance(value, dict) or set(value) != expected:
            raise ValueError("Legacy run evidence contains unknown or missing fields.")
        signature = value["grouping_signature"]
        sources = value["grouping_sources"]
        if not isinstance(signature, dict) or not isinstance(sources, list):
            raise ValueError("Legacy run signature and sources have unsupported values.")
        evidence = {name: EvidenceValue.from_dict(value[name]) for name in evidence_names}
        return cls(
            entry_id=uuid.UUID(str(value["entry_id"])),
            **evidence,
            grouping_signature=dict(signature),
            grouping_sources=tuple(
                EvidenceSourceReference.from_dict(source) for source in sources
            ),
        )


@dataclass(frozen=True)
class LegacyBatchCohort:
    cohort_id: uuid.UUID
    run_entry_ids: tuple[uuid.UUID, ...]
    start_unix_seconds: int
    end_unix_seconds: int
    grouping_signature: dict[str, str]
    sources: tuple[EvidenceSourceReference, ...]
    issues: tuple[QualityIssue, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.cohort_id, uuid.UUID):
            raise ValueError("Legacy cohort ID must be a UUID.")
        run_ids = tuple(self.run_entry_ids)
        if len(run_ids) < 2 or len(set(run_ids)) != len(run_ids):
            raise ValueError("Legacy cohorts require at least two unique run entries.")
        if any(not isinstance(value, uuid.UUID) for value in run_ids):
            raise ValueError("Legacy cohort run entry IDs must be UUIDs.")
        object.__setattr__(self, "run_entry_ids", run_ids)
        if (
            isinstance(self.start_unix_seconds, bool)
            or not isinstance(self.start_unix_seconds, int)
            or isinstance(self.end_unix_seconds, bool)
            or not isinstance(self.end_unix_seconds, int)
            or self.start_unix_seconds < 0
            or self.end_unix_seconds < self.start_unix_seconds
        ):
            raise ValueError("Legacy cohort timestamps are invalid.")
        if not self.sources or any(not isinstance(source, EvidenceSourceReference) for source in self.sources):
            raise ValueError("Legacy cohorts require evidence sources.")
        if any(not isinstance(issue, QualityIssue) for issue in self.issues):
            raise ValueError("Legacy cohort issues must be quality issues.")
        object.__setattr__(self, "sources", tuple(sorted(set(self.sources), key=lambda item: (item.kind, item.reference))))
        object.__setattr__(self, "issues", tuple(sorted(set(self.issues), key=lambda item: (item.code, item.message))))

    def to_dict(self) -> dict[str, object]:
        return {
            "cohort_id": str(self.cohort_id),
            "run_entry_ids": [str(value) for value in self.run_entry_ids],
            "start_unix_seconds": self.start_unix_seconds,
            "end_unix_seconds": self.end_unix_seconds,
            "grouping_signature": dict(sorted(self.grouping_signature.items())),
            "confidence": ConfidenceLevel.LOW.value,
            "provenance": EvidenceProvenance.LEGACY_INFERRED.value,
            "sources": [source.to_dict() for source in self.sources],
            "issues": [issue.to_dict() for issue in self.issues],
        }

    @classmethod
    def from_dict(cls, value: object) -> "LegacyBatchCohort":
        expected = {
            "cohort_id",
            "run_entry_ids",
            "start_unix_seconds",
            "end_unix_seconds",
            "grouping_signature",
            "confidence",
            "provenance",
            "sources",
            "issues",
        }
        if not isinstance(value, dict) or set(value) != expected:
            raise ValueError("Legacy batch cohort contains unknown or missing fields.")
        for name in ("run_entry_ids", "sources", "issues"):
            if not isinstance(value[name], list):
                raise ValueError(f"Legacy batch cohort {name} must be a list.")
        if not isinstance(value["grouping_signature"], dict):
            raise ValueError("Legacy batch cohort signature must be an object.")
        if (
            value["confidence"] != ConfidenceLevel.LOW.value
            or value["provenance"] != EvidenceProvenance.LEGACY_INFERRED.value
        ):
            raise ValueError("Legacy batch cohort must retain LOW inferred provenance.")
        return cls(
            cohort_id=uuid.UUID(str(value["cohort_id"])),
            run_entry_ids=tuple(uuid.UUID(str(item)) for item in value["run_entry_ids"]),
            start_unix_seconds=value["start_unix_seconds"],
            end_unix_seconds=value["end_unix_seconds"],
            grouping_signature=dict(value["grouping_signature"]),
            sources=tuple(
                EvidenceSourceReference.from_dict(source) for source in value["sources"]
            ),
            issues=tuple(QualityIssue.from_dict(issue) for issue in value["issues"]),
        )


@dataclass(frozen=True)
class LegacyBatchMigrationReport:
    generated_at_unix_seconds: float
    source_fingerprint_sha256: str
    source_index: EvidenceSourceReference
    policy: LegacyBatchInferencePolicy
    runs: tuple[LegacyRunEvidence, ...]
    inferred_cohorts: tuple[LegacyBatchCohort, ...]

    def __post_init__(self) -> None:
        if (
            isinstance(self.generated_at_unix_seconds, bool)
            or not isinstance(self.generated_at_unix_seconds, (int, float))
            or not math.isfinite(float(self.generated_at_unix_seconds))
            or self.generated_at_unix_seconds < 0
        ):
            raise ValueError("Legacy migration generation time must be finite and non-negative.")
        if (
            not isinstance(self.source_fingerprint_sha256, str)
            or len(self.source_fingerprint_sha256) != 64
            or any(character not in "0123456789abcdef" for character in self.source_fingerprint_sha256)
        ):
            raise ValueError("Legacy migration source fingerprint must be SHA-256.")
        if not isinstance(self.source_index, EvidenceSourceReference):
            raise ValueError("Legacy migration source index is invalid.")
        if not isinstance(self.policy, LegacyBatchInferencePolicy):
            raise ValueError("Legacy migration policy is invalid.")
        runs = tuple(self.runs)
        cohorts = tuple(self.inferred_cohorts)
        if any(not isinstance(run, LegacyRunEvidence) for run in runs):
            raise ValueError("Legacy migration runs are invalid.")
        if len({run.entry_id for run in runs}) != len(runs):
            raise ValueError("Legacy migration run entries must be unique.")
        if any(not isinstance(cohort, LegacyBatchCohort) for cohort in cohorts):
            raise ValueError("Legacy migration cohorts are invalid.")
        if len({cohort.cohort_id for cohort in cohorts}) != len(cohorts):
            raise ValueError("Legacy migration cohort IDs must be unique.")
        run_ids = {run.entry_id for run in runs}
        cohort_by_run: dict[uuid.UUID, uuid.UUID] = {}
        for cohort in cohorts:
            if set(cohort.run_entry_ids) - run_ids:
                raise ValueError("Legacy cohort references a run absent from the migration report.")
            for run_id in cohort.run_entry_ids:
                if run_id in cohort_by_run:
                    raise ValueError("Legacy run cannot belong to more than one inferred cohort.")
                cohort_by_run[run_id] = cohort.cohort_id
        for run in runs:
            if run.batch_membership.provenance is EvidenceProvenance.LEGACY_INFERRED:
                if cohort_by_run.get(run.entry_id) != uuid.UUID(str(run.batch_membership.value)):
                    raise ValueError("Legacy inferred membership does not match its cohort.")
            elif run.entry_id in cohort_by_run:
                raise ValueError("Legacy cohort run is missing inferred membership evidence.")
        object.__setattr__(self, "runs", tuple(sorted(runs, key=lambda run: (run.created, str(run.entry_id)))))
        object.__setattr__(self, "inferred_cohorts", tuple(sorted(cohorts, key=lambda cohort: (cohort.start_unix_seconds, str(cohort.cohort_id)))))

    @property
    def authoritative_run_count(self) -> int:
        return sum(run.has_authoritative_batch for run in self.runs)

    @property
    def inferred_run_count(self) -> int:
        return sum(
            run.batch_membership.provenance is EvidenceProvenance.LEGACY_INFERRED
            for run in self.runs
        )

    @property
    def ungrouped_run_count(self) -> int:
        return sum(
            run.batch_membership.confidence is ConfidenceLevel.UNAVAILABLE
            for run in self.runs
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": LEGACY_BATCH_MIGRATION_SCHEMA_VERSION,
            "generated_at_unix_seconds": float(self.generated_at_unix_seconds),
            "source_fingerprint_sha256": self.source_fingerprint_sha256,
            "source_index": self.source_index.to_dict(),
            "policy": self.policy.to_dict(),
            "summary": {
                "run_count": len(self.runs),
                "authoritative_run_count": self.authoritative_run_count,
                "inferred_cohort_count": len(self.inferred_cohorts),
                "inferred_run_count": self.inferred_run_count,
                "ungrouped_run_count": self.ungrouped_run_count,
            },
            "runs": [run.to_dict() for run in self.runs],
            "inferred_cohorts": [cohort.to_dict() for cohort in self.inferred_cohorts],
        }

    @classmethod
    def from_dict(cls, value: object) -> "LegacyBatchMigrationReport":
        expected = {
            "schema_version",
            "generated_at_unix_seconds",
            "source_fingerprint_sha256",
            "source_index",
            "policy",
            "summary",
            "runs",
            "inferred_cohorts",
        }
        if not isinstance(value, dict) or set(value) != expected:
            raise ValueError("Legacy migration report contains unknown or missing fields.")
        if value["schema_version"] != LEGACY_BATCH_MIGRATION_SCHEMA_VERSION:
            raise ValueError("Unsupported legacy migration schema version.")
        if not isinstance(value["runs"], list) or not isinstance(value["inferred_cohorts"], list):
            raise ValueError("Legacy migration runs and cohorts must be lists.")
        report = cls(
            generated_at_unix_seconds=value["generated_at_unix_seconds"],
            source_fingerprint_sha256=value["source_fingerprint_sha256"],
            source_index=EvidenceSourceReference.from_dict(value["source_index"]),
            policy=LegacyBatchInferencePolicy.from_dict(value["policy"]),
            runs=tuple(LegacyRunEvidence.from_dict(run) for run in value["runs"]),
            inferred_cohorts=tuple(
                LegacyBatchCohort.from_dict(cohort) for cohort in value["inferred_cohorts"]
            ),
        )
        if value["summary"] != report.to_dict()["summary"]:
            raise ValueError("Legacy migration report summary does not match its evidence.")
        if report.source_fingerprint_sha256 != _source_fingerprint(report.runs):
            raise ValueError("Legacy migration source fingerprint does not match its evidence.")
        return report


def _entry_source(entry_id: uuid.UUID, suffix: str, digest: str | None = None) -> EvidenceSourceReference:
    return EvidenceSourceReference("legacy_run", f"{entry_id}/{suffix}", digest)


def _load_run_config(folder: Path) -> tuple[dict[str, Any], uuid.UUID | None, EvidenceSourceReference]:
    path = folder / "run.json"
    try:
        payload = path.read_bytes()
        source = EvidenceSourceReference(
            "run_resource",
            f"{folder.name}/run.json",
            hashlib.sha256(payload).hexdigest(),
        )
        state = RunState.decode(payload.decode("utf-8"))
        config = state.get_settings().get_dict()
    except Exception:
        return (
            {},
            None,
            EvidenceSourceReference("run_resource", f"{folder.name}/run.json"),
        )
    return config, state.get_uuid(), source


def _text_fact(
    entry_id: uuid.UUID,
    tags: dict[str, object],
    config: dict[str, Any],
    config_source: EvidenceSourceReference,
    key: str,
) -> EvidenceValue[str]:
    value = tags.get(key)
    if isinstance(value, str) and value.strip():
        return _observed(value.strip(), _entry_source(entry_id, f"tags#{key}"))
    value = config.get(key)
    if isinstance(value, str) and value.strip():
        return _observed(
            value.strip(),
            config_source,
            issues=(
                QualityIssue(
                    f"{key}_from_run_config",
                    f"Legacy {key.replace('_', ' ')} was loaded from run config because its tag is absent.",
                    config_source,
                ),
            ),
        )
    return _unavailable(
        f"missing_{key}",
        f"Legacy run has no usable {key.replace('_', ' ')} evidence.",
        sources=(_entry_source(entry_id, f"tags#{key}"), config_source),
    )


def _number_fact(
    entry_id: uuid.UUID,
    tags: dict[str, object],
    config: dict[str, Any],
    config_source: EvidenceSourceReference,
    key: str,
    units: str,
) -> EvidenceValue[float]:
    numeric = _finite_non_negative(tags.get(key))
    if numeric is not None:
        return _observed(numeric, _entry_source(entry_id, f"tags#{key}"), units=units)
    numeric = _finite_non_negative(config.get(key))
    if numeric is not None:
        return _observed(
            numeric,
            config_source,
            units=units,
            issues=(
                QualityIssue(
                    f"{key}_from_run_config",
                    f"Legacy {key.replace('_', ' ')} was loaded from run config because its tag is absent.",
                    config_source,
                ),
            ),
        )
    return _unavailable(
        f"missing_{key}",
        f"Legacy run has no finite non-negative {key.replace('_', ' ')} evidence.",
        units=units,
        sources=(_entry_source(entry_id, f"tags#{key}"), config_source),
    )


def _terminal_facts(
    entry_id: uuid.UUID,
    folder: Path,
    tags: dict[str, object],
) -> tuple[EvidenceValue[float], EvidenceValue[str], EvidenceValue[str]]:
    path = folder / "end_metadata.json"
    metadata_issue = None
    try:
        payload = path.read_bytes()
        source = EvidenceSourceReference(
            "run_resource",
            f"{entry_id}/end_metadata.json",
            hashlib.sha256(payload).hexdigest(),
        )
        value = json.loads(payload.decode("utf-8"))
        if not isinstance(value, dict):
            raise ValueError("terminal metadata must be an object")
        end_time = float(value["end_time"])
        status = value["status"]
        reason = value["end_reason"]
        if not math.isfinite(end_time) or end_time < 0:
            raise ValueError("end_time must be finite and non-negative")
        if not isinstance(status, str) or not status.strip() or not isinstance(reason, str):
            raise ValueError("status and end_reason must be text")
    except FileNotFoundError:
        source = EvidenceSourceReference("run_resource", f"{entry_id}/end_metadata.json")
        metadata_issue = QualityIssue(
            "missing_terminal_metadata",
            "Legacy run terminal metadata is missing; terminal tags were used when available.",
            source,
        )
    except (KeyError, OSError, TypeError, ValueError, json.JSONDecodeError) as exc:
        source = EvidenceSourceReference("run_resource", f"{entry_id}/end_metadata.json")
        metadata_issue = QualityIssue(
            "invalid_terminal_metadata",
            f"Legacy run terminal metadata is invalid: {type(exc).__name__}: {exc}",
            source,
        )
    else:
        return (
            _observed(end_time, source, units="unix seconds"),
            _observed(status.strip(), source),
            _observed(reason, source),
        )

    issues = (metadata_issue,)
    status = tags.get("status")
    reason = tags.get("abort_reason")
    status_evidence = (
        _observed(
            status.strip(),
            _entry_source(entry_id, "tags#status"),
            confidence=ConfidenceLevel.MEDIUM,
            issues=issues,
        )
        if isinstance(status, str) and status.strip()
        else _unavailable(
            "missing_terminal_status",
            "Legacy run has no terminal status evidence.",
            sources=(source, _entry_source(entry_id, "tags#status")),
            issues=issues,
        )
    )
    reason_evidence = (
        _observed(
            reason,
            _entry_source(entry_id, "tags#abort_reason"),
            confidence=ConfidenceLevel.MEDIUM,
            issues=issues,
        )
        if isinstance(reason, str)
        else _unavailable(
            "missing_end_reason",
            "Legacy run has no terminal reason evidence.",
            sources=(source, _entry_source(entry_id, "tags#abort_reason")),
            issues=issues,
        )
    )
    return (
        _unavailable(
            "missing_terminal_end_time",
            "Legacy run has no terminal end timestamp evidence.",
            units="unix seconds",
            sources=(source,),
            issues=issues,
        ),
        status_evidence,
        reason_evidence,
    )


def _target_evidence(
    entry_id: uuid.UUID,
    dose: EvidenceValue[float],
    runtime: EvidenceValue[float],
) -> tuple[EvidenceValue[str], EvidenceValue[float]]:
    dose_value = None if dose.confidence is ConfidenceLevel.UNAVAILABLE else float(dose.value)
    runtime_value = None if runtime.confidence is ConfidenceLevel.UNAVAILABLE else float(runtime.value)
    source = _entry_source(entry_id, "inference#target_mode")
    available_sources = (*dose.sources, *runtime.sources, source)
    if dose_value is not None and dose_value > 0 and (runtime_value is None or runtime_value == 0):
        mode = "dose"
        target = dose
    elif runtime_value is not None and runtime_value > 0 and (dose_value is None or dose_value == 0):
        mode = "time"
        target = runtime
    else:
        return (
            _unavailable(
                "ambiguous_legacy_target_mode",
                "Legacy target mode cannot be inferred uniquely from target dose and time.",
                sources=available_sources,
                issues=(*dose.issues, *runtime.issues),
            ),
            _unavailable(
                "ambiguous_legacy_target",
                "Legacy target is unavailable because its mode is ambiguous.",
                sources=available_sources,
                issues=(*dose.issues, *runtime.issues),
            ),
        )
    mode_evidence = EvidenceValue(
        mode,
        ConfidenceLevel.LOW,
        EvidenceProvenance.LEGACY_INFERRED,
        available_sources,
        (
            QualityIssue(
                "legacy_target_mode_inferred",
                "Target mode was inferred from which historical target value is positive.",
                source,
            ),
        ),
    )
    return mode_evidence, target


def _build_run(entry, root: Path, index_source: EvidenceSourceReference) -> LegacyRunEvidence:
    entry_id = entry.get_uuid()
    folder = (root / entry.get_foldername()).resolve()
    if root != folder and root not in folder.parents:
        raise ValueError(f"Legacy entry folder is outside the data root: {entry.get_foldername()}")
    tags = dict(entry.get_tags())
    try:
        uuid.UUID(str(tags.get("run")))
        tagged_run_uuid_valid = True
    except (TypeError, ValueError, AttributeError):
        tagged_run_uuid_valid = False
    config_needed = (
        not tagged_run_uuid_valid
        or any(not isinstance(tags.get(key), str) or not str(tags[key]).strip() for key in ("operator", "sample_type"))
        or _sample_index(tags.get("sample")) is None
        or any(_finite_non_negative(tags.get(key)) is None for key in ("target_dose", "target_time"))
        or any(key not in tags for key in ("zr_filter", "base_pressure", "operating_pressure", "flow_sccm"))
    )
    if config_needed:
        config, config_run_uuid, config_source = _load_run_config(folder)
    else:
        config = {}
        config_run_uuid = None
        config_source = EvidenceSourceReference("run_resource", f"{entry_id}/run.json")

    raw_run_uuid = tags.get("run")
    try:
        run_uuid = uuid.UUID(str(raw_run_uuid))
    except (TypeError, ValueError, AttributeError):
        run_uuid = config_run_uuid
        run_uuid_evidence = (
            _observed(
                str(run_uuid),
                config_source,
                issues=(
                    QualityIssue(
                        "run_uuid_from_run_config",
                        "Legacy run UUID was loaded from run config because its tag is absent or invalid.",
                        config_source,
                    ),
                ),
            )
            if run_uuid is not None
            else _unavailable(
                "missing_run_uuid",
                "Legacy exposure has no valid run UUID evidence.",
                sources=(_entry_source(entry_id, "tags#run"), config_source),
            )
        )
    else:
        run_uuid_evidence = _observed(str(run_uuid), _entry_source(entry_id, "tags#run"))

    created = _observed(
        int(entry.get_timestamp()),
        index_source,
        units="unix seconds",
    )
    terminal_end, terminal_status, end_reason = _terminal_facts(entry_id, folder, tags)
    operator = _text_fact(entry_id, tags, config, config_source, "operator")
    sample_type = _text_fact(entry_id, tags, config, config_source, "sample_type")
    label_value = entry.get_description().strip() or entry.get_name().strip()
    label = (
        _observed(label_value, _entry_source(entry_id, "index#label"))
        if label_value
        else _unavailable(
            "missing_legacy_label",
            "Legacy exposure has neither a description nor a name.",
            sources=(_entry_source(entry_id, "index#label"),),
        )
    )
    raw_sample = tags.get("sample", config.get("sample"))
    sample = _sample_index(raw_sample)
    sample_evidence = (
        _observed(sample, _entry_source(entry_id, "tags#sample"), units=COUNT_UNITS)
        if sample is not None
        else _unavailable(
            "invalid_legacy_sample",
            "Legacy sample index is missing or outside the supported 0-11 range.",
            units=COUNT_UNITS,
            sources=(_entry_source(entry_id, "tags#sample"), config_source),
        )
    )
    target_dose = _number_fact(entry_id, tags, config, config_source, "target_dose", DOSE_UNITS)
    target_time = _number_fact(entry_id, tags, config, config_source, "target_time", TIME_UNITS)
    target_mode, target = _target_evidence(entry_id, target_dose, target_time)
    measured_dose = _number_fact(entry_id, tags, {}, config_source, "dose", DOSE_UNITS)
    runtime = _number_fact(entry_id, tags, {}, config_source, "runtime", TIME_UNITS)

    if terminal_end.confidence is ConfidenceLevel.UNAVAILABLE:
        elapsed = _unavailable(
            "legacy_wall_clock_elapsed_unavailable",
            "Legacy elapsed wall-clock duration requires terminal end metadata.",
            units=WALL_CLOCK_UNITS,
            sources=(*created.sources, *terminal_end.sources),
            issues=terminal_end.issues,
        )
    else:
        duration = float(terminal_end.value) - int(created.value)
        if duration < 0:
            elapsed = _unavailable(
                "legacy_terminal_time_precedes_creation",
                "Legacy terminal timestamp precedes the indexed creation timestamp.",
                units=WALL_CLOCK_UNITS,
                sources=(*created.sources, *terminal_end.sources),
            )
        else:
            elapsed = EvidenceValue(
                duration,
                ConfidenceLevel.MEDIUM,
                EvidenceProvenance.RECONSTRUCTED,
                (*created.sources, *terminal_end.sources),
                (
                    QualityIssue(
                        "coarse_legacy_start_timestamp",
                        "Legacy start time is the second-resolution entry creation timestamp.",
                        index_source,
                    ),
                ),
                units=WALL_CLOCK_UNITS,
            )

    raw_batch = tags.get("batch_uuid")
    try:
        batch_uuid = uuid.UUID(str(raw_batch))
    except (TypeError, ValueError, AttributeError):
        membership = _unavailable(
            "legacy_batch_membership_unavailable",
            "Exposure has no authoritative batch UUID and has not yet been assigned to an inferred cohort.",
            sources=(_entry_source(entry_id, "tags#batch_uuid"),),
        )
    else:
        membership = _observed(str(batch_uuid), _entry_source(entry_id, "tags#batch_uuid"))

    signature_values = {
        "operator": "" if operator.value is None else _normalize(operator.value),
        "label": "" if label.value is None else _normalize(label.value),
        "sample_type": "" if sample_type.value is None else _normalize(sample_type.value),
    }
    grouping_sources = [*operator.sources, *label.sources, *sample_type.sources, *created.sources]
    for key in ("zr_filter", "base_pressure", "operating_pressure", "flow_sccm"):
        value = tags.get(key, config.get(key))
        numeric = _finite_non_negative(value) if key != "zr_filter" else None
        signature_values[key] = (
            format(numeric, ".12g")
            if numeric is not None
            else _normalize(value)
        )
        grouping_sources.append(
            _entry_source(entry_id, f"tags#{key}") if key in tags else config_source
        )

    return LegacyRunEvidence(
        entry_id,
        run_uuid_evidence,
        created,
        terminal_end,
        terminal_status,
        end_reason,
        operator,
        label,
        sample_evidence,
        sample_type,
        target_mode,
        target,
        measured_dose,
        runtime,
        elapsed,
        membership,
        signature_values,
        tuple(grouping_sources),
    )


def _infer_cohorts(
    runs: tuple[LegacyRunEvidence, ...],
    policy: LegacyBatchInferencePolicy,
) -> tuple[tuple[LegacyRunEvidence, ...], tuple[LegacyBatchCohort, ...]]:
    groups: list[list[LegacyRunEvidence]] = []
    current: list[LegacyRunEvidence] = []

    def flush() -> None:
        nonlocal current
        if current:
            groups.append(current)
            current = []

    for run in runs:
        if run.has_authoritative_batch or not run.eligible_signature:
            flush()
            continue
        if current:
            gap = run.created - current[-1].created
            span = run.created - current[0].created
            if (
                run.grouping_signature != current[-1].grouping_signature
                or gap > policy.max_gap_seconds
                or span > policy.max_cohort_span_seconds
            ):
                flush()
        current.append(run)
    flush()

    membership_by_entry: dict[uuid.UUID, EvidenceValue[str]] = {}
    cohorts = []
    policy_source = EvidenceSourceReference(
        "inference_policy",
        f"{policy.policy_id}@{policy.version}",
        policy.policy_hash,
    )
    for group in groups:
        if len(group) < policy.minimum_cohort_runs:
            continue
        cohort_name = f"{policy.policy_hash}:" + ":".join(str(run.entry_id) for run in group)
        cohort_id = uuid.uuid5(LEGACY_BATCH_INFERENCE_NAMESPACE, cohort_name)
        issues = [
            QualityIssue(
                "legacy_batch_membership_inferred",
                "Cohort membership is inferred from contiguous timestamps and a stable run signature.",
                policy_source,
            )
        ]
        samples = {
            run.sample_index.value
            for run in group
            if run.sample_index.confidence is not ConfidenceLevel.UNAVAILABLE
        }
        if len(samples) < 2:
            issues.append(
                QualityIssue(
                    "single_sample_legacy_cohort",
                    "Inferred cohort contains fewer than two distinct observed sample indexes.",
                    policy_source,
                )
            )
        optional_missing = [
            key
            for key, value in group[0].grouping_signature.items()
            if key not in {"operator", "label"} and not value
        ]
        if optional_missing:
            issues.append(
                QualityIssue(
                    "incomplete_legacy_grouping_signature",
                    f"Legacy grouping signature omits: {', '.join(optional_missing)}.",
                    policy_source,
                )
            )
        sources = tuple(
            source
            for run in group
            for source in (*run.grouping_sources, _entry_source(run.entry_id, "cohort_membership"))
        )
        cohort = LegacyBatchCohort(
            cohort_id,
            tuple(run.entry_id for run in group),
            group[0].created,
            group[-1].created,
            group[0].grouping_signature,
            (*sources, policy_source),
            tuple(issues),
        )
        cohorts.append(cohort)
        for run in group:
            membership_by_entry[run.entry_id] = EvidenceValue(
                str(cohort_id),
                ConfidenceLevel.LOW,
                EvidenceProvenance.LEGACY_INFERRED,
                (_entry_source(run.entry_id, "cohort_membership"), policy_source),
                tuple(issues),
            )

    return (
        tuple(
            replace(run, batch_membership=membership_by_entry.get(run.entry_id, run.batch_membership))
            for run in runs
        ),
        tuple(cohorts),
    )


def _source_fingerprint(runs: tuple[LegacyRunEvidence, ...]) -> str:
    values = []
    for run in runs:
        value = run.to_dict()
        value["batch_membership"] = (
            run.batch_membership.to_dict() if run.has_authoritative_batch else None
        )
        values.append(value)
    return _canonical_hash(values)


def scan_legacy_batch_evidence(
    data_path: str | Path,
    *,
    policy: LegacyBatchInferencePolicy = DEFAULT_LEGACY_BATCH_INFERENCE_POLICY,
    generated_at_unix_seconds: float | None = None,
    progress: Callable[[int, int], None] | None = None,
) -> LegacyBatchMigrationReport:
    if not isinstance(policy, LegacyBatchInferencePolicy):
        raise ValueError("Legacy batch migration requires an inference policy.")
    root = Path(data_path).resolve()
    index_path = root / "library.sqlite3"
    index_source = EvidenceSourceReference(
        "library_index",
        "library.sqlite3",
        _sha256(index_path),
    )
    library = Library(str(root), read_only=True)
    try:
        entries = tuple(
            sorted(
                library.query({"tags": {"experiment": "exposure"}}, limit=None),
                key=lambda item: (item.get_timestamp(), str(item.get_uuid())),
            )
        )
        loaded_runs = []
        for position, entry in enumerate(entries, start=1):
            loaded_runs.append(_build_run(entry, root, index_source))
            if progress is not None and (
                position == 1 or position % 100 == 0 or position == len(entries)
            ):
                progress(position, len(entries))
        runs = tuple(loaded_runs)
    finally:
        library.close()
    if _sha256(index_path) != index_source.content_sha256:
        raise RuntimeError(
            "Legacy source index changed during the scan; retry against a stable archive snapshot."
        )
    inferred_runs, cohorts = _infer_cohorts(runs, policy)
    source_fingerprint = _source_fingerprint(runs)
    return LegacyBatchMigrationReport(
        time.time() if generated_at_unix_seconds is None else generated_at_unix_seconds,
        source_fingerprint,
        index_source,
        policy,
        inferred_runs,
        cohorts,
    )


def write_legacy_batch_migration_report(
    report: LegacyBatchMigrationReport,
    output_path: str | Path,
    *,
    replace_existing: bool = False,
) -> Path:
    if not isinstance(report, LegacyBatchMigrationReport):
        raise ValueError("Legacy migration output requires a report.")
    destination = Path(output_path).resolve()
    if destination.exists() and not replace_existing:
        raise FileExistsError(f"Legacy migration output already exists: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f".{destination.name}.{uuid.uuid4().hex}.tmp")
    try:
        payload = json.dumps(
            report.to_dict(),
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        with temporary.open("xb") as output:
            output.write(payload)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)
    return destination


def read_legacy_batch_migration_report(
    input_path: str | Path,
) -> LegacyBatchMigrationReport:
    path = Path(input_path).resolve()
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"Legacy migration report cannot be read: {type(exc).__name__}: {exc}") from exc
    return LegacyBatchMigrationReport.from_dict(value)


def _legacy_evidence(
    value,
    *,
    units: str | None,
    sources: tuple[EvidenceSourceReference, ...],
    issues: tuple[QualityIssue, ...] = (),
    coverage: EvidenceCoverage | None = None,
) -> EvidenceValue:
    return EvidenceValue(
        value,
        ConfidenceLevel.LOW,
        EvidenceProvenance.LEGACY_INFERRED,
        sources,
        issues,
        coverage=coverage,
        units=units,
    )


def _legacy_ratio(
    numerator: EvidenceValue,
    denominator: EvidenceValue,
    *,
    units: str,
    code: str,
    message: str,
) -> EvidenceValue:
    sources = (*numerator.sources, *denominator.sources)
    issues = (*numerator.issues, *denominator.issues)
    if (
        numerator.confidence is ConfidenceLevel.UNAVAILABLE
        or denominator.confidence is ConfidenceLevel.UNAVAILABLE
        or not denominator.value
    ):
        return _unavailable(code, message, units=units, sources=sources, issues=issues)
    return _legacy_evidence(
        100.0 * float(numerator.value) / float(denominator.value),
        units=units,
        sources=sources,
        issues=issues,
    )


def analyze_legacy_batch_reliability(
    report: LegacyBatchMigrationReport,
    inclusion_policy: AnalysisInclusionPolicy = DEFAULT_ANALYSIS_INCLUSION_POLICY,
) -> BatchReliabilityMetrics:
    if not isinstance(report, LegacyBatchMigrationReport):
        raise ValueError("Legacy reliability analysis requires a migration report.")
    if not isinstance(inclusion_policy, AnalysisInclusionPolicy):
        raise ValueError("Legacy reliability analysis requires an inclusion policy.")

    migration_source = EvidenceSourceReference(
        "legacy_migration",
        f"{report.policy.policy_id}@{report.policy.version}",
        report.source_fingerprint_sha256,
    )
    policy_source = EvidenceSourceReference(
        "analysis_policy",
        f"{inclusion_policy.policy_id}@{inclusion_policy.version}",
        inclusion_policy.policy_hash,
    )
    runs_by_id = {run.entry_id: run for run in report.runs}
    included_runs: list[LegacyRunEvidence] = []
    included_batch_ids = []
    excluded_batch_ids = []
    mixed_batch_ids = []
    for cohort in report.inferred_cohorts:
        cohort_runs = tuple(runs_by_id[entry_id] for entry_id in cohort.run_entry_ids)
        decisions = tuple(
            inclusion_policy.evaluate(
                AnalysisPolicyEntity.RUN,
                {AnalysisPolicyField.SAMPLE_TYPE.value: run.sample_type.value},
            )
            for run in cohort_runs
        )
        selected = tuple(
            run for run, decision in zip(cohort_runs, decisions) if decision.included
        )
        included_runs.extend(selected)
        if not selected:
            excluded_batch_ids.append(cohort.cohort_id)
        elif len(selected) != len(cohort_runs):
            mixed_batch_ids.append(cohort.cohort_id)
        else:
            included_batch_ids.append(cohort.cohort_id)

    run_sources = tuple(
        source
        for run in included_runs
        for source in (*run.batch_membership.sources, *run.terminal_status.sources)
    ) or (migration_source, policy_source)
    inference_issues = tuple(
        sorted(
            {
                issue
                for run in included_runs
                for issue in (*run.batch_membership.issues, *run.sample_type.issues)
            },
            key=lambda issue: (issue.code, issue.message),
        )
    )
    exposure_count = _legacy_evidence(
        len(included_runs),
        units=COUNT_UNITS,
        sources=run_sources,
        issues=inference_issues,
        coverage=EvidenceCoverage(
            CoverageStatus.COMPLETE,
            observed_count=len(included_runs),
            expected_count=len(included_runs),
        ),
    )

    statuses = []
    status_issues = []
    for run in included_runs:
        if run.terminal_status.confidence is ConfidenceLevel.UNAVAILABLE:
            statuses.append(None)
            status_issues.extend(run.terminal_status.issues)
            continue
        status = str(run.terminal_status.value).strip().upper()
        statuses.append(status if status in {"STOPPED", "ABORTED"} else None)
        if statuses[-1] is None:
            status_issues.append(
                QualityIssue(
                    "unsupported_legacy_terminal_status",
                    f"Legacy run {run.entry_id} has unsupported terminal status {status!r}.",
                    run.terminal_status.sources[0],
                )
            )
    if any(status is None for status in statuses):
        aborted_count = _unavailable(
            "legacy_terminal_status_incomplete",
            "Legacy abort metrics require a recognized terminal status for every included run.",
            units=COUNT_UNITS,
            sources=run_sources,
            issues=tuple(status_issues),
        )
        abort_causes = _unavailable(
            "legacy_terminal_status_incomplete",
            "Legacy abort causes require a recognized terminal status for every included run.",
            sources=run_sources,
            issues=tuple(status_issues),
        )
    else:
        aborted_runs = tuple(
            run for run, status in zip(included_runs, statuses) if status == "ABORTED"
        )
        causes = Counter()
        reason_issues = []
        for run in aborted_runs:
            if run.end_reason.confidence is ConfidenceLevel.UNAVAILABLE:
                causes["unknown"] += 1
                reason_issues.extend(run.end_reason.issues)
            else:
                causes[str(run.end_reason.value).strip() or "unknown"] += 1
        aborted_count = _legacy_evidence(
            len(aborted_runs),
            units=COUNT_UNITS,
            sources=run_sources,
            issues=tuple(status_issues),
        )
        abort_causes = _legacy_evidence(
            dict(sorted(causes.items())),
            units=None,
            sources=run_sources,
            issues=tuple(reason_issues),
        )
    abort_rate = _legacy_ratio(
        aborted_count,
        exposure_count,
        units=EFFICIENCY_UNITS,
        code="legacy_abort_rate_unavailable",
        message="Legacy abort rate requires included runs with complete terminal status evidence.",
    )

    batch_context_issue = QualityIssue(
        "legacy_batch_context_unavailable",
        "Inferred cohorts have no authoritative manifest, coordinator policy, or batch event journal.",
        migration_source,
    )
    health_issue = QualityIssue(
        "legacy_run_health_not_inventoried",
        "The migration product does not contain immutable run-event or cadence evidence.",
        migration_source,
    )

    def unavailable(code: str, message: str, units: str | None = None) -> EvidenceValue:
        return _unavailable(
            code,
            message,
            units=units,
            sources=(migration_source,),
            issues=(batch_context_issue,),
        )

    sample_unavailable = unavailable(
        "legacy_sample_outcomes_unavailable",
        "Legacy sample outcomes require an authoritative plan and coordinator tolerances.",
        COUNT_UNITS,
    )
    terminal_batch_count = unavailable(
        "legacy_batch_lifecycle_unavailable",
        "An inferred cohort does not establish an authoritative terminal batch lifecycle.",
        COUNT_UNITS,
    )
    intervention_count = unavailable(
        "legacy_intervention_history_unavailable",
        "Legacy operator interventions require an immutable batch event journal.",
        COUNT_UNITS,
    )
    repair_count = unavailable(
        "legacy_repair_history_unavailable",
        "Legacy metric repairs require an immutable batch event journal.",
        COUNT_UNITS,
    )
    restart_count = unavailable(
        "legacy_restart_history_unavailable",
        "Legacy controller restarts require immutable batch event streams.",
        COUNT_UNITS,
    )
    health_sources = (migration_source,)
    health_coverage = _legacy_evidence(
        {
            stream: {
                "expected_run_count": len(included_runs),
                "present_run_count": 0,
                "complete_run_count": 0,
            }
            for stream in (
                CONTROLLER_LIFECYCLE_STREAM,
                ACQUISITION_DIAGNOSTIC_STREAM,
                LASER_DIAGNOSTIC_STREAM,
            )
        },
        units=None,
        sources=health_sources,
        issues=(health_issue,),
        coverage=EvidenceCoverage(
            CoverageStatus.COMPLETE if not included_runs else CoverageStatus.PARTIAL,
            observed_count=0,
            expected_count=len(included_runs) * 3,
        ),
    )
    health_counts = _unavailable(
        "legacy_run_health_unavailable",
        "Exact legacy diagnostic counts require immutable run-event evidence.",
        sources=health_sources,
        issues=(health_issue,),
    )
    cadence_count = _unavailable(
        "legacy_capture_cadence_unavailable",
        "Legacy pulse counts require a persisted capture cadence graph.",
        units=COUNT_UNITS,
        sources=health_sources,
        issues=(health_issue,),
    )

    return BatchReliabilityMetrics(
        policy_id=inclusion_policy.policy_id,
        policy_version=inclusion_policy.version,
        policy_hash=inclusion_policy.policy_hash,
        batch_ids=tuple(cohort.cohort_id for cohort in report.inferred_cohorts),
        included_batch_ids=tuple(included_batch_ids),
        excluded_batch_ids=tuple(excluded_batch_ids),
        mixed_batch_ids=tuple(mixed_batch_ids),
        exposure_attempt_count=exposure_count,
        aborted_exposure_count=aborted_count,
        abort_rate_percent=abort_rate,
        abort_cause_counts=abort_causes,
        completed_sample_count=sample_unavailable,
        first_pass_sample_count=sample_unavailable,
        first_pass_yield_percent=unavailable(
            "legacy_first_pass_yield_unavailable",
            "Legacy first-pass yield requires authoritative sample outcomes.",
            EFFICIENCY_UNITS,
        ),
        retry_attempt_count=sample_unavailable,
        retry_attempts_per_100_samples=unavailable(
            "legacy_retry_burden_unavailable",
            "Legacy retry burden requires authoritative sample outcomes.",
            PER_100_SAMPLES_UNITS,
        ),
        terminal_batch_count=terminal_batch_count,
        autonomous_completion_count=terminal_batch_count,
        autonomous_completion_rate_percent=unavailable(
            "legacy_autonomous_completion_unavailable",
            "Legacy autonomous completion requires authoritative batch lifecycle evidence.",
            EFFICIENCY_UNITS,
        ),
        operator_intervention_count=intervention_count,
        operator_interventions_per_100_exposures=unavailable(
            "legacy_intervention_rate_unavailable",
            "Legacy intervention rates require immutable batch event history.",
            PER_100_EXPOSURES_UNITS,
        ),
        metric_repair_attempt_count=repair_count,
        metric_repairs_per_100_exposures=unavailable(
            "legacy_repair_rate_unavailable",
            "Legacy metric-repair rates require immutable batch event history.",
            PER_100_EXPOSURES_UNITS,
        ),
        controller_restart_count=restart_count,
        run_health_stream_coverage=health_coverage,
        acquisition_failure_counts=health_counts,
        laser_diagnostic_occurrence_counts=health_counts,
        captured_pulse_count=cadence_count,
        inferred_lost_pulse_count=cadence_count,
        ambiguous_cadence_gap_count=cadence_count,
        pulse_capture_efficiency_percent=_unavailable(
            "legacy_pulse_capture_efficiency_unavailable",
            "Legacy pulse-capture efficiency requires persisted cadence evidence.",
            units=EFFICIENCY_UNITS,
            sources=health_sources,
            issues=(health_issue,),
        ),
        phase_durations=(),
        controller_blocker_durations=(),
        run_lifecycle_phase_durations=(),
        run_lifecycle_blocker_durations=(),
        acquisition_finalization_durations=(),
        laser_blocker_durations=(),
        laser_diagnostic_durations=(),
        issues=(batch_context_issue, health_issue, *inference_issues),
    )