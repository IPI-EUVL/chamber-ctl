from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from typing import Any

from chamber_ctl.data.batch_analysis import ConfidenceLevel, EvidenceProvenance
from chamber_ctl.data.batch_events import (
    CONTROLLER_ACTION_KIND,
    CONTROLLER_PHASE_KIND,
    COORDINATOR_ASSESSMENT_KIND,
    STREAM_END_KIND,
    STREAM_START_KIND,
    BatchEvent,
    BatchEventTimeline,
)


BATCH_TIME_ACCOUNTING_SCHEMA_VERSION = 1


def _required_text(name: str, value: object, *, maximum: int = 256) -> str:
    if not isinstance(value, str) or not value or value != value.strip() or len(value) > maximum:
        raise ValueError(f"{name} must be non-empty trimmed text of at most {maximum} characters.")
    return value


def _optional_text(name: str, value: object, *, maximum: int = 256) -> str | None:
    if value is None:
        return None
    return _required_text(name, value, maximum=maximum)


def _non_negative_integer(name: str, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer.")
    return value


def _optional_non_negative_integer(name: str, value: object) -> int | None:
    if value is None:
        return None
    return _non_negative_integer(name, value)


def _optional_uuid(name: str, value: object) -> uuid.UUID | None:
    if value is None:
        return None
    if not isinstance(value, uuid.UUID):
        raise ValueError(f"{name} must be a UUID when present.")
    return value


def _json_object(name: str, value: object) -> dict[str, Any]:
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise ValueError(f"{name} must be a JSON object with string keys.")
    try:
        encoded = json.dumps(value, allow_nan=False, separators=(",", ":"), sort_keys=True)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must contain finite JSON values.") from exc
    return json.loads(encoded)


@dataclass(frozen=True)
class BatchTimeAccountingIssue:
    code: str
    message: str
    stream_id: uuid.UUID | None = None
    controller_session_uuid: uuid.UUID | None = None
    event_id: uuid.UUID | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "code", _required_text("Issue code", self.code, maximum=128))
        object.__setattr__(
            self,
            "message",
            _required_text("Issue message", self.message, maximum=2048),
        )
        for name in ("stream_id", "controller_session_uuid", "event_id"):
            _optional_uuid(name, getattr(self, name))

    def to_dict(self) -> dict[str, object]:
        return {
            "code": self.code,
            "message": self.message,
            "stream_id": None if self.stream_id is None else str(self.stream_id),
            "controller_session_uuid": (
                None
                if self.controller_session_uuid is None
                else str(self.controller_session_uuid)
            ),
            "event_id": None if self.event_id is None else str(self.event_id),
        }

    @classmethod
    def from_dict(cls, value: object) -> "BatchTimeAccountingIssue":
        expected = {
            "code",
            "message",
            "stream_id",
            "controller_session_uuid",
            "event_id",
        }
        if not isinstance(value, dict) or set(value) != expected:
            raise ValueError("Batch time-accounting issue contains unknown or missing fields.")
        return cls(
            code=value["code"],
            message=value["message"],
            stream_id=None if value["stream_id"] is None else uuid.UUID(str(value["stream_id"])),
            controller_session_uuid=(
                None
                if value["controller_session_uuid"] is None
                else uuid.UUID(str(value["controller_session_uuid"]))
            ),
            event_id=None if value["event_id"] is None else uuid.UUID(str(value["event_id"])),
        )


