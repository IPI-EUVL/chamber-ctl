from __future__ import annotations

import hashlib
import json
import math
import uuid
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Callable

from ipi_ecs.db.db_library import Library
from ipi_ecs.db.registry import is_registry_artifact
from ipi_ecs.subsystems.experiment_controller import RunState
from ipi_ecs.subsystems.run_events import (
    RUN_EVENT_RESOURCE,
    RUN_EVENT_RESOURCE_TYPE,
    load_run_event_timeline,
)

from chamber_ctl.data.batch_analysis import (
    ConfidenceLevel,
    EvidenceProvenance,
    EvidenceSourceReference,
    EvidenceValue,
    QualityIssue,
)
from chamber_ctl.data.calibration import CalibrationProfile
from chamber_ctl.data.capture_cadence_graph import (
    CAPTURE_CADENCE_GRAPH_RESOURCE,
    CAPTURE_CADENCE_GRAPH_RESOURCE_TYPE,
    read_capture_cadence_graph_path,
)
from chamber_ctl.data.dose_analysis import (
    ANALYSIS_RESOURCE_TYPE,
    CALIBRATION_PROVENANCE_RESOURCE,
    CAPTURE_SESSION_RESOURCE,
    CAPTURE_SESSION_RESOURCE_TYPE,
    CAPTURE_TIMELINE_RESOURCE,
    CAPTURE_TIMELINE_RESOURCE_TYPE,
    HDF5_SNAPSHOT_RESOURCE_TYPE,
    load_capture_timeline,
)
from chamber_ctl.data.exposure_graph import (
    EXPOSURE_GRAPH_RESOURCE,
    EXPOSURE_GRAPH_RESOURCE_TYPE,
    read_exposure_graph_path,
)
from chamber_ctl.data.observer_analysis import (
    OBSERVER_ANALYSIS_RESOURCE_TYPE,
    OBSERVER_GRAPH_RESOURCE_TYPE,
)
from chamber_ctl.data.observer_artifacts import (
    OBSERVER_CAPTURE_RESOURCE_TYPE,
    OBSERVER_CONTEXT_RESOURCE_TYPE,
)
from chamber_ctl.data.registry_repair import infer_resource_type


RUN_CAPABILITY_INVENTORY_SCHEMA_VERSION = 1
_KNOWN_DISK_RESOURCE_TYPES = {
    RUN_EVENT_RESOURCE: RUN_EVENT_RESOURCE_TYPE,
    CALIBRATION_PROVENANCE_RESOURCE: "euv_calibration_profile",
    CAPTURE_SESSION_RESOURCE: CAPTURE_SESSION_RESOURCE_TYPE,
    CAPTURE_TIMELINE_RESOURCE: CAPTURE_TIMELINE_RESOURCE_TYPE,
    EXPOSURE_GRAPH_RESOURCE: EXPOSURE_GRAPH_RESOURCE_TYPE,
    CAPTURE_CADENCE_GRAPH_RESOURCE: CAPTURE_CADENCE_GRAPH_RESOURCE_TYPE,
}


class CapabilityState(str, Enum):
    MISSING = "missing"
    UNREGISTERED = "unregistered"
    REGISTRY_ONLY = "registry_only"
    TYPE_MISMATCH = "type_mismatch"
    PRESENT = "present"
    VALID = "valid"
    INCOMPLETE = "incomplete"
    INVALID = "invalid"
    PARTIAL = "partial"


def _required_text(name: str, value: object, *, maximum: int = 256) -> str:
    if not isinstance(value, str) or not value or value != value.strip() or len(value) > maximum:
        raise ValueError(f"{name} must be non-empty trimmed text of at most {maximum} characters.")
    return value


def _resource_inventory(value: object) -> tuple[tuple[str, str], ...]:
    items = tuple(value)
    normalized = []
    for item in items:
        if not isinstance(item, (tuple, list)) or len(item) != 2:
            raise ValueError("Resource inventory entries must contain a filename and type.")
        filename = _required_text("Resource filename", item[0], maximum=512)
        if Path(filename).name != filename:
            raise ValueError("Resource inventory filenames must be local names.")
        resource_type = _required_text("Resource type", item[1], maximum=256)
        normalized.append((filename, resource_type))
    if len({name for name, _resource_type in normalized}) != len(normalized):
        raise ValueError("Resource inventory filenames must be unique.")
    return tuple(sorted(normalized, key=lambda item: (item[0].casefold(), item[0], item[1])))


