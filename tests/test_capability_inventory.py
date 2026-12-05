import json
import hashlib
import uuid
from pathlib import Path

import h5py
import numpy as np
import pytest
from ipi_ecs.db.db_library import Library
from ipi_ecs.subsystems.experiment_controller import RunSettings, RunState
from ipi_ecs.subsystems.run_events import RunEventStream, append_run_event, run_event_stream_id

from chamber_ctl.data.capability_inventory import (
    CapabilityState,
    RunCapabilityInventory,
    RunCapabilityInventoryRepository,
)
from chamber_ctl.data.exposure_graph import EXPOSURE_GRAPH_RESOURCE
from chamber_ctl.data.exposure_graph import (
    EXPOSURE_GRAPH_RESOURCE_TYPE,
    ExposureGraph,
    ExposureGraphLevel,
    _write_exposure_graph,
)


def _create_run(root: Path, *, terminal: bool = True, batch_uuid: object = None):
    library = Library(str(root))
    entry = library.create_entry("Exposure", "Capability fixture")
    run_id = uuid.uuid4()
    entry.set_tag("experiment", "exposure")
    entry.set_tag("run", run_id.hex)
    if batch_uuid is not None:
        entry.set_tag("batch_uuid", batch_uuid)
    state = RunState("exposure", RunSettings(), run_id)
    with entry.resource("run.json", "run_state", "w") as resource:
        resource.write(state.encode())
    with entry.resource("metadata.json", "metadata", "w") as resource:
        json.dump({"event_uuid": str(uuid.uuid4()), "created_at": 1.0, "version": 2}, resource)
    if terminal:
        with entry.resource("end_metadata.json", "metadata", "w") as resource:
            json.dump({"end_time": 2.0, "end_reason": "complete", "status": "STOPPED"}, resource)
    return library, entry, run_id


def _complete_run_events(entry, run_id: uuid.UUID) -> None:
    producer_id = uuid.uuid4()
    stream = RunEventStream(
        run_id,
        run_event_stream_id(run_id, producer_id, "controller.lifecycle"),
        "controller.lifecycle",
        producer_id,
    )
    append_run_event(entry, stream.event("stream.start"))
    append_run_event(entry, stream.event("stream.end", {"outcome": "STOPPED"}))


def _tree_bytes(root: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file()
    }


def _write_valid_exposure_graph(entry, folder: Path, run_id: uuid.UUID) -> None:
    level = ExposureGraphLevel(
        wall_elapsed_seconds=np.asarray([0.0, 1.0]),
        runtime_seconds=np.asarray([0.0, 1.0]),
        dose_increment_mj_cm2=np.asarray([0.0, 2.0]),
        cumulative_dose_mj_cm2=np.asarray([0.0, 2.0]),
        source_index=np.asarray([-1, 0]),
        source_sequence=np.asarray([-1, 0]),
        represented_pulse_count=np.asarray([0, 1]),
    )
    graph = ExposureGraph(
        run_id=run_id,
        generated_at_unix_seconds=3.0,
        source_fingerprint="fixture",
        raw_pulse_count=1,
        final_sequence=0,
        calibration_profile_id=uuid.uuid4(),
        calibration_revision=1,
        calibration_hash="fixture",
        wall_origin_quality="first_capture",
        runtime_basis="controller-transmitting-v1",
        runtime_quality="capture_timeline_anchored",
        issues=(),
        full=level,
        thumbnail=level,
    )
    _write_exposure_graph(folder / EXPOSURE_GRAPH_RESOURCE, graph)
    entry.register_existing_resource(EXPOSURE_GRAPH_RESOURCE, EXPOSURE_GRAPH_RESOURCE_TYPE)


