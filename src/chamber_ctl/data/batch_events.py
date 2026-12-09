from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass
from typing import Any


BATCH_EVENT_SCHEMA_VERSION = 1
BATCH_EVENT_RESOURCE = "batch_events.ndjson"
BATCH_EVENT_RESOURCE_TYPE = "batch_event_journal"
STREAM_START_KIND = "stream.start"
STREAM_END_KIND = "stream.end"
CONTROLLER_PHASE_KIND = "controller.phase"
COORDINATOR_ASSESSMENT_KIND = "coordinator.assessment"
CONTROLLER_ACTION_KIND = "controller.action"
CONTROLLER_CHECKPOINT_KIND = "controller.checkpoint"
STANDARD_BATCH_EVENT_KINDS = frozenset(
    {
        STREAM_START_KIND,
        STREAM_END_KIND,
        CONTROLLER_PHASE_KIND,
        COORDINATOR_ASSESSMENT_KIND,
        CONTROLLER_ACTION_KIND,
        CONTROLLER_CHECKPOINT_KIND,
    }
)
BATCH_EVENT_STREAM_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "ipi-chamber-ctl/batch-event-stream")


def _required_text(name: str, value: object, *, maximum: int = 128) -> str:
    if not isinstance(value, str) or not value or value != value.strip() or len(value) > maximum:
        raise ValueError(f"{name} must be non-empty trimmed text of at most {maximum} characters.")
    return value


def _non_negative_integer(name: str, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer.")
    return value


def batch_event_stream_id(
    batch_uuid: uuid.UUID,
    controller_session_uuid: uuid.UUID,
) -> uuid.UUID:
    if not isinstance(batch_uuid, uuid.UUID) or not isinstance(controller_session_uuid, uuid.UUID):
        raise ValueError("Batch event stream identity requires UUID batch and controller-session IDs.")
    return uuid.uuid5(BATCH_EVENT_STREAM_NAMESPACE, f"{batch_uuid}:{controller_session_uuid}")


@dataclass(frozen=True)
class BatchEvent:
    event_id: uuid.UUID
    batch_uuid: uuid.UUID
    controller_session_uuid: uuid.UUID
    stream_id: uuid.UUID
    sequence: int
    kind: str
    producer_unix_ns: int
    producer_monotonic_ns: int
    ingest_unix_ns: int
    payload: dict[str, Any]

    def __post_init__(self) -> None:
        for name in ("event_id", "batch_uuid", "controller_session_uuid", "stream_id"):
            if not isinstance(getattr(self, name), uuid.UUID):
                raise ValueError(f"{name} must be a UUID.")
        if self.stream_id != batch_event_stream_id(self.batch_uuid, self.controller_session_uuid):
            raise ValueError("stream_id does not match the batch and controller session.")
        _non_negative_integer("sequence", self.sequence)
        _required_text("kind", self.kind)
        if self.kind not in STANDARD_BATCH_EVENT_KINDS:
            raise ValueError(f"Unsupported batch event kind: {self.kind}.")
        _non_negative_integer("producer_unix_ns", self.producer_unix_ns)
        _non_negative_integer("producer_monotonic_ns", self.producer_monotonic_ns)
        _non_negative_integer("ingest_unix_ns", self.ingest_unix_ns)
        if not isinstance(self.payload, dict):
            raise ValueError("payload must be an object.")
        try:
            json.dumps(self.payload, allow_nan=False, separators=(",", ":"))
        except (TypeError, ValueError) as exc:
            raise ValueError("payload must contain finite JSON values.") from exc

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": BATCH_EVENT_SCHEMA_VERSION,
            "event_id": str(self.event_id),
            "batch_uuid": str(self.batch_uuid),
            "controller_session_uuid": str(self.controller_session_uuid),
            "stream_id": str(self.stream_id),
            "sequence": self.sequence,
            "kind": self.kind,
            "producer_unix_ns": self.producer_unix_ns,
            "producer_monotonic_ns": self.producer_monotonic_ns,
            "ingest_unix_ns": self.ingest_unix_ns,
            "payload": self.payload,
        }

    def encode(self) -> bytes:
        return json.dumps(
            self.to_dict(),
            allow_nan=False,
            separators=(",", ":"),
        ).encode("utf-8")

    @classmethod
    def from_dict(cls, value: object) -> "BatchEvent":
        expected = {
            "schema_version",
            "event_id",
            "batch_uuid",
            "controller_session_uuid",
            "stream_id",
            "sequence",
            "kind",
            "producer_unix_ns",
            "producer_monotonic_ns",
            "ingest_unix_ns",
            "payload",
        }
        if not isinstance(value, dict) or set(value) != expected:
            raise ValueError("Batch event contains unknown or missing fields.")
        if value["schema_version"] != BATCH_EVENT_SCHEMA_VERSION:
            raise ValueError("Unsupported batch event schema version.")
        try:
            return cls(
                event_id=uuid.UUID(str(value["event_id"])),
                batch_uuid=uuid.UUID(str(value["batch_uuid"])),
                controller_session_uuid=uuid.UUID(str(value["controller_session_uuid"])),
                stream_id=uuid.UUID(str(value["stream_id"])),
                sequence=value["sequence"],
                kind=value["kind"],
                producer_unix_ns=value["producer_unix_ns"],
                producer_monotonic_ns=value["producer_monotonic_ns"],
                ingest_unix_ns=value["ingest_unix_ns"],
                payload=value["payload"],
            )
        except (AttributeError, TypeError, ValueError) as exc:
            raise ValueError(f"Invalid batch event: {exc}") from exc

    @classmethod
    def decode(cls, payload: bytes) -> "BatchEvent":
        if not isinstance(payload, bytes):
            raise ValueError("Batch event payload must be bytes.")
        try:
            value = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("Batch event must be valid UTF-8 JSON.") from exc
        return cls.from_dict(value)


