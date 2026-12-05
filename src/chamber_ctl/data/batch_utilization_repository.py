from __future__ import annotations

import json
import hashlib
import math
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path

from ipi_ecs.db.db_library import Library
from ipi_ecs.subsystems.experiment_controller import RunState
from ipi_ecs.subsystems.run_events import (
    RUN_EVENT_RESOURCE,
    RunEventIssue,
    RunEventTimeline,
    load_run_event_timeline,
)

from chamber_ctl.data.analysis_policy import (
    DEFAULT_ANALYSIS_INCLUSION_POLICY,
    AnalysisInclusionPolicy,
    AnalysisPolicyField,
    InclusionFactIssue,
    InclusionFactSource,
    ResolvedInclusionFact,
    resolve_inclusion_fact,
)
from chamber_ctl.data.batch_analysis import (
    ConfidenceLevel,
    EvidenceProvenance,
    EvidenceSourceReference,
    EvidenceValue,
    QualityIssue,
)
from chamber_ctl.data.batch_events import (
    BATCH_EVENT_RESOURCE,
    CONTROLLER_ACTION_KIND,
    STREAM_START_KIND,
    BatchEventIssue,
    BatchEventTimeline,
    decode_batch_event_journal,
)
from chamber_ctl.data.batch_reliability import (
    COUNT_UNITS,
    BatchReliabilityInput,
    BatchReliabilityMetrics,
    BatchReliabilityRun,
    RunAcquisitionQuality,
    analyze_batch_reliability,
)
from chamber_ctl.data.batch_time_accounting import BatchTimeAccounting, reduce_batch_time_accounting
from chamber_ctl.data.batch_utilization import (
    DOSE_UNITS,
    TIME_UNITS,
    BatchUtilizationMetrics,
    BatchUtilizationRun,
    BatchUtilizationSample,
    analyze_batch_utilization,
)
from chamber_ctl.data.capture_cadence_graph import (
    CAPTURE_CADENCE_GRAPH_RESOURCE,
    CaptureCadenceGraphValidationError,
    read_capture_cadence_graph,
)
from chamber_ctl.data.reference_rate import REFERENCE_RATE_UNITS, ResolvedReferenceRate
from chamber_ctl.data.run_health import RunHealthEvidence, reduce_run_health
from chamber_ctl.subsystems.batch_storage import MANIFEST_RESOURCE
from chamber_ctl.subsystems.batcher import BatchManifest, batch_manifest_from_dict


def _entry_folder(root: Path, folder_name: str) -> Path:
    folder = (root / folder_name).resolve()
    if folder != root and root not in folder.parents:
        raise ValueError(f"Entry folder is outside the data path: {folder_name}")
    if not folder.is_dir():
        raise FileNotFoundError(f"Entry folder does not exist: {folder}")
    return folder


def _json_object(path: Path) -> dict:
    with path.open("r", encoding="utf-8") as resource:
        value = json.load(resource)
    if not isinstance(value, dict):
        raise ValueError(f"Resource {path.name} must contain a JSON object.")
    return value


