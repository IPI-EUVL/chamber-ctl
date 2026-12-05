from __future__ import annotations

from dataclasses import replace
import threading
import uuid

import pytest

from chamber_ctl.data.batch_events import (
    BATCH_EVENT_RESOURCE,
    BATCH_EVENT_RESOURCE_TYPE,
    CONTROLLER_PHASE_KIND,
    STREAM_END_KIND,
    STREAM_START_KIND,
    BatchEvent,
    BatchEventStream,
)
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
from ipi_ecs.db.db_library import Library


def _manifest(batch_uuid=None) -> BatchManifest:
    return BatchManifest(
        batch_uuid=batch_uuid or uuid.uuid4(),
        revision=1,
        status=ManifestStatus.DRAFT,
        mode=ExecutionMode.MANUAL,
        plan=BatchPlan(ExposureTemplate("Stored batch"), (BatchPlanEntry(0, TargetMode.DOSE, 10.0),)),
        created_at=100.0,
        updated_at=100.0,
    )


def test_repository_persists_current_manifest_and_append_only_revisions(tmp_path) -> None:
    repository = BatchManifestRepository(str(tmp_path))
    original = _manifest()
    repository.create(original)
    revised = replace(
        original,
        revision=2,
        updated_at=110.0,
        plan=BatchPlan(original.plan.template, (BatchPlanEntry(0, TargetMode.DOSE, 20.0),)),
        revision_note="Raised target",
    )
    repository.save_revision(revised, expected_revision=1)

    assert repository.get(original.batch_uuid) == revised
    assert repository.list() == (revised,)
    assert repository.revisions(original.batch_uuid) == (original, revised)
    repository.close()


def test_repository_rejects_revision_conflicts_and_archives_without_deletion(tmp_path) -> None:
    repository = BatchManifestRepository(str(tmp_path))
    original = _manifest()
    repository.create(original)

    with pytest.raises(ValueError, match="conflict"):
        repository.save_revision(replace(original, revision=2, updated_at=101.0), expected_revision=9)

    cancelled = replace(original, status=ManifestStatus.CANCELLED, updated_at=102.0)
    repository.save_control_state(cancelled)

    assert repository.get(original.batch_uuid).status is ManifestStatus.CANCELLED
    assert len(repository.list()) == 1
    repository.close()


def test_repository_enforces_thread_affinity(tmp_path) -> None:
    repository = BatchManifestRepository(str(tmp_path))
    errors = []

    def read_from_other_thread():
        try:
            repository.list()
        except Exception as exc:
            errors.append(exc)

    thread = threading.Thread(target=read_from_other_thread)
    thread.start()
    thread.join()

    assert len(errors) == 1
    assert isinstance(errors[0], RuntimeError)
    repository.close()


def test_repository_skips_malformed_manifest_and_reports_the_load_error(tmp_path) -> None:
    repository = BatchManifestRepository(str(tmp_path))
    valid = _manifest()
    repository.create(valid)
    repository.close()

    library = Library(str(tmp_path))
    malformed = library.create_entry("Malformed batch", "Fixture")
    malformed.set_tag("batch_manifest", "1")
    malformed.set_tag("batch_uuid", str(uuid.uuid4()))
    malformed.set_tag("batch_status", ManifestStatus.WITHDRAWN.value)
    with malformed.resource("batch_manifest.json", "batch_manifest", "w") as resource:
        resource.write("{")
    library.close()

    repository = BatchManifestRepository(str(tmp_path))
    try:
        assert repository.list() == (valid,)
        assert len(repository.load_errors) == 1
        assert repository.load_errors[0].status == ManifestStatus.WITHDRAWN.value
    finally:
        repository.close()


def test_repository_appends_batch_events_in_order_and_idempotently(tmp_path) -> None:
    repository = BatchManifestRepository(str(tmp_path))
    manifest = _manifest()
    repository.create(manifest)
    stream = BatchEventStream(manifest.batch_uuid, uuid.uuid4())
    start = stream.event(STREAM_START_KIND)
    phase = stream.event(CONTROLLER_PHASE_KIND, {"phase": "active"})
    end = stream.event(STREAM_END_KIND)

    assert repository.load_event_timeline(manifest.batch_uuid).resource_present is False
    assert repository.append_event(start) is True
    assert repository.append_event(phase) is True
    retried = BatchEvent.from_dict(phase.to_dict() | {"ingest_unix_ns": phase.ingest_unix_ns + 1})
    assert repository.append_event(retried) is False
    assert repository.append_event(end) is True
    assert repository.load_event_timeline(manifest.batch_uuid).events == (start, phase, end)
    repository.close()

    reopened = BatchManifestRepository(str(tmp_path))
    try:
        timeline = reopened.load_event_timeline(manifest.batch_uuid)
        assert timeline.events == (start, phase, end)
        assert timeline.complete is True
        assert timeline.resource_present is True
    finally:
        reopened.close()


