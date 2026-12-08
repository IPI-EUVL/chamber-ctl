from dataclasses import replace
import gc
from queue import Queue
import threading
import time
import tkinter as tk
from types import SimpleNamespace
import uuid
import weakref

import numpy as np
import pytest

from chamber_ctl.data.langmuir_analysis import (
    LangmuirCapture, LangmuirRunData, analyze_langmuir_run,
)
from chamber_ctl.data.langmuir_conditions import TIMING_NOTE
from chamber_ctl.gui.langmuir_analysis import (
    LangmuirAnalysisGUI, _analyze_requests, analysis_config_from_fields,
)


def dataset(name="850 mTorr", pressure=850):
    axis = np.linspace(0, 4e-6, 4001)
    captures = tuple(LangmuirCapture(
        filename=f"point_{index}.h5", capture_id=str(uuid.uuid4()), bias_index=index,
        bias_v=float(bias), shot_start=0, record_count=1, contributor_count=200,
        waveform_mode="average", time_seconds=axis,
        channels={1: (bias + 3) * axis / 1e-6, 2: np.full(len(axis), 8.)},
        probe_configuration=dict(current_channel=1, current_sign=1,
            sense_resistance_ohm=1000., current_waveform_scale=1.),
        source_kind="mxo", source_id="scope", sha256="a" * 64, acquisition_context=None,
    ) for index, bias in enumerate((-2, -1, 0)))
    return LangmuirRunData(str(uuid.uuid4()), name, "", "completed",
        dict(captures_per_bias=200), captures, pressure_summary_mtorr=pressure)


def conditions_dataset(name="850 mTorr", pressure=850):
    data = dataset(name, pressure)
    conditions = SimpleNamespace(
        pressure=SimpleNamespace(elapsed_seconds=np.array([0., 1., 2., 3.]),
            values=np.array([pressure, np.nan, pressure + 1, pressure - 1])),
        intensity=SimpleNamespace(elapsed_seconds=np.array([0., .5, 1., 2., 3.]),
            values=np.array([3., 3.5, np.nan, 4., 3.2])),
        capture_intervals=tuple(SimpleNamespace(bias_index=i, bias_v=float(i - 2),
            capture_id=capture.capture_id, start_seconds=i + .1, end_seconds=i + .4)
            for i, capture in enumerate(data.captures)),
        warnings=("A stale pressure observation and invalid EUV report remain gaps.",),
        timing_note=TIMING_NOTE,
    )
    return replace(data, conditions=conditions)


def fields(**changes):
    return dict(center_us="2.1", width_ns="10", current_channel="Saved", current_sign="Saved",
                sense_resistance_ohm="", current_waveform_scale="", **changes)


def wait(root, predicate, timeout=6):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and not predicate():
        root.update()
        time.sleep(.01)
    root.update()
    assert predicate(), "GUI operation timed out"


@pytest.fixture(scope="module")
def tk_host():
    root = tk.Tk()
    root.withdraw()
    yield root
    root.destroy()


@pytest.fixture
def make_gui(tk_host):
    applications = []
    def make(data=None, **kwargs):
        selected = data or (dataset(), dataset("500 mTorr", 500), dataset("100 mTorr", 100))
        by_id = {item.run_id: item for item in selected}
        loads = []
        def loader(_path, identity, **options):
            loads.append(identity)
            assert threading.current_thread() is not threading.main_thread()
            options["progress"](1, 1, "waveforms.h5")
            return by_id[identity]
        root = tk.Toplevel(tk_host)
        root.withdraw()
        root.attributes("-alpha", 0)
        app = LangmuirAnalysisGUI(root, "datasets", tuple(by_id), loader=kwargs.pop("loader", loader), **kwargs)
        applications.append(app)
        return app, root, loads
    yield make
    for app in applications:
        app.close()


def ready(app, root):
    wait(root, lambda: bool(app._results) and app._display_generation == app._generation)


def test_window_fields_use_total_width_and_si_units():
    config = analysis_config_from_fields(fields())
    assert config.center_seconds == pytest.approx(2.1e-6)
    assert config.width_seconds == pytest.approx(10e-9)
    assert config.bounds == pytest.approx((2.095e-6, 2.105e-6))
    values = fields()
    values.update(current_channel="2", current_sign="-1", sense_resistance_ohm="2000", current_waveform_scale="50")
    configured = analysis_config_from_fields(values)
    assert configured.current_channel == 2 and configured.current_sign == -1
    assert configured.sense_resistance_ohm == 2000 and configured.current_waveform_scale == 50


