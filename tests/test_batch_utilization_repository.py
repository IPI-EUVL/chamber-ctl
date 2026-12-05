from __future__ import annotations

import json
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from ipi_ecs.db.db_library import Library
from ipi_ecs.subsystems.experiment_controller import RunState

from chamber_ctl.data.batch_analysis import ConfidenceLevel
from chamber_ctl.data.batch_events import (
    CONTROLLER_ACTION_KIND,
    CONTROLLER_PHASE_KIND,
    STREAM_END_KIND,
    STREAM_START_KIND,
    BatchEventStream,
)
from chamber_ctl.data.batch_utilization_repository import BatchUtilizationRepository
from chamber_ctl.data.calibration import SourceKey
from chamber_ctl.data.reference_rate import DEFAULT_REFERENCE_RATE_POLICY, ReferenceRatePolicy
from chamber_ctl.subsystems.batch_storage import BatchManifestRepository
from chamber_ctl.subsystems.batcher import (
    BatchManifest,
    BatchPlan,
    BatchPlanEntry,
    ExecutionMode,
    ExposureTemplate,
    ManifestStatus,
    TargetMode,
)
from chamber_ctl.subsystems.exposure_controller import ExposureSettings


SOURCE = SourceKey("red_pitaya", "primary")


def _manifest(batch_uuid: uuid.UUID) -> BatchManifest:
    return BatchManifest(
        batch_uuid=batch_uuid,
        revision=1,
        status=ManifestStatus.COMPLETED,
        mode=ExecutionMode.AUTOMATIC,
        plan=BatchPlan(
            ExposureTemplate(
                "Utilization batch",
                sample_type="production",
            ),
            (
                BatchPlanEntry(0, TargetMode.DOSE, 100.0),
                BatchPlanEntry(
                    1,
                    TargetMode.DOSE,
                    200.0,
                    overrides={"sample_type": "TEST"},
                ),
            ),
        ),
        created_at=100.0,
        updated_at=1_300.0,
    )


def _reference_snapshot() -> dict[str, object]:
    return {
        "manifest_revision": 1,
        **DEFAULT_REFERENCE_RATE_POLICY.resolve(SOURCE).to_dict(),
        "issue_code": None,
    }


def _create_run(
    root: Path,
    batch_uuid: uuid.UUID,
    sample: int,
    dose: object,
    runtime: object,
    *,
    sample_type_tag: str | None,
    config_sample_type: str,
    status: str | None = "STOPPED",
    end_reason: str | None = "target reached",
    terminal_metadata: tuple[str, str] | None = None,
) -> uuid.UUID:
    library = Library(str(root))
    entry = library.create_entry("Exposure", "Utilization fixture")
    run_uuid = uuid.uuid4()
    entry.set_tag("experiment", "exposure")
    entry.set_tag("run", run_uuid.hex)
    entry.set_tag("batch_uuid", str(batch_uuid))
    entry.set_tag("sample", sample)
    if dose is not None:
        entry.set_tag("dose", dose)
    if runtime is not None:
        entry.set_tag("runtime", runtime)
    if sample_type_tag is not None:
        entry.set_tag("sample_type", sample_type_tag)
    if status is not None:
        entry.set_tag("status", status)
    if end_reason is not None:
        entry.set_tag("abort_reason", end_reason)
    settings = ExposureSettings(sample=str(sample), sample_type=config_sample_type)
    with entry.resource("run.json", "run_state", "w") as resource:
        resource.write(RunState("exposure", settings, run_uuid).encode())
    if terminal_metadata is not None:
        with entry.resource("end_metadata.json", "metadata", "w") as resource:
            json.dump(
                {
                    "end_time": 1_300.0,
                    "status": terminal_metadata[0],
                    "end_reason": terminal_metadata[1],
                },
                resource,
            )
    library.close()
    return run_uuid


def _tree_bytes(root: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file()
    }


