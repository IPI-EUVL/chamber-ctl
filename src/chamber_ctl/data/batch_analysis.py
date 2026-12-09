from __future__ import annotations

import json
import math
from dataclasses import dataclass
from enum import Enum
from typing import Any, Generic, TypeVar


EVIDENCE_VALUE_SCHEMA_VERSION = 1
_SHA256_LENGTH = 64
_ValueT = TypeVar("_ValueT")


class ConfidenceLevel(str, Enum):
    HIGH = "HIGH"
    MEDIUM = "MEDIUM"
    LOW = "LOW"
    UNAVAILABLE = "UNAVAILABLE"


class EvidenceProvenance(str, Enum):
    OBSERVED = "observed"
    RECONSTRUCTED = "reconstructed"
    LEGACY_INFERRED = "legacy_inferred"


class CoverageStatus(str, Enum):
    COMPLETE = "complete"
    PARTIAL = "partial"
    UNKNOWN = "unknown"


_CONFIDENCE_RANK = {
    ConfidenceLevel.UNAVAILABLE: 0,
    ConfidenceLevel.LOW: 1,
    ConfidenceLevel.MEDIUM: 2,
    ConfidenceLevel.HIGH: 3,
}


def _required_text(name: str, value: object, *, maximum: int) -> str:
    if not isinstance(value, str) or not value or value != value.strip() or len(value) > maximum:
        raise ValueError(f"{name} must be non-empty trimmed text of at most {maximum} characters.")
    return value


def _optional_non_negative_integer(name: str, value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer when present.")
    return value


def _optional_finite(name: str, value: object) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        raise ValueError(f"{name} must be finite when present.")
    return float(value)


def _sha256(name: str, value: object) -> str | None:
    if value is None:
        return None
    if (
        not isinstance(value, str)
        or len(value) != _SHA256_LENGTH
        or any(character not in "0123456789abcdef" for character in value)
    ):
        raise ValueError(f"{name} must be a lowercase SHA-256 digest when present.")
    return value


@dataclass(frozen=True)
class EvidenceSourceReference:
    kind: str
    reference: str
    content_sha256: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "kind", _required_text("Evidence source kind", self.kind, maximum=128))
        object.__setattr__(
            self,
            "reference",
            _required_text("Evidence source reference", self.reference, maximum=2048),
        )
        object.__setattr__(
            self,
            "content_sha256",
            _sha256("Evidence source content_sha256", self.content_sha256),
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "reference": self.reference,
            "content_sha256": self.content_sha256,
        }

    @classmethod
    def from_dict(cls, value: object) -> "EvidenceSourceReference":
        expected = {"kind", "reference", "content_sha256"}
        if not isinstance(value, dict) or set(value) != expected:
            raise ValueError("Evidence source reference contains unknown or missing fields.")
        return cls(value["kind"], value["reference"], value["content_sha256"])


@dataclass(frozen=True)
class QualityIssue:
    code: str
    message: str
    source: EvidenceSourceReference | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "code", _required_text("Quality issue code", self.code, maximum=128))
        object.__setattr__(
            self,
            "message",
            _required_text("Quality issue message", self.message, maximum=2048),
        )
        if self.source is not None and not isinstance(self.source, EvidenceSourceReference):
            raise ValueError("Quality issue source must be an evidence source reference when present.")

    def to_dict(self) -> dict[str, object]:
        return {
            "code": self.code,
            "message": self.message,
            "source": None if self.source is None else self.source.to_dict(),
        }

    @classmethod
    def from_dict(cls, value: object) -> "QualityIssue":
        expected = {"code", "message", "source"}
        if not isinstance(value, dict) or set(value) != expected:
            raise ValueError("Quality issue contains unknown or missing fields.")
        return cls(
            code=value["code"],
            message=value["message"],
            source=(
                None
                if value["source"] is None
                else EvidenceSourceReference.from_dict(value["source"])
            ),
        )