def test_superseded_analysis_never_publishes_a_partial_comparison():
    entered, release, cancel = threading.Event(), threading.Event(), threading.Event()
    requests, messages = Queue(maxsize=1), Queue()
    calls = []
    def analyzer(data, _config):
        calls.append(data)
        if len(calls) == 1:
            entered.set()
            assert release.wait(3)
        return data
    requests.put((1, None, ("first", "second")))
    worker = threading.Thread(target=_analyze_requests, args=(requests, messages, cancel, analyzer))
    worker.start()
    try:
        assert entered.wait(3)
        requests.put((1, None, ("first", "second")))
        release.set()
        assert messages.get(timeout=3) == ("analysis", 1, ("first", "second"), None)
        assert messages.empty()
    finally:
        cancel.set()
        release.set()
        worker.join(3)
    assert not worker.is_alive()


@pytest.mark.parametrize("key,value", [("width_ns", "0"), ("center_us", "nan"),
    ("sense_resistance_ohm", "-1"), ("current_channel", "1.5"), ("current_sign", "0")])
def test_invalid_fields_do_not_make_a_config(key, value):
    values = fields()
    values[key] = value
    with pytest.raises(ValueError, match="Invalid analysis settings"):
        analysis_config_from_fields(values)


def test_three_run_overlay_updates_window_without_reloading(make_gui):
    app, root, loads = make_gui()
    ready(app, root)
    assert len(app.iv_axes.lines) == 3
    assert len(loads) == 3
    assert all(pressure in app._run_choice["values"][index] for index, pressure in enumerate(("850", "500", "100")))
    assert app._results[0].points[0].current_a == pytest.approx(.0021)
    assert "11 samples" in app._details["text"]
    assert "1 ns" in app._details["text"]
    assert app.iv_axes.get_xlabel() == "Commanded bias (V)"
    assert app.iv_axes.get_ylabel() == "Probe current (mA)"
    app._fields["center_us"].set("3.1")
    ready(app, root)
    assert app._results[0].points[0].current_a == pytest.approx(.0031)
    assert len(loads) == 3
    assert "3.1 µs" in app._status["text"]


def test_conditions_overlay_preserves_gaps_units_colors_and_capture_intervals(make_gui):
    selected = tuple(conditions_dataset(f"{pressure} mTorr", pressure) for pressure in (850, 500, 100))
    app, root, loads = make_gui(data=selected)
    ready(app, root)
    app._plots.select(app._conditions_tab)
    root.update()
    assert len(app.pressure_axes.lines) == len(app.intensity_axes.lines) == 3
    assert app.pressure_axes.get_ylabel() == "Pressure (mTorr)"
    assert app.intensity_axes.get_ylabel() == "EUV intensity (mJ/cm²/min)"
    assert "Elapsed host time" in app.intensity_axes.get_xlabel()
    for index in range(3):
        assert app.pressure_axes.lines[index].get_color() == app.iv_axes.lines[index].get_color()
        assert app.intensity_axes.lines[index].get_color() == app.iv_axes.lines[index].get_color()
        assert np.isnan(app.pressure_axes.lines[index].get_ydata()[1])
        assert app.intensity_axes.lines[index].get_ydata()[1] == 3.5
    assert len(app._conditions_spans) == 2
    assert "0.1–0.4 s" in app._details["text"]
    assert "not hardware synchronized" in app._details["text"]
    assert "Invalid/stale records remain gaps" in app._status["text"]
    assert not app.toolbar.winfo_manager()
    assert app.conditions_toolbar.winfo_manager() == "pack"
    lines = tuple(app.pressure_axes.lines) + tuple(app.intensity_axes.lines)
    app.pressure_axes.set_xlim(.2, 2.5)
    app._fields["center_us"].set("3.1")
    ready(app, root)
    assert tuple(app.pressure_axes.lines) + tuple(app.intensity_axes.lines) == lines
    assert app.pressure_axes.get_xlim() == pytest.approx((.2, 2.5))
    app._run_choice.current(1)
    app._select_run()
    app._bias_choice.current(2)
    app._select_bias()
    assert "500 mTorr, 0 V" in app._details["text"]
    assert "2.1–2.4 s" in app._details["text"]
    assert app.pressure_axes.get_xlim() == pytest.approx((.2, 2.5))
    assert tuple(app.pressure_axes.lines) + tuple(app.intensity_axes.lines) == lines
    assert len(loads) == 3


