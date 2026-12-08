"""Saved pressure and photodiode observations alongside Langmuir waveforms.

The two instruments have independent clocks. Curves and capture-window markers
use controller-host observation/receipt times, not an inferred pulse alignment.
"""
from __future__ import annotations

from collections import Counter
import csv
from dataclasses import dataclass
import hashlib
import json
import math
import os
import uuid

import numpy as np

from chamber_ctl.data.calibration import CalibrationProfile


PRESSURE_RESOURCE = "langmuir_pressure.jsonl"
INTENSITY_RESOURCE = "euv_intensity_pulses.jsonl"
SESSION_RESOURCE = "euv_intensity_session.json"
TIMING_NOTE = ("Elapsed controller-host time: pressure observation timestamps and EUV report receipt timestamps. "
    "EUV uses the saved calibrated rolling dose rate, with no additional smoothing. "
    "Highlighted intervals are host capture requests, including instrument/transfer delays; "
    "the instruments are not hardware synchronized and these are not pulse-to-pulse matches.")


def _number(value):
    try:
        return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
    except OverflowError:
        return False


def _timestamp(value):
    return type(value) is int and 0 <= value <= np.iinfo(np.int64).max


def _cancelled(cancel):
    if cancel is not None and cancel.is_set():
        raise InterruptedError("Langmuir conditions loading cancelled.")


@dataclass(frozen=True)
class ConditionSeries:
    elapsed_seconds: np.ndarray
    values: np.ndarray
    unit: str
    label: str
    timestamp_basis: str
    statuses: tuple[str, ...]
    source_resource: str
    recorded_at_unix_ns: np.ndarray
    source_lines: tuple[int | None, ...]
    source_resources: tuple[str, ...] = ()


@dataclass(frozen=True)
class CaptureInterval:
    bias_index: int
    bias_v: float
    capture_id: str
    start_seconds: float
    end_seconds: float


@dataclass(frozen=True)
class LangmuirConditions:
    origin_unix_ns: int
    pressure: ConditionSeries
    intensity: ConditionSeries
    capture_intervals: tuple[CaptureInterval, ...]
    warnings: tuple[str, ...]
    sources: tuple[dict, ...]
    timing_note: str = TIMING_NOTE


class _Rows:
    def __init__(self, issues, label, *, maximum_gap_ns=None):
        self.rows = []
        self.issues, self.label = issues, label
        self.maximum_gap_ns = maximum_gap_ns
        self.pending_gap = None
        self.resources = []

    def append(self, timestamp, value, status, line, resource=None):
        if not _timestamp(timestamp):
            self.pending_gap = "record has no valid host timestamp"
            self.issues[f"{self.label}: records without a valid host timestamp were omitted"] += 1
            return
        previous = self.rows[-1][0] if self.rows else None
        reason = self.pending_gap
        if previous is not None:
            if timestamp < previous:
                reason = "host clock moved backwards"
            elif self.maximum_gap_ns is not None and timestamp - previous > self.maximum_gap_ns:
                reason = "more than 3 s without pressure observations"
        if reason and previous is not None:
            self.rows.append((timestamp, math.nan, reason, None))
            self.resources.append(resource)
            self.issues[f"{self.label}: {reason}"] += 1
        self.pending_gap = None
        self.rows.append((timestamp, value, status, line))
        self.resources.append(resource)

    def series(self, origin, unit, label, basis, resource):
        stamps = np.asarray([row[0] for row in self.rows], dtype=np.int64)
        # Subtract integers first to retain nanosecond precision at Unix epochs.
        elapsed = (stamps - origin).astype(np.float64) / 1e9
        values = np.asarray([row[1] for row in self.rows], dtype=np.float64)
        for array in (stamps, elapsed, values):
            array.flags.writeable = False
        return ConditionSeries(elapsed, values, unit, label, basis,
            tuple(row[2] for row in self.rows), resource, stamps, tuple(row[3] for row in self.rows),
            tuple(value or resource for value in self.resources))