@dataclass(frozen=True)
class EvidenceCoverage:
    status: CoverageStatus
    observed_count: int | None = None
    expected_count: int | None = None
    start_unix_ns: int | None = None
    end_unix_ns: int | None = None

    def __post_init__(self) -> None:
        try:
            object.__setattr__(self, "status", CoverageStatus(self.status))
        except (TypeError, ValueError) as exc:
            raise ValueError("Evidence coverage has an unsupported status.") from exc
        object.__setattr__(
            self,
            "observed_count",
            _optional_non_negative_integer("observed_count", self.observed_count),
        )
        object.__setattr__(
            self,
            "expected_count",
            _optional_non_negative_integer("expected_count", self.expected_count),
        )
        object.__setattr__(
            self,
            "start_unix_ns",
            _optional_non_negative_integer("start_unix_ns", self.start_unix_ns),
        )
        object.__setattr__(
            self,
            "end_unix_ns",
            _optional_non_negative_integer("end_unix_ns", self.end_unix_ns),
        )
        if (self.start_unix_ns is None) != (self.end_unix_ns is None):
            raise ValueError("Evidence coverage start and end timestamps must be provided together.")
        if (
            self.start_unix_ns is not None
            and self.end_unix_ns is not None
            and self.end_unix_ns < self.start_unix_ns
        ):
            raise ValueError("Evidence coverage end timestamp cannot precede its start timestamp.")
        if (
            self.status is CoverageStatus.COMPLETE
            and self.observed_count is not None
            and self.expected_count is not None
            and self.observed_count != self.expected_count
        ):
            raise ValueError("Complete evidence coverage must have equal observed and expected counts.")

    def to_dict(self) -> dict[str, object]:
        return {
            "status": self.status.value,
            "observed_count": self.observed_count,
            "expected_count": self.expected_count,
            "start_unix_ns": self.start_unix_ns,
            "end_unix_ns": self.end_unix_ns,
        }

    @classmethod
    def from_dict(cls, value: object) -> "EvidenceCoverage":
        expected = {"status", "observed_count", "expected_count", "start_unix_ns", "end_unix_ns"}
        if not isinstance(value, dict) or set(value) != expected:
            raise ValueError("Evidence coverage contains unknown or missing fields.")
        return cls(
            status=value["status"],
            observed_count=value["observed_count"],
            expected_count=value["expected_count"],
            start_unix_ns=value["start_unix_ns"],
            end_unix_ns=value["end_unix_ns"],
        )


def _issue_sort_key(issue: QualityIssue) -> tuple[str, str, str, str, str]:
    source = issue.source
    return (
        issue.code,
        issue.message,
        "" if source is None else source.kind,
        "" if source is None else source.reference,
        "" if source is None or source.content_sha256 is None else source.content_sha256,
    )


def _source_sort_key(source: EvidenceSourceReference) -> tuple[str, str, str]:
    return (source.kind, source.reference, source.content_sha256 or "")