def _create_batch_events(
    root: Path,
    manifest: BatchManifest,
    reference: dict | None,
    *,
    revised_reference: dict | None = None,
) -> None:
    repository = BatchManifestRepository(str(root))
    repository.create(manifest)
    stream = BatchEventStream(manifest.batch_uuid, uuid.uuid4())
    start_payload = {} if reference is None else {"reference_rate": reference}
    start_payload["coordinator_config"] = {
        "schema_version": 1,
        "poll_interval_seconds": 10.0,
        "repair_attempt_limit": 3,
        "source_failure_limit": 3,
        "assessment": {
            "finalization_delay_seconds": 5.0,
            "dose_tolerance_mj_cm2": 1.0,
            "time_tolerance_seconds": 5.0,
            "minimum_dose_mj_cm2": -0.1,
            "minimum_runtime_seconds": -0.1,
        },
    }
    repository.append_event(
        stream.event(
            STREAM_START_KIND,
            start_payload,
            producer_unix_ns=100_000_000_000,
            producer_monotonic_ns=10_000_000_000,
            ingest_unix_ns=100_000_000_000,
        )
    )
    repository.append_event(
        stream.event(
            CONTROLLER_PHASE_KIND,
            {"previous_phase": "idle", "phase": "active", "message": "Active"},
            producer_unix_ns=100_000_000_001,
            producer_monotonic_ns=10_000_000_001,
            ingest_unix_ns=100_000_000_001,
        )
    )
    if revised_reference is not None:
        repository.append_event(
            stream.event(
                CONTROLLER_ACTION_KIND,
                {
                    "action": "reference_rate.snapshot",
                    "stage": "result",
                    "reason": "active_plan_revision",
                    "reference_rate": revised_reference,
                },
                producer_unix_ns=200_000_000_000,
                producer_monotonic_ns=110_000_000_000,
                ingest_unix_ns=200_000_000_000,
            )
        )
    repository.append_event(
        stream.event(
            STREAM_END_KIND,
            {"outcome": "completed"},
            producer_unix_ns=1_300_000_000_000,
            producer_monotonic_ns=1_210_000_000_000,
            ingest_unix_ns=1_300_000_000_000,
        )
    )
    repository.close()


def test_repository_loads_authoritative_batch_read_only_and_applies_fallbacks(tmp_path: Path) -> None:
    batch_uuid = uuid.uuid4()
    manifest = _manifest(batch_uuid)
    _create_batch_events(tmp_path, manifest, _reference_snapshot())
    included_run = _create_run(
        tmp_path,
        batch_uuid,
        0,
        75.0,
        300.0,
        sample_type_tag=None,
        config_sample_type="production",
    )
    excluded_run = _create_run(
        tmp_path,
        batch_uuid,
        0,
        0.0,
        0.0,
        sample_type_tag=" test ",
        config_sample_type="production",
    )
    manifest_fallback_run = _create_run(
        tmp_path,
        batch_uuid,
        0,
        0.0,
        0.0,
        sample_type_tag=None,
        config_sample_type="",
    )
    unrelated_run = _create_run(
        tmp_path,
        uuid.uuid4(),
        0,
        500.0,
        500.0,
        sample_type_tag="production",
        config_sample_type="production",
    )
    before = _tree_bytes(tmp_path)

    repository = BatchUtilizationRepository(tmp_path)
    try:
        result = repository.get(batch_uuid)
    finally:
        repository.close()

    assert result is not None
    assert set(result.included_run_ids) == {included_run, manifest_fallback_run}
    assert result.excluded_run_ids == (excluded_run,)
    assert unrelated_run not in (*result.included_run_ids, *result.excluded_run_ids)
    assert result.reference_rate_mj_cm2_min.value == 15.0
    assert result.reference_rate_mj_cm2_min.provenance.value == "observed"
    assert result.measured_dose_mj_cm2.value == 75.0
    assert result.transmitting_seconds.value == 300.0
    assert result.exposure_rate_efficiency_percent.value == 100.0
    assert result.whole_batch_throughput_efficiency_percent.confidence is ConfidenceLevel.UNAVAILABLE
    manifest_issue = next(issue for issue in result.issues if issue.code == "blank_inclusion_fact")
    assert manifest_issue.source is not None
    assert manifest_issue.source.kind == "batch_resource"
    assert manifest_issue.source.content_sha256 is not None
    assert all(source.content_sha256 is not None for source in result.reference_rate_mj_cm2_min.sources)
    assert _tree_bytes(tmp_path) == before


