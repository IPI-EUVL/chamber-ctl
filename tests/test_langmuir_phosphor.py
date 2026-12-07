from collections import deque
from dataclasses import replace
import threading
import time
import tkinter as tk
import uuid

import numpy as np
import pytest

from chamber_ctl.data.langmuir_preview import LangmuirPreview
from chamber_ctl.gui.langmuir import LangmuirStatusInterface
from chamber_ctl.gui.langmuir_preview import LangmuirPhosphor, preview_signals
from chamber_ctl.langmuir import LangmuirSettings


def preview(*, run_id=None, point=0, timestamp=100):
    settings = LangmuirSettings().data
    keys = ("current_channel", "voltage_channel", "sense_resistance_ohm", "current_sign",
            "current_probe_ratio", "voltage_probe_ratio", "current_waveform_scale", "voltage_waveform_scale")
    config = {key: settings[key] for key in keys}
    config.update(current_channel=2, voltage_channel=1, current_waveform_scale=50., current_sign=-1,
                  sense_resistance_ohm=1000., voltage_waveform_scale=10.)
    channels = {2: np.array([[0., 1., 2., 1.], [0., 2., 1., 0.]], dtype=np.float32),
                1: np.ones((2, 4), dtype=np.float32)}
    return LangmuirPreview(channels, np.arange(4, dtype=np.float64) * 1e-6,
        np.array([timestamp, timestamp + 1], dtype=np.int64),
        dict(schema_version=1, run_id=run_id or str(uuid.uuid4()), capture_id=str(uuid.uuid4()),
             bias_index=point, bias_v=-150 + point, shot_start=498, total_count=500, included_count=2,
             original_samples=4, sample_stride=1, probe_configuration=config,
             source_kind="simulated", source_id="preview-test"))


@pytest.fixture(scope="module")
def tk_host():
    root = tk.Tk()
    root.withdraw()
    yield root
    root.destroy()


@pytest.fixture
def view(tk_host):
    root = tk.Toplevel(tk_host)
    root.withdraw()
    widget = LangmuirPhosphor(root)
    widget.pack(fill=tk.BOTH, expand=True)
    yield widget
    widget.close()
    root.destroy()


def test_current_and_voltage_use_captured_scaling_without_altering_raw_data():
    data = preview()
    signals = preview_signals(data)
    np.testing.assert_array_equal(signals["Probe current (mA)"][0], data.channels[2] * -50)
    np.testing.assert_array_equal(signals["Probe voltage (V)"][0], data.channels[1] * 10)
    np.testing.assert_array_equal(data.channels[2][0], [0, 1, 2, 1])
    assert signals["CH2 raw (V)"][0] is data.channels[2]


def test_display_identifies_channel_and_reports_selected_sample_range(view):
    data = preview()
    view.accept(data)
    assert "Probe current from CH2" in view.scope.ax.get_title()
    assert "displayed min -100, max -0, peak-to-peak 100 mA" in view._detail_label["text"]
    assert "samples are constant" not in view._detail_label["text"]
    view._selection.set("Probe voltage (V)")
    view._redraw()
    assert "Probe voltage from CH1" in view.scope.ax.get_title()
    assert "displayed min 10, max 10, peak-to-peak 0 V" in view._detail_label["text"]
    assert "samples are constant" in view._detail_label["text"]
    assert "Check channel selection and scope range" in view._detail_label["text"]
    view._selection.set("CH2 raw (V)")
    view._redraw()
    assert "displayed min 0, max 2, peak-to-peak 2 V" in view._detail_label["text"]
    assert "samples are constant" not in view._detail_label["text"]


def test_flat_current_and_pulsed_other_channel_remain_distinguishable(view):
    data = preview()
    data.channels[2].fill(-20.014659)
    data.channels[1][:] = np.array([-.1, .2, .1, -.1], dtype=np.float32)
    data.metadata["probe_configuration"]["current_waveform_scale"] = 1.
    view.accept(data)
    assert "Probe current from CH2" in view._detail_label["text"]
    assert "peak-to-peak 0 mA" in view._detail_label["text"]
    assert "samples are constant" in view._detail_label["text"]
    view._selection.set("CH1 raw (V)")
    view._redraw()
    assert "peak-to-peak 0.3 V" in view._detail_label["text"]
    assert "samples are constant" not in view._detail_label["text"]
    assert len(np.flatnonzero(view.scope.buf.sum(axis=1))) > 1


