import json
import uuid
from dataclasses import replace
from pathlib import Path

import pytest
from ipi_ecs.db.db_library import Library
from ipi_ecs.subsystems.experiment_controller import RunSettings, RunState

from chamber_ctl.data.batch_capability_inventory import (
    BatchCapabilityInventory,
    BatchCapabilityInventoryRepository,
    inspect_batch_capabilities,
)
from chamber_ctl.data.batch_events import (
    BATCH_EVENT_RESOURCE,
    BATCH_EVENT_RESOURCE_TYPE,
    STREAM_END_KIND,
    STREAM_START_KIND,
    BatchEventStream,
)
from chamber_ctl.data.capability_inventory import CapabilityState
from chamber_ctl.subsystems.batch_storage import BatchManifestRepository
from chamber_ctl.subsystems.batcher import (
    BatchManifest,
    BatchPlan,
    BatchPlanEntry,
    ExecutionMode,
    ExposureTemplate,
    ManifestStatus,
    TargetMode,
    batch_manifest_to_dict,
)


def _manifest(batch_uuid: uuid.UUID | None = None) -> BatchManifest:
    return BatchManifest(
        batch_uuid=batch_uuid or uuid.uuid4(),
        revision=1,
        status=ManifestStatus.ACTIVE,
        mode=ExecutionMode.AUTOMATIC,
        plan=BatchPlan(ExposureTemplate("Inventory batch"), (BatchPlanEntry(0, TargetMode.DOSE, 10.0),)),
        created_at=100.0,
        updated_at=100.0,
        paused=False,
    )


def _create_linked_run(root: Path, batch_uuid: uuid.UUID) -> uuid.UUID:
    library = Library(str(root))
    entry = library.create_entry("Exposure", "Linked run")
    run_id = uuid.uuid4()
    entry.set_tag("experiment", "exposure")
    entry.set_tag("run", run_id.hex)
    entry.set_tag("batch_uuid", str(batch_uuid))
    with entry.resource("run.json", "run_state", "w") as resource:
        resource.write(RunState("exposure", RunSettings(), run_id).encode())
    with entry.resource("metadata.json", "metadata", "w") as resource:
        json.dump({"created_at": 101.0}, resource)
    library.close()
    return run_id


def _tree_bytes(root: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file()
    }


def test_batch_inventory_is_read_only_and_links_only_explicit_runs(tmp_path: Path) -> None:
    manifest = _manifest()
    repository = BatchManifestRepository(str(tmp_path))
    repository.create(manifest)
    stream = BatchEventStream(manifest.batch_uuid, uuid.uuid4())
    repository.append_event(stream.event(STREAM_START_KIND))
    repository.append_event(stream.event(STREAM_END_KIND))
    repository.close()
    run_id = _create_linked_run(tmp_path, manifest.batch_uuid)
    before = _tree_bytes(tmp_path)

    inventory_repository = BatchCapabilityInventoryRepository(tmp_path)
    try:
        inventory = inventory_repository.get(manifest.batch_uuid)
    finally:
        inventory_repository.close()

    assert inventory is not None
    assert inventory.capability("current_manifest").state is CapabilityState.VALID
    assert inventory.capability("manifest_revisions").state is CapabilityState.VALID
    assert inventory.capability("batch_event_journal").state is CapabilityState.VALID
    assert inventory.capability("linked_runs").state is CapabilityState.VALID
    assert [run.run_id for run in inventory.linked_runs] == [run_id]
    assert inventory.capability("current_manifest").sources[0].content_sha256 is not None
    assert BatchCapabilityInventory.from_dict(inventory.to_dict()) == inventory
    assert _tree_bytes(tmp_path) == before


