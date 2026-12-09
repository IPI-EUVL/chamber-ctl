"""Bounded display previews, separate from the lossless Langmuir artifacts."""
from __future__ import annotations

from dataclasses import dataclass
import json
import math
import struct
import uuid

import numpy as np
from euv_acquisition.waveforms import validate_averaging_metadata
from chamber_ctl.langmuir import LangmuirSettings


MAX_PREVIEW_PAYLOAD_BYTES = 60_000
MAX_PREVIEW_METADATA_BYTES = 8_192
PREVIEW_TRACE_LIMIT = 8
PREVIEW_SAMPLE_LIMIT = 2_048
_MAGIC = b"LPW1"
_PROBE_FIELDS = ("current_channel", "voltage_channel", "sense_resistance_ohm", "current_sign",
                 "current_probe_ratio", "voltage_probe_ratio", "current_waveform_scale", "voltage_waveform_scale")
_METADATA_FIELDS = {"schema_version", "run_id", "capture_id", "bias_index", "bias_v", "shot_start",
                    "total_count", "included_count", "original_samples", "sample_stride",
                    "probe_configuration", "source_kind", "source_id"}
_AVERAGING_FIELDS = {"waveform_mode", "averaging_count_requested", "averaging_count_confirmed"}


def _integer(value, minimum, maximum):
    return isinstance(value, int) and not isinstance(value, bool) and minimum <= value <= maximum