def test_repository_never_substitutes_current_policy_for_missing_snapshot(tmp_path: Path) -> None:
    batch_uuid = uuid.uuid4()
    _create_batch_events(tmp_path, _manifest(batch_uuid), None)
    _create_run(
        tmp_path,
        batch_uuid,
        0,
        75.0,
        300.0,
        sample_type_tag="production",
        config_sample_type="production",
    )

    repository = BatchUtilizationRepository(tmp_path)
    try:
        result = repository.get(batch_uuid)
    finally:
        repository.close()

    assert result is not None
    assert result.reference_rate_mj_cm2_min.confidence is ConfidenceLevel.UNAVAILABLE
    assert result.exposure_rate_efficiency_percent.confidence is ConfidenceLevel.UNAVAILABLE
    assert result.whole_batch_throughput_efficiency_percent.confidence is ConfidenceLevel.UNAVAILABLE
    assert {issue.code for issue in result.reference_rate_mj_cm2_min.issues} == {
        "missing_reference_rate_snapshot"
    }


@pytest.mark.parametrize(
    ("dose", "issue_code"),
    (("not-a-number", "invalid_dose"), (None, "missing_dose")),
)
def test_repository_preserves_unusable_metric_as_unavailable(
    tmp_path: Path,
    dose: object,
    issue_code: str,
) -> None:
    batch_uuid = uuid.uuid4()
    _create_batch_events(tmp_path, _manifest(batch_uuid), _reference_snapshot())
    _create_run(
        tmp_path,
        batch_uuid,
        0,
        dose,
        300.0,
        sample_type_tag="production",
        config_sample_type="production",
    )

    repository = BatchUtilizationRepository(tmp_path)
    try:
        result = repository.get(batch_uuid)
    finally:
        repository.close()

    assert result is not None
    assert result.measured_dose_mj_cm2.confidence is ConfidenceLevel.UNAVAILABLE
    assert result.exposure_rate_efficiency_percent.confidence is ConfidenceLevel.UNAVAILABLE
    assert issue_code in {issue.code for issue in result.measured_dose_mj_cm2.issues}


def test_repository_withholds_metrics_for_conflicting_reference_snapshots(tmp_path: Path) -> None:
    batch_uuid = uuid.uuid4()
    revised_policy = ReferenceRatePolicy("production-reference-rate", 2, 30.0)
    revised = {
        "manifest_revision": 2,
        **revised_policy.resolve(SOURCE).to_dict(),
        "issue_code": None,
    }
    _create_batch_events(
        tmp_path,
        _manifest(batch_uuid),
        _reference_snapshot(),
        revised_reference=revised,
    )
    _create_run(
        tmp_path,
        batch_uuid,
        0,
        75.0,
        300.0,
        sample_type_tag="production",
        config_sample_type="production",
    )

    repository = BatchUtilizationRepository(tmp_path)
    try:
        result = repository.get(batch_uuid)
    finally:
        repository.close()

    assert result is not None
    assert result.reference_rate_mj_cm2_min.confidence is ConfidenceLevel.UNAVAILABLE
    assert {issue.code for issue in result.reference_rate_mj_cm2_min.issues} == {
        "conflicting_reference_rate_snapshots"
    }
    assert result.exposure_rate_efficiency_percent.confidence is ConfidenceLevel.UNAVAILABLE