def test_batch_inventory_preserves_torn_journal_and_revision_gap(tmp_path: Path) -> None:
    original = _manifest()
    repository = BatchManifestRepository(str(tmp_path))
    repository.create(original)
    revised = replace(original, revision=2, updated_at=110.0, revision_note="Revision two")
    repository.save_revision(revised, expected_revision=1)
    stream = BatchEventStream(original.batch_uuid, uuid.uuid4())
    repository.append_event(stream.event(STREAM_START_KIND))
    repository.close()

    library = Library(str(tmp_path))
    entry = library.query({"tags": {"batch_uuid": str(original.batch_uuid)}}, limit=1)[0]
    folder = tmp_path / entry.get_foldername()
    (folder / "batch_revision_000001.json").unlink()
    with entry.resource(BATCH_EVENT_RESOURCE, BATCH_EVENT_RESOURCE_TYPE, "ab") as resource:
        resource.write(b'{"partial"')
    library.close()

    inventory_repository = BatchCapabilityInventoryRepository(tmp_path)
    try:
        inventory = inventory_repository.get(original.batch_uuid)
    finally:
        inventory_repository.close()

    assert inventory is not None
    revisions = inventory.capability("manifest_revisions")
    journal = inventory.capability("batch_event_journal")
    assert revisions.state is CapabilityState.INCOMPLETE
    assert {issue.code for issue in revisions.issues} == {
        "missing_batch_revision_files",
        "missing_batch_revisions",
    }
    assert journal.state is CapabilityState.INCOMPLETE
    assert {issue.code for issue in journal.issues} == {"stream_end", "truncated_tail"}


def test_batch_inventory_isolates_invalid_manifest_identity(tmp_path: Path) -> None:
    manifest = _manifest()
    repository = BatchManifestRepository(str(tmp_path))
    repository.create(manifest)
    repository.close()

    library = Library(str(tmp_path))
    entry = library.query({"tags": {"batch_uuid": str(manifest.batch_uuid)}}, limit=1)[0]
    folder = tmp_path / entry.get_foldername()
    invalid = replace(manifest, batch_uuid=uuid.uuid4())
    (folder / "batch_manifest.json").write_text(
        json.dumps(batch_manifest_to_dict(invalid)),
        encoding="utf-8",
    )
    library.close()

    inventory_repository = BatchCapabilityInventoryRepository(tmp_path)
    try:
        inventory = inventory_repository.get(manifest.batch_uuid)
    finally:
        inventory_repository.close()

    assert inventory is not None
    current = inventory.capability("current_manifest")
    assert current.state is CapabilityState.INVALID
    assert current.issues[0].code == "invalid_batch_manifest"
    assert inventory.capability("manifest_revisions").state is CapabilityState.VALID


def test_batch_inventory_rejects_invalid_batch_tag_and_unknown_batch(tmp_path: Path) -> None:
    manifest = _manifest()
    repository = BatchManifestRepository(str(tmp_path))
    repository.create(manifest)
    repository.close()

    library = Library(str(tmp_path))
    entry = library.query({"tags": {"batch_uuid": str(manifest.batch_uuid)}}, limit=1)[0]
    entry.set_tag("batch_uuid", "not-a-uuid")
    with pytest.raises(ValueError, match="valid batch UUID"):
        inspect_batch_capabilities(tmp_path, library, entry)
    library.close()

    inventory_repository = BatchCapabilityInventoryRepository(tmp_path)
    try:
        assert inventory_repository.get(uuid.uuid4()) is None
    finally:
        inventory_repository.close()


def test_batch_inventory_preserves_disk_evidence_with_corrupt_registry(tmp_path: Path) -> None:
    manifest = _manifest()
    repository = BatchManifestRepository(str(tmp_path))
    repository.create(manifest)
    repository.close()

    library = Library(str(tmp_path))
    entry = library.query({"tags": {"batch_uuid": str(manifest.batch_uuid)}}, limit=1)[0]
    folder = tmp_path / entry.get_foldername()
    library.close()
    (folder / "registry.dat").write_bytes(b"invalid registry")
    before = _tree_bytes(tmp_path)

    inventory_repository = BatchCapabilityInventoryRepository(tmp_path)
    try:
        inventory = inventory_repository.get(manifest.batch_uuid)
    finally:
        inventory_repository.close()

    assert inventory is not None
    assert inventory.registry_available is False
    assert inventory.registered_resources == ()
    assert inventory.unregistered_resources == ()
    assert inventory.registry_only_resources == ()
    assert inventory.capability("current_manifest").state is CapabilityState.PARTIAL
    assert inventory.capability("manifest_revisions").state is CapabilityState.PARTIAL
    assert {issue.code for issue in inventory.issues} == {"invalid_resource_registry"}
    assert _tree_bytes(tmp_path) == before