@dataclass(frozen=True)
class BatchPhaseInterval:
    batch_uuid: uuid.UUID
    controller_session_uuid: uuid.UUID
    stream_id: uuid.UUID
    phase: str
    start_event_id: uuid.UUID
    end_event_id: uuid.UUID
    start_sequence: int
    end_sequence: int
    start_unix_ns: int
    end_unix_ns: int
    start_monotonic_ns: int
    end_monotonic_ns: int
    duration_ns: int
    assessment_event_id: uuid.UUID | None
    decision_kind: str | None
    reason_code: str | None
    blocking_component: str | None
    run_uuid: uuid.UUID | None
    sample: int | None
    confidence: ConfidenceLevel = ConfidenceLevel.HIGH
    provenance: EvidenceProvenance = EvidenceProvenance.RECONSTRUCTED

    def __post_init__(self) -> None:
        for name in (
            "batch_uuid",
            "controller_session_uuid",
            "stream_id",
            "start_event_id",
            "end_event_id",
        ):
            if not isinstance(getattr(self, name), uuid.UUID):
                raise ValueError(f"{name} must be a UUID.")
        object.__setattr__(self, "phase", _required_text("Phase", self.phase, maximum=128))
        for name in (
            "start_sequence",
            "end_sequence",
            "start_unix_ns",
            "end_unix_ns",
            "start_monotonic_ns",
            "end_monotonic_ns",
            "duration_ns",
        ):
            _non_negative_integer(name, getattr(self, name))
        if self.end_sequence <= self.start_sequence:
            raise ValueError("Phase interval end sequence must follow its start sequence.")
        if self.end_monotonic_ns < self.start_monotonic_ns:
            raise ValueError("Phase interval monotonic time cannot regress.")
        if self.duration_ns != self.end_monotonic_ns - self.start_monotonic_ns:
            raise ValueError("Phase interval duration must equal its monotonic endpoint delta.")
        _optional_uuid("assessment_event_id", self.assessment_event_id)
        object.__setattr__(
            self,
            "decision_kind",
            _optional_text("Decision kind", self.decision_kind, maximum=128),
        )
        object.__setattr__(
            self,
            "reason_code",
            _optional_text("Reason code", self.reason_code, maximum=128),
        )
        object.__setattr__(
            self,
            "blocking_component",
            _optional_text("Blocking component", self.blocking_component, maximum=128),
        )
        _optional_uuid("run_uuid", self.run_uuid)
        object.__setattr__(
            self,
            "sample",
            _optional_non_negative_integer("sample", self.sample),
        )
        try:
            confidence = ConfidenceLevel(self.confidence)
            provenance = EvidenceProvenance(self.provenance)
        except (TypeError, ValueError) as exc:
            raise ValueError("Phase interval has unsupported evidence metadata.") from exc
        if confidence is not ConfidenceLevel.HIGH or provenance is not EvidenceProvenance.RECONSTRUCTED:
            raise ValueError("Phase intervals must be HIGH-confidence reconstructed evidence.")
        object.__setattr__(self, "confidence", confidence)
        object.__setattr__(self, "provenance", provenance)

    def to_dict(self) -> dict[str, object]:
        return {
            "batch_uuid": str(self.batch_uuid),
            "controller_session_uuid": str(self.controller_session_uuid),
            "stream_id": str(self.stream_id),
            "phase": self.phase,
            "start_event_id": str(self.start_event_id),
            "end_event_id": str(self.end_event_id),
            "start_sequence": self.start_sequence,
            "end_sequence": self.end_sequence,
            "start_unix_ns": self.start_unix_ns,
            "end_unix_ns": self.end_unix_ns,
            "start_monotonic_ns": self.start_monotonic_ns,
            "end_monotonic_ns": self.end_monotonic_ns,
            "duration_ns": self.duration_ns,
            "assessment_event_id": (
                None if self.assessment_event_id is None else str(self.assessment_event_id)
            ),
            "decision_kind": self.decision_kind,
            "reason_code": self.reason_code,
            "blocking_component": self.blocking_component,
            "run_uuid": None if self.run_uuid is None else str(self.run_uuid),
            "sample": self.sample,
            "confidence": self.confidence.value,
            "provenance": self.provenance.value,
        }

    @classmethod
    def from_dict(cls, value: object) -> "BatchPhaseInterval":
        expected = {
            "batch_uuid",
            "controller_session_uuid",
            "stream_id",
            "phase",
            "start_event_id",
            "end_event_id",
            "start_sequence",
            "end_sequence",
            "start_unix_ns",
            "end_unix_ns",
            "start_monotonic_ns",
            "end_monotonic_ns",
            "duration_ns",
            "assessment_event_id",
            "decision_kind",
            "reason_code",
            "blocking_component",
            "run_uuid",
            "sample",
            "confidence",
            "provenance",
        }
        if not isinstance(value, dict) or set(value) != expected:
            raise ValueError("Batch phase interval contains unknown or missing fields.")
        return cls(
            batch_uuid=uuid.UUID(str(value["batch_uuid"])),
            controller_session_uuid=uuid.UUID(str(value["controller_session_uuid"])),
            stream_id=uuid.UUID(str(value["stream_id"])),
            phase=value["phase"],
            start_event_id=uuid.UUID(str(value["start_event_id"])),
            end_event_id=uuid.UUID(str(value["end_event_id"])),
            start_sequence=value["start_sequence"],
            end_sequence=value["end_sequence"],
            start_unix_ns=value["start_unix_ns"],
            end_unix_ns=value["end_unix_ns"],
            start_monotonic_ns=value["start_monotonic_ns"],
            end_monotonic_ns=value["end_monotonic_ns"],
            duration_ns=value["duration_ns"],
            assessment_event_id=(
                None
                if value["assessment_event_id"] is None
                else uuid.UUID(str(value["assessment_event_id"]))
            ),
            decision_kind=value["decision_kind"],
            reason_code=value["reason_code"],
            blocking_component=value["blocking_component"],
            run_uuid=None if value["run_uuid"] is None else uuid.UUID(str(value["run_uuid"])),
            sample=value["sample"],
            confidence=value["confidence"],
            provenance=value["provenance"],
        )