def test_average_preview_uses_confirmed_count_and_captured_conversion(view):
    data = preview()
    data = replace(data, channels={key: value[:1] for key, value in data.channels.items()},
                   captured_at_unix_ns=data.captured_at_unix_ns[:1],
                   metadata=dict(data.metadata, schema_version=2, waveform_mode="average",
                                 averaging_count_requested=50, averaging_count_confirmed=50,
                                 total_count=1, included_count=1, shot_start=0))
    data = LangmuirPreview.decode(data.encode())
    view.accept(data)
    assert "average of 50 acquisitions (confirmed)" in view.scope.ax.get_title()
    assert "1 of 1 averaged waveforms" in view._detail_label["text"]
    assert "50 acquisitions confirmed (50 requested)" in view._detail_label["text"]
    assert "individual acquisitions are not saved" in view._detail_label["text"]
    signals = preview_signals(data)
    assert signals["CH2 average (V)"][0] is data.channels[2]
    assert "CH2 raw (V)" not in signals
    np.testing.assert_array_equal(signals["Probe current (mA)"][0], data.channels[2] * -50)
    # Later individual points must return to the ordinary title and raw labels.
    view.accept(preview(run_id=data.metadata["run_id"], point=1))
    assert "average of" not in view.scope.ax.get_title()
    assert "CH2 raw (V)" in view._selector["values"]


def test_average_preview_does_not_present_requested_count_as_confirmed(view):
    data = preview()
    data.metadata.update(waveform_mode="average", averaging_count_requested=500,
                         averaging_count_confirmed=None)
    view.accept(data)
    assert "count unconfirmed" in view.scope.ax.get_title()
    assert "Averaging count unconfirmed (500 requested)" in view._detail_label["text"]
    assert "500 acquisitions confirmed" not in view._detail_label["text"]


def test_completed_point_stays_visible_and_next_point_replaces_it(view):
    first = preview()
    view.accept(first, time.monotonic() - 10)
    before = view.scope.buf.copy()
    assert before.sum() > 0
    assert "-150 V" in view._point_label["text"]
    assert "2 of 500" in view._detail_label["text"]
    for _ in range(5):
        view.refresh()
        view.scope._tick_render()
    np.testing.assert_array_equal(view.scope.buf, before)
    second = preview(run_id=first.metadata["run_id"], point=1, timestamp=200)
    view.accept(second)
    # The second point replaces rather than accumulating traces from the first.
    np.testing.assert_array_equal(view.scope.buf, before)
    assert "-149 V" in view._point_label["text"]
    assert view._displayed is second


def test_pause_holds_display_then_resumes_at_latest_completed_point(view):
    first = preview()
    view.accept(first)
    view.toggle_pause()
    second = preview(run_id=first.metadata["run_id"], point=1, timestamp=200)
    view.accept(second)
    assert view._displayed is first
    assert "Updates paused" in view._detail_label["text"]
    view.toggle_pause()
    assert view._displayed is second
    view.clear()
    assert not view.scope.buf.any()
    assert "does not change the saved" in view._detail_label["text"]


def test_replayed_or_older_points_never_replace_newer_preview(view):
    first = preview(point=2, timestamp=300)
    view.accept(first)
    view.accept(first)
    view.accept(preview(run_id=first.metadata["run_id"], point=1, timestamp=400))
    assert view._displayed is first
    # Different instruments may use unrelated local clock epochs.
    newer_run = preview(timestamp=200)
    view.accept(newer_run)
    assert view._displayed is newer_run
    view.accept(first)
    assert view._displayed is newer_run


def test_channel_selection_manual_range_and_invalid_range(view):
    view.accept(preview())
    view._selection.set("CH2 raw (V)")
    view._redraw()
    assert view.scope.ax.get_ylabel() == "Voltage (V)"
    view._minimum.set("-5")
    view._maximum.set("5")
    view._manual_range()
    assert (view.scope.vmin, view.scope.vmax) == (-5, 5)
    view._maximum.set("-6")
    view._manual_range()
    view.refresh()
    assert "finite and increasing" in view._detail_label["text"]
    assert (view.scope.vmin, view.scope.vmax) == (-5, 5)
    view._maximum.set("5")
    view._manual_range()
    assert "Cannot display" not in view._detail_label["text"]


def test_dds_callback_bounds_queue_and_ignores_invalid_preview():
    interface = object.__new__(LangmuirStatusInterface)
    interface._lock = threading.Lock()
    interface._previews = deque(maxlen=1)
    interface._preview_latest = None
    interface._preview_runs = set()
    first, second = preview(), preview(timestamp=200)
    interface._receive_preview(first.encode())
    interface._receive_preview(b"malformed")
    interface._receive_preview(second.encode())
    interface._receive_preview(first.encode())
    queued = interface.drain_previews()
    assert len(queued) == 1
    assert queued[0][0].metadata["capture_id"] == second.metadata["capture_id"]
    assert interface.drain_previews() == []
