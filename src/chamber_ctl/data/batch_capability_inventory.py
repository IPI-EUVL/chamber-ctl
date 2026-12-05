from __future__ import annotations

import hashlib
import json
import math
import re
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ipi_ecs.db.db_library import Library
from ipi_ecs.db.registry import is_registry_artifact

from chamber_ctl.data.batch_analysis import EvidenceSourceReference, QualityIssue
from chamber_ctl.data.batch_events import (
    BATCH_EVENT_RESOURCE,
    BATCH_EVENT_RESOURCE_TYPE,
    decode_batch_event_journal,
)
from chamber_ctl.data.capability_inventory import (
    CapabilityObservation,
    CapabilityState,
    RunCapabilityInventory,
    inspect_run_capabilities,
)
from chamber_ctl.data.registry_repair import infer_resource_type
from chamber_ctl.subsystems.batch_storage import (
    MANIFEST_RESOURCE,
    MANIFEST_RESOURCE_TYPE,
    REVISION_RESOURCE_TYPE,
)
from chamber_ctl.subsystems.batcher import BatchManifest, batch_manifest_from_dict


BATCH_CAPABILITY_INVENTORY_SCHEMA_VERSION = 1
_REVISION_PATTERN = re.compile(r"^batch_revision_(\d{6})\.json$")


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
        normalized.append((filename, _required_text("Resource type", item[1], maximum=256)))
    if len({filename for filename, _resource_type in normalized}) != len(normalized):
        raise ValueError("Resource inventory filenames must be unique.")
    return tuple(sorted(normalized, key=lambda item: (item[0].casefold(), item[0], item[1])))