def test_missing_conditions_do_not_block_iv_and_are_explained(make_gui):
    app, root, _ = make_gui()
    ready(app, root)
    assert len(app.iv_axes.lines) == 3
    app._plots.select(app._conditions_tab)
    root.update()
    assert "no saved pressure/EUV telemetry" in app._status["text"]
    assert "No valid saved pressure" in app.pressure_axes.texts[0].get_text()
    assert "No valid saved EUV intensity" in app.intensity_axes.texts[0].get_text()
    assert str(app._conditions_csv_button["state"]) == "disabled"


def test_conditions_export_and_active_png_are_independent_of_iv_window(make_gui, monkeypatch, tmp_path):
    exports, figures = [], []
    def exporter(path, data):
        assert threading.current_thread() is not threading.main_thread()
        exports.append((path, data))
    app, root, _ = make_gui(data=(conditions_dataset(),), conditions_exporter=exporter)
    ready(app, root)
    monkeypatch.setattr("chamber_ctl.gui.langmuir_analysis.filedialog.asksaveasfilename",
        lambda **kwargs: str(tmp_path / kwargs["initialfile"]))
    monkeypatch.setattr(app.figure, "savefig", lambda *args, **kwargs: figures.append("iv"))
    monkeypatch.setattr(app.conditions_figure, "savefig", lambda *args, **kwargs: figures.append("conditions"))
    app._export_png()
    assert figures == ["iv"]
    app._plots.select(app._conditions_tab)
    root.update()
    app._fields["width_ns"].set("invalid")
    assert str(app._csv_button["state"]) == "disabled"
    assert str(app._conditions_csv_button["state"]) == "normal"
    app._export_conditions_csv()
    wait(root, lambda: not app._saving)
    assert len(exports) == 1 and exports[0][1] is app._data
    app._export_png()
    assert figures == ["iv", "conditions"]


def test_plot_selection_and_channel_override(make_gui):
    app, root, loads = make_gui()
    ready(app, root)
    line = app.iv_axes.lines[2]
    app._pick_point(SimpleNamespace(artist=line, ind=np.array([1])))
    assert app._run_index == 2 and app._bias_index == 1
    app._plot_click(SimpleNamespace(inaxes=app.waveform_axes, xdata=2.5))
    ready(app, root)
    assert app._results[0].config.center_seconds == pytest.approx(2.5e-6)
    app._fields["current_channel"].set("2")
    app._fields["current_sign"].set("-1")
    ready(app, root)
    assert all(point.current_a == pytest.approx(-.008) for point in app._results[0].points)
    assert "CH2, sign -1" in app._details["text"]
    assert len(loads) == 3


def test_unsupported_window_stays_a_gap_and_explains_resolution(make_gui):
    app, root, _ = make_gui()
    ready(app, root)
    app._fields["center_us"].set("2.1005")
    app._fields["width_ns"].set("0.01")
    ready(app, root)
    assert all(point.current_a is None for point in app._results[0].points)
    assert np.isnan(app.iv_axes.lines[0].get_ydata()).all()
    assert "0 samples" in app._details["text"]
    assert "No saved samples" in app._status["text"]


def test_invalid_edit_disables_export_without_replacing_previous_analysis(make_gui):
    app, root, _ = make_gui()
    ready(app, root)
    previous = app._results
    app._fields["width_ns"].set("-")
    wait(root, lambda: "Invalid analysis settings" in app._status["text"])
    assert app._results is previous
    assert str(app._save_button["state"]) == "disabled"
    with pytest.raises(ValueError, match="current analysis"):
        app._current_results()


def test_obsolete_background_result_cannot_replace_newer_window(make_gui):
    entered, release = threading.Event(), threading.Event()
    def analyze(data, config):
        if np.isclose(config.center_seconds, 3e-6, atol=1e-12):
            entered.set()
            assert release.wait(4)
        return analyze_langmuir_run(data, config)
    app, root, _ = make_gui(data=(dataset(),), analyzer=analyze)
    ready(app, root)
    app._fields["center_us"].set("3")
    wait(root, entered.is_set)
    app._fields["center_us"].set("3.5")
    generation = app._generation
    release.set()
    ready(app, root)
    assert app._display_generation == generation
    assert app._results[0].config.center_seconds == pytest.approx(3.5e-6)