@dataclass(frozen=True)
class BatchIntervention:
    batch_uuid: uuid.UUID
    controller_session_uuid: uuid.UUID
    stream_id: uuid.UUID
    event_id: uuid.UUID
    sequence: int
    producer_unix_ns: int
    producer_monotonic_ns: int
    action: str
    stage: str
    detail: dict[str, Any]
    confidence: ConfidenceLevel = ConfidenceLevel.HIGH
    provenance: EvidenceProvenance = EvidenceProvenance.OBSERVED

    def __post_init__(self) -> None:
        for name in ("batch_uuid", "controller_session_uuid", "stream_id", "event_id"):
            if not isinstance(getattr(self, name), uuid.UUID):
                raise ValueError(f"{name} must be a UUID.")
        for name in ("sequence", "producer_unix_ns", "producer_monotonic_ns"):
            _non_negative_integer(name, getattr(self, name))
        object.__setattr__(self, "action", _required_text("Action", self.action, maximum=128))
        object.__setattr__(self, "stage", _required_text("Action stage", self.stage, maximum=128))
        object.__setattr__(self, "detail", _json_object("Action detail", self.detail))
        try:
            confidence = ConfidenceLevel(self.confidence)
            provenance = EvidenceProvenance(self.provenance)
        except (TypeError, ValueError) as exc:
            raise ValueError("Intervention has unsupported evidence metadata.") from exc
        if confidence is not ConfidenceLevel.HIGH or provenance is not EvidenceProvenance.OBSERVED:
            raise ValueError("Interventions must be HIGH-confidence observed evidence.")
        object.__setattr__(self, "confidence", confidence)
        object.__setattr__(self, "provenance", provenance)

    def to_dict(self) -> dict[str, object]:
        return {
            "batch_uuid": str(self.batch_uuid),
            "controller_session_uuid": str(self.controller_session_uuid),
            "stream_id": str(self.stream_id),
            "event_id": str(self.event_id),
            "sequence": self.sequence,
            "producer_unix_ns": self.producer_unix_ns,
            "producer_monotonic_ns": self.producer_monotonic_ns,
            "action": self.action,
            "stage": self.stage,
            "detail": _json_object("Action detail", self.detail),
            "confidence": self.confidence.value,
            "provenance": self.provenance.value,
        }

    @classmethod
    def from_dict(cls, value: object) -> "BatchIntervention":
        expected = {
            "batch_uuid",
            "controller_session_uuid",
            "stream_id",
            "event_id",
            "sequence",
            "producer_unix_ns",
            "producer_monotonic_ns",
            "action",
            "stage",
            "detail",
            "confidence",
            "provenance",
        }
        if not isinstance(value, dict) or set(value) != expected:
            raise ValueError("Batch intervention contains unknown or missing fields.")
        return cls(
            batch_uuid=uuid.UUID(str(value["batch_uuid"])),
            controller_session_uuid=uuid.UUID(str(value["controller_session_uuid"])),
            stream_id=uuid.UUID(str(value["stream_id"])),
            event_id=uuid.UUID(str(value["event_id"])),
            sequence=value["sequence"],
            producer_unix_ns=value["producer_unix_ns"],
            producer_monotonic_ns=value["producer_monotonic_ns"],
            action=value["action"],
            stage=value["stage"],
            detail=value["detail"],
            confidence=value["confidence"],
            provenance=value["provenance"],
        )