@dataclass(frozen=True)
class BatchCapabilityInventory:
    batch_uuid: uuid.UUID
    entry_id: uuid.UUID
    folder_name: str
    entry_created_unix_seconds: int
    registry_available: bool
    registered_resources: tuple[tuple[str, str], ...]
    disk_resources: tuple[tuple[str, str], ...]
    unregistered_resources: tuple[tuple[str, str], ...]
    registry_only_resources: tuple[tuple[str, str], ...]
    capabilities: tuple[CapabilityObservation, ...]
    linked_runs: tuple[RunCapabilityInventory, ...]
    issues: tuple[QualityIssue, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.batch_uuid, uuid.UUID) or not isinstance(self.entry_id, uuid.UUID):
            raise ValueError("Batch capability inventory IDs must be UUIDs.")
        if not isinstance(self.folder_name, str) or not self.folder_name or Path(self.folder_name).name != self.folder_name:
            raise ValueError("Batch capability inventory folder must be a local name.")
        if (
            isinstance(self.entry_created_unix_seconds, bool)
            or not isinstance(self.entry_created_unix_seconds, int)
            or self.entry_created_unix_seconds < 0
        ):
            raise ValueError("Batch capability inventory creation time must be a non-negative integer.")
        if not isinstance(self.registry_available, bool):
            raise ValueError("Batch capability inventory registry availability must be boolean.")
        for field_name in (
            "registered_resources",
            "disk_resources",
            "unregistered_resources",
            "registry_only_resources",
        ):
            object.__setattr__(self, field_name, _resource_inventory(getattr(self, field_name)))
        capabilities = tuple(self.capabilities)
        if any(not isinstance(capability, CapabilityObservation) for capability in capabilities):
            raise ValueError("Batch capabilities must be capability observations.")
        if len({capability.name for capability in capabilities}) != len(capabilities):
            raise ValueError("Batch capability names must be unique.")
        object.__setattr__(self, "capabilities", tuple(sorted(capabilities, key=lambda item: item.name)))
        linked_runs = tuple(self.linked_runs)
        if any(not isinstance(run, RunCapabilityInventory) for run in linked_runs):
            raise ValueError("Linked runs must be run capability inventories.")
        if len({run.entry_id for run in linked_runs}) != len(linked_runs):
            raise ValueError("Linked run entries must be unique.")
        if any(run.batch_membership.value != str(self.batch_uuid) for run in linked_runs):
            raise ValueError("Linked runs must have authoritative membership in this batch.")
        object.__setattr__(
            self,
            "linked_runs",
            tuple(sorted(linked_runs, key=lambda run: (run.entry_created_unix_seconds, str(run.entry_id)))),
        )
        issues = tuple(self.issues)
        if any(not isinstance(issue, QualityIssue) for issue in issues):
            raise ValueError("Batch inventory issues must be quality issues.")
        object.__setattr__(self, "issues", tuple(sorted(set(issues), key=lambda issue: (issue.code, issue.message))))

    def capability(self, name: str) -> CapabilityObservation:
        for capability in self.capabilities:
            if capability.name == name:
                return capability
        raise KeyError(name)

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": BATCH_CAPABILITY_INVENTORY_SCHEMA_VERSION,
            "batch_uuid": str(self.batch_uuid),
            "entry_id": str(self.entry_id),
            "folder_name": self.folder_name,
            "entry_created_unix_seconds": self.entry_created_unix_seconds,
            "registry_available": self.registry_available,
            "registered_resources": [list(item) for item in self.registered_resources],
            "disk_resources": [list(item) for item in self.disk_resources],
            "unregistered_resources": [list(item) for item in self.unregistered_resources],
            "registry_only_resources": [list(item) for item in self.registry_only_resources],
            "capabilities": [capability.to_dict() for capability in self.capabilities],
            "linked_runs": [run.to_dict() for run in self.linked_runs],
            "issues": [issue.to_dict() for issue in self.issues],
        }

    @classmethod
    def from_dict(cls, value: object) -> "BatchCapabilityInventory":
        expected = {
            "schema_version",
            "batch_uuid",
            "entry_id",
            "folder_name",
            "entry_created_unix_seconds",
            "registry_available",
            "registered_resources",
            "disk_resources",
            "unregistered_resources",
            "registry_only_resources",
            "capabilities",
            "linked_runs",
            "issues",
        }
        if not isinstance(value, dict) or set(value) != expected:
            raise ValueError("Batch capability inventory contains unknown or missing fields.")
        if value["schema_version"] != BATCH_CAPABILITY_INVENTORY_SCHEMA_VERSION:
            raise ValueError("Batch capability inventory has an unsupported schema version.")
        for field_name in (
            "registered_resources",
            "disk_resources",
            "unregistered_resources",
            "registry_only_resources",
            "capabilities",
            "linked_runs",
            "issues",
        ):
            if not isinstance(value[field_name], list):
                raise ValueError(f"Batch capability inventory {field_name} must be a list.")
        return cls(
            batch_uuid=uuid.UUID(str(value["batch_uuid"])),
            entry_id=uuid.UUID(str(value["entry_id"])),
            folder_name=value["folder_name"],
            entry_created_unix_seconds=value["entry_created_unix_seconds"],
            registry_available=value["registry_available"],
            registered_resources=tuple(tuple(item) for item in value["registered_resources"]),
            disk_resources=tuple(tuple(item) for item in value["disk_resources"]),
            unregistered_resources=tuple(tuple(item) for item in value["unregistered_resources"]),
            registry_only_resources=tuple(tuple(item) for item in value["registry_only_resources"]),
            capabilities=tuple(CapabilityObservation.from_dict(item) for item in value["capabilities"]),
            linked_runs=tuple(RunCapabilityInventory.from_dict(item) for item in value["linked_runs"]),
            issues=tuple(QualityIssue.from_dict(item) for item in value["issues"]),
        )


def _entry_folder(data_path: str | Path, folder_name: str) -> Path:
    root = Path(data_path).resolve()
    folder = (root / folder_name).resolve()
    if folder != root and root not in folder.parents:
        raise ValueError(f"Entry folder is outside the data path: {folder_name}")
    if not folder.is_dir():
        raise FileNotFoundError(f"Entry folder does not exist: {folder}")
    return folder