def test_repository_returns_none_for_unknown_batch(tmp_path: Path) -> None:
    library = Library(str(tmp_path))
    library.close()
    repository = BatchUtilizationRepository(tmp_path)
    try:
        assert repository.get(uuid.uuid4()) is None
    finally:
        repository.close()


def test_repository_analyzes_reliability_from_the_same_persisted_evidence(tmp_path: Path) -> None:
    batch_uuid = uuid.uuid4()
    manifest = BatchManifest(
        batch_uuid=batch_uuid,
        revision=1,
        status=ManifestStatus.COMPLETED,
        mode=ExecutionMode.AUTOMATIC,
        plan=BatchPlan(
            ExposureTemplate("Production batch", sample_type="production"),
            (BatchPlanEntry(0, TargetMode.DOSE, 100.0),),
        ),
        created_at=100.0,
        updated_at=1_300.0,
    )
    _create_batch_events(tmp_path, manifest, _reference_snapshot())
    _create_run(
        tmp_path,
        batch_uuid,
        0,
        100.0,
        300.0,
        sample_type_tag=None,
        config_sample_type="production",
    )

    repository = BatchUtilizationRepository(tmp_path)
    try:
        result = repository.analyze_reliability((batch_uuid,))
    finally:
        repository.close()

    assert result.exposure_attempt_count.value == 1
    assert result.completed_sample_count.value == 1
    assert result.first_pass_yield_percent.value == 100.0
    assert result.autonomous_completion_rate_percent.value == 100.0


def test_repository_prefers_terminal_metadata_over_conflicting_tags(tmp_path: Path) -> None:
    batch_uuid = uuid.uuid4()
    manifest = _manifest(batch_uuid)
    _create_batch_events(tmp_path, manifest, _reference_snapshot())
    _create_run(
        tmp_path,
        batch_uuid,
        0,
        75.0,
        300.0,
        sample_type_tag="production",
        config_sample_type="production",
        status="ABORTED",
        end_reason="stale tag",
        terminal_metadata=("STOPPED", "target reached"),
    )

    repository = BatchUtilizationRepository(tmp_path)
    try:
        loaded = repository.load(batch_uuid)
    finally:
        repository.close()

    assert loaded is not None
    assert loaded.runs[0].terminal_status.value == "STOPPED"
    assert loaded.runs[0].end_reason.value == "target reached"
    assert loaded.runs[0].terminal_status.sources[0].content_sha256 is not None
    assert {issue.code for issue in loaded.runs[0].terminal_status.issues} == {
        "conflicting_terminal_tags"
    }


def test_repository_maps_persisted_cadence_summary_into_reliability(
    monkeypatch,
    tmp_path: Path,
) -> None:
    import chamber_ctl.data.batch_utilization_repository as repository_module

    batch_uuid = uuid.uuid4()
    manifest = _manifest(batch_uuid)
    _create_batch_events(tmp_path, manifest, _reference_snapshot())
    _create_run(
        tmp_path,
        batch_uuid,
        0,
        100.0,
        300.0,
        sample_type_tag="production",
        config_sample_type="production",
    )
    monkeypatch.setattr(
        repository_module,
        "read_capture_cadence_graph",
        lambda *_args: SimpleNamespace(
            raw_capture_count=1_000,
            inferred_lost_count=4,
            ambiguous_gap_count=1,
            issues=(),
        ),
    )

    repository = BatchUtilizationRepository(tmp_path)
    try:
        result = repository.analyze_reliability((batch_uuid,))
    finally:
        repository.close()

    assert result.captured_pulse_count.value == 1_000
    assert result.inferred_lost_pulse_count.value == 4
    assert result.inferred_lost_pulse_count.confidence is ConfidenceLevel.LOW
    assert result.ambiguous_cadence_gap_count.value == 1
    assert result.pulse_capture_efficiency_percent.value == pytest.approx(100_000 / 1_004)