def test_repository_rejects_batch_event_sequence_conflicts_and_gaps(tmp_path) -> None:
    repository = BatchManifestRepository(str(tmp_path))
    manifest = _manifest()
    repository.create(manifest)
    stream = BatchEventStream(manifest.batch_uuid, uuid.uuid4())
    start = stream.event(STREAM_START_KIND)
    repository.append_event(start)

    conflict = BatchEvent.from_dict(start.to_dict() | {"event_id": str(uuid.uuid4())})
    with pytest.raises(ValueError, match="sequence conflicts"):
        repository.append_event(conflict)
    conflicting_retry = BatchEvent.from_dict(start.to_dict() | {"payload": {"changed": True}})
    with pytest.raises(ValueError, match="ID conflicts"):
        repository.append_event(conflicting_retry)
    stream.next_sequence = 3
    with pytest.raises(ValueError, match="expected sequence 1"):
        repository.append_event(stream.event(STREAM_END_KIND))
    repository.close()


def test_repository_rejects_append_after_truncated_tail(tmp_path) -> None:
    repository = BatchManifestRepository(str(tmp_path))
    manifest = _manifest()
    repository.create(manifest)
    stream = BatchEventStream(manifest.batch_uuid, uuid.uuid4())
    start = stream.event(STREAM_START_KIND)
    repository.append_event(start)
    repository.close()

    library = Library(str(tmp_path))
    entry = library.query({"tags": {"batch_uuid": str(manifest.batch_uuid)}}, limit=1)[0]
    with entry.resource(BATCH_EVENT_RESOURCE, BATCH_EVENT_RESOURCE_TYPE, "ab") as resource:
        resource.write(b'{"partial"')
    library.close()

    repository = BatchManifestRepository(str(tmp_path))
    try:
        timeline = repository.load_event_timeline(manifest.batch_uuid)
        assert {issue.code for issue in timeline.issues} == {"truncated_tail", "stream_end"}
        with pytest.raises(ValueError, match="incomplete batch event journal"):
            repository.append_event(stream.event(STREAM_END_KIND))
    finally:
        repository.close()


def test_repository_distinguishes_missing_and_present_empty_event_journals(tmp_path) -> None:
    repository = BatchManifestRepository(str(tmp_path))
    manifest = _manifest()
    repository.create(manifest)
    assert repository.load_event_timeline(manifest.batch_uuid).resource_present is False
    repository.close()

    library = Library(str(tmp_path))
    entry = library.query({"tags": {"batch_uuid": str(manifest.batch_uuid)}}, limit=1)[0]
    with entry.resource(BATCH_EVENT_RESOURCE, BATCH_EVENT_RESOURCE_TYPE, "wb"):
        pass
    library.close()

    repository = BatchManifestRepository(str(tmp_path))
    try:
        timeline = repository.load_event_timeline(manifest.batch_uuid)
        assert timeline.resource_present is True
        assert timeline.complete is True
        assert timeline.events == ()
    finally:
        repository.close()


def test_repository_rejects_events_for_missing_manifest(tmp_path) -> None:
    repository = BatchManifestRepository(str(tmp_path))
    stream = BatchEventStream(uuid.uuid4(), uuid.uuid4())
    try:
        with pytest.raises(ValueError, match="was not found"):
            repository.append_event(stream.event(STREAM_START_KIND))
        with pytest.raises(ValueError, match="was not found"):
            repository.load_event_timeline(stream.batch_uuid)
    finally:
        repository.close()


def test_repository_rejects_event_journal_with_wrong_resource_type(tmp_path) -> None:
    repository = BatchManifestRepository(str(tmp_path))
    manifest = _manifest()
    repository.create(manifest)
    repository.close()

    library = Library(str(tmp_path))
    entry = library.query({"tags": {"batch_uuid": str(manifest.batch_uuid)}}, limit=1)[0]
    with entry.resource(BATCH_EVENT_RESOURCE, "wrong_type", "wb"):
        pass
    library.close()

    repository = BatchManifestRepository(str(tmp_path))
    try:
        with pytest.raises(ValueError, match="unexpected type"):
            repository.load_event_timeline(manifest.batch_uuid)
    finally:
        repository.close()