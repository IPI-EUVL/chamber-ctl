from __future__ import annotations

import math
import uuid

import pytest

from chamber_ctl.data.batch_events import (
    CONTROLLER_ACTION_KIND,
    CONTROLLER_CHECKPOINT_KIND,
    CONTROLLER_PHASE_KIND,
    COORDINATOR_ASSESSMENT_KIND,
    STANDARD_BATCH_EVENT_KINDS,
    STREAM_END_KIND,
    STREAM_START_KIND,
    BatchEvent,
    BatchEventStream,
    batch_event_stream_id,
    decode_batch_event_journal,
)


def _stream() -> BatchEventStream:
    return BatchEventStream(uuid.uuid4(), uuid.uuid4())


def test_batch_event_codec_is_strict_and_round_trips() -> None:
    stream = _stream()
    event = stream.event(
        CONTROLLER_PHASE_KIND,
        {"phase": "active", "attempt": 2},
        producer_unix_ns=10,
        producer_monotonic_ns=20,
        ingest_unix_ns=30,
    )

    assert BatchEvent.decode(event.encode()) == event
    value = event.to_dict()
    value["unknown"] = True
    with pytest.raises(ValueError, match="unknown or missing"):
        BatchEvent.from_dict(value)


def test_batch_event_codec_rejects_unsupported_schema_and_invalid_json() -> None:
    event = _stream().event(STREAM_START_KIND)
    value = event.to_dict()
    value["schema_version"] = 2

    with pytest.raises(ValueError, match="Unsupported batch event schema"):
        BatchEvent.from_dict(value)
    with pytest.raises(ValueError, match="valid UTF-8 JSON"):
        BatchEvent.decode(b'{"partial"')
    with pytest.raises(ValueError, match="must be bytes"):
        BatchEvent.decode("{}")


def test_stream_identity_is_stable_per_batch_and_controller_session() -> None:
    batch_uuid = uuid.uuid4()
    controller_session_uuid = uuid.uuid4()

    first = batch_event_stream_id(batch_uuid, controller_session_uuid)

    assert first == batch_event_stream_id(batch_uuid, controller_session_uuid)
    assert first != batch_event_stream_id(batch_uuid, uuid.uuid4())
    assert first != batch_event_stream_id(uuid.uuid4(), controller_session_uuid)


def test_stream_assigns_source_order_sequences_and_timestamps() -> None:
    stream = _stream()

    start = stream.event(STREAM_START_KIND)
    checkpoint = stream.event(CONTROLLER_CHECKPOINT_KIND)

    assert (start.sequence, checkpoint.sequence, stream.next_sequence) == (0, 1, 2)
    assert start.batch_uuid == checkpoint.batch_uuid == stream.batch_uuid
    assert start.controller_session_uuid == checkpoint.controller_session_uuid
    assert start.stream_id == checkpoint.stream_id == stream.stream_id
    assert start.producer_unix_ns > 0
    assert start.producer_monotonic_ns > 0
    assert start.ingest_unix_ns > 0


@pytest.mark.parametrize(
    "payload",
    [
        {"value": math.nan},
        {"value": math.inf},
        {"value": b"not-json"},
    ],
)
def test_stream_rejects_non_finite_or_non_json_payload_without_consuming_sequence(
    payload: dict[str, object],
) -> None:
    stream = _stream()

    with pytest.raises(ValueError, match="finite JSON"):
        stream.event(COORDINATOR_ASSESSMENT_KIND, payload)

    assert stream.next_sequence == 0


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("sequence", -1, "sequence must be a non-negative integer"),
        ("producer_unix_ns", True, "producer_unix_ns must be a non-negative integer"),
        ("producer_monotonic_ns", -1, "producer_monotonic_ns must be a non-negative integer"),
        ("ingest_unix_ns", -1, "ingest_unix_ns must be a non-negative integer"),
        ("kind", " phase ", "kind must be non-empty trimmed text"),
    ],
)
def test_batch_event_rejects_invalid_fields(field: str, value: object, message: str) -> None:
    event = _stream().event(STREAM_START_KIND)
    serialized = event.to_dict()
    serialized[field] = value

    with pytest.raises(ValueError, match=message):
        BatchEvent.from_dict(serialized)