@dataclass(frozen=True)
class BatchRecoveryGap:
    batch_uuid: uuid.UUID
    previous_controller_session_uuid: uuid.UUID
    next_controller_session_uuid: uuid.UUID
    previous_stream_id: uuid.UUID
    next_stream_id: uuid.UUID
    previous_event_id: uuid.UUID
    next_event_id: uuid.UUID
    previous_unix_ns: int
    next_unix_ns: int
    lower_bound_ns: int
    upper_bound_ns: int | None
    confidence: ConfidenceLevel
    provenance: EvidenceProvenance | None

    def __post_init__(self) -> None:
        for name in (
            "batch_uuid",
            "previous_controller_session_uuid",
            "next_controller_session_uuid",
            "previous_stream_id",
            "next_stream_id",
            "previous_event_id",
            "next_event_id",
        ):
            if not isinstance(getattr(self, name), uuid.UUID):
                raise ValueError(f"{name} must be a UUID.")
        for name in ("previous_unix_ns", "next_unix_ns", "lower_bound_ns"):
            _non_negative_integer(name, getattr(self, name))
        upper_bound_ns = _optional_non_negative_integer("upper_bound_ns", self.upper_bound_ns)
        object.__setattr__(self, "upper_bound_ns", upper_bound_ns)
        if self.lower_bound_ns != 0:
            raise ValueError("Recovery gaps must use a conservative zero lower bound.")
        if upper_bound_ns is not None and upper_bound_ns < self.lower_bound_ns:
            raise ValueError("Recovery gap upper bound cannot be below its lower bound.")
        try:
            confidence = ConfidenceLevel(self.confidence)
            provenance = None if self.provenance is None else EvidenceProvenance(self.provenance)
        except (TypeError, ValueError) as exc:
            raise ValueError("Recovery gap has unsupported evidence metadata.") from exc
        if upper_bound_ns is None:
            if confidence is not ConfidenceLevel.UNAVAILABLE or provenance is not None:
                raise ValueError("Unbounded recovery gaps must use UNAVAILABLE confidence.")
        elif confidence is not ConfidenceLevel.MEDIUM or provenance is not EvidenceProvenance.RECONSTRUCTED:
            raise ValueError("Bounded recovery gaps must be MEDIUM-confidence reconstructed evidence.")
        object.__setattr__(self, "confidence", confidence)
        object.__setattr__(self, "provenance", provenance)

    def to_dict(self) -> dict[str, object]:
        return {
            "batch_uuid": str(self.batch_uuid),
            "previous_controller_session_uuid": str(self.previous_controller_session_uuid),
            "next_controller_session_uuid": str(self.next_controller_session_uuid),
            "previous_stream_id": str(self.previous_stream_id),
            "next_stream_id": str(self.next_stream_id),
            "previous_event_id": str(self.previous_event_id),
            "next_event_id": str(self.next_event_id),
            "previous_unix_ns": self.previous_unix_ns,
            "next_unix_ns": self.next_unix_ns,
            "lower_bound_ns": self.lower_bound_ns,
            "upper_bound_ns": self.upper_bound_ns,
            "confidence": self.confidence.value,
            "provenance": None if self.provenance is None else self.provenance.value,
        }

    @classmethod
    def from_dict(cls, value: object) -> "BatchRecoveryGap":
        expected = {
            "batch_uuid",
            "previous_controller_session_uuid",
            "next_controller_session_uuid",
            "previous_stream_id",
            "next_stream_id",
            "previous_event_id",
            "next_event_id",
            "previous_unix_ns",
            "next_unix_ns",
            "lower_bound_ns",
            "upper_bound_ns",
            "confidence",
            "provenance",
        }
        if not isinstance(value, dict) or set(value) != expected:
            raise ValueError("Batch recovery gap contains unknown or missing fields.")
        return cls(
            batch_uuid=uuid.UUID(str(value["batch_uuid"])),
            previous_controller_session_uuid=uuid.UUID(
                str(value["previous_controller_session_uuid"])
            ),
            next_controller_session_uuid=uuid.UUID(str(value["next_controller_session_uuid"])),
            previous_stream_id=uuid.UUID(str(value["previous_stream_id"])),
            next_stream_id=uuid.UUID(str(value["next_stream_id"])),
            previous_event_id=uuid.UUID(str(value["previous_event_id"])),
            next_event_id=uuid.UUID(str(value["next_event_id"])),
            previous_unix_ns=value["previous_unix_ns"],
            next_unix_ns=value["next_unix_ns"],
            lower_bound_ns=value["lower_bound_ns"],
            upper_bound_ns=value["upper_bound_ns"],
            confidence=value["confidence"],
            provenance=value["provenance"],
        )


@dataclass(frozen=True)
class BatchControllerSessionInterval:
    batch_uuid: uuid.UUID
    controller_session_uuid: uuid.UUID
    stream_id: uuid.UUID
    start_event_id: uuid.UUID
    end_event_id: uuid.UUID
    start_sequence: int
    end_sequence: int
    start_unix_ns: int
    end_unix_ns: int
    start_monotonic_ns: int
    end_monotonic_ns: int
    duration_ns: int
    outcome: str | None
    confidence: ConfidenceLevel = ConfidenceLevel.HIGH
    provenance: EvidenceProvenance = EvidenceProvenance.RECONSTRUCTED

    def __post_init__(self) -> None:
        for name in (
            "batch_uuid",
            "controller_session_uuid",
            "stream_id",
            "start_event_id",
            "end_event_id",
        ):
            if not isinstance(getattr(self, name), uuid.UUID):
                raise ValueError(f"{name} must be a UUID.")
        for name in (
            "start_sequence",
            "end_sequence",
            "start_unix_ns",
            "end_unix_ns",
            "start_monotonic_ns",
            "end_monotonic_ns",
            "duration_ns",
        ):
            _non_negative_integer(name, getattr(self, name))
        if self.end_sequence <= self.start_sequence:
            raise ValueError("Controller-session end sequence must follow its start sequence.")
        if self.end_monotonic_ns < self.start_monotonic_ns:
            raise ValueError("Controller-session monotonic time cannot regress.")
        if self.duration_ns != self.end_monotonic_ns - self.start_monotonic_ns:
            raise ValueError("Controller-session duration must equal its monotonic endpoint delta.")
        object.__setattr__(self, "outcome", _optional_text("Stream outcome", self.outcome, maximum=128))
        try:
            confidence = ConfidenceLevel(self.confidence)
            provenance = EvidenceProvenance(self.provenance)
        except (TypeError, ValueError) as exc:
            raise ValueError("Controller-session interval has unsupported evidence metadata.") from exc
        if confidence is not ConfidenceLevel.HIGH or provenance is not EvidenceProvenance.RECONSTRUCTED:
            raise ValueError(
                "Controller-session intervals must be HIGH-confidence reconstructed evidence."
            )
        object.__setattr__(self, "confidence", confidence)
        object.__setattr__(self, "provenance", provenance)

    def to_dict(self) -> dict[str, object]:
        return {
            "batch_uuid": str(self.batch_uuid),
            "controller_session_uuid": str(self.controller_session_uuid),
            "stream_id": str(self.stream_id),
            "start_event_id": str(self.start_event_id),
            "end_event_id": str(self.end_event_id),
            "start_sequence": self.start_sequence,
            "end_sequence": self.end_sequence,
            "start_unix_ns": self.start_unix_ns,
            "end_unix_ns": self.end_unix_ns,
            "start_monotonic_ns": self.start_monotonic_ns,
            "end_monotonic_ns": self.end_monotonic_ns,
            "duration_ns": self.duration_ns,
            "outcome": self.outcome,
            "confidence": self.confidence.value,
            "provenance": self.provenance.value,
        }

    @classmethod
    def from_dict(cls, value: object) -> "BatchControllerSessionInterval":
        expected = {
            "batch_uuid",
            "controller_session_uuid",
            "stream_id",
            "start_event_id",
            "end_event_id",
            "start_sequence",
            "end_sequence",
            "start_unix_ns",
            "end_unix_ns",
            "start_monotonic_ns",
            "end_monotonic_ns",
            "duration_ns",
            "outcome",
            "confidence",
            "provenance",
        }
        if not isinstance(value, dict) or set(value) != expected:
            raise ValueError("Controller-session interval contains unknown or missing fields.")
        return cls(
            batch_uuid=uuid.UUID(str(value["batch_uuid"])),
            controller_session_uuid=uuid.UUID(str(value["controller_session_uuid"])),
            stream_id=uuid.UUID(str(value["stream_id"])),
            start_event_id=uuid.UUID(str(value["start_event_id"])),
            end_event_id=uuid.UUID(str(value["end_event_id"])),
            start_sequence=value["start_sequence"],
            end_sequence=value["end_sequence"],
            start_unix_ns=value["start_unix_ns"],
            end_unix_ns=value["end_unix_ns"],
            start_monotonic_ns=value["start_monotonic_ns"],
            end_monotonic_ns=value["end_monotonic_ns"],
            duration_ns=value["duration_ns"],
            outcome=value["outcome"],
            confidence=value["confidence"],
            provenance=value["provenance"],
        )


