import json
import struct
import uuid
from types import SimpleNamespace

import numpy as np
import pytest

from chamber_ctl.data.langmuir_preview import (
    LangmuirPreview, MAX_PREVIEW_PAYLOAD_BYTES, PREVIEW_SAMPLE_LIMIT,
    build_langmuir_preview,
)
from chamber_ctl.langmuir import LangmuirSettings, probe_current_a, probe_voltage_v


def batch(count=12, samples=101):
    axis = np.arange(samples, dtype=np.float64) * 1e-8 - 2e-7
    values = np.arange(count * samples, dtype=np.float64).reshape(count, samples) / 1000
    return SimpleNamespace(channels={1: values, 2: -values}, time_seconds=axis,
        captured_at_unix_ns=np.arange(count, dtype=np.int64) + 1_700_000_000_000_000_000,
        metadata={"source_kind": "mxo", "source_id": "scope", "capture_id": str(uuid.UUID(int=3))},
        count=count)


def preview(value=None, **kwargs):
    return build_langmuir_preview(value or batch(), run_id=uuid.UUID(int=2),
        bias_index=4, bias_v=-17.5, shot_start=kwargs.pop("shot_start", 0),
        settings=LangmuirSettings(), **kwargs)


def change_header(payload, change):
    size = struct.unpack("!I", payload[4:8])[0]
    header = json.loads(payload[8:8 + size])
    change(header)
    encoded = json.dumps(header).encode()
    return payload[:4] + struct.pack("!I", len(encoded)) + encoded + payload[8 + size:]


def test_preview_round_trip_keeps_both_channels_and_pretrigger_axis():
    raw = batch()
    original = {channel: values.copy() for channel, values in raw.channels.items()}
    decoded = LangmuirPreview.decode(preview(raw).encode())
    assert decoded.metadata["total_count"] == 12
    assert decoded.metadata["included_count"] == 8
    assert decoded.metadata["shot_start"] == 4
    assert decoded.metadata["bias_index"] == 4
    assert decoded.metadata["bias_v"] == -17.5
    assert decoded.metadata["capture_id"] == raw.metadata["capture_id"]
    np.testing.assert_array_equal(decoded.time_seconds, raw.time_seconds)
    np.testing.assert_array_equal(decoded.captured_at_unix_ns, raw.captured_at_unix_ns[-8:])
    for channel, values in original.items():
        assert decoded.channels[channel].dtype == np.dtype("float32")
        np.testing.assert_array_equal(decoded.channels[channel], values[-8:].astype(np.float32))
        np.testing.assert_array_equal(raw.channels[channel], values)
    probe = decoded.metadata["probe_configuration"]
    assert probe["current_probe_ratio"] == 50 and probe["voltage_probe_ratio"] == 10
    assert probe["sense_resistance_ohm"] == 1000 and probe["current_sign"] == -1
    np.testing.assert_allclose(probe_current_a(decoded, probe), -decoded.channels[2] / 1000)
    np.testing.assert_allclose(probe_voltage_v(decoded, probe), decoded.channels[1])


def test_large_display_is_bounded_and_keeps_actual_selected_times():
    raw = batch(count=50, samples=20_003)
    result = preview(raw)
    encoded = result.encode()
    assert len(encoded) <= MAX_PREVIEW_PAYLOAD_BYTES
    assert len(result.time_seconds) <= PREVIEW_SAMPLE_LIMIT
    assert result.metadata["original_samples"] == 20_003
    assert result.metadata["total_count"] == 50
    assert result.metadata["included_count"] == 8
    stride, count = result.metadata["sample_stride"], result.metadata["included_count"]
    np.testing.assert_array_equal(result.time_seconds, raw.time_seconds[::stride])
    np.testing.assert_array_equal(result.channels[2], raw.channels[2][-count:, ::stride].astype(np.float32))
    assert result.time_seconds[0] < 0
    assert LangmuirPreview.decode(encoded).metadata == result.metadata


def test_last_batch_describes_full_completed_point_and_selected_shot_indices():
    result = preview(batch(count=3), shot_start=500, total_count=503)
    assert result.metadata["total_count"] == 503
    assert result.metadata["included_count"] == 3
    assert result.metadata["shot_start"] == 500


def test_legacy_individual_preview_still_decodes():
    def legacy(header):
        header["metadata"]["schema_version"] = 1
        for key in ("waveform_mode", "averaging_count_requested", "averaging_count_confirmed"):
            del header["metadata"][key]
    decoded = LangmuirPreview.decode(change_header(preview().encode(), legacy))
    assert decoded.metadata["schema_version"] == 1
    assert decoded.metadata["included_count"] == 8


def test_average_preview_keeps_confirmed_contribution_count():
    raw = batch(count=1)
    raw.metadata.update(waveform_mode="average", averaging_count_requested=500, averaging_counts_confirmed=[500])
    settings = LangmuirSettings()
    settings.data["waveform_mode"] = "average"
    value = build_langmuir_preview(raw, run_id=uuid.UUID(int=2), bias_index=0,
        bias_v=-10., shot_start=0, settings=settings, total_count=1)
    decoded = LangmuirPreview.decode(value.encode())
    assert decoded.metadata["waveform_mode"] == "average"
    assert decoded.metadata["averaging_count_confirmed"] == 500
    raw.metadata["averaging_counts_confirmed"] = [499]
    with pytest.raises(ValueError, match="Incomplete"):
        build_langmuir_preview(raw, run_id=uuid.UUID(int=2), bias_index=0,
            bias_v=-10., shot_start=0, settings=settings, total_count=1)


@pytest.mark.parametrize("change", [
    lambda h: h.update(samples=10**20),
    lambda h: h.update(channels=[1, 1]),
    lambda h: h["metadata"].update(included_count=100000),
    lambda h: h["metadata"].update(run_id=42),
    lambda h: h["metadata"].update(schema_version=True),
    lambda h: h["metadata"].update(shot_start=12),
    lambda h: h["metadata"].update(bias_v=float("nan")),
    lambda h: h["metadata"]["probe_configuration"].update(sense_resistance_ohm=0),
])
def test_malformed_headers_are_rejected(change):
    with pytest.raises(ValueError):
        LangmuirPreview.decode(change_header(preview().encode(), change))


@pytest.mark.parametrize("payload", [b"", b"PK\x03\x04" + b"0" * 100,
    b"LPW1" + struct.pack("!I", 8193) + b"0" * 8193,
    b"LPW1" + b"0" * MAX_PREVIEW_PAYLOAD_BYTES])
def test_unknown_or_oversized_payloads_are_rejected(payload):
    with pytest.raises(ValueError):
        LangmuirPreview.decode(payload)


def test_truncated_extra_and_nonfinite_array_bytes_are_rejected():
    payload = preview().encode()
    for malformed in (payload[:-1], payload + b"0"):
        with pytest.raises(ValueError, match="byte count"):
            LangmuirPreview.decode(malformed)
    size = struct.unpack("!I", payload[4:8])[0]
    malformed = payload[:8 + size] + struct.pack("<d", float("nan")) + payload[16 + size:]
    with pytest.raises(ValueError, match="finite"):
        LangmuirPreview.decode(malformed)