def _content_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as resource:
        for chunk in iter(lambda: resource.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _source(entry_id: uuid.UUID, folder: Path, filename: str) -> EvidenceSourceReference:
    path = folder / filename
    return EvidenceSourceReference(
        "batch_resource",
        f"{entry_id}/{filename}",
        _content_sha256(path) if path.is_file() else None,
    )


def _infer_batch_resource_type(filename: str) -> str:
    if filename == MANIFEST_RESOURCE:
        return MANIFEST_RESOURCE_TYPE
    if filename == BATCH_EVENT_RESOURCE:
        return BATCH_EVENT_RESOURCE_TYPE
    if _REVISION_PATTERN.fullmatch(filename):
        return REVISION_RESOURCE_TYPE
    return infer_resource_type(filename)


def _discover_disk_resources(folder: Path) -> dict[str, str]:
    return {
        path.name: _infer_batch_resource_type(path.name)
        for path in sorted(folder.iterdir(), key=lambda item: (item.name.casefold(), item.name))
        if path.is_file() and not is_registry_artifact(path.name)
    }


def _load_json_object(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as resource:
        value = json.load(resource)
    if not isinstance(value, dict):
        raise ValueError(f"Resource {path.name} must contain a JSON object.")
    return value


def _load_manifest(path: Path, batch_uuid: uuid.UUID) -> BatchManifest:
    manifest = batch_manifest_from_dict(_load_json_object(path))
    if manifest.batch_uuid != batch_uuid:
        raise ValueError("Batch manifest UUID does not match the indexed batch UUID.")
    return manifest


def _resource_sources(entry_id: uuid.UUID, folder: Path, filename: str, on_disk: bool) -> tuple[EvidenceSourceReference, ...]:
    sources = [_source(entry_id, folder, "registry.dat")]
    if on_disk:
        sources.append(_source(entry_id, folder, filename))
    return tuple(sources)


def _manifest_capability(
    entry,
    folder: Path,
    batch_uuid: uuid.UUID,
    registry_available: bool,
    registered: dict[str, str],
    disk: dict[str, str],
) -> tuple[CapabilityObservation, BatchManifest | None]:
    registered_type = registered.get(MANIFEST_RESOURCE) if registry_available else None
    on_disk = MANIFEST_RESOURCE in disk
    details: dict[str, Any] = {
        "registry_available": registry_available,
        "registered": None if not registry_available else registered_type is not None,
        "on_disk": on_disk,
        "registered_type": registered_type,
        "expected_type": MANIFEST_RESOURCE_TYPE,
    }
    issues: list[QualityIssue] = []
    manifest = None
    if not on_disk:
        state = CapabilityState.REGISTRY_ONLY if registered_type is not None else CapabilityState.MISSING
        if registered_type is not None:
            issues.append(QualityIssue("missing_resource_file", "Registered batch manifest is missing on disk."))
    else:
        try:
            manifest = _load_manifest(folder / MANIFEST_RESOURCE, batch_uuid)
            tags = dict(entry.get_tags())
            expected_tags = {
                "batch_manifest": "1",
                "batch_uuid": str(manifest.batch_uuid),
                "batch_status": manifest.status.value,
                "batch_mode": manifest.mode.value,
            }
            mismatched_tags = sorted(key for key, value in expected_tags.items() if tags.get(key) != value)
            try:
                revision_tag = int(tags["batch_revision"])
            except (KeyError, TypeError, ValueError):
                revision_tag = None
            if revision_tag != manifest.revision:
                mismatched_tags.append("batch_revision")
            try:
                updated_at_tag = float(tags["batch_updated_at"])
            except (KeyError, TypeError, ValueError):
                updated_at_tag = math.nan
            if not math.isfinite(updated_at_tag) or updated_at_tag != manifest.updated_at:
                mismatched_tags.append("batch_updated_at")
            if mismatched_tags:
                raise ValueError(f"Batch manifest tags disagree for: {', '.join(mismatched_tags)}.")
        except Exception as exc:
            state = CapabilityState.INVALID
            manifest = None
            issues.append(
                QualityIssue(
                    "invalid_batch_manifest",
                    f"Batch manifest is invalid: {type(exc).__name__}: {exc}",
                    _source(entry.get_uuid(), folder, MANIFEST_RESOURCE),
                )
            )
        else:
            details.update(
                {
                    "batch_uuid": str(manifest.batch_uuid),
                    "revision": manifest.revision,
                    "status": manifest.status.value,
                    "mode": manifest.mode.value,
                    "planned_sample_count": len(manifest.plan.entries),
                }
            )
            if not registry_available:
                state = CapabilityState.PARTIAL
                issues.append(
                    QualityIssue(
                        "resource_registry_unavailable",
                        "Batch manifest registration state is unavailable because the resource registry is invalid.",
                    )
                )
            elif registered_type is None:
                state = CapabilityState.UNREGISTERED
                issues.append(QualityIssue("unregistered_resource", "Batch manifest exists but is not registered."))
            elif registered_type != MANIFEST_RESOURCE_TYPE:
                state = CapabilityState.TYPE_MISMATCH
                issues.append(
                    QualityIssue(
                        "resource_type_mismatch",
                        f"Batch manifest has type {registered_type!r}, expected {MANIFEST_RESOURCE_TYPE!r}.",
                    )
                )
            else:
                state = CapabilityState.VALID
    return (
        CapabilityObservation(
            "current_manifest",
            state,
            (MANIFEST_RESOURCE,),
            details,
            _resource_sources(entry.get_uuid(), folder, MANIFEST_RESOURCE, on_disk),
            tuple(issues),
        ),
        manifest,
    )


def _revision_capability(
    entry_id: uuid.UUID,
    folder: Path,
    batch_uuid: uuid.UUID,
    current_manifest: BatchManifest | None,
    registry_available: bool,
    registered: dict[str, str],
    disk: dict[str, str],
) -> CapabilityObservation:
    names = tuple(
        sorted(
            {
                filename
                for filename, resource_type in registered.items()
                if resource_type == REVISION_RESOURCE_TYPE or _REVISION_PATTERN.fullmatch(filename)
            }
            | {filename for filename in disk if _REVISION_PATTERN.fullmatch(filename)},
            key=lambda item: (item.casefold(), item),
        )
    )
    registered_names = {
        filename for filename in names if registry_available and filename in registered
    }
    disk_names = {filename for filename in names if filename in disk}
    unregistered = sorted(disk_names - registered_names) if registry_available else []
    registry_only = sorted(registered_names - disk_names) if registry_available else []
    mismatched = sorted(
        filename
        for filename in names
        if registry_available and filename in registered and registered[filename] != REVISION_RESOURCE_TYPE
    )
    issues: list[QualityIssue] = []
    if not registry_available:
        issues.append(
            QualityIssue(
                "resource_registry_unavailable",
                "Batch revision registration state is unavailable because the resource registry is invalid.",
            )
        )
    if unregistered:
        issues.append(QualityIssue("unregistered_batch_revisions", f"{len(unregistered)} batch revision(s) are unregistered."))
    if registry_only:
        issues.append(QualityIssue("missing_batch_revision_files", f"{len(registry_only)} registered batch revision(s) are missing."))
    if mismatched:
        issues.append(QualityIssue("batch_revision_type_mismatches", f"{len(mismatched)} batch revision(s) have unexpected types."))

    valid_revisions: dict[int, str] = {}
    invalid_count = 0
    for filename in names:
        if filename not in disk_names:
            continue
        match = _REVISION_PATTERN.fullmatch(filename)
        if match is None:
            invalid_count += 1
            issues.append(QualityIssue("invalid_batch_revision_filename", f"Batch revision resource {filename} has an invalid filename."))
            continue
        filename_revision = int(match.group(1))
        try:
            manifest = _load_manifest(folder / filename, batch_uuid)
            if manifest.revision != filename_revision:
                raise ValueError(
                    f"Revision payload is {manifest.revision}, filename identifies {filename_revision}."
                )
            if manifest.revision in valid_revisions:
                raise ValueError(f"Revision {manifest.revision} is duplicated.")
        except Exception as exc:
            invalid_count += 1
            issues.append(
                QualityIssue(
                    "invalid_batch_revision",
                    f"Batch revision {filename} is invalid: {type(exc).__name__}: {exc}",
                    _source(entry_id, folder, filename),
                )
            )
        else:
            valid_revisions[manifest.revision] = filename

    highest_expected = current_manifest.revision if current_manifest is not None else max(valid_revisions, default=0)
    missing_revisions = sorted(set(range(1, highest_expected + 1)) - set(valid_revisions))
    revisions_ahead = sorted(revision for revision in valid_revisions if revision > highest_expected)
    if missing_revisions:
        issues.append(
            QualityIssue(
                "missing_batch_revisions",
                f"Batch revision sequence is missing: {', '.join(str(item) for item in missing_revisions)}.",
            )
        )
    if revisions_ahead:
        invalid_count += len(revisions_ahead)
        issues.append(
            QualityIssue(
                "batch_revisions_ahead_of_current",
                f"Batch revisions exceed the current manifest: {', '.join(str(item) for item in revisions_ahead)}.",
            )
        )

    if not names:
        state = CapabilityState.MISSING
    elif invalid_count:
        state = CapabilityState.INVALID
    elif missing_revisions or registry_only:
        state = CapabilityState.INCOMPLETE
    elif not registry_available:
        state = CapabilityState.PARTIAL
    elif unregistered or mismatched:
        state = CapabilityState.PARTIAL
    else:
        state = CapabilityState.VALID
    sources = [_source(entry_id, folder, "registry.dat")]
    sources.extend(_source(entry_id, folder, filename) for filename in names if filename in disk_names)
    return CapabilityObservation(
        "manifest_revisions",
        state,
        names,
        {
            "revision_count": len(valid_revisions),
            "valid_revisions": sorted(valid_revisions),
            "current_revision": None if current_manifest is None else current_manifest.revision,
            "registry_available": registry_available,
            "unregistered_count": len(unregistered),
            "registry_only_count": len(registry_only),
            "type_mismatch_count": len(mismatched),
            "invalid_count": invalid_count,
        },
        tuple(sources),
        tuple(issues),
    )


def _event_capability(
    entry_id: uuid.UUID,
    folder: Path,
    batch_uuid: uuid.UUID,
    registry_available: bool,
    registered: dict[str, str],
    disk: dict[str, str],
) -> CapabilityObservation:
    registered_type = registered.get(BATCH_EVENT_RESOURCE) if registry_available else None
    on_disk = BATCH_EVENT_RESOURCE in disk
    details: dict[str, Any] = {
        "registry_available": registry_available,
        "registered": None if not registry_available else registered_type is not None,
        "on_disk": on_disk,
        "registered_type": registered_type,
        "expected_type": BATCH_EVENT_RESOURCE_TYPE,
    }
    issues: list[QualityIssue] = []
    if not on_disk:
        state = CapabilityState.REGISTRY_ONLY if registered_type is not None else CapabilityState.MISSING
        if registered_type is not None:
            issues.append(QualityIssue("missing_resource_file", "Registered batch event journal is missing on disk."))
    else:
        path = folder / BATCH_EVENT_RESOURCE
        try:
            timeline = decode_batch_event_journal(path.read_bytes())
            if any(event.batch_uuid != batch_uuid for event in timeline.events):
                raise ValueError("Batch event journal contains events for another batch.")
        except Exception as exc:
            state = CapabilityState.INVALID
            issues.append(
                QualityIssue(
                    "invalid_batch_event_journal",
                    f"Batch event journal is invalid: {type(exc).__name__}: {exc}",
                    _source(entry_id, folder, BATCH_EVENT_RESOURCE),
                )
            )
        else:
            details.update(
                {
                    "event_count": len(timeline.events),
                    "stream_count": len({event.stream_id for event in timeline.events}),
                    "complete": timeline.complete and bool(timeline.events),
                }
            )
            issues.extend(
                QualityIssue(
                    issue.code,
                    issue.message,
                    _source(entry_id, folder, BATCH_EVENT_RESOURCE),
                )
                for issue in timeline.issues
            )
            if not timeline.events:
                issues.append(
                    QualityIssue(
                        "empty_batch_event_journal",
                        "Batch event journal is present but contains no events.",
                        _source(entry_id, folder, BATCH_EVENT_RESOURCE),
                    )
                )
            if not timeline.complete or not timeline.events:
                state = CapabilityState.INCOMPLETE
            elif not registry_available:
                state = CapabilityState.PARTIAL
                issues.append(
                    QualityIssue(
                        "resource_registry_unavailable",
                        "Batch event journal registration state is unavailable because the resource registry is invalid.",
                    )
                )
            elif registered_type is None:
                state = CapabilityState.UNREGISTERED
                issues.append(QualityIssue("unregistered_resource", "Batch event journal exists but is not registered."))
            elif registered_type != BATCH_EVENT_RESOURCE_TYPE:
                state = CapabilityState.TYPE_MISMATCH
                issues.append(
                    QualityIssue(
                        "resource_type_mismatch",
                        f"Batch event journal has type {registered_type!r}, expected {BATCH_EVENT_RESOURCE_TYPE!r}.",
                    )
                )
            else:
                state = CapabilityState.VALID
    return CapabilityObservation(
        "batch_event_journal",
        state,
        (BATCH_EVENT_RESOURCE,),
        details,
        _resource_sources(entry_id, folder, BATCH_EVENT_RESOURCE, on_disk),
        tuple(issues),
    )


def _linked_run_capability(
    data_path: Path,
    library: Library,
    batch_uuid: uuid.UUID,
) -> tuple[CapabilityObservation, tuple[RunCapabilityInventory, ...]]:
    entries = library.query(
        {"tags": {"experiment": "exposure", "batch_uuid": str(batch_uuid)}},
        limit=None,
    )
    inventories = []
    issues = []
    sources = []
    seen_run_ids: set[uuid.UUID] = set()
    for entry in entries:
        source = EvidenceSourceReference("run_tag", f"{entry.get_uuid()}#batch_uuid")
        sources.append(source)
        try:
            inventory = inspect_run_capabilities(data_path, entry)
            if inventory.run_id in seen_run_ids:
                raise ValueError(f"Run UUID {inventory.run_id} is indexed by multiple entries.")
        except Exception as exc:
            issues.append(
                QualityIssue(
                    "invalid_linked_run",
                    f"Linked run entry {entry.get_uuid()} could not be inventoried: {type(exc).__name__}: {exc}",
                    source,
                )
            )
        else:
            seen_run_ids.add(inventory.run_id)
            inventories.append(inventory)
    if issues:
        state = CapabilityState.PARTIAL
    elif inventories:
        state = CapabilityState.VALID
    else:
        state = CapabilityState.MISSING
    observation = CapabilityObservation(
        "linked_runs",
        state,
        (),
        {
            "explicit_membership": True,
            "linked_entry_count": len(entries),
            "inventory_count": len(inventories),
            "run_ids": sorted(str(inventory.run_id) for inventory in inventories),
        },
        tuple(sources),
        tuple(issues),
    )
    return observation, tuple(inventories)


def inspect_batch_capabilities(
    data_path: str | Path,
    library: Library,
    entry,
    *,
    expected_batch_uuid: uuid.UUID | None = None,
) -> BatchCapabilityInventory:
    root = Path(data_path).resolve()
    folder = _entry_folder(root, entry.get_foldername())
    tags = dict(entry.get_tags())
    try:
        batch_uuid = uuid.UUID(str(tags.get("batch_uuid")))
    except (TypeError, ValueError, AttributeError) as exc:
        raise ValueError("Batch manifest entry has no valid batch UUID tag.") from exc
    if expected_batch_uuid is not None and batch_uuid != expected_batch_uuid:
        raise ValueError("Batch manifest UUID does not match the requested batch.")

    issues = []
    try:
        registered = dict(entry.list_resources())
    except Exception as exc:
        registry_available = False
        registered = {}
        issues.append(
            QualityIssue(
                "invalid_resource_registry",
                f"Batch resource registry is invalid: {type(exc).__name__}: {exc}",
                _source(entry.get_uuid(), folder, "registry.dat"),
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
    registry_source = _source(entry.get_uuid(), folder, "registry.dat")
    issues.extend(
        QualityIssue(
            "unregistered_resource",
            f"Resource {name} exists on disk but is not registered.",
            _source(entry.get_uuid(), folder, name),
        )
        for name in sorted(unregistered)
    )
    issues.extend(
        QualityIssue(
            "missing_resource_file",
            f"Registered resource {name} is missing on disk.",
            registry_source,
        )
        for name in sorted(registry_only)
    )

    manifest_capability, manifest = _manifest_capability(
        entry,
        folder,
        batch_uuid,
        registry_available,
        registered,
        disk,
    )
    revisions = _revision_capability(
        entry.get_uuid(),
        folder,
        batch_uuid,
        manifest,
        registry_available,
        registered,
        disk,
    )
    events = _event_capability(
        entry.get_uuid(),
        folder,
        batch_uuid,
        registry_available,
        registered,
        disk,
    )
    linked_run_capability, linked_runs = _linked_run_capability(root, library, batch_uuid)
    return BatchCapabilityInventory(
        batch_uuid=batch_uuid,
        entry_id=entry.get_uuid(),
        folder_name=entry.get_foldername(),
        entry_created_unix_seconds=int(entry.get_timestamp()),
        registry_available=registry_available,
        registered_resources=tuple(registered.items()),
        disk_resources=tuple(disk.items()),
        unregistered_resources=tuple(unregistered.items()),
        registry_only_resources=tuple(registry_only.items()),
        capabilities=(manifest_capability, revisions, events, linked_run_capability),
        linked_runs=linked_runs,
        issues=tuple(issues),
    )


class BatchCapabilityInventoryRepository:
    def __init__(self, data_path: str | Path) -> None:
        self._data_path = Path(data_path).resolve()
        self._library = Library(str(self._data_path), read_only=True)

    def get(self, batch_uuid: uuid.UUID) -> BatchCapabilityInventory | None:
        if not isinstance(batch_uuid, uuid.UUID):
            raise ValueError("Batch inventory lookup requires a UUID.")
        entries = self._library.query(
            {"tags": {"batch_manifest": "1", "batch_uuid": str(batch_uuid)}},
            limit=2,
        )
        if len(entries) > 1:
            raise ValueError(f"Multiple manifest records exist for batch {batch_uuid}.")
        if not entries:
            return None
        return inspect_batch_capabilities(
            self._data_path,
            self._library,
            entries[0],
            expected_batch_uuid=batch_uuid,
        )

    def close(self) -> None:
        self._library.close()