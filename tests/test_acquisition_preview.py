from dataclasses import replace
import io
import hashlib
import queue
import uuid

import numpy as np
import pytest
import segment_bytes

from ipi_ecs.core.transactions import TransactionManager
from ipi_ecs.core.tcp import DELIM, escape_bytes, sliced, unescape_bytes
from ipi_ecs.dds.client import DDSClient
from ipi_ecs.dds.magics import MAGIC_SUBSCRIBED_UPD, MAGIC_TRANSACT, TRANSACT_SET_KV, TRANSOP_STATE_OK

from chamber_ctl.data.acquisition_preview import (
    MAX_PREVIEW_PAYLOAD_BYTES,
    MAX_PREVIEW_SAMPLES_PER_TRACE,
    PREVIEW_TRACE_LIMIT,
    AcquisitionPreview,
    build_acquisition_preview,
)
from euv_acquisition.analysis import analyze_pulse
from euv_acquisition.models import CaptureConfig, CapturedPulse, PulseRecord, SnapshotCloseReason
from euv_acquisition.snapshot import SnapshotStore, read_snapshot


def _snapshot(tmp_path, pulse_count=20):
    config = CaptureConfig(sample_rate_hz=1_000_000.0, window_seconds=4e-6, pretrigger_seconds=1e-6)
    session_id = uuid.uuid4()
    records = []
    for sequence in range(pulse_count):
        samples = np.asarray([0.0, 0.1 + sequence / 100, 0.2, 0.0], dtype=np.float32)
        pulse = CapturedPulse(samples, 1_000 + sequence, 2_000 + sequence)
        records.append(PulseRecord(session_id, sequence, pulse, analyze_pulse(samples, config)))
    store = SnapshotStore(tmp_path)
    manifest = store.write(
        records,
        config,
        SnapshotCloseReason.EXPLICIT_FLUSH,
        source_kind="simulated",
        source_id="preview-fixture",
    )
    return store.path_for(manifest), manifest


def test_preview_round_trip_keeps_latest_full_resolution_traces(tmp_path) -> None:
    path, manifest = _snapshot(tmp_path)
    run_id = uuid.uuid4()

    preview = build_acquisition_preview(path, manifest, context="experiment", run_id=run_id)
    payload = preview.encode()
    decoded = AcquisitionPreview.decode(payload)

    assert len(payload) < MAX_PREVIEW_PAYLOAD_BYTES
    assert decoded.run_id == run_id
    assert decoded.total_pulse_count == 20
    assert decoded.included_pulse_count == PREVIEW_TRACE_LIMIT
    assert decoded.samples_v.shape == (PREVIEW_TRACE_LIMIT, 4)
    assert decoded.sequence.tolist() == list(range(4, 20))
    assert decoded.quality.dtype == np.dtype("uint32")
    assert np.array_equal(decoded.samples_v, preview.samples_v)
    pulses = decoded.to_pulses()
    assert pulses.shape == (PREVIEW_TRACE_LIMIT, 4, 2)
    assert pulses[0, 0, 0] == pytest.approx(-1e-6)


def test_preview_rejects_nonfinite_samples_and_invalid_context(tmp_path) -> None:
    path, manifest = _snapshot(tmp_path, pulse_count=1)
    preview = build_acquisition_preview(path, manifest, context="diagnostic")
    invalid_samples = preview.samples_v.copy()
    invalid_samples[0, 0] = np.nan

    with pytest.raises(ValueError, match="invalid values"):
        replace(preview, samples_v=invalid_samples)
    with pytest.raises(ValueError, match="context"):
        build_acquisition_preview(path, manifest, context="other")


def test_preview_decode_rejects_oversized_and_unknown_archive_fields() -> None:
    with pytest.raises(ValueError, match="size"):
        AcquisitionPreview.decode(b"x" * (MAX_PREVIEW_PAYLOAD_BYTES + 1))

    output = io.BytesIO()
    np.savez_compressed(output, metadata=np.asarray([], dtype=np.uint8), unexpected=np.asarray([1]))
    with pytest.raises(ValueError, match="unknown or missing"):
        AcquisitionPreview.decode(output.getvalue())


def _noisy_snapshot(tmp_path, sample_count):
    config = CaptureConfig(sample_rate_hz=125_000_000.0,
                           window_seconds=sample_count / 125_000_000.0, pretrigger_seconds=1e-6)
    session_id = uuid.uuid4()
    generator = np.random.default_rng(1)
    records = []
    for sequence in range(20):
        samples = generator.normal(0.0, 0.01, sample_count).astype(np.float32)
        pulse = CapturedPulse(samples, 1_800_000_000_000_000_000 + sequence, 1_000 + sequence)
        records.append(PulseRecord(session_id, sequence, pulse, analyze_pulse(samples, config)))
    store = SnapshotStore(tmp_path)
    manifest = store.write(records, config, SnapshotCloseReason.EXPLICIT_FLUSH,
                           source_kind="simulated", source_id="dds-timing-analytic-seed-1")
    return store.path_for(manifest), manifest


