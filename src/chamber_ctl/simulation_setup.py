"""Initialize an explicitly isolated dataset for local simulated experiments.

The calibration below is an arbitrary software fixture. It has no measurement
traceability and must never be used as a photodiode measurement calibration.
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path
import uuid

from chamber_ctl.backends import SIMULATED_CAPTURE_SOURCE
from chamber_ctl.data.calibration import (
    CalibrationProfile,
    CalibrationRepository,
    SourceCalibrationBinding,
    SourceKey,
    source_configuration_run_tags,
)
from chamber_ctl.subsystems.exposure_controller import ExposureSettings


SIMULATION_MARKER = ".chamber-simulation.json"
SIMULATION_SETTINGS = "exposure-settings.json"
SIMULATION_PROFILE_ID = uuid.uuid5(uuid.NAMESPACE_URL, "ipi/chamber-ctl/simulation/synthetic-photodiode/v1")
_MARKER_CONTENT = {"schema_version": 1, "purpose": "chamber-ctl local simulation only"}


@dataclass(frozen=True)
class SimulationSetup:
    data_root: Path
    data_path: Path
    source_key: SourceKey
    settings: ExposureSettings
    run_tags: dict[str, str]
    calibration: CalibrationProfile


def _synthetic_calibration() -> CalibrationProfile:
    return CalibrationProfile(
        profile_id=SIMULATION_PROFILE_ID,
        revision=1,
        name="SIMULATION ONLY - synthetic photodiode response",
        created_at=0.0,
        algorithm_version="simulation-dose-v1",
        signal_polarity=1,
        load_resistance_ohms=50.0,
        photodiode_responsivity_a_per_w=0.14,
        illuminated_area_cm2=0.05,
        provenance="Analytic simulator software fixture; not a measured calibration.",
        notes="Arbitrary coefficients for exercising capture, persistence, and analysis. Do not use for measurements.",
    )


def _default_settings() -> ExposureSettings:
    settings = ExposureSettings(
        target_time=3.0,
        target_dose=0.0,
        operator="SIMULATION",
        zr_filter="SIMULATED",
        sample="0",
        sample_type="SIMULATED - no physical sample",
        calibration_profile_id=str(SIMULATION_PROFILE_ID),
        calibration_revision=1,
        chopper_frequency_hz=192.0,
    )
    settings.set_attr("name", "SIMULATION - three second timed exposure")
    settings.set_attr("description", "Synthetic data for local software validation; not an experimental measurement.")
    return settings


def _inside(root: Path, name: str) -> Path:
    path = root / name
    if not path.resolve().is_relative_to(root):
        raise ValueError(f"Simulation path escapes its isolated root: {path}")
    return path


def _write_new_json(path: Path, content: dict) -> None:
    # Exclusive creation preserves user configuration and concurrent launches.
    with path.open("x", encoding="utf-8") as output:
        json.dump(content, output, allow_nan=False, indent=2, sort_keys=True)
        output.write("\n")


def _read_settings(path: Path) -> ExposureSettings:
    try:
        content = path.read_text(encoding="utf-8")
        if not isinstance(json.loads(content), dict):
            raise ValueError("settings must be a JSON object")
        settings = ExposureSettings.decode(content)
        duration, dose = float(settings.get_target_time()), float(settings.get_target_dose())
        if not all(math.isfinite(value) and value >= 0 for value in (duration, dose)):
            raise ValueError("duration and dose must be finite and non-negative")
        if (duration > 0.1) == (dose > 0.1):
            raise ValueError("choose either a positive target time or target dose")
        if int(settings.get_sample()) < 0:
            raise ValueError("sample must be a non-negative slot index")
        frequency = float(settings.get_chopper_frequency_hz())
        if not math.isfinite(frequency) or frequency <= 0:
            raise ValueError("chopper frequency must be positive")
        uuid.UUID(settings.get_calibration_profile_id())
        if settings.get_calibration_revision() < 1:
            raise ValueError("calibration revision must be positive")
    except (AssertionError, KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"Invalid simulation settings in {path}: {exc}. The file was left unchanged.") from exc
    return settings


def prepare_simulation(data_root: str | Path) -> SimulationSetup:
    """Seed only a new/empty root, or a root bearing our simulation marker.

    Existing settings and immutable calibration revisions are never overwritten.
    This function opens no network connections and changes no environment values.
    Call before creating supervisor logs or spool directories on the first run.
    """
    root = Path(data_root).expanduser().resolve()
    if root.exists() and not root.is_dir():
        raise ValueError("Simulation data root must be a directory.")
    root.mkdir(parents=True, exist_ok=True)
    marker = _inside(root, SIMULATION_MARKER)
    if marker.exists():
        if json.loads(marker.read_text(encoding="utf-8")) != _MARKER_CONTENT:
            raise ValueError("Simulation root has an unrecognized marker; nothing was seeded.")
    else:
        if any(root.iterdir()):
            raise ValueError("Refusing to seed a non-empty directory without a simulation marker. Choose a new isolated data root.")
        _write_new_json(marker, _MARKER_CONTENT)

    data_path = _inside(root, "datasets")
    settings_path = _inside(root, SIMULATION_SETTINGS)
    if not settings_path.exists():
        _write_new_json(settings_path, _default_settings().get_dict())
    settings = _read_settings(settings_path)

    profile = _synthetic_calibration()
    data_path.mkdir(parents=True, exist_ok=True)
    repository = CalibrationRepository(data_path)
    try:
        existing = repository.get(profile.profile_id, profile.revision)
        if existing is None:
            repository.create(profile)
        elif existing != profile:
            raise ValueError("The synthetic profile identity already contains different content; it was not overwritten.")
        selected = repository.get(uuid.UUID(settings.get_calibration_profile_id()), settings.get_calibration_revision())
        if selected is None:
            raise ValueError("The configured simulation calibration revision is absent from the isolated dataset; settings were left unchanged.")
    finally:
        repository.close()

    binding = SourceCalibrationBinding(
        SIMULATED_CAPTURE_SOURCE.source_kind,
        SIMULATED_CAPTURE_SOURCE.source_id,
        selected.profile_id,
        selected.revision,
    )
    run_tags = source_configuration_run_tags((binding,), SIMULATED_CAPTURE_SOURCE)
    run_tags.update({"simulation": "1", "simulation_model": "analytic-pulse-seed-1"})
    return SimulationSetup(root, data_path, SIMULATED_CAPTURE_SOURCE, settings, run_tags, selected)
