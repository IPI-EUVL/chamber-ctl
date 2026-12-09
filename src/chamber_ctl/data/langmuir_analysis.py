"""Reproducible, time-window I–V reduction of saved Langmuir waveforms.

Loading, numerical reduction, and saving a derived revision are separate steps.
Loading retains one full-resolution mean per channel/capture, so changing the
window does not reread the library or retain all individual pulse arrays.
"""
from __future__ import annotations

import csv
from dataclasses import asdict, dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import time
from types import SimpleNamespace
import uuid

import h5py
import numpy as np

from euv_acquisition.waveforms import WaveformCaptureConfig, validate_averaging_metadata
from ipi_ecs.subsystems.experiment_controller import ExperimentReader

from chamber_ctl.data.langmuir import WAVEFORM_RESOURCE
from chamber_ctl.data.langmuir_conditions import LangmuirConditions, load_langmuir_conditions
from chamber_ctl.langmuir import LangmuirSettings


ANALYSIS_VERSION = "langmuir-window-mean-v1"
ANALYSIS_RESOURCE_TYPE = "langmuir_iv_analysis"


def _finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _integer(value, minimum=0):
    return isinstance(value, int) and not isinstance(value, bool) and value >= minimum


def _cancelled(cancel):
    if cancel is not None and cancel.is_set():
        raise InterruptedError("Langmuir analysis loading cancelled.")


def _digest(path, cancel=None):
    digest = hashlib.sha256()
    with Path(path).open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            _cancelled(cancel)
            digest.update(block)
    return digest.hexdigest()


@dataclass(frozen=True)
class LangmuirAnalysisConfig:
    center_seconds: float = 2.1e-6
    width_seconds: float = 10e-9
    current_channel: int | None = None
    current_sign: int | None = None
    sense_resistance_ohm: float | None = None
    current_waveform_scale: float | None = None

    def __post_init__(self):
        if not _finite(self.center_seconds) or not _finite(self.width_seconds) or self.width_seconds <= 0:
            raise ValueError("Window center must be finite and total width must be positive and finite.")
        if not all(math.isfinite(value) for value in self.bounds):
            raise ValueError("Window bounds must be finite.")
        if self.current_channel is not None and (not _integer(self.current_channel, 1) or self.current_channel > 4):
            raise ValueError("Current channel override must be 1, 2, 3, or 4.")
        if self.current_sign is not None and (type(self.current_sign) is not int or self.current_sign not in (-1, 1)):
            raise ValueError("Current sign override must be -1 or +1.")
        for key in ("sense_resistance_ohm", "current_waveform_scale"):
            value = getattr(self, key)
            if value is not None and (not _finite(value) or value <= 0):
                raise ValueError(f"{key.replace('_', ' ')} override must be positive and finite.")

    @property
    def bounds(self):
        return self.center_seconds - self.width_seconds / 2, self.center_seconds + self.width_seconds / 2

    def to_dict(self):
        return asdict(self)


@dataclass(frozen=True)
class LangmuirCapture:
    filename: str
    capture_id: str
    bias_index: int
    bias_v: float
    shot_start: int
    record_count: int
    contributor_count: int
    waveform_mode: str
    time_seconds: np.ndarray
    channels: dict[int, np.ndarray]
    probe_configuration: dict
    source_kind: str
    source_id: str
    sha256: str
    acquisition_context: dict | None
    warnings: tuple[str, ...] = ()

    def provenance(self):
        return dict(filename=self.filename, capture_id=self.capture_id, sha256=self.sha256,
            bias_index=self.bias_index, bias_v=self.bias_v, shot_start=self.shot_start,
            record_count=self.record_count, contributor_count=self.contributor_count,
            waveform_mode=self.waveform_mode, source_kind=self.source_kind, source_id=self.source_id,
            probe_configuration=dict(self.probe_configuration))


@dataclass(frozen=True)
class LangmuirRunData:
    run_id: str
    name: str
    description: str
    status: str
    settings: dict
    captures: tuple[LangmuirCapture, ...]
    warnings: tuple[str, ...] = ()
    pressure_summary_mtorr: float | None = None
    lifecycle_status: str | None = None
    capture_status: str | None = None
    end_reason: str | None = None
    conditions: LangmuirConditions | None = None


@dataclass(frozen=True)
class LangmuirIVPoint:
    bias_index: int
    bias_v: float
    current_a: float | None
    record_count: int
    contributor_count: int
    expected_contributor_count: int | None
    sample_count: int
    min_sample_count: int
    max_sample_count: int
    sample_spacing_seconds: float
    complete: bool
    warnings: tuple[str, ...]