@dataclass(frozen=True)
class BatchTimeAccounting:
    batch_uuid: uuid.UUID | None
    resource_present: bool
    source_event_count: int
    source_stream_count: int
    source_complete: bool
    complete: bool
    session_intervals: tuple[BatchControllerSessionInterval, ...]
    phase_intervals: tuple[BatchPhaseInterval, ...]
    interventions: tuple[BatchIntervention, ...]
    recovery_gaps: tuple[BatchRecoveryGap, ...]
    issues: tuple[BatchTimeAccountingIssue, ...]

    def __post_init__(self) -> None:
        _optional_uuid("batch_uuid", self.batch_uuid)
        if not isinstance(self.resource_present, bool):
            raise ValueError("resource_present must be boolean.")
        if not isinstance(self.source_complete, bool) or not isinstance(self.complete, bool):
            raise ValueError("Time-accounting completeness fields must be boolean.")
        _non_negative_integer("source_event_count", self.source_event_count)
        _non_negative_integer("source_stream_count", self.source_stream_count)
        for name, expected_type in (
            ("session_intervals", BatchControllerSessionInterval),
            ("phase_intervals", BatchPhaseInterval),
            ("interventions", BatchIntervention),
            ("recovery_gaps", BatchRecoveryGap),
            ("issues", BatchTimeAccountingIssue),
        ):
            values = tuple(getattr(self, name))
            if any(not isinstance(value, expected_type) for value in values):
                raise ValueError(f"{name} contains an unsupported value.")
            object.__setattr__(self, name, values)
        evidence = (
            *self.session_intervals,
            *self.phase_intervals,
            *self.interventions,
            *self.recovery_gaps,
        )
        if self.batch_uuid is None:
            if evidence:
                raise ValueError("Time accounting without a batch UUID cannot contain evidence.")
        elif any(item.batch_uuid != self.batch_uuid for item in evidence):
            raise ValueError("Time-accounting evidence contains a different batch UUID.")
        if self.complete and (not self.source_complete or self.issues):
            raise ValueError("Complete time accounting cannot contain source gaps or issues.")

    @property
    def observed_phase_duration_ns(self) -> int:
        return sum(interval.duration_ns for interval in self.phase_intervals)

    @property
    def observed_controller_duration_ns(self) -> int:
        return sum(interval.duration_ns for interval in self.session_intervals)

    @property
    def elapsed_lower_bound_ns(self) -> int:
        return self.observed_controller_duration_ns + sum(
            gap.lower_bound_ns for gap in self.recovery_gaps
        )

    @property
    def elapsed_upper_bound_ns(self) -> int | None:
        if any(gap.upper_bound_ns is None for gap in self.recovery_gaps):
            return None
        return self.observed_controller_duration_ns + sum(
            gap.upper_bound_ns for gap in self.recovery_gaps if gap.upper_bound_ns is not None
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": BATCH_TIME_ACCOUNTING_SCHEMA_VERSION,
            "batch_uuid": None if self.batch_uuid is None else str(self.batch_uuid),
            "resource_present": self.resource_present,
            "source_event_count": self.source_event_count,
            "source_stream_count": self.source_stream_count,
            "source_complete": self.source_complete,
            "complete": self.complete,
            "observed_controller_duration_ns": self.observed_controller_duration_ns,
            "observed_phase_duration_ns": self.observed_phase_duration_ns,
            "elapsed_lower_bound_ns": self.elapsed_lower_bound_ns,
            "elapsed_upper_bound_ns": self.elapsed_upper_bound_ns,
            "session_intervals": [interval.to_dict() for interval in self.session_intervals],
            "phase_intervals": [interval.to_dict() for interval in self.phase_intervals],
            "interventions": [intervention.to_dict() for intervention in self.interventions],
            "recovery_gaps": [gap.to_dict() for gap in self.recovery_gaps],
            "issues": [issue.to_dict() for issue in self.issues],
        }

    @classmethod
    def from_dict(cls, value: object) -> "BatchTimeAccounting":
        expected = {
            "schema_version",
            "batch_uuid",
            "resource_present",
            "source_event_count",
            "source_stream_count",
            "source_complete",
            "complete",
            "observed_controller_duration_ns",
            "observed_phase_duration_ns",
            "elapsed_lower_bound_ns",
            "elapsed_upper_bound_ns",
            "session_intervals",
            "phase_intervals",
            "interventions",
            "recovery_gaps",
            "issues",
        }
        if not isinstance(value, dict) or set(value) != expected:
            raise ValueError("Batch time accounting contains unknown or missing fields.")
        if value["schema_version"] != BATCH_TIME_ACCOUNTING_SCHEMA_VERSION:
            raise ValueError("Unsupported batch time-accounting schema version.")
        result = cls(
            batch_uuid=None if value["batch_uuid"] is None else uuid.UUID(str(value["batch_uuid"])),
            resource_present=value["resource_present"],
            source_event_count=value["source_event_count"],
            source_stream_count=value["source_stream_count"],
            source_complete=value["source_complete"],
            complete=value["complete"],
            session_intervals=tuple(
                BatchControllerSessionInterval.from_dict(item)
                for item in value["session_intervals"]
            ),
            phase_intervals=tuple(
                BatchPhaseInterval.from_dict(item) for item in value["phase_intervals"]
            ),
            interventions=tuple(
                BatchIntervention.from_dict(item) for item in value["interventions"]
            ),
            recovery_gaps=tuple(BatchRecoveryGap.from_dict(item) for item in value["recovery_gaps"]),
            issues=tuple(BatchTimeAccountingIssue.from_dict(item) for item in value["issues"]),
        )
        if value["observed_phase_duration_ns"] != result.observed_phase_duration_ns:
            raise ValueError("Batch time-accounting duration total is inconsistent.")
        if value["observed_controller_duration_ns"] != result.observed_controller_duration_ns:
            raise ValueError("Batch time-accounting controller duration total is inconsistent.")
        if value["elapsed_lower_bound_ns"] != result.elapsed_lower_bound_ns:
            raise ValueError("Batch time-accounting elapsed lower bound is inconsistent.")
        if value["elapsed_upper_bound_ns"] != result.elapsed_upper_bound_ns:
            raise ValueError("Batch time-accounting elapsed upper bound is inconsistent.")
        return result