@dataclass(frozen=True)
class LangmuirPreview:
    channels: dict[int, np.ndarray]
    time_seconds: np.ndarray
    captured_at_unix_ns: np.ndarray
    metadata: dict

    def __post_init__(self):
        self._validate()

    def _validate(self):
        meta = self.metadata
        if not isinstance(meta, dict) or not _integer(meta.get("schema_version"), 1, 2):
            raise ValueError("Unsupported Langmuir preview metadata.")
        fields = _METADATA_FIELDS | (_AVERAGING_FIELDS if meta["schema_version"] == 2 else set())
        if set(meta) != fields:
            raise ValueError("Unsupported Langmuir preview metadata.")
        if meta["schema_version"] == 2:
            requested, confirmed = meta["averaging_count_requested"], meta["averaging_count_confirmed"]
            if (meta["waveform_mode"] not in ("individual", "average")
                    or not _integer(requested, 1, 100_000) or not _integer(confirmed, 1, requested)
                    or confirmed != requested):
                raise ValueError("Invalid preview averaging count.")
            if meta["waveform_mode"] == "individual" and requested != 1:
                raise ValueError("Individual previews cannot contain averaged waveforms.")
            if meta["waveform_mode"] == "average" and (meta["included_count"] != 1 or meta["total_count"] != 1):
                raise ValueError("An averaged point preview must contain one waveform record.")
        for key in ("run_id", "capture_id"):
            if not isinstance(meta[key], str):
                raise ValueError(f"Invalid preview {key}.")
            uuid.UUID(meta[key])
        for key in ("bias_index", "shot_start"):
            if not _integer(meta[key], 0, 100_000_000):
                raise ValueError(f"Invalid preview {key}.")
        if not _integer(meta["total_count"], 1, 100_000):
            raise ValueError("Invalid preview batch count.")
        if not _integer(meta["included_count"], 1, min(meta["total_count"], PREVIEW_TRACE_LIMIT)):
            raise ValueError("Invalid preview trace count.")
        if meta["shot_start"] + meta["included_count"] > meta["total_count"]:
            raise ValueError("Preview traces exceed the completed bias point.")
        if not _integer(meta["original_samples"], 2, 100_000_000) or not _integer(meta["sample_stride"], 1, 100_000_000):
            raise ValueError("Invalid preview sample selection.")
        if not isinstance(meta["bias_v"], (int, float)) or not math.isfinite(meta["bias_v"]):
            raise ValueError("Invalid preview bias.")
        if any(not isinstance(meta[key], str) or not meta[key].strip() for key in ("source_kind", "source_id")):
            raise ValueError("Preview source identity is missing.")
        probe = meta["probe_configuration"]
        if not isinstance(probe, dict) or set(probe) != set(_PROBE_FIELDS):
            raise ValueError("Invalid preview probe configuration.")
        if probe["current_sign"] not in (-1, 1):
            raise ValueError("Invalid preview current sign.")
        for key in _PROBE_FIELDS[2:]:
            if key == "current_sign":
                continue
            if not isinstance(probe[key], (int, float)) or not math.isfinite(probe[key]) or probe[key] <= 0:
                raise ValueError("Invalid preview conversion factor.")
        if not isinstance(self.channels, dict) or not 1 <= len(self.channels) <= 4:
            raise ValueError("Invalid preview channels.")
        if any(not _integer(channel, 1, 4) for channel in self.channels):
            raise ValueError("Invalid preview channel number.")
        if (not _integer(probe["current_channel"], 1, 4) or not _integer(probe["voltage_channel"], 0, 4)
                or probe["current_channel"] not in self.channels
                or (probe["voltage_channel"] and probe["voltage_channel"] not in self.channels)):
            raise ValueError("Preview channels do not match the probe configuration.")
        axis = np.asarray(self.time_seconds)
        samples = (meta["original_samples"] + meta["sample_stride"] - 1) // meta["sample_stride"]
        if axis.dtype != np.dtype("float64") or axis.shape != (samples,) or not 2 <= samples <= PREVIEW_SAMPLE_LIMIT:
            raise ValueError("Invalid preview time axis.")
        if not np.isfinite(axis).all() or not (np.diff(axis) > 0).all():
            raise ValueError("Preview time axis must be finite and increasing.")
        for values in self.channels.values():
            array = np.asarray(values)
            if (array.dtype != np.dtype("float32") or array.shape != (meta["included_count"], samples)
                    or not np.isfinite(array).all()):
                raise ValueError("Invalid preview waveform array.")
        timestamps = np.asarray(self.captured_at_unix_ns)
        if (timestamps.dtype != np.dtype("int64") or timestamps.shape != (meta["included_count"],)
                or (timestamps < 0).any()):
            raise ValueError("Invalid preview capture timestamps.")

    def encode(self):
        self._validate()
        header = json.dumps({"metadata": self.metadata, "channels": sorted(self.channels),
                             "samples": len(self.time_seconds)}, allow_nan=False, separators=(",", ":")).encode()
        if len(header) > MAX_PREVIEW_METADATA_BYTES:
            raise ValueError("Langmuir preview metadata is too large.")
        payload = (_MAGIC + struct.pack("!I", len(header)) + header
                   + self.time_seconds.astype("<f8", copy=False).tobytes()
                   + self.captured_at_unix_ns.astype("<i8", copy=False).tobytes()
                   + b"".join(self.channels[channel].astype("<f4", copy=False).tobytes()
                              for channel in sorted(self.channels)))
        if len(payload) > MAX_PREVIEW_PAYLOAD_BYTES:
            raise ValueError("Langmuir preview exceeds the DDS payload limit.")
        return payload

    @classmethod
    def decode(cls, payload):
        # A fixed numeric layout avoids pickle, archive decompression, and
        # allocation from untrusted shape headers. Verify all lengths first.
        if (not isinstance(payload, bytes) or not 8 <= len(payload) <= MAX_PREVIEW_PAYLOAD_BYTES
                or payload[:4] != _MAGIC):
            raise ValueError("Invalid Langmuir preview payload.")
        size = struct.unpack("!I", payload[4:8])[0]
        if not 1 <= size <= MAX_PREVIEW_METADATA_BYTES or size + 8 > len(payload):
            raise ValueError("Invalid Langmuir preview header length.")
        try:
            header = json.loads(payload[8:8 + size])
            if not isinstance(header, dict) or set(header) != {"metadata", "channels", "samples"}:
                raise ValueError("Invalid Langmuir preview header.")
            meta, channels, samples = header["metadata"], header["channels"], header["samples"]
            if not isinstance(meta, dict):
                raise ValueError("Invalid Langmuir preview metadata.")
            count = meta.get("included_count")
            if (not _integer(count, 1, PREVIEW_TRACE_LIMIT) or not _integer(samples, 2, PREVIEW_SAMPLE_LIMIT)
                    or not isinstance(channels, list) or not 1 <= len(channels) <= 4
                    or any(not _integer(channel, 1, 4) for channel in channels) or len(set(channels)) != len(channels)):
                raise ValueError("Invalid Langmuir preview array dimensions.")
            offset = 8 + size
            expected = offset + samples * 8 + count * 8 + len(channels) * count * samples * 4
            if len(payload) != expected:
                raise ValueError("Langmuir preview byte count does not match its dimensions.")
            axis = np.frombuffer(payload, dtype="<f8", count=samples, offset=offset).copy()
            offset += samples * 8
            timestamps = np.frombuffer(payload, dtype="<i8", count=count, offset=offset).copy()
            offset += count * 8
            values = {}
            for channel in channels:
                values[channel] = np.frombuffer(payload, dtype="<f4", count=count * samples,
                                                 offset=offset).reshape(count, samples).copy()
                offset += count * samples * 4
            return cls(values, axis, timestamps, meta)
        except (KeyError, TypeError, UnicodeError, OverflowError) as exc:
            raise ValueError(f"Invalid Langmuir preview: {exc}") from exc