@dataclass(frozen=True)
class LangmuirAnalysisResult:
    run_id: str
    name: str
    status: str
    config: LangmuirAnalysisConfig
    points: tuple[LangmuirIVPoint, ...]
    sources: tuple[dict, ...]
    warnings: tuple[str, ...]
    pressure_summary_mtorr: float | None
    lifecycle_status: str | None = None
    capture_status: str | None = None
    end_reason: str | None = None

    def to_dict(self):
        return dict(schema_version=1, algorithm=ANALYSIS_VERSION, run_id=self.run_id,
            name=self.name, run_status=self.status, config=self.config.to_dict(),
            current_unit="A", bias_unit="V", bias_basis="commanded_bias_voltage",
            window_basis="saved_trigger_relative_time_seconds; inclusive sampled arithmetic mean",
            weighting="individual records: 1; scope averages: confirmed contributor count",
            uncertainty="Not inferred from averaged waveforms or cached means",
            pressure_basis="median of fresh capture-boundary observations; not a nominal setpoint",
            pressure_summary_mtorr=self.pressure_summary_mtorr,
            lifecycle_status=self.lifecycle_status, capture_status=self.capture_status, end_reason=self.end_reason,
            points=[asdict(point) for point in self.points], sources=list(self.sources), warnings=list(self.warnings))


@dataclass(frozen=True)
class LangmuirTrace:
    time_seconds: np.ndarray
    current_a: np.ndarray
    label: str