@dataclass(frozen=True)
class CapabilityObservation:
    name: str
    state: CapabilityState
    resources: tuple[str, ...]
    details: dict[str, Any]
    sources: tuple[EvidenceSourceReference, ...]
    issues: tuple[QualityIssue, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "name", _required_text("Capability name", self.name, maximum=128))
        try:
            object.__setattr__(self, "state", CapabilityState(self.state))
        except (TypeError, ValueError) as exc:
            raise ValueError("Capability observation has an unsupported state.") from exc
        resources = tuple(self.resources)
        if any(not isinstance(name, str) or not name or Path(name).name != name for name in resources):
            raise ValueError("Capability resource names must be non-empty local filenames.")
        object.__setattr__(self, "resources", tuple(sorted(set(resources), key=lambda item: (item.casefold(), item))))
        if not isinstance(self.details, dict):
            raise ValueError("Capability details must be an object.")
        try:
            json.dumps(self.details, allow_nan=False, sort_keys=True, separators=(",", ":"))
        except (TypeError, ValueError) as exc:
            raise ValueError("Capability details must contain finite JSON data.") from exc
        sources = tuple(self.sources)
        if any(not isinstance(source, EvidenceSourceReference) for source in sources):
            raise ValueError("Capability sources must be evidence source references.")
        object.__setattr__(
            self,
            "sources",
            tuple(sorted(set(sources), key=lambda source: (source.kind, source.reference))),
        )
        issues = tuple(self.issues)
        if any(not isinstance(issue, QualityIssue) for issue in issues):
            raise ValueError("Capability issues must be quality issues.")
        object.__setattr__(self, "issues", tuple(sorted(set(issues), key=lambda issue: (issue.code, issue.message))))

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "state": self.state.value,
            "resources": list(self.resources),
            "details": self.details,
            "sources": [source.to_dict() for source in self.sources],
            "issues": [issue.to_dict() for issue in self.issues],
        }

    @classmethod
    def from_dict(cls, value: object) -> "CapabilityObservation":
        expected = {"name", "state", "resources", "details", "sources", "issues"}
        if not isinstance(value, dict) or set(value) != expected:
            raise ValueError("Capability observation contains unknown or missing fields.")
        if not isinstance(value["resources"], list):
            raise ValueError("Capability observation resources must be a list.")
        if not isinstance(value["sources"], list) or not isinstance(value["issues"], list):
            raise ValueError("Capability observation sources and issues must be lists.")
        return cls(
            name=value["name"],
            state=value["state"],
            resources=tuple(value["resources"]),
            details=value["details"],
            sources=tuple(EvidenceSourceReference.from_dict(source) for source in value["sources"]),
            issues=tuple(QualityIssue.from_dict(issue) for issue in value["issues"]),
        )


