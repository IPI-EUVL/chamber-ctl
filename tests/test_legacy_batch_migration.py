from __future__ import annotations

import json
import sqlite3
import uuid
from pathlib import Path

import pytest
from ipi_ecs.db.db_library import Library
from ipi_ecs.subsystems.experiment_controller import RunState

from chamber_ctl.data.batch_analysis import ConfidenceLevel, EvidenceProvenance
from chamber_ctl.data.legacy_batch_migration import (
    LegacyBatchInferencePolicy,
    analyze_legacy_batch_reliability,
    read_legacy_batch_migration_report,
    scan_legacy_batch_evidence,
    write_legacy_batch_migration_report,
)
from chamber_ctl.subsystems.exposure_controller import ExposureSettings


def _run(
    root: Path,
    *,
    created: int,
    sample: int,
    description: str = "Contrast curve",
    batch_uuid: uuid.UUID | None = None,
    corrupt_registry: bool = False,
    status: str = "STOPPED",
    end_reason: str = "target reached",
) -> uuid.UUID:
    library = Library(str(root))
    entry = library.create_entry(f"Sample {sample + 1}", description)
    entry_id = entry.get_uuid()
    run_uuid = uuid.uuid4()
    values = {
        "experiment": "exposure",
        "run": str(run_uuid),
        "operator": "Operator",
        "sample": sample,
        "sample_type": "CAR",
        "target_dose": 10.0 + sample,
        "target_time": 0.0,
        "dose": 10.0 + sample,
        "runtime": 60.0,
        "status": status,
        "abort_reason": end_reason,
        "zr_filter": "open",
        "base_pressure": 1e-6,
        "operating_pressure": 2e-6,
        "flow_sccm": 0.0,
    }
    if batch_uuid is not None:
        values["batch_uuid"] = str(batch_uuid)
    for key, value in values.items():
        entry.set_tag(key, value)
    settings = ExposureSettings(
        operator="Operator",
        sample=str(sample),
        sample_type="CAR",
        target_dose=10.0 + sample,
        target_time=0.0,
        zr_filter="open",
        base_pressure=1e-6,
        operating_pressure=2e-6,
        flow_sccm=0.0,
    )
    with entry.resource("run.json", "run_state", "w") as resource:
        resource.write(RunState("exposure", settings, run_uuid).encode())
    with entry.resource("end_metadata.json", "metadata", "w") as resource:
        json.dump(
            {
                "end_time": created + 90.0,
                "status": status,
                "end_reason": end_reason,
            },
            resource,
        )
    folder = root / entry.get_foldername()
    library.close()
    connection = sqlite3.connect(root / "library.sqlite3")
    connection.execute("UPDATE library SET created = ? WHERE uuid = ?", (created, str(entry_id)))
    connection.commit()
    connection.close()
    if corrupt_registry:
        (folder / "registry.dat").write_text("malformed registry\n", encoding="utf-8")
    return entry_id


def test_scan_infers_only_contiguous_stable_legacy_cohorts(tmp_path: Path) -> None:
    first = _run(tmp_path, created=1_000, sample=0)
    second = _run(tmp_path, created=1_100, sample=1, corrupt_registry=True)
    singleton = _run(tmp_path, created=5_000, sample=2, description="Different work")
    authoritative_batch = uuid.uuid4()
    authoritative = _run(
        tmp_path,
        created=5_100,
        sample=3,
        description="Different work",
        batch_uuid=authoritative_batch,
    )

    progress = []
    report = scan_legacy_batch_evidence(
        tmp_path,
        policy=LegacyBatchInferencePolicy(max_gap_seconds=300),
        generated_at_unix_seconds=10_000.0,
        progress=lambda completed, total: progress.append((completed, total)),
    )

    assert progress == [(1, 4), (4, 4)]
    assert len(report.inferred_cohorts) == 1
    assert report.inferred_cohorts[0].run_entry_ids == (first, second)
    by_entry = {run.entry_id: run for run in report.runs}
    inferred = by_entry[first].batch_membership
    assert inferred.confidence is ConfidenceLevel.LOW
    assert inferred.provenance is EvidenceProvenance.LEGACY_INFERRED
    assert by_entry[second].batch_membership.value == inferred.value
    assert by_entry[singleton].batch_membership.confidence is ConfidenceLevel.UNAVAILABLE
    assert by_entry[authoritative].batch_membership.value == str(authoritative_batch)
    assert by_entry[authoritative].batch_membership.confidence is ConfidenceLevel.HIGH
    assert report.authoritative_run_count == 1
    assert report.inferred_run_count == 2
    assert report.ungrouped_run_count == 1