def test_explicit_save_and_export_use_current_reusable_results(make_gui, monkeypatch, tmp_path):
    writes, exports = [], []
    def writer(path, result):
        assert threading.current_thread() is not threading.main_thread()
        writes.append((path, result))
        return result.run_id + ".json"
    def exporter(path, results):
        exports.append((path, results))
    app, root, _ = make_gui(writer=writer, exporter=exporter)
    ready(app, root)
    assert not writes and not exports
    app._save()
    wait(root, lambda: not app._saving)
    assert len(writes) == 3 and "Saved analysis revisions" in app._status["text"]
    monkeypatch.setattr("chamber_ctl.gui.langmuir_analysis.filedialog.asksaveasfilename", lambda **_kwargs: str(tmp_path / "iv.csv"))
    app._export_csv()
    wait(root, lambda: not app._saving)
    assert len(exports) == 1 and len(exports[0][1]) == 3


def test_missing_run_does_not_hide_other_loaded_runs(make_gui):
    good = dataset()
    def loader(_path, identity, **_kwargs):
        if identity == good.run_id:
            return good
        raise OSError("waveform unavailable")
    app, root, _ = make_gui(data=(good, dataset("missing")), loader=loader)
    ready(app, root)
    assert len(app._results) == 1
    assert "waveform unavailable" in app._status["text"]


def test_aborted_run_keeps_valid_points_and_displays_provenance(make_gui):
    original = dataset("100 mTorr", 100)
    aborted = replace(original, status="ABORTED",
        warnings=("Run was aborted; saved points remain available.",))
    app, root, _ = make_gui(data=(aborted,))
    ready(app, root)
    assert all(point.current_a is not None for point in app._results[0].points)
    assert "ABORTED" in app._run_choice["values"][0]
    assert "Run was aborted" in app._status["text"]
    assert "3/3 points plotted" in app._status["text"]


def test_run_level_conversion_warning_is_visible(make_gui):
    original = dataset()
    first, *others = original.captures
    first = replace(first, probe_configuration=dict(first.probe_configuration, current_sign=-1))
    data = replace(original, captures=(first, *others))
    app, root, _ = make_gui(data=(data,))
    ready(app, root)
    assert "Current conversion settings vary across the run" in app._status["text"]


def test_missing_conversion_metadata_remains_editable_and_can_be_overridden(make_gui):
    original = dataset()
    data = replace(original, captures=tuple(replace(capture, probe_configuration={}) for capture in original.captures))
    app, root, _ = make_gui(data=(data,))
    ready(app, root)
    assert all(point.current_a is None for point in app._results[0].points)
    assert "CHunknown, sign unknown, R=unknown Ω, scale=unknown" in app._details["text"]
    for key, value in dict(current_channel="1", current_sign="1", sense_resistance_ohm="1000", current_waveform_scale="1").items():
        app._fields[key].set(value)
    ready(app, root)
    assert app._results[0].points[0].current_a == pytest.approx(.0021)
    assert "CH1, sign +1, R=1000 Ω, scale=1" in app._details["text"]


def test_selected_point_shows_sample_count_range_across_capture_grids(make_gui):
    original = dataset()
    first = replace(original.captures[0], contributor_count=100)
    second = replace(first, capture_id=str(uuid.uuid4()), filename="other_grid.h5", shot_start=1,
        time_seconds=first.time_seconds[::2], channels={channel: values[::2] for channel, values in first.channels.items()})
    data = replace(original, captures=(first, second))
    app, root, _ = make_gui(data=(data,))
    ready(app, root)
    assert "5–11 samples in window" in app._details["text"]
    assert "2 ns" in app._details["text"]
    assert "different numbers of samples" in app._status["text"]


def test_closing_cancels_loading_without_waiting_for_file_io(make_gui):
    entered, released = threading.Event(), threading.Event()
    observed_cancel = []
    def loader(_path, _identity, **kwargs):
        entered.set()
        assert released.wait(4)
        observed_cancel.append(kwargs["cancel"].is_set())
        raise InterruptedError("cancelled")
    app, root, _ = make_gui(data=(dataset(),), loader=loader)
    wait(root, entered.is_set)
    app.close()
    released.set()
    app._load_worker.join(2)
    assert observed_cancel == [True]
    assert app._closed