def build_langmuir_preview(batch, *, run_id, bias_index, bias_v, shot_start, settings, total_count=None):
    values = settings.data if hasattr(settings, "data") else settings
    config = LangmuirSettings.decode(json.dumps(values)).capture_config()
    confirmed = validate_averaging_metadata(batch, config, require_complete=True)
    samples = len(batch.time_seconds)
    count = min(PREVIEW_TRACE_LIMIT, batch.count)
    sample_budget = ((MAX_PREVIEW_PAYLOAD_BYTES - MAX_PREVIEW_METADATA_BYTES - 8 - count * 8)
                     // (8 + len(batch.channels) * count * 4))
    stride = max(1, math.ceil(samples / min(PREVIEW_SAMPLE_LIMIT, sample_budget)))
    capture_id = batch.metadata.get("capture_id") or str(uuid.uuid5(uuid.UUID(str(run_id)), f"bias:{bias_index}:shot:{shot_start}"))
    metadata = dict(schema_version=2, run_id=str(run_id), capture_id=str(capture_id),
        waveform_mode=config.waveform_mode, averaging_count_requested=config.averaging_count,
        averaging_count_confirmed=confirmed[-1] if confirmed else 0,
        bias_index=bias_index, bias_v=bias_v, shot_start=shot_start,
        total_count=shot_start + batch.count if total_count is None else total_count,
        included_count=count, original_samples=samples, sample_stride=stride,
        probe_configuration={key: values[key] for key in _PROBE_FIELDS},
        source_kind=batch.metadata.get("source_kind") or values["source_kind"],
        source_id=batch.metadata.get("source_id") or values["source_id"] or f"{values['source_kind']}-local")
    while True:
        metadata = dict(metadata, included_count=count, sample_stride=stride,
                        shot_start=shot_start + batch.count - count)
        preview = LangmuirPreview(
            {channel: np.asarray(data[-count:, ::stride], dtype=np.float32).copy()
             for channel, data in batch.channels.items()},
            np.asarray(batch.time_seconds[::stride], dtype=np.float64).copy(),
            np.asarray(batch.captured_at_unix_ns[-count:], dtype=np.int64).copy(), metadata)
        try:
            preview.encode()
            return preview
        except ValueError as exc:
            if "payload limit" not in str(exc):
                raise
            stride *= 2