def _json_lines(entry, name, kind, sources, issues, cancel, rows):
    """Stream optional observations; retain good rows around a damaged append."""
    digest = hashlib.sha256()
    try:
        with entry.resource(name, kind, "rb") as source:
            before = os.fstat(source.fileno())
            for line_number, line in enumerate(source, 1):
                _cancelled(cancel)
                digest.update(line)
                try:
                    value = json.loads(line)
                    if not isinstance(value, dict):
                        raise ValueError("Expected an observation object.")
                except (ValueError, UnicodeError):
                    issues[f"{name}: malformed records were omitted"] += 1
                    rows.pending_gap = "malformed observation"
                    continue
                yield line_number, value
            after = os.fstat(source.fileno())
            if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                issues[f"{name}: file changed during loading; reload for a complete snapshot"] += 1
            sources.append(dict(filename=name, sha256=digest.hexdigest()))
    except InterruptedError:
        raise
    except OSError as exc:
        issues[f"{name}: unavailable ({exc})"] += 1


def _pressure_value(observation):
    if observation.get("fresh") is not True:
        return math.nan, "stale or unavailable pressure observation"
    state = observation.get("state")
    if not isinstance(state, dict):
        return math.nan, "pressure state missing"
    control = state.get("control")
    control = control if isinstance(control, dict) else {}
    if control.get("readings_valid") is True and _number(control.get("pressure_mtorr")):
        value = float(control["pressure_mtorr"])
        settings = control.get("settings")
        channel = settings.get("gauge_id", "unspecified") if isinstance(settings, dict) else "unspecified"
        return (value, f"valid controller pressure ({channel})") if value >= 0 else (math.nan, "invalid pressure")
    gauges = state.get("gauges")
    gauges = [value for value in gauges if isinstance(value, dict)] if isinstance(gauges, list) else []
    settings = control.get("settings")
    selected = settings.get("gauge_id") if isinstance(settings, dict) else None
    if selected:
        gauges = [gauge for gauge in gauges if gauge.get("channel_id") == selected]
    if len(gauges) != 1:
        return math.nan, "chamber pressure gauge unavailable or ambiguous"
    gauge = gauges[0]
    pressure = gauge.get("pressure_mbar")
    if gauge.get("fresh") is not True or not _number(pressure) or pressure < 0:
        return math.nan, "stale or invalid gauge pressure"
    return float(pressure) * 750.061683, f"valid gauge pressure ({gauge.get('channel_id', 'unknown')})"


def _session(entry, inventory, run_id, sources, issues):
    if inventory.get(SESSION_RESOURCE) != "euv_intensity_session":
        issues["EUV intensity calibration/session metadata is absent"] += 1
        return None
    try:
        with entry.resource(SESSION_RESOURCE, "euv_intensity_session", "rb") as source:
            raw = source.read()
        value = json.loads(raw)
        if value.get("schema_version") != 1 or value.get("run_id") != run_id:
            raise ValueError("session schema or run identity does not match")
        uuid.UUID(value["session_id"])
        key = value["source"]
        if not isinstance(key, dict) or not all(isinstance(key.get(k), str) and key[k]
                for k in ("source_kind", "source_id")):
            raise ValueError("acquisition source identity is missing")
        if value.get("calibration") is None:
            raise ValueError("no calibrated EUV intensity was saved")
        CalibrationProfile.from_dict(value["calibration"])
        sources.append(dict(filename=SESSION_RESOURCE, sha256=hashlib.sha256(raw).hexdigest(),
            session_id=value["session_id"], source=key, calibration=value["calibration"]))
        return value
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        issues[f"EUV intensity session is unusable ({exc})"] += 1
        return None