def test_standard_event_kinds_are_stable() -> None:
    assert STANDARD_BATCH_EVENT_KINDS == {
        STREAM_START_KIND,
        STREAM_END_KIND,
        CONTROLLER_PHASE_KIND,
        COORDINATOR_ASSESSMENT_KIND,
        CONTROLLER_ACTION_KIND,
        CONTROLLER_CHECKPOINT_KIND,
    }


def test_event_rejects_unknown_kind_and_mismatched_stream_identity() -> None:
    event = _stream().event(STREAM_START_KIND)
    unknown_kind = event.to_dict() | {"kind": "controller.future"}
    wrong_stream = event.to_dict() | {"stream_id": str(uuid.uuid4())}

    with pytest.raises(ValueError, match="Unsupported batch event kind"):
        BatchEvent.from_dict(unknown_kind)
    with pytest.raises(ValueError, match="stream_id does not match"):
        BatchEvent.from_dict(wrong_stream)


def test_journal_supports_multiple_complete_controller_sessions() -> None:
    batch_uuid = uuid.uuid4()
    first = BatchEventStream(batch_uuid, uuid.uuid4())
    second = BatchEventStream(batch_uuid, uuid.uuid4())
    events = (
        first.event(STREAM_START_KIND),
        first.event(CONTROLLER_PHASE_KIND, {"phase": "active"}),
        first.event(STREAM_END_KIND),
        second.event(STREAM_START_KIND),
        second.event(CONTROLLER_CHECKPOINT_KIND),
        second.event(STREAM_END_KIND),
    )

    timeline = decode_batch_event_journal(b"".join(event.encode() + b"\n" for event in events))

    assert timeline.events == events
    assert timeline.complete is True
    assert timeline.issues == ()
    assert timeline.resource_present is True


def test_journal_reports_truncated_tail_and_open_stream() -> None:
    stream = _stream()
    start = stream.event(STREAM_START_KIND)

    timeline = decode_batch_event_journal(start.encode() + b"\n" + b'{"partial"')

    assert timeline.events == (start,)
    assert timeline.complete is False
    assert {issue.code for issue in timeline.issues} == {"truncated_tail", "stream_end"}


def test_journal_reports_sequence_gap_without_discarding_events() -> None:
    stream = _stream()
    start = stream.event(STREAM_START_KIND)
    stream.next_sequence = 2
    end = stream.event(STREAM_END_KIND)

    timeline = decode_batch_event_journal(start.encode() + b"\n" + end.encode() + b"\n")

    assert timeline.events == (start, end)
    assert timeline.complete is False
    assert [issue.code for issue in timeline.issues] == ["sequence_gap"]


def test_journal_rejects_conflicting_event_ids_and_mixed_batches() -> None:
    stream = _stream()
    start = stream.event(STREAM_START_KIND)
    conflict = BatchEvent.from_dict(start.to_dict() | {"kind": STREAM_END_KIND})
    other = _stream().event(STREAM_START_KIND)

    with pytest.raises(ValueError, match="conflicting records"):
        decode_batch_event_journal(start.encode() + b"\n" + conflict.encode() + b"\n")
    with pytest.raises(ValueError, match="multiple batch UUIDs"):
        decode_batch_event_journal(start.encode() + b"\n" + other.encode() + b"\n")


def test_empty_journal_is_present_and_complete() -> None:
    timeline = decode_batch_event_journal(b"")

    assert timeline.events == ()
    assert timeline.complete is True
    assert timeline.issues == ()
    assert timeline.resource_present is True