def test_run_capability_inventory_is_read_only_and_reconciles_registry_with_disk(tmp_path: Path) -> None:
    batch_uuid = uuid.uuid4()
    library, entry, run_id = _create_run(tmp_path, batch_uuid=str(batch_uuid))
    _complete_run_events(entry, run_id)
    folder = tmp_path / entry.get_foldername()
    (folder / EXPOSURE_GRAPH_RESOURCE).write_bytes(b"unregistered graph")
    missing_snapshot = f"snap_{uuid.uuid4()}.h5"
    with entry.resource(missing_snapshot, "euv_snapshot", "wb") as resource:
        resource.write(b"registered")
    (folder / missing_snapshot).unlink()
    library.close()
    before = _tree_bytes(tmp_path)

    repository = RunCapabilityInventoryRepository(tmp_path)
    try:
        inventory = repository.get(run_id)
    finally:
        repository.close()

    assert inventory is not None
    assert inventory.batch_membership.value == str(batch_uuid)
    assert inventory.capability("run_state").state is CapabilityState.VALID
    assert inventory.capability("start_metadata").state is CapabilityState.VALID
    assert inventory.capability("terminal_metadata").state is CapabilityState.VALID
    assert inventory.capability("run_event_journal").state is CapabilityState.VALID
    exposure_graph = inventory.capability("exposure_graph")
    assert exposure_graph.state is CapabilityState.INVALID
    assert {issue.code for issue in exposure_graph.issues} == {
        "invalid_resource",
        "unregistered_resource",
    }
    assert inventory.capability("hdf5_snapshots").state is CapabilityState.REGISTRY_ONLY
    run_state_source = next(
        source
        for source in inventory.capability("run_state").sources
        if source.reference.endswith("/run.json")
    )
    assert run_state_source.content_sha256 == hashlib.sha256((folder / "run.json").read_bytes()).hexdigest()
    assert dict(inventory.unregistered_resources)[EXPOSURE_GRAPH_RESOURCE] == "euv_exposure_dose_graph"
    assert dict(inventory.registry_only_resources)[missing_snapshot] == "euv_snapshot"
    assert _tree_bytes(tmp_path) == before
    assert RunCapabilityInventory.from_dict(inventory.to_dict()) == inventory


def test_run_capability_inventory_reports_torn_journal_and_missing_batch_membership(tmp_path: Path) -> None:
    library, entry, run_id = _create_run(tmp_path, terminal=False)
    _complete_run_events(entry, run_id)
    with entry.resource("run_events.ndjson", "run_event_journal", "ab") as resource:
        resource.write(b'{"partial"')
    library.close()

    repository = RunCapabilityInventoryRepository(tmp_path)
    try:
        inventory = repository.get(run_id)
    finally:
        repository.close()

    assert inventory is not None
    journal = inventory.capability("run_event_journal")
    assert journal.state is CapabilityState.INCOMPLETE
    assert journal.details["event_count"] == 2
    assert {issue.code for issue in journal.issues} == {"truncated_tail"}
    assert inventory.capability("terminal_metadata").state is CapabilityState.MISSING
    assert inventory.batch_membership.value is None
    assert inventory.batch_membership.confidence.value == "UNAVAILABLE"
    assert inventory.batch_membership.issues[0].code == "missing_batch_uuid"


def test_run_capability_inventory_isolates_invalid_and_mistyped_resources(tmp_path: Path) -> None:
    library, entry, run_id = _create_run(tmp_path, batch_uuid="not-a-uuid")
    with entry.resource("euv_calibration_profile.json", "euv_calibration_profile", "w") as resource:
        resource.write("{}")
    with entry.resource("euv_capture_session.json", "wrong_type", "w") as resource:
        json.dump(
            {
                "session_id": str(uuid.uuid4()),
                "source_kind": "simulated",
                "source_id": "fixture",
            },
            resource,
        )
    library.close()

    repository = RunCapabilityInventoryRepository(tmp_path)
    try:
        inventory = repository.get(run_id)
    finally:
        repository.close()

    assert inventory is not None
    calibration = inventory.capability("calibration_provenance")
    session = inventory.capability("capture_session")
    assert calibration.state is CapabilityState.INVALID
    assert calibration.issues[0].code == "invalid_resource"
    assert session.state is CapabilityState.TYPE_MISMATCH
    assert session.details["registered_type"] == "wrong_type"
    assert inventory.batch_membership.confidence.value == "UNAVAILABLE"
    assert inventory.batch_membership.issues[0].code == "invalid_batch_uuid"