@dataclass(frozen=True)
class _AssessmentSnapshot:
    event_id: uuid.UUID
    decision_kind: str
    reason_code: str
    blocking_component: str | None
    run_uuid: uuid.UUID | None
    sample: int | None


@dataclass(frozen=True)
class _ActivePhase:
    event: BatchEvent
    phase: str
    assessment: _AssessmentSnapshot | None


def _assessment_snapshot(event: BatchEvent) -> _AssessmentSnapshot:
    decision = event.payload.get("decision")
    if not isinstance(decision, dict):
        raise ValueError("assessment decision must be an object")
    decision_kind = _required_text("Decision kind", decision.get("kind"), maximum=128)
    reason_code = _required_text("Reason code", decision.get("reason_code"), maximum=128)
    blocking_component = _optional_text(
        "Blocking component",
        decision.get("blocking_component"),
        maximum=128,
    )
    raw_run_uuid = decision.get("run_uuid")
    try:
        run_uuid = None if raw_run_uuid is None else uuid.UUID(str(raw_run_uuid))
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValueError("assessment run_uuid must be a UUID when present") from exc
    sample = _optional_non_negative_integer("assessment sample", decision.get("sample"))
    return _AssessmentSnapshot(
        event.event_id,
        decision_kind,
        reason_code,
        blocking_component,
        run_uuid,
        sample,
    )


def _phase_name(event: BatchEvent) -> tuple[str, str | None]:
    phase = _required_text("Phase", event.payload.get("phase"), maximum=128)
    previous_phase = _optional_text(
        "Previous phase",
        event.payload.get("previous_phase"),
        maximum=128,
    )
    return phase, previous_phase