@dataclass(frozen=True)
class RunCapabilityInventory:
    run_id: uuid.UUID
    entry_id: uuid.UUID
    folder_name: str
    entry_created_unix_seconds: int
    registry_available: bool
    batch_membership: EvidenceValue[str]
    registered_resources: tuple[tuple[str, str], ...]
    disk_resources: tuple[tuple[str, str], ...]
    unregistered_resources: tuple[tuple[str, str], ...]
    registry_only_resources: tuple[tuple[str, str], ...]
    capabilities: tuple[CapabilityObservation, ...]
    issues: tuple[QualityIssue, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.run_id, uuid.UUID) or not isinstance(self.entry_id, uuid.UUID):
            raise ValueError("Run capability inventory IDs must be UUIDs.")
        if not isinstance(self.folder_name, str) or not self.folder_name or Path(self.folder_name).name != self.folder_name:
            raise ValueError("Run capability inventory folder must be a local name.")
        if (
            isinstance(self.entry_created_unix_seconds, bool)
            or not isinstance(self.entry_created_unix_seconds, int)
            or self.entry_created_unix_seconds < 0
        ):
            raise ValueError("Run capability inventory creation time must be a non-negative integer.")
        if not isinstance(self.registry_available, bool):
            raise ValueError("Run capability inventory registry availability must be boolean.")
        if not isinstance(self.batch_membership, EvidenceValue):
            raise ValueError("Run batch membership must be an evidence value.")
        for field_name in (
            "registered_resources",
            "disk_resources",
            "unregistered_resources",
            "registry_only_resources",
        ):
            object.__setattr__(self, field_name, _resource_inventory(getattr(self, field_name)))
        capabilities = tuple(self.capabilities)
        if any(not isinstance(capability, CapabilityObservation) for capability in capabilities):
            raise ValueError("Run capabilities must be capability observations.")
        if len({capability.name for capability in capabilities}) != len(capabilities):
            raise ValueError("Run capability names must be unique.")
        object.__setattr__(self, "capabilities", tuple(sorted(capabilities, key=lambda item: item.name)))
        issues = tuple(self.issues)
        if any(not isinstance(issue, QualityIssue) for issue in issues):
            raise ValueError("Run inventory issues must be quality issues.")
        object.__setattr__(self, "issues", tuple(sorted(set(issues), key=lambda issue: (issue.code, issue.message))))

    def capability(self, name: str) -> CapabilityObservation:
        for capability in self.capabilities:
            if capability.name == name:
                return capability
        raise KeyError(name)

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": RUN_CAPABILITY_INVENTORY_SCHEMA_VERSION,
            "run_id": str(self.run_id),
            "entry_id": str(self.entry_id),
            "folder_name": self.folder_name,
            "entry_created_unix_seconds": self.entry_created_unix_seconds,
            "registry_available": self.registry_available,
            "batch_membership": self.batch_membership.to_dict(),
            "registered_resources": [list(item) for item in self.registered_resources],
            "disk_resources": [list(item) for item in self.disk_resources],
            "unregistered_resources": [list(item) for item in self.unregistered_resources],
            "registry_only_resources": [list(item) for item in self.registry_only_resources],
            "capabilities": [capability.to_dict() for capability in self.capabilities],
            "issues": [issue.to_dict() for issue in self.issues],
        }

    @classmethod
    def from_dict(cls, value: object) -> "RunCapabilityInventory":
        expected = {
            "schema_version",
            "run_id",
            "entry_id",
            "folder_name",
            "entry_created_unix_seconds",
            "registry_available",
            "batch_membership",
            "registered_resources",
            "disk_resources",
            "unregistered_resources",
            "registry_only_resources",
            "capabilities",
            "issues",
        }
        if not isinstance(value, dict) or set(value) != expected:
            raise ValueError("Run capability inventory contains unknown or missing fields.")
        if value["schema_version"] != RUN_CAPABILITY_INVENTORY_SCHEMA_VERSION:
            raise ValueError("Run capability inventory has an unsupported schema version.")
        for field_name in (
            "registered_resources",
            "disk_resources",
            "unregistered_resources",
            "registry_only_resources",
            "capabilities",
            "issues",
        ):
            if not isinstance(value[field_name], list):
                raise ValueError(f"Run capability inventory {field_name} must be a list.")
        return cls(
            run_id=uuid.UUID(str(value["run_id"])),
            entry_id=uuid.UUID(str(value["entry_id"])),
            folder_name=value["folder_name"],
            entry_created_unix_seconds=value["entry_created_unix_seconds"],
            registry_available=value["registry_available"],
            batch_membership=EvidenceValue.from_dict(value["batch_membership"]),
            registered_resources=tuple(tuple(item) for item in value["registered_resources"]),
            disk_resources=tuple(tuple(item) for item in value["disk_resources"]),
            unregistered_resources=tuple(tuple(item) for item in value["unregistered_resources"]),
            registry_only_resources=tuple(tuple(item) for item in value["registry_only_resources"]),
            capabilities=tuple(CapabilityObservation.from_dict(item) for item in value["capabilities"]),
            issues=tuple(QualityIssue.from_dict(item) for item in value["issues"]),
        )


@dataclass(frozen=True)
class _ValidationResult:
    state: CapabilityState
    details: dict[str, Any]
    issues: tuple[QualityIssue, ...] = ()


def _entry_folder(data_path: str | Path, folder_name: str) -> Path:
    root = Path(data_path).resolve()
    folder = (root / folder_name).resolve()
    if folder != root and root not in folder.parents:
        raise ValueError(f"Entry folder is outside the data path: {folder_name}")
    if not folder.is_dir():
        raise FileNotFoundError(f"Entry folder does not exist: {folder}")
    return folder


def _discover_disk_resources(folder: Path) -> dict[str, str]:
    return {
        path.name: _KNOWN_DISK_RESOURCE_TYPES.get(path.name, infer_resource_type(path.name))
        for path in sorted(folder.iterdir(), key=lambda item: (item.name.casefold(), item.name))
        if path.is_file() and not is_registry_artifact(path.name)
    }