def test_run_capability_inventory_returns_none_for_an_unknown_run(tmp_path: Path) -> None:
    library = Library(str(tmp_path))
    library.close()
    repository = RunCapabilityInventoryRepository(tmp_path)
    try:
        assert repository.get(uuid.uuid4()) is None
    finally:
        repository.close()


def test_run_capability_inventory_validates_graph_schema_and_run_identity(tmp_path: Path) -> None:
    library, entry, run_id = _create_run(tmp_path)
    folder = tmp_path / entry.get_foldername()
    _write_valid_exposure_graph(entry, folder, run_id)
    library.close()

    repository = RunCapabilityInventoryRepository(tmp_path)
    try:
        inventory = repository.get(run_id)
    finally:
        repository.close()
    assert inventory is not None
    assert inventory.capability("exposure_graph").state is CapabilityState.VALID
    assert inventory.capability("exposure_graph").details["raw_pulse_count"] == 1

    with h5py.File(folder / EXPOSURE_GRAPH_RESOURCE, "r+") as graph:
        graph.attrs["run_id"] = str(uuid.uuid4())
    repository = RunCapabilityInventoryRepository(tmp_path)
    try:
        inventory = repository.get(run_id)
    finally:
        repository.close()
    assert inventory is not None
    assert inventory.capability("exposure_graph").state is CapabilityState.INVALID


def test_run_capability_inventory_isolates_corrupt_journal(tmp_path: Path) -> None:
    library, entry, run_id = _create_run(tmp_path)
    with entry.resource("run_events.ndjson", "run_event_journal", "wb") as resource:
        resource.write(b"not-json\n")
    library.close()

    repository = RunCapabilityInventoryRepository(tmp_path)
    try:
        inventory = repository.get(run_id)
    finally:
        repository.close()

    assert inventory is not None
    journal = inventory.capability("run_event_journal")
    assert journal.state is CapabilityState.INVALID
    assert journal.issues[0].code == "invalid_resource"
    assert inventory.capability("run_state").state is CapabilityState.VALID


def test_run_capability_inventory_rejects_invalid_run_tag(tmp_path: Path) -> None:
    library, entry, _run_id = _create_run(tmp_path)
    entry.set_tag("run", "not-a-uuid")
    with pytest.raises(ValueError, match="valid run UUID"):
        from chamber_ctl.data.capability_inventory import inspect_run_capabilities

        inspect_run_capabilities(tmp_path, entry)
    library.close()


def test_run_capability_inventory_preserves_disk_evidence_with_corrupt_registry(tmp_path: Path) -> None:
    library, entry, run_id = _create_run(tmp_path)
    folder = tmp_path / entry.get_foldername()
    library.close()
    (folder / "registry.dat").write_bytes(b"invalid registry")
    before = _tree_bytes(tmp_path)

    repository = RunCapabilityInventoryRepository(tmp_path)
    try:
        inventory = repository.get(run_id)
    finally:
        repository.close()

    assert inventory is not None
    assert inventory.registry_available is False
    assert inventory.registered_resources == ()
    assert inventory.unregistered_resources == ()
    assert inventory.registry_only_resources == ()
    assert inventory.capability("run_state").state is CapabilityState.PARTIAL
    assert "resource_registry_unavailable" in {
        issue.code for issue in inventory.capability("run_state").issues
    }
    assert {issue.code for issue in inventory.issues} == {"invalid_resource_registry"}
    assert _tree_bytes(tmp_path) == before