def _dds_preview_frames(payload):
    """Exercise the real client/transaction encoders without opening sockets."""
    outgoing = queue.Queue()
    transactions = TransactionManager(outgoing)
    connection = object.__new__(DDSClient)
    connection._DDSClient__is_ready = True
    connection._DDSClient__transactions = transactions
    provider = uuid.uuid4()
    key = b"acquisition_preview"
    connection.set_kv(key, payload, provider, provider)
    publish = bytes([MAGIC_TRANSACT]) + outgoing.get_nowait()
    assert publish[18] == TRANSACT_SET_KV
    assert segment_bytes.decode(publish[19:]) == [provider.bytes, provider.bytes, key, payload]

    subscribed = bytes([MAGIC_SUBSCRIBED_UPD]) + segment_bytes.encode([provider.bytes, key, payload])
    assert segment_bytes.decode(subscribed[1:]) == [provider.bytes, key, payload]
    transactions._send_ret(uuid.uuid4(), bytes([TRANSOP_STATE_OK]) + payload)
    cached_read = bytes([MAGIC_TRANSACT]) + outgoing.get_nowait()
    assert cached_read[18:] == bytes([TRANSOP_STATE_OK]) + payload
    for frame in (publish, subscribed, cached_read):
        assert len(frame) <= 65_535
        escaped, remainder = sliced(escape_bytes(frame) + DELIM)
        assert remainder == b""
        assert unescape_bytes(escaped) == frame
    return publish, subscribed, cached_read


def test_preview_budget_accounts_for_complete_dds_kv_envelopes():
    publish, subscribed, cached_read = _dds_preview_frames(b"x" * MAX_PREVIEW_PAYLOAD_BYTES)
    assert len(publish) == 65_535
    assert len(publish) - MAX_PREVIEW_PAYLOAD_BYTES == 78
    assert len(subscribed) - MAX_PREVIEW_PAYLOAD_BYTES == 42
    assert len(cached_read) - MAX_PREVIEW_PAYLOAD_BYTES == 19


@pytest.mark.parametrize("sample_count", [1_250, MAX_PREVIEW_SAMPLES_PER_TRACE])
@pytest.mark.parametrize("context", ["experiment", "diagnostic"])
def test_noisy_preview_selects_latest_whole_traces_that_fit_dds_without_altering_raw_capture(tmp_path, sample_count, context):
    path, manifest = _noisy_snapshot(tmp_path, sample_count)
    original_digest = hashlib.sha256(path.read_bytes()).digest()
    raw = read_snapshot(path)
    run_id = uuid.uuid4() if context == "experiment" else None

    preview = build_acquisition_preview(path, manifest, context=context, run_id=run_id)
    payload = preview.encode()
    _dds_preview_frames(payload)
    decoded = AcquisitionPreview.decode(payload)

    assert 1 <= decoded.included_pulse_count < PREVIEW_TRACE_LIMIT
    included = decoded.included_pulse_count
    assert decoded.samples_v.shape == (included, sample_count)
    assert np.array_equal(decoded.samples_v, raw.samples_v[-included:])
    assert np.array_equal(decoded.samples_v, preview.samples_v)
    assert np.array_equal(decoded.sequence, raw.sequence[-included:])
    assert np.array_equal(decoded.captured_at_unix_ns, raw.captured_at_unix_ns[-included:])
    assert decoded.total_pulse_count == manifest.pulse_count == 20
    assert (decoded.first_sequence, decoded.final_sequence) == (manifest.first_sequence, manifest.final_sequence)
    assert (decoded.first_capture_unix_ns, decoded.final_capture_unix_ns) == (
        manifest.first_capture_unix_ns, manifest.final_capture_unix_ns)
    assert decoded.sample_rate_hz == raw.capture_config.sample_rate_hz
    assert decoded.window_seconds == raw.capture_config.window_seconds
    assert hashlib.sha256(path.read_bytes()).digest() == original_digest


def test_preview_refuses_to_decimate_when_one_whole_trace_cannot_fit(tmp_path, monkeypatch):
    import chamber_ctl.data.acquisition_preview as preview_module
    path, manifest = _snapshot(tmp_path, pulse_count=1)
    original = path.read_bytes()
    monkeypatch.setattr(preview_module, "MAX_PREVIEW_PAYLOAD_BYTES", 128)

    with pytest.raises(ValueError, match="One full-resolution.*DDS payload limit"):
        build_acquisition_preview(path, manifest, context="diagnostic")
    assert path.read_bytes() == original