def load_langmuir_conditions(entry, run_id, captures, *, origin_unix_ns=None, cancel=None, progress=None):
    """Load optional saved observations using an existing read-only library entry.

    Optional damage is reported here and never discards the I–V data. The caller
    owns its reader/thread. No hardware calls, recalibration, or raw writes occur.
    """
    _cancelled(cancel)
    issues, sources = Counter(), []
    inventory = dict(entry.list_resources())
    pressure = _Rows(issues, "Pressure", maximum_gap_ns=3_000_000_000)
    intensity = _Rows(issues, "EUV intensity")
    intervals = []
    fallback = []
    for capture in captures:
        context = capture.acquisition_context
        if not isinstance(context, dict):
            continue
        before, after = context.get("before"), context.get("after")
        before, after = (value if isinstance(value, dict) else {} for value in (before, after))
        start, end = before.get("observed_at_unix_ns"), after.get("observed_at_unix_ns")
        if context.get("timing_basis") == "host_capture_request_window" and _timestamp(start) and _timestamp(end) and end >= start:
            intervals.append((capture.bias_index, capture.bias_v, capture.capture_id, start, end))
        else:
            issues["Some captures have no complete host request interval"] += 1
        for boundary in (before, after):
            observation = boundary.get("pressure")
            if isinstance(observation, dict):
                stamp = observation.get("recorded_at_unix_ns", boundary.get("observed_at_unix_ns"))
                if _timestamp(stamp):
                    fallback.append((stamp, observation, capture.filename, capture.sha256))
    pressure_resource = PRESSURE_RESOURCE
    if inventory.get(PRESSURE_RESOURCE) == "langmuir_pressure":
        previous_basis = None
        for line, value in _json_lines(entry, PRESSURE_RESOURCE, "langmuir_pressure", sources, issues, cancel, pressure):
            stamp = value.get("recorded_at_unix_ns")
            if value.get("run_id") != run_id or value.get("schema_version") != 1:
                sample, status = math.nan, "pressure schema or run identity mismatch"
            else:
                sample, status = _pressure_value(value)
            if math.isfinite(sample):
                state = value.get("state")
                basis = (status, state.get("backend") if isinstance(state, dict) else None)
                if previous_basis is not None and basis != previous_basis:
                    pressure.pending_gap = "pressure channel or measurement basis changed"
                previous_basis = basis
            pressure.append(stamp, sample, status, line)
    elif fallback:
        pressure_resource = "waveform acquisition_context"
        issues["Pressure history is absent; showing sparse capture-boundary observations only"] += 1
        for stamp, observation, name, digest in sorted(fallback, key=lambda item: item[0]):
            sample, status = _pressure_value(observation)
            pressure.append(stamp, sample, status, None, name)
        sources.extend(dict(filename=name, sha256=digest, use="capture-boundary pressure")
                       for name, digest in sorted({(value[2], value[3]) for value in fallback}))
    else:
        issues["No pressure observations were saved"] += 1
    if progress is not None:
        progress(1, 2, PRESSURE_RESOURCE)
    if inventory.get(INTENSITY_RESOURCE) == "euv_intensity_pulses":
        session = _session(entry, inventory, run_id, sources, issues)
        previous_sequence = None
        rate_seen = False
        for line, value in _json_lines(entry, INTENSITY_RESOURCE, "euv_intensity_pulses", sources, issues, cancel, intensity):
            stamp, rate, sequence = value.get("received_at_unix_ns"), value.get("dose_rate_mj_cm2_s"), value.get("sequence")
            analysis = value.get("analysis")
            quality = analysis.get("quality") if isinstance(analysis, dict) else None
            if session is None:
                sample, status = math.nan, "calibrated session metadata unavailable"
            elif value.get("schema_version") != 1 or value.get("session_id") != session["session_id"]:
                sample, status = math.nan, "intensity schema or session identity mismatch"
            elif type(sequence) is not int or sequence < 0:
                sample, status = math.nan, "invalid pulse sequence"
            else:
                if previous_sequence is not None and sequence != previous_sequence + 1:
                    intensity.pending_gap = "missing or repeated pulse sequence"
                duplicate = previous_sequence is not None and sequence <= previous_sequence
                previous_sequence = sequence if previous_sequence is None else max(sequence, previous_sequence)
                if duplicate:
                    sample, status = math.nan, "repeated or out-of-order pulse report"
                elif not _number(rate) or rate < 0 or not math.isfinite(rate * 60):
                    sample, status = math.nan, "rolling rate initializing" if rate is None and not rate_seen else "calibrated rate unavailable"
                else:
                    sample, status = float(rate) * 60, "valid saved calibrated rolling rate"
                    rate_seen = True
                    if type(quality) is not int or quality != 0:
                        status += f"; pulse quality={quality}"
                        issues["EUV pulse quality is flagged or unavailable; the saved rolling rate is retained"] += 1
            intensity.append(stamp, sample, status, line)
    else:
        issues["No EUV intensity observations were saved"] += 1
    if progress is not None:
        progress(2, 2, INTENSITY_RESOURCE)
    _cancelled(cancel)
    for rows in (pressure, intensity):
        invalid = sum(not math.isfinite(row[1]) and row[2] != "rolling rate initializing" for row in rows.rows)
        if invalid:
            issues[f"{rows.label}: invalid, unavailable, or discontinuous observations are shown as gaps"] += invalid
    if not _timestamp(origin_unix_ns):
        stamps = [row[0] for rows in (pressure, intensity) for row in rows.rows]
        stamps.extend(item[3] for item in intervals)
        origin_unix_ns = min(stamps) if stamps else 0
        issues["Elapsed time starts at the earliest available host observation; run start is unavailable"] += 1
    return LangmuirConditions(origin_unix_ns,
        pressure.series(origin_unix_ns, "mTorr", "Chamber pressure", "host recorded_at_unix_ns", pressure_resource),
        intensity.series(origin_unix_ns, "mJ/cm²/min", "EUV intensity", "host received_at_unix_ns", INTENSITY_RESOURCE),
        tuple(CaptureInterval(index, bias, identity, (start-origin_unix_ns)/1e9, (end-origin_unix_ns)/1e9)
              for index, bias, identity, start, end in intervals),
        tuple(f"{message} ({count})" if count > 1 else message for message, count in issues.items()), tuple(sources))