class BatchEventStream:
    def __init__(
        self,
        batch_uuid: uuid.UUID,
        controller_session_uuid: uuid.UUID,
        *,
        next_sequence: int = 0,
    ) -> None:
        self.batch_uuid = batch_uuid
        self.controller_session_uuid = controller_session_uuid
        self.stream_id = batch_event_stream_id(batch_uuid, controller_session_uuid)
        self.next_sequence = _non_negative_integer("next_sequence", next_sequence)

    def event(
        self,
        kind: str,
        payload: dict[str, Any] | None = None,
        *,
        producer_unix_ns: int | None = None,
        producer_monotonic_ns: int | None = None,
        ingest_unix_ns: int | None = None,
    ) -> BatchEvent:
        event = BatchEvent(
            event_id=uuid.uuid4(),
            batch_uuid=self.batch_uuid,
            controller_session_uuid=self.controller_session_uuid,
            stream_id=self.stream_id,
            sequence=self.next_sequence,
            kind=kind,
            producer_unix_ns=time.time_ns() if producer_unix_ns is None else producer_unix_ns,
            producer_monotonic_ns=(
                time.monotonic_ns() if producer_monotonic_ns is None else producer_monotonic_ns
            ),
            ingest_unix_ns=time.time_ns() if ingest_unix_ns is None else ingest_unix_ns,
            payload={} if payload is None else payload,
        )
        self.next_sequence += 1
        return event


@dataclass(frozen=True)
class BatchEventIssue:
    code: str
    message: str
    stream_id: uuid.UUID | None = None
    controller_session_uuid: uuid.UUID | None = None


@dataclass(frozen=True)
class BatchEventTimeline:
    events: tuple[BatchEvent, ...]
    complete: bool
    issues: tuple[BatchEventIssue, ...]
    resource_present: bool = True


def decode_batch_event_journal(payload: bytes) -> BatchEventTimeline:
    if not isinstance(payload, bytes):
        raise ValueError("Batch event journal payload must be bytes.")
    issues: list[BatchEventIssue] = []
    complete = True
    valid_payload = payload
    if payload and not payload.endswith(b"\n"):
        complete = False
        issues.append(BatchEventIssue("truncated_tail", "Batch event journal ends with an incomplete record."))
        last_newline = payload.rfind(b"\n")
        valid_payload = b"" if last_newline < 0 else payload[: last_newline + 1]

    events: list[BatchEvent] = []
    for line_number, line in enumerate(valid_payload.splitlines(), start=1):
        if not line:
            raise ValueError(f"Batch event journal contains an empty record on line {line_number}.")
        try:
            event = BatchEvent.decode(line)
        except ValueError as exc:
            raise ValueError(f"Invalid batch event journal line {line_number}: {exc}") from exc
        events.append(event)

    event_ids: dict[uuid.UUID, BatchEvent] = {}
    stream_events: dict[uuid.UUID, list[BatchEvent]] = {}
    batch_uuids: set[uuid.UUID] = set()
    for event in events:
        existing = event_ids.get(event.event_id)
        if existing is not None:
            if existing != event:
                raise ValueError(f"Batch event ID {event.event_id} has conflicting records.")
            continue
        event_ids[event.event_id] = event
        batch_uuids.add(event.batch_uuid)
        stream_events.setdefault(event.stream_id, []).append(event)
    if len(batch_uuids) > 1:
        raise ValueError("Batch event journal contains multiple batch UUIDs.")

    for stream_id, items in stream_events.items():
        session_uuid = items[0].controller_session_uuid
        if any(event.controller_session_uuid != session_uuid for event in items):
            raise ValueError(f"Batch event stream {stream_id} contains multiple controller sessions.")
        sequences = [event.sequence for event in items]
        expected_sequences = list(range(len(items)))
        if sequences != expected_sequences:
            complete = False
            issues.append(
                BatchEventIssue(
                    "sequence_gap",
                    f"Batch event stream {stream_id} has sequences {sequences}, expected {expected_sequences}.",
                    stream_id,
                    session_uuid,
                )
            )
        starts = sum(event.kind == STREAM_START_KIND for event in items)
        ends = sum(event.kind == STREAM_END_KIND for event in items)
        if starts != 1:
            complete = False
            issues.append(
                BatchEventIssue(
                    "stream_start",
                    f"Batch event stream {stream_id} has {starts} start records.",
                    stream_id,
                    session_uuid,
                )
            )
        if ends != 1:
            complete = False
            issues.append(
                BatchEventIssue(
                    "stream_end",
                    f"Batch event stream {stream_id} has {ends} end records.",
                    stream_id,
                    session_uuid,
                )
            )

    return BatchEventTimeline(tuple(event_ids.values()), complete, tuple(issues))