@dataclass(frozen=True)
class EvidenceValue(Generic[_ValueT]):
    value: _ValueT | None
    confidence: ConfidenceLevel
    provenance: EvidenceProvenance | None
    sources: tuple[EvidenceSourceReference, ...]
    issues: tuple[QualityIssue, ...] = ()
    coverage: EvidenceCoverage | None = None
    lower_bound: float | None = None
    upper_bound: float | None = None
    units: str | None = None

    def __post_init__(self) -> None:
        try:
            confidence = ConfidenceLevel(self.confidence)
        except (TypeError, ValueError) as exc:
            raise ValueError("Evidence value has an unsupported confidence level.") from exc
        object.__setattr__(self, "confidence", confidence)
        if self.provenance is not None:
            try:
                object.__setattr__(self, "provenance", EvidenceProvenance(self.provenance))
            except (TypeError, ValueError) as exc:
                raise ValueError("Evidence value has unsupported provenance.") from exc
        sources = tuple(self.sources)
        if any(not isinstance(source, EvidenceSourceReference) for source in sources):
            raise ValueError("Evidence value sources must be evidence source references.")
        object.__setattr__(self, "sources", tuple(sorted(set(sources), key=_source_sort_key)))
        issues = tuple(self.issues)
        if any(not isinstance(issue, QualityIssue) for issue in issues):
            raise ValueError("Evidence value issues must be quality issues.")
        object.__setattr__(self, "issues", tuple(sorted(set(issues), key=_issue_sort_key)))
        if self.coverage is not None and not isinstance(self.coverage, EvidenceCoverage):
            raise ValueError("Evidence value coverage must be EvidenceCoverage when present.")
        lower_bound = _optional_finite("lower_bound", self.lower_bound)
        upper_bound = _optional_finite("upper_bound", self.upper_bound)
        object.__setattr__(self, "lower_bound", lower_bound)
        object.__setattr__(self, "upper_bound", upper_bound)
        if lower_bound is not None and upper_bound is not None and lower_bound > upper_bound:
            raise ValueError("Evidence value lower_bound cannot exceed upper_bound.")
        if self.units is not None:
            object.__setattr__(self, "units", _required_text("Evidence value units", self.units, maximum=128))

        if confidence is ConfidenceLevel.UNAVAILABLE:
            if self.value is not None:
                raise ValueError("Unavailable evidence must have a null value.")
            if self.provenance is not None:
                raise ValueError("Unavailable evidence cannot claim provenance.")
            if lower_bound is not None or upper_bound is not None:
                raise ValueError("Unavailable evidence cannot claim numeric bounds.")
            if not issues:
                raise ValueError("Unavailable evidence must include a quality issue.")
        else:
            if self.value is None:
                raise ValueError("Available evidence must have a value.")
            if self.provenance is None:
                raise ValueError("Available evidence must include provenance.")
            if not sources:
                raise ValueError("Available evidence must include at least one source reference.")
            if self.provenance is EvidenceProvenance.LEGACY_INFERRED and confidence not in (
                ConfidenceLevel.LOW,
                ConfidenceLevel.UNAVAILABLE,
            ):
                raise ValueError("Legacy-inferred evidence cannot exceed LOW confidence.")
            try:
                json.dumps(self.value, allow_nan=False, separators=(",", ":"))
            except (TypeError, ValueError) as exc:
                raise ValueError("Evidence value must contain finite JSON data.") from exc
            if lower_bound is not None or upper_bound is not None:
                if isinstance(self.value, bool) or not isinstance(self.value, (int, float)):
                    raise ValueError("Only numeric evidence values may have bounds.")
                numeric_value = float(self.value)
                if not math.isfinite(numeric_value):
                    raise ValueError("Evidence value must be finite when bounds are present.")
                if lower_bound is not None and numeric_value < lower_bound:
                    raise ValueError("Evidence value cannot be below its lower_bound.")
                if upper_bound is not None and numeric_value > upper_bound:
                    raise ValueError("Evidence value cannot exceed its upper_bound.")

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": EVIDENCE_VALUE_SCHEMA_VERSION,
            "value": self.value,
            "confidence": self.confidence.value,
            "provenance": None if self.provenance is None else self.provenance.value,
            "sources": [source.to_dict() for source in self.sources],
            "issues": [issue.to_dict() for issue in self.issues],
            "coverage": None if self.coverage is None else self.coverage.to_dict(),
            "lower_bound": self.lower_bound,
            "upper_bound": self.upper_bound,
            "units": self.units,
        }

    @classmethod
    def from_dict(cls, value: object) -> "EvidenceValue[Any]":
        expected = {
            "schema_version",
            "value",
            "confidence",
            "provenance",
            "sources",
            "issues",
            "coverage",
            "lower_bound",
            "upper_bound",
            "units",
        }
        if not isinstance(value, dict) or set(value) != expected:
            raise ValueError("Evidence value contains unknown or missing fields.")
        if value["schema_version"] != EVIDENCE_VALUE_SCHEMA_VERSION:
            raise ValueError("Evidence value has an unsupported schema version.")
        sources = value["sources"]
        issues = value["issues"]
        if not isinstance(sources, list) or not isinstance(issues, list):
            raise ValueError("Evidence value sources and issues must be lists.")
        return cls(
            value=value["value"],
            confidence=value["confidence"],
            provenance=(
                None
                if value["provenance"] is None
                else value["provenance"]
            ),
            sources=tuple(EvidenceSourceReference.from_dict(source) for source in sources),
            issues=tuple(QualityIssue.from_dict(issue) for issue in issues),
            coverage=(
                None
                if value["coverage"] is None
                else EvidenceCoverage.from_dict(value["coverage"])
            ),
            lower_bound=value["lower_bound"],
            upper_bound=value["upper_bound"],
            units=value["units"],
        )


def weakest_confidence(*levels: ConfidenceLevel) -> ConfidenceLevel:
    if not levels:
        raise ValueError("At least one confidence level is required.")
    normalized: list[ConfidenceLevel] = []
    for level in levels:
        try:
            normalized.append(ConfidenceLevel(level))
        except (TypeError, ValueError) as exc:
            raise ValueError("Unsupported confidence level.") from exc
    return min(normalized, key=_CONFIDENCE_RANK.__getitem__)


def evidence_confidence(*values: EvidenceValue[Any]) -> ConfidenceLevel:
    if not values or any(not isinstance(value, EvidenceValue) for value in values):
        raise ValueError("Evidence confidence requires at least one evidence value.")
    return weakest_confidence(*(value.confidence for value in values))


def cap_confidence(level: ConfidenceLevel, maximum: ConfidenceLevel) -> ConfidenceLevel:
    try:
        normalized_level = ConfidenceLevel(level)
        normalized_maximum = ConfidenceLevel(maximum)
    except (TypeError, ValueError) as exc:
        raise ValueError("Unsupported confidence level.") from exc
    return min((normalized_level, normalized_maximum), key=_CONFIDENCE_RANK.__getitem__)