def _read_capture(path, filename, run_id, cancel):
    before = path.stat()
    sha256 = _digest(path, cancel)
    with h5py.File(path, "r") as source:
        if source.attrs.get("schema_version") != 1 or set(source) != {"channels", "time_seconds", "captured_at_unix_ns"}:
            raise ValueError(f"{filename}: unsupported waveform schema.")
        metadata = json.loads(source.attrs["metadata_json"])
        capture_id = str(uuid.UUID(str(source.attrs["capture_id"])))
        if str(metadata.get("run_id")) != run_id or str(metadata.get("capture_id", capture_id)) != capture_id:
            raise ValueError(f"{filename}: waveform run/capture identity mismatch.")
        config = WaveformCaptureConfig.from_dict(json.loads(source.attrs["configuration_json"]))
        axis = np.asarray(source["time_seconds"][:], dtype=np.float64)
        if axis.ndim != 1 or len(axis) < 2 or not np.isfinite(axis).all() or not (np.diff(axis) > 0).all():
            raise ValueError(f"{filename}: waveform times must be finite and strictly increasing.")
        stamps = source["captured_at_unix_ns"]
        if stamps.ndim != 1 or stamps.dtype.kind not in "iu":
            raise ValueError(f"{filename}: invalid capture timestamps.")
        count = len(stamps)
        if count < 1:
            raise ValueError(f"{filename}: no saved waveform records.")
        stamp_values = stamps[:]
        if np.any(stamp_values < 0) or np.any(stamp_values > np.iinfo(np.int64).max):
            raise ValueError(f"{filename}: capture timestamps are outside the supported range.")
        if metadata.get("captured_count", count) != count:
            raise ValueError(f"{filename}: metadata record count does not match saved waveforms.")
        weights = np.asarray(validate_averaging_metadata(SimpleNamespace(count=count, metadata=metadata), config), dtype=np.float64)
        contributors = int(weights.sum())
        warnings = []
        if config.waveform_mode == "average" and any(weight < config.averaging_count for weight in weights):
            warnings.append("A saved scope average has fewer confirmed contributors than requested.")
        channels = {}
        for name, samples in source["channels"].items():
            channel = int(name)
            if channel not in (1, 2, 3, 4) or samples.shape != (count, len(axis)) or samples.dtype.kind != "f":
                raise ValueError(f"{filename}: invalid channel shape or type.")
            total = np.zeros(len(axis), dtype=np.float64)
            # Bound transient memory even for long individual-waveform captures.
            chunk_rows = max(1, min(128, 1_000_000 // len(axis)))
            for start in range(0, count, chunk_rows):
                _cancelled(cancel)
                values = np.asarray(samples[start:start + chunk_rows], dtype=np.float64)
                if not np.isfinite(values).all():
                    raise ValueError(f"{filename}: channel {channel} contains nonfinite samples.")
                total += np.sum(values * (weights[start:start + len(values), None] / contributors), axis=0)
            mean = total
            if not np.isfinite(mean).all():
                raise ValueError(f"{filename}: waveform average overflowed.")
            mean.flags.writeable = False
            channels[channel] = mean
        if not channels or set(channels) != set(config.channels):
            raise ValueError(f"{filename}: channels do not match capture configuration.")
        index, bias, shot_start = (metadata.get(key) for key in ("bias_index", "bias_v", "shot_start"))
        if not _integer(index) or not _integer(shot_start) or not _finite(bias):
            raise ValueError(f"{filename}: bias identity is missing or invalid.")
        probe = metadata.get("probe_configuration")
        if not isinstance(probe, dict):
            raise ValueError(f"{filename}: saved probe configuration is missing.")
        kind, identity = str(source.attrs["source_kind"]), str(source.attrs["source_id"])
        if not kind.strip() or not identity.strip():
            raise ValueError(f"{filename}: acquisition source identity is missing.")
        axis.flags.writeable = False
        capture = LangmuirCapture(filename, capture_id, index, float(bias), shot_start, count,
            contributors, config.waveform_mode, axis, channels, probe, kind, identity, sha256,
            metadata.get("acquisition_context"), tuple(warnings))
    after = path.stat()
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise ValueError(f"{filename}: waveform changed while it was being read; reload the run.")
    return capture


def _pressure_summary(captures):
    values = []
    for capture in captures:
        context = capture.acquisition_context
        if not isinstance(context, dict):
            continue
        for boundary in ("before", "after"):
            observation = context.get(boundary)
            if not isinstance(observation, dict):
                continue
            pressure = observation.get("pressure")
            if not isinstance(pressure, dict) or pressure.get("fresh") is not True:
                continue
            state = pressure.get("state")
            if not isinstance(state, dict):
                continue
            control = state.get("control")
            control = control if isinstance(control, dict) else {}
            value = control.get("pressure_mtorr")
            if control.get("readings_valid") is True and _finite(value):
                values.append(float(value))
            else:
                raw_gauges = state.get("gauges")
                raw_gauges = raw_gauges if isinstance(raw_gauges, list) else []
                gauges = [g for g in raw_gauges if isinstance(g, dict) and g.get("fresh") is True
                          and _finite(g.get("pressure_mbar"))]
                # Multiple unselected gauges do not identify the chamber pressure.
                if len(gauges) == 1:
                    values.append(float(gauges[0]["pressure_mbar"]) * 750.061683)
    return None if not values else float(np.median(values))


def load_langmuir_run(data_path, run_id, *, cancel=None, progress=None):
    """Read and reduce registered raw resources on the caller's worker thread."""
    run_id = str(uuid.UUID(str(run_id)))
    _cancelled(cancel)
    reader = ExperimentReader(str(data_path), "langmuir", read_only=True)
    try:
        record = reader.get_run(uuid.UUID(run_id))
        state = record.get_state()
        if state.get_type() != "langmuir":
            raise ValueError("Selected experiment is not a Langmuir run.")
        settings = state.get_settings().get_dict()
        entry = record.get_record()
        names = sorted(name for name, kind in entry.list_resources() if kind == WAVEFORM_RESOURCE)
        captures = []
        for index, name in enumerate(names):
            _cancelled(cancel)
            with entry.resource(name, WAVEFORM_RESOURCE, "rb") as resource:
                captures.append(_read_capture(Path(resource.name), name, run_id, cancel))
            if progress is not None:
                progress(index + 1, len(names), name)
        captures.sort(key=lambda value: (value.bias_index, value.shot_start))
        seen, positions = set(), {}
        for capture in captures:
            if capture.capture_id in seen:
                raise ValueError("Duplicate capture identity in the selected run.")
            seen.add(capture.capture_id)
            previous = positions.get(capture.bias_index)
            if previous is not None and (previous.bias_v != capture.bias_v
                    or previous.shot_start + previous.record_count > capture.shot_start):
                raise ValueError("Conflicting bias voltage or overlapping saved waveform records.")
            positions[capture.bias_index] = capture
        if len({(c.source_kind, c.source_id) for c in captures}) > 1:
            raise ValueError("The run contains conflicting acquisition source identities.")
        end = record.get_end_metadata() or {}
        lifecycle_status = str(end.get("status", entry.get_tags().get("status", "active")))
        capture_status = None
        inventory = dict(entry.list_resources())
        if inventory.get("langmuir_result.json") == "langmuir_result":
            with entry.resource("langmuir_result.json", "langmuir_result", "r") as source:
                capture_status = str(json.load(source).get("status", "unknown"))
        # The generic lifecycle calls a successful run STOPPED; the LP result
        # separately records whether acquisition actually completed.
        status = "completed" if capture_status == "completed" else lifecycle_status
        warnings = []
        if not captures:
            warnings.append("This run has no registered Langmuir waveform resources.")
        if status.lower() not in ("completed", "complete", "success", "successful"):
            warnings.append(f"Run status is {status}; saved points may be incomplete.")
        try:
            expected_biases = LangmuirSettings.decode(json.dumps(settings)).bias_voltages()
        except (TypeError, ValueError, KeyError):
            warnings.append("The expected bias-point coverage could not be determined from saved settings.")
        else:
            missing = set(range(len(expected_biases))) - set(positions)
            if missing:
                warnings.append(f"Saved {len(positions)} of {len(expected_biases)} expected bias points; {len(missing)} are missing.")
            if any(c.bias_index >= len(expected_biases) or c.bias_v != expected_biases[c.bias_index] for c in captures):
                warnings.append("Some saved bias identities differ from the original sweep settings.")
        created_at = (record.get_metadata() or {}).get("created_at")
        origin = int(created_at * 1e9) if _finite(created_at) and 0 <= created_at <= np.iinfo(np.int64).max / 1e9 else None
        conditions = load_langmuir_conditions(entry, run_id, captures, origin_unix_ns=origin, cancel=cancel)
        return LangmuirRunData(run_id, record.get_name() or run_id, record.get_description() or "", status,
            settings, tuple(captures), tuple(warnings), _pressure_summary(captures),
            lifecycle_status, capture_status, end.get("end_reason"), conditions)
    finally:
        reader.close()


def _conversion(capture, config):
    probe = capture.probe_configuration
    values = {key: probe.get(key) if getattr(config, key) is None else getattr(config, key)
              for key in ("current_channel", "current_sign", "sense_resistance_ohm", "current_waveform_scale")}
    channel, sign, resistance, scale = (values[key] for key in values)
    if not _integer(channel, 1) or channel > 4 or channel not in capture.channels:
        raise ValueError("Selected current channel is absent from this capture.")
    if type(sign) is not int or sign not in (-1, 1):
        raise ValueError("Saved current sign is invalid; supply an explicit override.")
    if not _finite(resistance) or resistance <= 0 or not _finite(scale) or scale <= 0:
        raise ValueError("Saved current resistance/scale is invalid; supply an explicit override.")
    factor = sign * scale / resistance
    if not math.isfinite(factor):
        raise ValueError("Current conversion factor is not finite.")
    return channel, factor, values


def waveform_for_bias(data, bias_index, config):
    """Return full-resolution mean current traces, retaining distinct capture axes."""
    traces = []
    for capture in data.captures:
        if capture.bias_index != bias_index:
            continue
        channel, factor, _ = _conversion(capture, config)
        values = capture.channels[channel] * factor
        if not np.isfinite(values).all():
            raise ValueError("Converted current waveform is not finite.")
        values.flags.writeable = False
        label = f"{capture.bias_v:g} V · CH{channel} · {capture.contributor_count} contributing acquisitions"
        traces.append(LangmuirTrace(capture.time_seconds, values, label))
    return tuple(traces)


def analyze_langmuir_run(data, config):
    if not isinstance(config, LangmuirAnalysisConfig):
        raise TypeError("Use a LangmuirAnalysisConfig to select the current/time window.")
    grouped = {}
    for capture in data.captures:
        grouped.setdefault(capture.bias_index, []).append(capture)
    points, run_conversions = [], []
    expected = data.settings.get("test_captures" if data.settings.get("acquisition_mode") == "single_point" else "captures_per_bias")
    expected = expected if _integer(expected, 1) else None
    for index, captures in sorted(grouped.items()):
        warnings, selected, weighted, conversions = [], [], [], []
        count = sum(c.contributor_count for c in captures)
        complete = expected is not None and count == expected
        if not complete:
            warnings.append(f"Saved contributors: {count}; expected: {expected if expected is not None else 'unknown'}.")
        failed = False
        spacing = max(float(np.diff(c.time_seconds).max()) for c in captures)
        for capture in captures:
            warnings.extend(capture.warnings)
            axis = capture.time_seconds
            low, high = config.bounds
            # Only compensate for floating-point endpoint representation, never
            # broaden the window to the nearest physical sample.
            epsilon = 8 * np.finfo(float).eps * max(abs(low), abs(high), float(np.max(np.abs(axis))), 1e-30)
            mask = (axis >= low - epsilon) & (axis <= high + epsilon)
            samples = int(mask.sum())
            selected.append(samples)
            if low < axis[0] - epsilon or high > axis[-1] + epsilon:
                warnings.append("Requested time window extends outside the saved waveform.")
                failed = True
            if not samples:
                warnings.append("No saved samples fall inside the requested time window; no interpolation was applied.")
                failed = True
            elif samples == 1:
                warnings.append("Window contains one sample; this is not a multi-sample time average.")
            try:
                channel, factor, conversion = _conversion(capture, config)
                conversions.append(conversion)
                run_conversions.append(conversion)
                if samples:
                    current = float(np.mean(capture.channels[channel][mask])) * factor
                    if not math.isfinite(current):
                        raise ValueError("Converted current is not finite.")
                    weighted.append((current, capture.contributor_count))
            except ValueError as exc:
                warnings.append(str(exc))
                failed = True
        if conversions and any(value != conversions[0] for value in conversions[1:]):
            warnings.append("Capture conversion settings differ at this bias; use consistent explicit overrides.")
            failed = True
        if len(set(c.waveform_mode for c in captures)) > 1:
            warnings.append("Individual and scope-averaged captures are mixed at this bias.")
        if len(set(selected)) > 1:
            warnings.append("Captures have different numbers of samples inside the window.")
        if any(c.shot_start != sum(p.record_count for p in captures[:i]) for i, c in enumerate(captures)):
            warnings.append("Saved waveform record ranges contain a gap.")
            complete = False
        current = None if failed else math.fsum(value * (weight / count) for value, weight in weighted)
        if current is not None and not math.isfinite(current):
            current = None
            warnings.append("Weighted current mean is not finite.")
        points.append(LangmuirIVPoint(index, captures[0].bias_v, current,
            sum(c.record_count for c in captures), count, expected, min(selected), min(selected), max(selected),
            spacing, complete, tuple(dict.fromkeys(warnings))))
    warnings = list(data.warnings)
    if run_conversions and any(value != run_conversions[0] for value in run_conversions[1:]):
        warnings.append("Current conversion settings vary across the run; inspect recorded configuration or supply explicit overrides.")
    return LangmuirAnalysisResult(data.run_id, data.name, data.status, config, tuple(points),
        tuple(c.provenance() for c in data.captures), tuple(warnings), data.pressure_summary_mtorr,
        data.lifecycle_status, data.capture_status, data.end_reason)


def write_langmuir_analysis_revision(data_path, result):
    """Append a derived revision after verifying its raw inputs remain unchanged."""
    reader = ExperimentReader(str(data_path), "langmuir")
    try:
        entry = reader.get_run(uuid.UUID(result.run_id)).get_record()
        inventory = dict(entry.list_resources())
        for source in result.sources:
            if inventory.get(source["filename"]) != WAVEFORM_RESOURCE:
                raise ValueError("Analysis input is no longer a registered Langmuir waveform.")
            with entry.resource(source["filename"], WAVEFORM_RESOURCE, "rb") as resource:
                if _digest(resource.name) != source["sha256"]:
                    raise ValueError("Analysis input changed; reload before saving a revision.")
        identity = uuid.uuid4()
        filename = f"langmuir_iv_analysis_{identity}.json"
        value = dict(result.to_dict(), analysis_id=str(identity), created_at=time.time())
        with entry.resource(filename, ANALYSIS_RESOURCE_TYPE, "w") as resource:
            json.dump(value, resource, allow_nan=False, separators=(",", ":"))
            resource.flush()
            os.fsync(resource.fileno())
        return filename
    finally:
        reader.close()


def export_langmuir_csv(path, result_or_results):
    """Export one or more curves with units, reduction settings, and provenance."""
    results = (result_or_results,) if isinstance(result_or_results, LangmuirAnalysisResult) else tuple(result_or_results)
    fields = ["run_id", "name", "run_status", "pressure_summary_mtorr", "bias_index", "bias_v", "current_a",
              "center_seconds", "width_seconds", "record_count", "contributor_count", "expected_contributor_count",
              "sample_count", "min_sample_count", "max_sample_count", "sample_spacing_seconds", "complete",
              "warnings", "analysis_algorithm", "config_json", "sources_json"]
    with Path(path).open("w", newline="", encoding="utf-8") as output:
        writer = csv.DictWriter(output, fieldnames=fields)
        writer.writeheader()
        for result in results:
            for point in result.points:
                row = asdict(point)
                row.update(run_id=result.run_id, name=result.name, run_status=result.status,
                    pressure_summary_mtorr=result.pressure_summary_mtorr,
                    center_seconds=result.config.center_seconds, width_seconds=result.config.width_seconds,
                    warnings="; ".join((*result.warnings, *point.warnings)), analysis_algorithm=ANALYSIS_VERSION,
                    config_json=json.dumps(result.config.to_dict(), allow_nan=False, sort_keys=True),
                    sources_json=json.dumps([source for source in result.sources if source["bias_index"] == point.bias_index],
                                            allow_nan=False, sort_keys=True))
                writer.writerow(row)