def export_langmuir_conditions_csv(path, data_or_runs):
    """Export saved condition series with their validity and time provenance."""
    runs = (data_or_runs,) if hasattr(data_or_runs, "run_id") else tuple(data_or_runs)
    fields = ("run_id", "name", "measurement", "elapsed_seconds", "host_timestamp_unix_ns", "value", "unit",
        "status", "origin_unix_ns", "timestamp_basis", "source_resource", "source_line", "source_sha256",
        "session_id", "source_kind", "source_id", "calibration_profile_id", "calibration_revision", "calibration_content_hash",
        "session_resource_sha256", "warnings", "timing_note")
    with open(path, "w", newline="", encoding="utf-8") as output:
        writer = csv.DictWriter(output, fieldnames=fields)
        writer.writeheader()
        for data in runs:
            conditions = data.conditions
            if conditions is None:
                continue
            sources = {source["filename"]: source for source in conditions.sources}
            session = sources.get(SESSION_RESOURCE, {})
            source_key, calibration = session.get("source", {}), session.get("calibration", {})
            for kind, series in (("pressure", conditions.pressure), ("euv_intensity", conditions.intensity)):
                for elapsed, stamp, value, status, line, resource in zip(series.elapsed_seconds, series.recorded_at_unix_ns,
                        series.values, series.statuses, series.source_lines,
                        series.source_resources or (series.source_resource,) * len(series.values)):
                    writer.writerow(dict(run_id=data.run_id, name=data.name, measurement=kind,
                        elapsed_seconds=elapsed, host_timestamp_unix_ns=int(stamp), value=value if math.isfinite(value) else "",
                        unit=series.unit, status=status, origin_unix_ns=conditions.origin_unix_ns,
                        timestamp_basis=series.timestamp_basis, source_resource=resource, source_line=line,
                        source_sha256=sources.get(resource, {}).get("sha256", ""),
                        session_id=session.get("session_id", "") if kind == "euv_intensity" else "",
                        source_kind=source_key.get("source_kind", "") if kind == "euv_intensity" else "",
                        source_id=source_key.get("source_id", "") if kind == "euv_intensity" else "",
                        calibration_profile_id=calibration.get("profile_id", "") if kind == "euv_intensity" else "",
                        calibration_revision=calibration.get("revision", "") if kind == "euv_intensity" else "",
                        calibration_content_hash=calibration.get("content_hash", "") if kind == "euv_intensity" else "",
                        session_resource_sha256=session.get("sha256", "") if kind == "euv_intensity" else "",
                        warnings="; ".join(conditions.warnings), timing_note=conditions.timing_note))