def _content_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as resource:
        for chunk in iter(lambda: resource.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _source(
    entry_id: uuid.UUID,
    filename: str,
    *,
    folder: Path | None = None,
    kind: str = "run_resource",
) -> EvidenceSourceReference:
    path = None if folder is None else folder / filename
    content_sha256 = _content_sha256(path) if path is not None and path.is_file() else None
    return EvidenceSourceReference(kind, f"{entry_id}/{filename}", content_sha256)


def _json_object(entry, filename: str, resource_type: str) -> dict[str, Any]:
    with entry.resource(filename, resource_type, "r") as resource:
        value = json.load(resource)
    if not isinstance(value, dict):
        raise ValueError(f"Resource {filename} must contain a JSON object.")
    return value


def _validate_run_state(entry, run_id: uuid.UUID) -> _ValidationResult:
    with entry.resource("run.json", "run_state", "r") as resource:
        state = RunState.decode(resource.read())
    if state.get_uuid() != run_id:
        raise ValueError("Run state UUID does not match the indexed run UUID.")
    if state.get_type() != "exposure":
        raise ValueError("Run state is not an exposure.")
    return _ValidationResult(
        CapabilityState.VALID,
        {"experiment_type": state.get_type(), "config_keys": sorted(state.get_settings().get_keys())},
    )


def _validate_start_metadata(entry, _run_id: uuid.UUID) -> _ValidationResult:
    value = _json_object(entry, "metadata.json", "metadata")
    if "created_at" in value:
        created_at = value["created_at"]
        if isinstance(created_at, bool) or not isinstance(created_at, (int, float)) or not math.isfinite(float(created_at)):
            raise ValueError("Run start metadata created_at must be finite.")
    return _ValidationResult(CapabilityState.VALID, {"keys": sorted(value)})


def _validate_terminal_metadata(entry, _run_id: uuid.UUID) -> _ValidationResult:
    value = _json_object(entry, "end_metadata.json", "metadata")
    required = {"end_time", "end_reason", "status"}
    if not required.issubset(value):
        raise ValueError("Run terminal metadata is missing end_time, end_reason, or status.")
    if (
        isinstance(value["end_time"], bool)
        or not isinstance(value["end_time"], (int, float))
        or not math.isfinite(float(value["end_time"]))
    ):
        raise ValueError("Run terminal metadata end_time must be finite.")
    if not isinstance(value["end_reason"], str) or not isinstance(value["status"], str):
        raise ValueError("Run terminal metadata reason and status must be text.")
    return _ValidationResult(
        CapabilityState.VALID,
        {"status": value["status"], "end_time": float(value["end_time"])},
    )


def _validate_run_events(entry, run_id: uuid.UUID) -> _ValidationResult:
    timeline = load_run_event_timeline(entry)
    if any(event.run_id != run_id for event in timeline.events):
        raise ValueError("Run event journal contains events for another run.")
    stream_names = sorted({event.stream_name for event in timeline.events})
    details = {
        "event_count": len(timeline.events),
        "stream_count": len({event.stream_id for event in timeline.events}),
        "stream_names": stream_names,
        "complete": timeline.complete and bool(timeline.events),
    }
    issues = tuple(
        QualityIssue(issue.code, issue.message, _source(entry.get_uuid(), RUN_EVENT_RESOURCE))
        for issue in timeline.issues
    )
    if not timeline.events:
        issues += (
            QualityIssue(
                "empty_run_event_journal",
                "Run event journal is present but contains no events.",
                _source(entry.get_uuid(), RUN_EVENT_RESOURCE),
            ),
        )
    state = CapabilityState.VALID if timeline.complete and timeline.events else CapabilityState.INCOMPLETE
    return _ValidationResult(state, details, issues)


def _validate_calibration(entry, _run_id: uuid.UUID) -> _ValidationResult:
    value = _json_object(entry, CALIBRATION_PROVENANCE_RESOURCE, "euv_calibration_profile")
    profile = CalibrationProfile.from_dict(value)
    return _ValidationResult(
        CapabilityState.VALID,
        {
            "profile_id": str(profile.profile_id),
            "revision": profile.revision,
            "content_hash": profile.content_hash,
        },
    )


def _validate_capture_session(entry, _run_id: uuid.UUID) -> _ValidationResult:
    value = _json_object(entry, CAPTURE_SESSION_RESOURCE, CAPTURE_SESSION_RESOURCE_TYPE)
    try:
        session_id = uuid.UUID(str(value["session_id"]))
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise ValueError("Capture session provenance has an invalid session_id.") from exc
    source_kind = value.get("source_kind")
    source_id = value.get("source_id")
    if (source_kind is None) != (source_id is None):
        raise ValueError("Capture session provenance has incomplete source identity.")
    if source_kind is not None and (
        not isinstance(source_kind, str)
        or not source_kind.strip()
        or not isinstance(source_id, str)
        or not source_id.strip()
    ):
        raise ValueError("Capture session provenance source identity must be non-empty text.")
    return _ValidationResult(
        CapabilityState.VALID,
        {
            "session_id": str(session_id),
            "source_kind": source_kind,
            "source_id": source_id,
        },
    )


def _validate_capture_timeline(entry, _run_id: uuid.UUID) -> _ValidationResult:
    points = load_capture_timeline(entry)
    return _ValidationResult(
        CapabilityState.VALID,
        {"snapshot_count": len(points)},
    )


def _validate_exposure_graph(_entry, run_id: uuid.UUID, path: Path) -> _ValidationResult:
    graph = read_exposure_graph_path(path, expected_run_id=run_id)
    return _ValidationResult(
        CapabilityState.VALID,
        {
            "raw_pulse_count": graph.raw_pulse_count,
            "final_sequence": graph.final_sequence,
            "runtime_quality": graph.runtime_quality,
            "issue_count": len(graph.issues),
        },
    )


def _validate_cadence_graph(_entry, run_id: uuid.UUID, path: Path) -> _ValidationResult:
    graph = read_capture_cadence_graph_path(path, expected_run_id=run_id)
    return _ValidationResult(
        CapabilityState.VALID,
        {
            "raw_capture_count": graph.raw_capture_count,
            "inferred_lost_count": graph.inferred_lost_count,
            "ambiguous_gap_count": graph.ambiguous_gap_count,
            "quality": graph.quality.value,
            "issue_count": len(graph.issues),
        },
    )


def _single_resource_capability(
    *,
    name: str,
    filename: str,
    expected_type: str,
    entry,
    run_id: uuid.UUID,
    folder: Path,
    registry_available: bool,
    registered: dict[str, str],
    disk: dict[str, str],
    validator: Callable[[Any, uuid.UUID], _ValidationResult] | None = None,
) -> CapabilityObservation:
    entry_id = entry.get_uuid()
    registered_type = registered.get(filename) if registry_available else None
    on_disk = filename in disk
    details: dict[str, Any] = {
        "registry_available": registry_available,
        "registered": None if not registry_available else registered_type is not None,
        "on_disk": on_disk,
        "registered_type": registered_type,
        "expected_type": expected_type,
    }
    sources = [_source(entry_id, "registry.dat", folder=folder)]
    if on_disk:
        sources.append(_source(entry_id, filename, folder=folder))
    issues: list[QualityIssue] = []
    validation_result = None
    validation_failed = False
    if on_disk and validator is not None:
        try:
            validation_result = validator(entry, run_id)
        except Exception as exc:
            validation_failed = True
            issues.append(
                QualityIssue(
                    "invalid_resource",
                    f"Resource {filename} is invalid: {type(exc).__name__}: {exc}",
                    _source(entry_id, filename),
                )
            )
        else:
            details.update(validation_result.details)
            issues.extend(validation_result.issues)

    if not registry_available:
        issues.append(
            QualityIssue(
                "resource_registry_unavailable",
                f"Registration state for {filename} is unavailable because the resource registry is invalid.",
            )
        )
    elif registered_type is None and on_disk:
        issues.append(QualityIssue("unregistered_resource", f"Resource {filename} exists but is not registered."))
    elif registered_type is not None and not on_disk:
        issues.append(QualityIssue("missing_resource_file", f"Registered resource {filename} is missing on disk."))
    elif registered_type is not None and registered_type != expected_type:
        issues.append(
            QualityIssue(
                "resource_type_mismatch",
                f"Resource {filename} has type {registered_type!r}, expected {expected_type!r}.",
            )
        )

    if not on_disk:
        state = CapabilityState.REGISTRY_ONLY if registered_type is not None else CapabilityState.MISSING
    elif validation_failed:
        state = CapabilityState.INVALID
    elif validation_result is not None and validation_result.state in {
        CapabilityState.INVALID,
        CapabilityState.INCOMPLETE,
    }:
        state = validation_result.state
    elif not registry_available:
        state = CapabilityState.PARTIAL
    elif registered_type is None:
        state = CapabilityState.UNREGISTERED
    elif registered_type != expected_type:
        state = CapabilityState.TYPE_MISMATCH
    elif validation_result is not None:
        state = validation_result.state
    else:
        state = CapabilityState.PRESENT
    return CapabilityObservation(name, state, (filename,), details, tuple(sources), tuple(issues))


def _resource_group_capability(
    *,
    name: str,
    resource_type: str,
    entry_id: uuid.UUID,
    folder: Path,
    registry_available: bool,
    registered: dict[str, str],
    disk: dict[str, str],
    filename_filter: Callable[[str], bool] | None = None,
) -> CapabilityObservation:
    candidates = {
        filename
        for filename, current_type in registered.items()
        if current_type == resource_type or (filename_filter is not None and filename_filter(filename))
    } | {
        filename
        for filename, inferred_type in disk.items()
        if inferred_type == resource_type or (filename_filter is not None and filename_filter(filename))
    }
    names = tuple(sorted(candidates, key=lambda item: (item.casefold(), item)))
    registered_names = {
        filename
        for filename in names
        if registry_available and registered.get(filename) == resource_type
    }
    disk_names = {filename for filename in names if filename in disk}
    unregistered = sorted(disk_names - registered_names) if registry_available else []
    registry_only = sorted(registered_names - disk_names) if registry_available else []
    mismatched = sorted(
        filename
        for filename in names
        if registry_available and filename in registered and registered[filename] != resource_type
    )
    if not names:
        state = CapabilityState.MISSING
    elif not registry_available:
        state = CapabilityState.PRESENT
    elif len(unregistered) == len(names) and not registry_only and not mismatched:
        state = CapabilityState.UNREGISTERED
    elif len(registry_only) == len(names) and not unregistered and not mismatched:
        state = CapabilityState.REGISTRY_ONLY
    elif unregistered or registry_only or mismatched:
        state = CapabilityState.PARTIAL
    else:
        state = CapabilityState.PRESENT
    issues = []
    if not registry_available:
        issues.append(
            QualityIssue(
                "resource_registry_unavailable",
                f"Registration state for {name} is unavailable because the resource registry is invalid.",
            )
        )
    if unregistered:
        issues.append(QualityIssue("unregistered_resources", f"{len(unregistered)} {name} resource(s) are unregistered."))
    if registry_only:
        issues.append(QualityIssue("missing_resource_files", f"{len(registry_only)} registered {name} resource(s) are missing."))
    if mismatched:
        issues.append(QualityIssue("resource_type_mismatches", f"{len(mismatched)} {name} resource(s) have unexpected types."))
    sources = [_source(entry_id, "registry.dat", folder=folder)]
    sources.extend(_source(entry_id, filename) for filename in names if filename in disk)
    return CapabilityObservation(
        name,
        state,
        names,
        {
            "resource_type": resource_type,
            "registry_available": registry_available,
            "resource_count": len(names),
            "registered_count": len(registered_names),
            "disk_count": len(disk_names),
            "unregistered_count": len(unregistered),
            "registry_only_count": len(registry_only),
            "type_mismatch_count": len(mismatched),
        },
        tuple(sources),
        tuple(issues),
    )


def inspect_run_capabilities(
    data_path: str | Path,
    entry,
    *,
    expected_run_id: uuid.UUID | None = None,
) -> RunCapabilityInventory:
    root = Path(data_path).resolve()
    folder = _entry_folder(root, entry.get_foldername())
    tags = dict(entry.get_tags())
    try:
        run_id = uuid.UUID(str(tags.get("run")))
    except (TypeError, ValueError, AttributeError) as exc:
        raise ValueError("Exposure entry has no valid run UUID tag.") from exc
    if expected_run_id is not None and run_id != expected_run_id:
        raise ValueError("Exposure entry run UUID does not match the requested run.")

    issues = []
    try:
        registered = dict(entry.list_resources())
    except Exception as exc:
        registry_available = False
        registered = {}
        issues.append(
            QualityIssue(
                "invalid_resource_registry",
                f"Run resource registry is invalid: {type(exc).__name__}: {exc}",
                _source(entry.get_uuid(), "registry.dat", folder=folder),
            )
        )
    else:
        registry_available = True
    disk = _discover_disk_resources(folder)
    unregistered = (
        {name: disk[name] for name in disk.keys() - registered.keys()}
        if registry_available
        else {}
    )
    registry_only = (
        {name: registered[name] for name in registered.keys() - disk.keys()}
        if registry_available
        else {}
    )
    registry_source = _source(entry.get_uuid(), "registry.dat", folder=folder)
    issues.extend(
        QualityIssue(
            "unregistered_resource",
            f"Resource {name} exists on disk but is not registered.",
            _source(entry.get_uuid(), name, folder=folder),
        )
        for name in sorted(unregistered)
    )
    issues.extend(
        QualityIssue("missing_resource_file", f"Registered resource {name} is missing on disk.", registry_source)
        for name in sorted(registry_only)
    )

    batch_value = tags.get("batch_uuid")
    if batch_value is None:
        batch_membership = EvidenceValue(
            value=None,
            confidence=ConfidenceLevel.UNAVAILABLE,
            provenance=None,
            sources=(),
            issues=(QualityIssue("missing_batch_uuid", "Run has no authoritative batch UUID tag."),),
        )
    else:
        try:
            batch_uuid = uuid.UUID(str(batch_value))
        except (TypeError, ValueError, AttributeError):
            batch_membership = EvidenceValue(
                value=None,
                confidence=ConfidenceLevel.UNAVAILABLE,
                provenance=None,
                sources=(),
                issues=(QualityIssue("invalid_batch_uuid", "Run batch UUID tag is invalid."),),
            )
        else:
            batch_membership = EvidenceValue(
                value=str(batch_uuid),
                confidence=ConfidenceLevel.HIGH,
                provenance=EvidenceProvenance.OBSERVED,
                sources=(EvidenceSourceReference("run_tag", f"{entry.get_uuid()}#batch_uuid"),),
            )

    capabilities = [
        _single_resource_capability(
            name="run_state",
            filename="run.json",
            expected_type="run_state",
            entry=entry,
            run_id=run_id,
            folder=folder,
            registry_available=registry_available,
            registered=registered,
            disk=disk,
            validator=_validate_run_state,
        ),
        _single_resource_capability(
            name="start_metadata",
            filename="metadata.json",
            expected_type="metadata",
            entry=entry,
            run_id=run_id,
            folder=folder,
            registry_available=registry_available,
            registered=registered,
            disk=disk,
            validator=_validate_start_metadata,
        ),
        _single_resource_capability(
            name="terminal_metadata",
            filename="end_metadata.json",
            expected_type="metadata",
            entry=entry,
            run_id=run_id,
            folder=folder,
            registry_available=registry_available,
            registered=registered,
            disk=disk,
            validator=_validate_terminal_metadata,
        ),
        _single_resource_capability(
            name="run_event_journal",
            filename=RUN_EVENT_RESOURCE,
            expected_type=RUN_EVENT_RESOURCE_TYPE,
            entry=entry,
            run_id=run_id,
            folder=folder,
            registry_available=registry_available,
            registered=registered,
            disk=disk,
            validator=_validate_run_events,
        ),
        _single_resource_capability(
            name="calibration_provenance",
            filename=CALIBRATION_PROVENANCE_RESOURCE,
            expected_type="euv_calibration_profile",
            entry=entry,
            run_id=run_id,
            folder=folder,
            registry_available=registry_available,
            registered=registered,
            disk=disk,
            validator=_validate_calibration,
        ),
        _single_resource_capability(
            name="capture_session",
            filename=CAPTURE_SESSION_RESOURCE,
            expected_type=CAPTURE_SESSION_RESOURCE_TYPE,
            entry=entry,
            run_id=run_id,
            folder=folder,
            registry_available=registry_available,
            registered=registered,
            disk=disk,
            validator=_validate_capture_session,
        ),
        _single_resource_capability(
            name="capture_timeline",
            filename=CAPTURE_TIMELINE_RESOURCE,
            expected_type=CAPTURE_TIMELINE_RESOURCE_TYPE,
            entry=entry,
            run_id=run_id,
            folder=folder,
            registry_available=registry_available,
            registered=registered,
            disk=disk,
            validator=_validate_capture_timeline,
        ),
        _single_resource_capability(
            name="exposure_graph",
            filename=EXPOSURE_GRAPH_RESOURCE,
            expected_type=EXPOSURE_GRAPH_RESOURCE_TYPE,
            entry=entry,
            run_id=run_id,
            folder=folder,
            registry_available=registry_available,
            registered=registered,
            disk=disk,
            validator=lambda item, item_run_id: _validate_exposure_graph(
                item,
                item_run_id,
                folder / EXPOSURE_GRAPH_RESOURCE,
            ),
        ),
        _single_resource_capability(
            name="capture_cadence_graph",
            filename=CAPTURE_CADENCE_GRAPH_RESOURCE,
            expected_type=CAPTURE_CADENCE_GRAPH_RESOURCE_TYPE,
            entry=entry,
            run_id=run_id,
            folder=folder,
            registry_available=registry_available,
            registered=registered,
            disk=disk,
            validator=lambda item, item_run_id: _validate_cadence_graph(
                item,
                item_run_id,
                folder / CAPTURE_CADENCE_GRAPH_RESOURCE,
            ),
        ),
        _resource_group_capability(
            name="hdf5_snapshots",
            resource_type=HDF5_SNAPSHOT_RESOURCE_TYPE,
            entry_id=entry.get_uuid(),
            folder=folder,
            registry_available=registry_available,
            registered=registered,
            disk=disk,
            filename_filter=lambda filename: filename.startswith("snap_") and filename.endswith(".h5"),
        ),
        _resource_group_capability(
            name="legacy_snapshots",
            resource_type="snapshot",
            entry_id=entry.get_uuid(),
            folder=folder,
            registry_available=registry_available,
            registered=registered,
            disk=disk,
            filename_filter=lambda filename: filename.startswith("snap_") and filename.endswith(".npz"),
        ),
        _resource_group_capability(
            name="dose_analyses",
            resource_type=ANALYSIS_RESOURCE_TYPE,
            entry_id=entry.get_uuid(),
            folder=folder,
            registry_available=registry_available,
            registered=registered,
            disk=disk,
        ),
        _resource_group_capability(
            name="observer_captures",
            resource_type=OBSERVER_CAPTURE_RESOURCE_TYPE,
            entry_id=entry.get_uuid(),
            folder=folder,
            registry_available=registry_available,
            registered=registered,
            disk=disk,
        ),
        _resource_group_capability(
            name="observer_contexts",
            resource_type=OBSERVER_CONTEXT_RESOURCE_TYPE,
            entry_id=entry.get_uuid(),
            folder=folder,
            registry_available=registry_available,
            registered=registered,
            disk=disk,
        ),
        _resource_group_capability(
            name="observer_analyses",
            resource_type=OBSERVER_ANALYSIS_RESOURCE_TYPE,
            entry_id=entry.get_uuid(),
            folder=folder,
            registry_available=registry_available,
            registered=registered,
            disk=disk,
        ),
        _resource_group_capability(
            name="observer_graphs",
            resource_type=OBSERVER_GRAPH_RESOURCE_TYPE,
            entry_id=entry.get_uuid(),
            folder=folder,
            registry_available=registry_available,
            registered=registered,
            disk=disk,
        ),
    ]
    return RunCapabilityInventory(
        run_id=run_id,
        entry_id=entry.get_uuid(),
        folder_name=entry.get_foldername(),
        entry_created_unix_seconds=int(entry.get_timestamp()),
        registry_available=registry_available,
        batch_membership=batch_membership,
        registered_resources=tuple(registered.items()),
        disk_resources=tuple(disk.items()),
        unregistered_resources=tuple(unregistered.items()),
        registry_only_resources=tuple(registry_only.items()),
        capabilities=tuple(capabilities),
        issues=tuple(issues),
    )


class RunCapabilityInventoryRepository:
    def __init__(self, data_path: str | Path) -> None:
        self._data_path = Path(data_path).resolve()
        self._library = Library(str(self._data_path), read_only=True)

    def get(self, run_id: uuid.UUID) -> RunCapabilityInventory | None:
        if not isinstance(run_id, uuid.UUID):
            raise ValueError("Run inventory lookup requires a UUID.")
        entries_by_id = {}
        for encoded_run_id in (run_id.hex, str(run_id)):
            for entry in self._library.query(
                {"tags": {"experiment": "exposure", "run": encoded_run_id}},
                limit=2,
            ):
                entries_by_id[entry.get_uuid()] = entry
        entries = tuple(entries_by_id.values())
        if len(entries) > 1:
            raise ValueError(f"Multiple exposure entries exist for run {run_id}.")
        if not entries:
            return None
        return inspect_run_capabilities(self._data_path, entries[0], expected_run_id=run_id)

    def close(self) -> None:
        self._library.close()