def _close_phase(
    active: _ActivePhase,
    end_event: BatchEvent,
) -> BatchPhaseInterval:
    assessment = active.assessment
    return BatchPhaseInterval(
        batch_uuid=active.event.batch_uuid,
        controller_session_uuid=active.event.controller_session_uuid,
        stream_id=active.event.stream_id,
        phase=active.phase,
        start_event_id=active.event.event_id,
        end_event_id=end_event.event_id,
        start_sequence=active.event.sequence,
        end_sequence=end_event.sequence,
        start_unix_ns=active.event.producer_unix_ns,
        end_unix_ns=end_event.producer_unix_ns,
        start_monotonic_ns=active.event.producer_monotonic_ns,
        end_monotonic_ns=end_event.producer_monotonic_ns,
        duration_ns=end_event.producer_monotonic_ns - active.event.producer_monotonic_ns,
        assessment_event_id=None if assessment is None else assessment.event_id,
        decision_kind=None if assessment is None else assessment.decision_kind,
        reason_code=None if assessment is None else assessment.reason_code,
        blocking_component=None if assessment is None else assessment.blocking_component,
        run_uuid=None if assessment is None else assessment.run_uuid,
        sample=None if assessment is None else assessment.sample,
    )


def _issue(
    code: str,
    message: str,
    event: BatchEvent | None = None,
) -> BatchTimeAccountingIssue:
    return BatchTimeAccountingIssue(
        code,
        message,
        None if event is None else event.stream_id,
        None if event is None else event.controller_session_uuid,
        None if event is None else event.event_id,
    )