def test_report_is_finite_atomic_and_never_overwrites_without_opt_in(tmp_path: Path) -> None:
    _run(tmp_path, created=1_000, sample=0)
    _run(tmp_path, created=1_100, sample=1)
    report = scan_legacy_batch_evidence(tmp_path, generated_at_unix_seconds=2_000.0)
    output = tmp_path / "analysis" / "legacy-batches.json"

    write_legacy_batch_migration_report(report, output)

    value = json.loads(output.read_text(encoding="utf-8"))
    assert value["schema_version"] == 1
    assert value["summary"]["inferred_cohort_count"] == 1
    assert value["inferred_cohorts"][0]["confidence"] == "LOW"
    assert value["inferred_cohorts"][0]["provenance"] == "legacy_inferred"
    loaded = read_legacy_batch_migration_report(output)
    assert loaded.to_dict() == value
    with pytest.raises(FileExistsError):
        write_legacy_batch_migration_report(report, output)

    write_legacy_batch_migration_report(report, output, replace_existing=True)
    assert not tuple(output.parent.glob("*.tmp"))


@pytest.mark.parametrize("field", ("summary", "policy"))
def test_report_rejects_tampered_derived_content(tmp_path: Path, field: str) -> None:
    _run(tmp_path, created=1_000, sample=0)
    _run(tmp_path, created=1_100, sample=1)
    report = scan_legacy_batch_evidence(tmp_path, generated_at_unix_seconds=2_000.0)
    output = tmp_path / "legacy-batches.json"
    write_legacy_batch_migration_report(report, output)
    value = json.loads(output.read_text(encoding="utf-8"))
    if field == "summary":
        value[field]["inferred_run_count"] = 99
    else:
        value[field]["max_gap_seconds"] = 1
    output.write_text(json.dumps(value), encoding="utf-8")

    with pytest.raises(ValueError):
        read_legacy_batch_migration_report(output)


def test_legacy_reliability_exposes_only_supported_run_metrics(tmp_path: Path) -> None:
    _run(tmp_path, created=1_000, sample=0)
    _run(
        tmp_path,
        created=1_100,
        sample=1,
        status="ABORTED",
        end_reason="laser fault",
    )
    report = scan_legacy_batch_evidence(tmp_path, generated_at_unix_seconds=2_000.0)

    metrics = analyze_legacy_batch_reliability(report)

    assert metrics.exposure_attempt_count.value == 2
    assert metrics.exposure_attempt_count.confidence is ConfidenceLevel.LOW
    assert metrics.exposure_attempt_count.provenance is EvidenceProvenance.LEGACY_INFERRED
    assert metrics.aborted_exposure_count.value == 1
    assert metrics.abort_rate_percent.value == 50.0
    assert metrics.abort_cause_counts.value == {"laser fault": 1}
    assert metrics.completed_sample_count.confidence is ConfidenceLevel.UNAVAILABLE
    assert metrics.terminal_batch_count.confidence is ConfidenceLevel.UNAVAILABLE
    assert metrics.operator_intervention_count.confidence is ConfidenceLevel.UNAVAILABLE
    assert metrics.run_health_stream_coverage.value["controller.lifecycle"] == {
        "expected_run_count": 2,
        "present_run_count": 0,
        "complete_run_count": 0,
    }


def test_scan_rejects_source_index_changes(tmp_path: Path) -> None:
    entry_id = _run(tmp_path, created=1_000, sample=0)

    def mutate_index(_completed: int, _total: int) -> None:
        connection = sqlite3.connect(tmp_path / "library.sqlite3")
        connection.execute(
            "UPDATE library SET description = ? WHERE uuid = ?",
            ("changed concurrently", str(entry_id)),
        )
        connection.commit()
        connection.close()

    with pytest.raises(RuntimeError, match="changed during the scan"):
        scan_legacy_batch_evidence(tmp_path, progress=mutate_index)