def test_closed_viewer_is_released_on_main_thread_while_loader_remains_busy(tk_host):
    entered, release = threading.Event(), threading.Event()
    def loader(_path, _identity, **_kwargs):
        entered.set()
        release.wait(4)
        raise InterruptedError("closed")
    window = tk.Toplevel(tk_host)
    window.withdraw()
    app = LangmuirAnalysisGUI(window, "datasets", [str(uuid.uuid4())], loader=loader)
    wait(window, entered.is_set)
    loader_thread = app._load_worker
    analysis_thread = app._analysis_worker
    reference = weakref.ref(app)
    finalized = []
    weakref.finalize(app, lambda: finalized.append(threading.current_thread()))
    app.close()
    del app
    gc.collect()
    try:
        assert reference() is None
        assert finalized == [threading.main_thread()]
        assert loader_thread.is_alive()
    finally:
        release.set()
        loader_thread.join(2)
        analysis_thread.join(2)


def test_destroying_parent_cancels_loading_and_analysis_worker(tk_host, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    callback_errors = []
    monkeypatch.setattr(tk_host, "report_callback_exception", lambda *error: callback_errors.append(error))
    def loader(_path, _identity, **_kwargs):
        entered.set()
        assert release.wait(4)
        raise InterruptedError("closed")
    browser = tk.Toplevel(tk_host)
    browser.withdraw()
    window = tk.Toplevel(browser)
    window.withdraw()
    app = LangmuirAnalysisGUI(window, "datasets", [str(uuid.uuid4())], loader=loader)
    try:
        wait(window, entered.is_set)
        child = tk.Frame(window)
        child.destroy()
        assert not app._closed
        browser.destroy()
        assert app._closed and app._cancel.is_set()
        assert not app._fields and not app._traces
        assert app._debounce is None and app._poll_id is None
        app._analysis_worker.join(2)
        assert not app._analysis_worker.is_alive()
        assert app._load_worker.is_alive()
        app.close()  # Idempotent even though the entire widget tree is already gone.
        tk_host.update()
        assert not callback_errors
    finally:
        release.set()
        app._load_worker.join(2)
        app.close()


def test_destroying_viewer_during_analysis_cancels_worker(make_gui, tk_host, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    callback_errors = []
    monkeypatch.setattr(tk_host, "report_callback_exception", lambda *error: callback_errors.append(error))
    def analyze(data, config):
        entered.set()
        assert release.wait(4)
        return analyze_langmuir_run(data, config)
    app, window, _ = make_gui(analyzer=analyze)
    try:
        wait(window, entered.is_set)
        window.destroy()
        assert app._closed and app._cancel.is_set()
        release.set()
        app._analysis_worker.join(2)
        assert not app._analysis_worker.is_alive()
        tk_host.update()
        assert not callback_errors
    finally:
        release.set()
        app._analysis_worker.join(2)
        app.close()


@pytest.mark.parametrize("geometry", ["1280x850", "850x600"])
@pytest.mark.parametrize("tab", ["iv", "conditions"])
def test_footer_actions_and_long_status_stay_visible_at_supported_sizes(make_gui, geometry, tab):
    original = conditions_dataset("100 mTorr", 100)
    data = replace(original, status="ABORTED", warnings=(
        "Run status is ABORTED; saved points may be incomplete.",
        "Saved 203 of 211 expected bias points; 8 are missing.",
        "Current conversion settings vary across the run; inspect recorded configuration or supply explicit overrides.",
    ))
    app, root, _ = make_gui(data=(data,))
    ready(app, root)
    if tab == "conditions":
        app._plots.select(app._conditions_tab)
    root.geometry(geometry)
    root.deiconify()
    root.update()
    root.update()
    bottom = app._outer.winfo_rooty() + app._outer.winfo_height()
    for widget in (app._save_button, app._csv_button, app._conditions_csv_button, app._png_button, app._status, app._details):
        assert widget.winfo_height() >= 15
        assert widget.winfo_rooty() + widget.winfo_height() <= bottom
    canvas = app.conditions_canvas if tab == "conditions" else app.canvas
    assert canvas.get_tk_widget().winfo_height() > 60
    root.withdraw()