def reduce_batch_time_accounting(timeline: BatchEventTimeline) -> BatchTimeAccounting:
    if not isinstance(timeline, BatchEventTimeline):
        raise ValueError("Batch time accounting requires a BatchEventTimeline.")
    batch_uuids = {event.batch_uuid for event in timeline.events}
    if len(batch_uuids) > 1:
        raise ValueError("Batch time accounting cannot combine multiple batch UUIDs.")
    batch_uuid = next(iter(batch_uuids), None)
    issues = [
        BatchTimeAccountingIssue(
            item.code,
            item.message,
            item.stream_id,
            item.controller_session_uuid,
        )
        for item in timeline.issues
    ]
    if not timeline.resource_present:
        issues.append(_issue("resource_missing", "The batch event journal is not present."))
    elif not timeline.events:
        issues.append(_issue("empty_timeline", "The batch event journal contains no events."))

    indexed_streams: dict[uuid.UUID, list[tuple[int, BatchEvent]]] = {}
    for index, event in enumerate(timeline.events):
        indexed_streams.setdefault(event.stream_id, []).append((index, event))
    stream_groups = sorted(indexed_streams.values(), key=lambda items: items[0][0])

    intervals: list[BatchPhaseInterval] = []
    session_intervals: list[BatchControllerSessionInterval] = []
    interventions: list[BatchIntervention] = []
    session_boundaries: list[tuple[BatchEvent, BatchEvent]] = []
    for indexed_events in stream_groups:
        journal_events = [event for _, event in indexed_events]
        stream_events = [
            event for _, event in sorted(indexed_events, key=lambda item: (item[1].sequence, item[0]))
        ]
        if journal_events != stream_events:
            issues.append(
                _issue(
                    "event_order",
                    "Batch event records are not in stream sequence order.",
                    stream_events[0],
                )
            )
        sequences = [event.sequence for event in stream_events]
        if sequences != list(range(len(stream_events))) and not any(
            item.code == "sequence_gap" and item.stream_id == stream_events[0].stream_id
            for item in issues
        ):
            issues.append(
                _issue(
                    "sequence_gap",
                    f"Batch event stream has sequences {sequences}, expected {list(range(len(stream_events)))}.",
                    stream_events[0],
                )
            )

        latest_assessment: _AssessmentSnapshot | None = None
        active: _ActivePhase | None = None
        stream_start: BatchEvent | None = None
        saw_phase = False
        stream_ended = False
        for position, event in enumerate(stream_events):
            if stream_ended:
                issues.append(
                    _issue(
                        "event_after_stream_end",
                        "A batch event appears after stream.end.",
                        event,
                    )
                )
                continue
            if event.kind == STREAM_START_KIND:
                if position != 0:
                    issues.append(
                        _issue(
                            "stream_start_order",
                            "stream.start is not the first event in its controller session.",
                            event,
                        )
                    )
                if stream_start is not None:
                    issues.append(
                        _issue(
                            "duplicate_stream_start",
                            "Controller session contains more than one stream.start event.",
                            event,
                        )
                    )
                else:
                    stream_start = event
                continue
            if event.kind == COORDINATOR_ASSESSMENT_KIND:
                try:
                    latest_assessment = _assessment_snapshot(event)
                except ValueError as exc:
                    latest_assessment = None
                    issues.append(_issue("invalid_assessment", str(exc), event))
                continue
            if event.kind == CONTROLLER_ACTION_KIND:
                try:
                    action = _required_text("Action", event.payload.get("action"), maximum=128)
                    stage = _required_text("Action stage", event.payload.get("stage"), maximum=128)
                    detail = {
                        key: value
                        for key, value in event.payload.items()
                        if key not in {"action", "stage"}
                    }
                    interventions.append(
                        BatchIntervention(
                            event.batch_uuid,
                            event.controller_session_uuid,
                            event.stream_id,
                            event.event_id,
                            event.sequence,
                            event.producer_unix_ns,
                            event.producer_monotonic_ns,
                            action,
                            stage,
                            detail,
                        )
                    )
                except ValueError as exc:
                    issues.append(_issue("invalid_action", str(exc), event))
                continue
            if event.kind == CONTROLLER_PHASE_KIND:
                try:
                    phase, previous_phase = _phase_name(event)
                except ValueError as exc:
                    issues.append(_issue("invalid_phase", str(exc), event))
                    continue
                saw_phase = True
                if active is not None:
                    if previous_phase is not None and previous_phase != active.phase:
                        issues.append(
                            _issue(
                                "phase_discontinuity",
                                f"Phase transition claims previous phase {previous_phase!r}, "
                                f"but the active phase is {active.phase!r}.",
                                event,
                            )
                        )
                    try:
                        intervals.append(_close_phase(active, event))
                    except ValueError as exc:
                        issues.append(_issue("monotonic_clock_regression", str(exc), event))
                active = _ActivePhase(event, phase, latest_assessment)
                continue
            if event.kind == STREAM_END_KIND:
                if active is not None:
                    try:
                        intervals.append(_close_phase(active, event))
                    except ValueError as exc:
                        issues.append(_issue("monotonic_clock_regression", str(exc), event))
                active = None
                if stream_start is None:
                    issues.append(
                        _issue(
                            "missing_stream_start",
                            "Controller session cannot be timed because stream.start is missing.",
                            event,
                        )
                    )
                else:
                    try:
                        session_interval = BatchControllerSessionInterval(
                            event.batch_uuid,
                            event.controller_session_uuid,
                            event.stream_id,
                            stream_start.event_id,
                            event.event_id,
                            stream_start.sequence,
                            event.sequence,
                            stream_start.producer_unix_ns,
                            event.producer_unix_ns,
                            stream_start.producer_monotonic_ns,
                            event.producer_monotonic_ns,
                            event.producer_monotonic_ns - stream_start.producer_monotonic_ns,
                            _optional_text(
                                "Stream outcome",
                                event.payload.get("outcome"),
                                maximum=128,
                            ),
                        )
                    except ValueError as exc:
                        issues.append(_issue("session_clock_regression", str(exc), event))
                    else:
                        session_intervals.append(session_interval)
                        session_boundaries.append((stream_start, event))
                stream_ended = True

        if not saw_phase:
            issues.append(
                _issue(
                    "missing_phase",
                    "Controller session contains no controller.phase events.",
                    stream_events[0],
                )
            )
        if active is not None:
            issues.append(
                _issue(
                    "open_phase_interval",
                    f"Phase {active.phase!r} has no following phase or stream.end boundary.",
                    active.event,
                )
            )

    recovery_gaps: list[BatchRecoveryGap] = []
    if batch_uuid is not None:
        for previous_boundary, next_boundary in zip(session_boundaries, session_boundaries[1:]):
            previous_event = previous_boundary[1]
            next_event = next_boundary[0]
            if next_event.producer_unix_ns >= previous_event.producer_unix_ns:
                upper_bound_ns = next_event.producer_unix_ns - previous_event.producer_unix_ns
                confidence = ConfidenceLevel.MEDIUM
                provenance: EvidenceProvenance | None = EvidenceProvenance.RECONSTRUCTED
            else:
                upper_bound_ns = None
                confidence = ConfidenceLevel.UNAVAILABLE
                provenance = None
                issues.append(
                    _issue(
                        "wall_clock_regression",
                        "Wall-clock time regressed across controller sessions; recovery upper bound is unavailable.",
                        next_event,
                    )
                )
            recovery_gaps.append(
                BatchRecoveryGap(
                    batch_uuid,
                    previous_event.controller_session_uuid,
                    next_event.controller_session_uuid,
                    previous_event.stream_id,
                    next_event.stream_id,
                    previous_event.event_id,
                    next_event.event_id,
                    previous_event.producer_unix_ns,
                    next_event.producer_unix_ns,
                    0,
                    upper_bound_ns,
                    confidence,
                    provenance,
                )
            )

    return BatchTimeAccounting(
        batch_uuid=batch_uuid,
        resource_present=timeline.resource_present,
        source_event_count=len(timeline.events),
        source_stream_count=len(stream_groups),
        source_complete=timeline.complete,
        complete=timeline.complete and not issues,
        session_intervals=tuple(session_intervals),
        phase_intervals=tuple(intervals),
        interventions=tuple(interventions),
        recovery_gaps=tuple(recovery_gaps),
        issues=tuple(issues),
    )