def _content_sha256(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _optional_metric(
    entry_id: uuid.UUID,
    tags: Mapping[str, object],
    key: str,
    units: str,
) -> EvidenceValue[float]:
    source = EvidenceSourceReference("run_tag", f"{entry_id}#{key}")
    raw_value = tags.get(key)
    try:
        value = math.nan if isinstance(raw_value, bool) else float(raw_value)
    except (TypeError, ValueError):
        value = math.nan
    if raw_value is None or not math.isfinite(value) or value < 0:
        issue_code = f"missing_{key}" if raw_value is None else f"invalid_{key}"
        return EvidenceValue(
            value=None,
            confidence=ConfidenceLevel.UNAVAILABLE,
            provenance=None,
            sources=(source,),
            issues=(
                QualityIssue(
                    issue_code,
                    f"Run {key} tag is missing or is not finite and non-negative.",
                    source,
                ),
            ),
            units=units,
        )
    return EvidenceValue(
        value=value,
        confidence=ConfidenceLevel.HIGH,
        provenance=EvidenceProvenance.OBSERVED,
        sources=(source,),
        units=units,
    )


def _text_tag(
    entry_id: uuid.UUID,
    tags: Mapping[str, object],
    key: str,
    evidence_name: str,
    *,
    extra_issues: tuple[QualityIssue, ...] = (),
) -> EvidenceValue[str]:
    source = EvidenceSourceReference("run_tag", f"{entry_id}#{key}")
    value = tags.get(key)
    if not isinstance(value, str) or not value.strip():
        issue_code = f"missing_{evidence_name}" if value is None else f"invalid_{evidence_name}"
        return EvidenceValue(
            value=None,
            confidence=ConfidenceLevel.UNAVAILABLE,
            provenance=None,
            sources=(source,),
            issues=(
                *extra_issues,
                QualityIssue(
                    issue_code,
                    f"Run {evidence_name.replace('_', ' ')} tag is missing or blank.",
                    source,
                ),
            ),
        )
    return EvidenceValue(
        value=value,
        confidence=ConfidenceLevel.HIGH,
        provenance=EvidenceProvenance.OBSERVED,
        sources=(source,),
        issues=extra_issues,
    )


def _terminal_evidence(
    entry_id: uuid.UUID,
    folder: Path,
    tags: Mapping[str, object],
) -> tuple[EvidenceValue[str], EvidenceValue[str]]:
    path = folder / "end_metadata.json"
    source = EvidenceSourceReference(
        "run_resource",
        f"{entry_id}/end_metadata.json",
        _content_sha256(path),
    )
    try:
        value = _json_object(path)
        status = value["status"]
        end_reason = value["end_reason"]
        if not isinstance(status, str) or not status.strip():
            raise ValueError("status must be non-empty text")
        if not isinstance(end_reason, str):
            raise ValueError("end_reason must be text")
    except FileNotFoundError:
        issue = QualityIssue(
            "missing_terminal_metadata",
            "Run terminal metadata is missing; terminal tags were used as fallback evidence.",
            source,
        )
    except (KeyError, OSError, ValueError) as exc:
        issue = QualityIssue(
            "invalid_terminal_metadata",
            f"Run terminal metadata is invalid; terminal tags were used as fallback evidence: {exc}",
            source,
        )
    else:
        issues = []
        if tags.get("status") not in (None, status) or tags.get("abort_reason") not in (
            None,
            end_reason,
        ):
            issues.append(
                QualityIssue(
                    "conflicting_terminal_tags",
                    "Run terminal tags conflict with authoritative terminal metadata.",
                    source,
                )
            )
        return (
            EvidenceValue(
                value=status,
                confidence=ConfidenceLevel.HIGH,
                provenance=EvidenceProvenance.OBSERVED,
                sources=(source,),
                issues=tuple(issues),
            ),
            EvidenceValue(
                value=end_reason,
                confidence=ConfidenceLevel.HIGH,
                provenance=EvidenceProvenance.OBSERVED,
                sources=(source,),
                issues=tuple(issues),
            ),
        )
    return (
        _text_tag(entry_id, tags, "status", "terminal_status", extra_issues=(issue,)),
        _text_tag(entry_id, tags, "abort_reason", "end_reason", extra_issues=(issue,)),
    )


def _run_health_evidence(
    entry,
    entry_id: uuid.UUID,
    run_uuid: uuid.UUID,
    folder: Path,
) -> RunHealthEvidence:
    path = folder / RUN_EVENT_RESOURCE
    source = EvidenceSourceReference(
        "run_resource",
        f"{entry_id}/{RUN_EVENT_RESOURCE}",
        _content_sha256(path),
    )
    try:
        timeline = load_run_event_timeline(entry)
    except (OSError, ValueError) as exc:
        timeline = RunEventTimeline(
            (),
            False,
            (
                RunEventIssue(
                    "invalid_run_event_journal",
                    f"Run event journal is invalid: {type(exc).__name__}: {exc}",
                ),
            ),
        )
    return reduce_run_health(run_uuid, timeline, source)


def _run_acquisition_quality(
    entry,
    entry_id: uuid.UUID,
    run_uuid: uuid.UUID,
    folder: Path,
    data_path: Path,
) -> RunAcquisitionQuality:
    path = folder / CAPTURE_CADENCE_GRAPH_RESOURCE
    source = EvidenceSourceReference(
        "run_resource",
        f"{entry_id}/{CAPTURE_CADENCE_GRAPH_RESOURCE}",
        _content_sha256(path),
    )
    try:
        graph = read_capture_cadence_graph(entry, data_path, run_uuid)
    except FileNotFoundError:
        issue = QualityIssue(
            "missing_capture_cadence_graph",
            "Run has no registered persisted capture cadence graph.",
            source,
        )
    except (OSError, CaptureCadenceGraphValidationError) as exc:
        issue = QualityIssue(
            "invalid_capture_cadence_graph",
            f"Persisted capture cadence graph is invalid: {type(exc).__name__}: {exc}",
            source,
        )
    else:
        graph_issues = tuple(
            QualityIssue("capture_cadence_graph_issue", message, source)
            for message in graph.issues
        )
        inferred_confidence = (
            ConfidenceLevel.LOW
            if graph.ambiguous_gap_count > 0 or graph_issues
            else ConfidenceLevel.MEDIUM
        )
        return RunAcquisitionQuality(
            EvidenceValue(
                graph.raw_capture_count,
                ConfidenceLevel.HIGH,
                EvidenceProvenance.RECONSTRUCTED,
                (source,),
                issues=graph_issues,
                units=COUNT_UNITS,
            ),
            EvidenceValue(
                graph.inferred_lost_count,
                inferred_confidence,
                EvidenceProvenance.RECONSTRUCTED,
                (source,),
                issues=graph_issues,
                units=COUNT_UNITS,
            ),
            EvidenceValue(
                graph.ambiguous_gap_count,
                ConfidenceLevel.HIGH,
                EvidenceProvenance.RECONSTRUCTED,
                (source,),
                issues=graph_issues,
                units=COUNT_UNITS,
            ),
        )

    unavailable = EvidenceValue(
        value=None,
        confidence=ConfidenceLevel.UNAVAILABLE,
        provenance=None,
        sources=(source,),
        issues=(issue,),
        units=COUNT_UNITS,
    )
    return RunAcquisitionQuality(unavailable, unavailable, unavailable)


def _sample_index(entry_id: uuid.UUID, value: object) -> int:
    if isinstance(value, bool):
        raise ValueError(f"Linked run entry {entry_id} has an invalid sample tag.")
    try:
        numeric = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Linked run entry {entry_id} has an invalid sample tag.") from exc
    if not math.isfinite(numeric) or not numeric.is_integer() or not 0 <= int(numeric) < 12:
        raise ValueError(f"Linked run entry {entry_id} has an invalid sample tag.")
    return int(numeric)


def _run_config(
    folder: Path,
    run_uuid: uuid.UUID,
) -> tuple[dict | None, tuple[InclusionFactIssue, ...]]:
    try:
        state = RunState.decode((folder / "run.json").read_text(encoding="utf-8"))
        if state.get_uuid() != run_uuid:
            raise ValueError("Run-state UUID does not match the indexed run UUID.")
        if state.get_type() != "exposure":
            raise ValueError("Run state is not an exposure.")
        config = state.get_settings().get_dict()
    except Exception as exc:
        return None, (
            InclusionFactIssue(
                "invalid_run_config",
                f"Run config could not be loaded: {type(exc).__name__}: {exc}",
                InclusionFactSource.RUN_CONFIG,
            ),
        )
    return config, ()


def _run_inclusion_fact(
    entry_id: uuid.UUID,
    run_uuid: uuid.UUID,
    folder: Path,
    tags: Mapping[str, object],
    manifest_template: Mapping[str, object],
    manifest_overrides: Mapping[str, object],
    manifest_source: EvidenceSourceReference,
) -> tuple[ResolvedInclusionFact, EvidenceSourceReference]:
    run_config, load_issues = _run_config(folder, run_uuid)
    resolved = resolve_inclusion_fact(
        AnalysisPolicyField.SAMPLE_TYPE,
        run_tags=tags,
        run_config=run_config,
        manifest_template=manifest_template,
        manifest_overrides=manifest_overrides,
    )
    if load_issues:
        resolved = ResolvedInclusionFact(
            resolved.field,
            resolved.value,
            resolved.source,
            (*load_issues, *resolved.issues),
        )
    sources = {
        InclusionFactSource.RUN_TAG: EvidenceSourceReference(
            "run_tag",
            f"{entry_id}#sample_type",
        ),
        InclusionFactSource.RUN_CONFIG: EvidenceSourceReference(
            "run_resource",
            f"{entry_id}/run.json#config.sample_type",
            _content_sha256(folder / "run.json"),
        ),
        InclusionFactSource.MANIFEST: manifest_source,
        InclusionFactSource.UNKNOWN: EvidenceSourceReference(
            "inclusion_resolution",
            f"{entry_id}#sample_type",
        ),
    }
    return resolved, sources[resolved.source]


def _load_event_timeline(path: Path) -> BatchEventTimeline:
    if not path.is_file():
        return BatchEventTimeline((), True, (), resource_present=False)
    try:
        return decode_batch_event_journal(path.read_bytes())
    except (OSError, ValueError) as exc:
        return BatchEventTimeline(
            (),
            False,
            (
                BatchEventIssue(
                    "invalid_batch_event_journal",
                    f"Batch event journal is invalid: {type(exc).__name__}: {exc}",
                ),
            ),
            resource_present=True,
        )


def _reference_rate_snapshot(
    timeline,
    event_path: Path,
) -> EvidenceValue[float]:
    candidates: list[tuple[ResolvedReferenceRate, EvidenceSourceReference]] = []
    issues: list[QualityIssue] = []
    for event in timeline.events:
        snapshot = None
        if event.kind == STREAM_START_KIND:
            snapshot = event.payload.get("reference_rate")
        elif (
            event.kind == CONTROLLER_ACTION_KIND
            and event.payload.get("action") == "reference_rate.snapshot"
        ):
            snapshot = event.payload.get("reference_rate")
        if snapshot is None:
            continue
        source = EvidenceSourceReference(
            "batch_event",
            f"{event.stream_id}/{event.event_id}#reference_rate",
            _content_sha256(event_path),
        )
        if not isinstance(snapshot, dict):
            issues.append(
                QualityIssue(
                    "invalid_reference_rate_snapshot",
                    "Reference-rate snapshot is not an object.",
                    source,
                )
            )
            continue
        issue_code = snapshot.get("issue_code")
        if issue_code is not None:
            issues.append(
                QualityIssue(
                    str(issue_code),
                    "Reference-rate snapshot reports that no rate was resolved.",
                    source,
                )
            )
            continue
        try:
            resolved = ResolvedReferenceRate.from_dict(
                {
                    key: value
                    for key, value in snapshot.items()
                    if key not in {"manifest_revision", "issue_code"}
                }
            )
        except Exception as exc:
            issues.append(
                QualityIssue(
                    "invalid_reference_rate_snapshot",
                    f"Reference-rate snapshot is invalid: {type(exc).__name__}: {exc}",
                    source,
                )
            )
            continue
        candidates.append((resolved, source))

    if not candidates:
        return EvidenceValue(
            value=None,
            confidence=ConfidenceLevel.UNAVAILABLE,
            provenance=None,
            sources=(),
            issues=(
                *issues,
                QualityIssue(
                    "missing_reference_rate_snapshot",
                    "Batch events contain no valid snapshotted reference rate.",
                ),
            ),
            units=REFERENCE_RATE_UNITS,
        )
    if not timeline.complete:
        return EvidenceValue(
            value=None,
            confidence=ConfidenceLevel.UNAVAILABLE,
            provenance=None,
            sources=tuple(source for _candidate, source in candidates),
            issues=(
                *issues,
                QualityIssue(
                    "incomplete_reference_rate_history",
                    "Batch event history is incomplete, so later reference-rate changes cannot be excluded.",
                    EvidenceSourceReference(
                        "batch_resource",
                        event_path.name,
                        _content_sha256(event_path),
                    ),
                ),
            ),
            units=REFERENCE_RATE_UNITS,
        )
    identities = {
        (
            candidate.source_key,
            candidate.value_mj_cm2_min,
            candidate.resolution,
            candidate.policy_id,
            candidate.policy_version,
            candidate.policy_hash,
        )
        for candidate, _source in candidates
    }
    sources = tuple(source for _candidate, source in candidates)
    if len(identities) != 1:
        return EvidenceValue(
            value=None,
            confidence=ConfidenceLevel.UNAVAILABLE,
            provenance=None,
            sources=sources,
            issues=(
                *issues,
                QualityIssue(
                    "conflicting_reference_rate_snapshots",
                    "Batch reference-rate snapshots changed during the batch; one aggregate rate is not defensible.",
                ),
            ),
            units=REFERENCE_RATE_UNITS,
        )
    resolved = candidates[0][0]
    return EvidenceValue(
        value=resolved.value_mj_cm2_min,
        confidence=ConfidenceLevel.HIGH,
        provenance=EvidenceProvenance.OBSERVED,
        sources=sources,
        issues=tuple(issues),
        units=REFERENCE_RATE_UNITS,
    )


def _coordinator_config_snapshot(
    timeline: BatchEventTimeline,
    event_path: Path,
) -> EvidenceValue[dict[str, object]]:
    candidates: list[tuple[dict[str, object], EvidenceSourceReference]] = []
    issues: list[QualityIssue] = []
    stream_starts = [event for event in timeline.events if event.kind == STREAM_START_KIND]
    for event in stream_starts:
        snapshot = event.payload.get("coordinator_config")
        source = EvidenceSourceReference(
            "batch_event",
            f"{event.stream_id}/{event.event_id}#coordinator_config",
            _content_sha256(event_path),
        )
        try:
            if not isinstance(snapshot, dict) or snapshot.get("schema_version") != 1:
                raise ValueError("unsupported or missing schema version")
            assessment = snapshot["assessment"]
            if not isinstance(assessment, dict):
                raise ValueError("assessment must be an object")
            dose_tolerance = float(assessment["dose_tolerance_mj_cm2"])
            time_tolerance = float(assessment["time_tolerance_seconds"])
            if (
                isinstance(assessment["dose_tolerance_mj_cm2"], bool)
                or isinstance(assessment["time_tolerance_seconds"], bool)
                or not math.isfinite(dose_tolerance)
                or not math.isfinite(time_tolerance)
                or dose_tolerance < 0
                or time_tolerance < 0
            ):
                raise ValueError("target tolerances must be finite and non-negative")
        except (KeyError, TypeError, ValueError) as exc:
            issues.append(
                QualityIssue(
                    "invalid_coordinator_config_snapshot",
                    f"Coordinator config snapshot is invalid: {exc}",
                    source,
                )
            )
            continue
        candidates.append(
            (
                {
                    "dose_tolerance_mj_cm2": dose_tolerance,
                    "time_tolerance_seconds": time_tolerance,
                },
                source,
            )
        )

    sources = tuple(source for _value, source in candidates)
    if (
        not candidates
        or len(candidates) != len(stream_starts)
        or not timeline.complete
        or len({json.dumps(value, sort_keys=True) for value, _source in candidates}) != 1
    ):
        if not candidates:
            code = "missing_coordinator_config_snapshot"
            message = "Batch events contain no valid coordinator config snapshot."
        elif len(candidates) != len(stream_starts):
            code = "incomplete_coordinator_config_history"
            message = "At least one controller session has no valid coordinator config snapshot."
        elif not timeline.complete:
            code = "incomplete_coordinator_config_history"
            message = "Batch event history is incomplete, so coordinator config continuity is unknown."
        else:
            code = "conflicting_coordinator_config_snapshots"
            message = "Coordinator target tolerances changed during the batch."
        return EvidenceValue(
            value=None,
            confidence=ConfidenceLevel.UNAVAILABLE,
            provenance=None,
            sources=sources,
            issues=(*issues, QualityIssue(code, message)),
        )
    return EvidenceValue(
        value=candidates[0][0],
        confidence=ConfidenceLevel.HIGH,
        provenance=EvidenceProvenance.OBSERVED,
        sources=sources,
        issues=tuple(issues),
    )


@dataclass(frozen=True)
class PersistedBatchAnalysis:
    manifest: BatchManifest
    samples: tuple[BatchUtilizationSample, ...]
    runs: tuple[BatchReliabilityRun, ...]
    reference_rate_mj_cm2_min: EvidenceValue[float]
    time_accounting: BatchTimeAccounting
    coordinator_config: EvidenceValue[dict[str, object]]
    source: EvidenceSourceReference

    @property
    def utilization_runs(self) -> tuple[BatchUtilizationRun, ...]:
        return tuple(run.utilization for run in self.runs)

    def reliability_input(self) -> BatchReliabilityInput:
        return BatchReliabilityInput(
            self.manifest.batch_uuid,
            self.manifest.status,
            self.manifest.mode,
            self.samples,
            self.runs,
            self.time_accounting,
            self.coordinator_config,
            self.source,
        )


class BatchUtilizationRepository:
    def __init__(
        self,
        data_path: str | Path,
        *,
        inclusion_policy: AnalysisInclusionPolicy = DEFAULT_ANALYSIS_INCLUSION_POLICY,
    ) -> None:
        if not isinstance(inclusion_policy, AnalysisInclusionPolicy):
            raise ValueError("Batch utilization repository requires an inclusion policy.")
        self._data_path = Path(data_path).resolve()
        self._library = Library(str(self._data_path), read_only=True)
        self._inclusion_policy = inclusion_policy

    def load(self, batch_uuid: uuid.UUID) -> PersistedBatchAnalysis | None:
        if not isinstance(batch_uuid, uuid.UUID):
            raise ValueError("Batch utilization lookup requires a UUID.")
        entries = self._library.query(
            {"tags": {"batch_manifest": "1", "batch_uuid": str(batch_uuid)}},
            limit=2,
        )
        if len(entries) > 1:
            raise ValueError(f"Multiple manifest records exist for batch {batch_uuid}.")
        if not entries:
            return None
        manifest_entry = entries[0]
        manifest_folder = _entry_folder(self._data_path, manifest_entry.get_foldername())
        manifest_path = manifest_folder / MANIFEST_RESOURCE
        manifest = batch_manifest_from_dict(_json_object(manifest_path))
        if manifest.batch_uuid != batch_uuid:
            raise ValueError("Batch manifest UUID does not match the requested batch.")
        event_path = manifest_folder / BATCH_EVENT_RESOURCE
        timeline = _load_event_timeline(event_path)
        if any(event.batch_uuid != batch_uuid for event in timeline.events):
            raise ValueError("Batch event journal contains events for another batch.")

        template = {"sample_type": manifest.plan.template.sample_type}
        manifest_hash = _content_sha256(manifest_path)
        samples = tuple(
            BatchUtilizationSample(
                entry.sample,
                entry.mode,
                entry.target,
                resolve_inclusion_fact(
                    AnalysisPolicyField.SAMPLE_TYPE,
                    manifest_template=template,
                    manifest_overrides=entry.overrides,
                ),
                EvidenceSourceReference(
                    "batch_resource",
                    f"{manifest_entry.get_uuid()}/{MANIFEST_RESOURCE}#sample-{entry.sample}",
                    manifest_hash,
                ),
            )
            for entry in manifest.plan.entries
        )
        entries_by_sample = {entry.sample: entry for entry in manifest.plan.entries}
        run_entries = self._library.query(
            {"tags": {"experiment": "exposure", "batch_uuid": str(batch_uuid)}},
            limit=None,
        )
        runs = []
        for run_entry in run_entries:
            entry_id = run_entry.get_uuid()
            tags = dict(run_entry.get_tags())
            try:
                run_uuid = uuid.UUID(str(tags.get("run")))
            except (AttributeError, TypeError, ValueError) as exc:
                raise ValueError(f"Linked run entry {entry_id} has an invalid run UUID tag.") from exc
            sample = _sample_index(entry_id, tags.get("sample"))
            planned_entry = entries_by_sample.get(sample)
            if planned_entry is None:
                raise ValueError(
                    f"Linked run {run_uuid} references sample {sample}, which is not in the batch manifest."
                )
            run_folder = _entry_folder(self._data_path, run_entry.get_foldername())
            inclusion_fact, inclusion_source = _run_inclusion_fact(
                entry_id,
                run_uuid,
                run_folder,
                tags,
                template,
                dict(planned_entry.overrides),
                EvidenceSourceReference(
                    "batch_resource",
                    f"{manifest_entry.get_uuid()}/{MANIFEST_RESOURCE}#sample-{sample}.sample_type",
                    manifest_hash,
                ),
            )
            terminal_status, end_reason = _terminal_evidence(entry_id, run_folder, tags)
            runs.append(
                BatchReliabilityRun(
                    BatchUtilizationRun(
                        run_uuid,
                        sample,
                        inclusion_fact,
                        inclusion_source,
                        _optional_metric(entry_id, tags, "dose", DOSE_UNITS),
                        _optional_metric(entry_id, tags, "runtime", TIME_UNITS),
                    ),
                    terminal_status,
                    end_reason,
                    _run_health_evidence(run_entry, entry_id, run_uuid, run_folder),
                    _run_acquisition_quality(
                        run_entry,
                        entry_id,
                        run_uuid,
                        run_folder,
                        self._data_path,
                    ),
                )
            )

        accounting = reduce_batch_time_accounting(timeline)
        if accounting.batch_uuid is None:
            accounting = replace(accounting, batch_uuid=batch_uuid)
        manifest_source = EvidenceSourceReference(
            "batch_resource",
            f"{manifest_entry.get_uuid()}/{MANIFEST_RESOURCE}",
            manifest_hash,
        )
        return PersistedBatchAnalysis(
            manifest,
            samples,
            tuple(runs),
            _reference_rate_snapshot(timeline, event_path),
            accounting,
            _coordinator_config_snapshot(timeline, event_path),
            manifest_source,
        )

    def get(self, batch_uuid: uuid.UUID) -> BatchUtilizationMetrics | None:
        loaded = self.load(batch_uuid)
        if loaded is None:
            return None
        return analyze_batch_utilization(
            batch_uuid,
            loaded.samples,
            loaded.utilization_runs,
            loaded.reference_rate_mj_cm2_min,
            loaded.time_accounting,
            self._inclusion_policy,
        )

    def analyze_reliability(
        self,
        batch_uuids: Iterable[uuid.UUID],
    ) -> BatchReliabilityMetrics:
        inputs = []
        for batch_uuid in batch_uuids:
            loaded = self.load(batch_uuid)
            if loaded is None:
                raise ValueError(f"Batch manifest {batch_uuid} was not found.")
            inputs.append(loaded.reliability_input())
        return analyze_batch_reliability(tuple(inputs), self._inclusion_policy)

    def close(self) -> None:
        self._library.close()