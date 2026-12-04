import json
import queue
import threading
import uuid
from types import SimpleNamespace

import pytest

from chamber_ctl.data.calibration import CalibrationProfile, CalibrationRepository, SourceKey
from chamber_ctl.gui import acquisition
from chamber_ctl.gui.acquisition import AcquisitionGUI, UNCALIBRATED_DIAGNOSTIC


class _Value:
    def __init__(self, value):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


class _Widget:
    def __init__(self):
        self.disabled = None
        self.values = ()

    def state(self, values):
        self.disabled = "disabled" in values

    def configure(self, *, values):
        self.values = values


@pytest.fixture
def gui():
    panel = object.__new__(AcquisitionGUI)
    panel._AcquisitionGUI__status = {
        "state": "idle", "capture_connected": True,
        "configured_source_kind": "red_pitaya", "configured_source_id": "red-pitaya",
    }
    panel._AcquisitionGUI__dds_connected = True
    panel._AcquisitionGUI__data_path = "test-library"
    panel._AcquisitionGUI__calibration_source = SourceKey("red_pitaya", "red-pitaya")
    panel._AcquisitionGUI__calibration_options = {"Photodiode r3": (uuid.uuid4(), 3)}
    panel._AcquisitionGUI__calibration_choice = _Value(UNCALIBRATED_DIAGNOSTIC)
    panel._AcquisitionGUI__calibration_note = _Value("")
    panel._AcquisitionGUI__result_text = _Value("")
    panel._AcquisitionGUI__calibration_loading = False
    panel._AcquisitionGUI__cadence_plot_pending = False
    panel._AcquisitionGUI__pending_actions = set()
    panel._AcquisitionGUI__work_queue = queue.Queue()
    for name in (
        "start_button", "one_shot_button", "flush_button", "stop_button", "calibration_combo",
        "calibration_refresh_button", "laser_toggle", "chopper_toggle", "pll_toggle",
        "restore_button", "authorize_recovery_button", "recover_orphan_button", "open_cadence_button",
    ):
        setattr(panel, "_AcquisitionGUI__" + name, _Widget())
    return panel


@pytest.mark.parametrize(
    ("callback", "action", "event", "timeout"),
    [("__start_continuous", "start", b"acquisition_test_start", 45.0),
     ("__one_shot", "one_shot", b"acquisition_test_one_shot", 75.0)],
)
def test_diagnostic_selection_is_local_until_start_and_sends_exact_revision(gui, callback, action, event, timeout):
    gui._AcquisitionGUI__calibration_choice.set("Photodiode r3")
    gui._AcquisitionGUI__select_diagnostic_calibration()
    assert gui._AcquisitionGUI__work_queue.empty()

    getattr(gui, "_AcquisitionGUI" + callback)()

    kind, payload = gui._AcquisitionGUI__work_queue.get_nowait()
    requested_action, requested_event, encoded, _label, requested_timeout = payload
    assert (kind, requested_action, requested_event, requested_timeout) == ("event", action, event, timeout)
    profile_id, revision = gui._AcquisitionGUI__calibration_options["Photodiode r3"]
    assert json.loads(encoded) == {
        "source_kind": "red_pitaya", "source_id": "red-pitaya",
        "profile_id": str(profile_id), "revision": revision,
    }
    assert gui._AcquisitionGUI__calibration_combo.disabled
    assert gui._AcquisitionGUI__calibration_refresh_button.disabled
    assert gui._AcquisitionGUI__start_button.disabled


def test_waveforms_only_sends_no_calibration(gui):
    gui._AcquisitionGUI__start_continuous()
    _, payload = gui._AcquisitionGUI__work_queue.get_nowait()
    assert payload[2] == b""


@pytest.mark.parametrize("loading,label", [(True, "Photodiode r3"), (False, "Removed profile")])
def test_invalid_or_loading_selection_cannot_silently_start_uncalibrated(gui, loading, label):
    gui._AcquisitionGUI__calibration_loading = loading
    gui._AcquisitionGUI__calibration_choice.set(label)
    gui._AcquisitionGUI__start_continuous()
    assert gui._AcquisitionGUI__work_queue.empty()
    assert "not started" in gui._AcquisitionGUI__result_text.get()


def test_changed_source_requires_a_new_selection(gui):
    gui._AcquisitionGUI__calibration_choice.set("Photodiode r3")
    gui._AcquisitionGUI__select_diagnostic_calibration()
    gui._AcquisitionGUI__status["configured_source_id"] = "other-board"

    gui._AcquisitionGUI__start_continuous()
    assert gui._AcquisitionGUI__work_queue.empty()
    assert "source changed" in gui._AcquisitionGUI__result_text.get()

    gui._AcquisitionGUI__sync_diagnostic_source(gui._AcquisitionGUI__status)
    assert gui._AcquisitionGUI__calibration_choice.get() == UNCALIBRATED_DIAGNOSTIC
    assert "source changed" in gui._AcquisitionGUI__calibration_note.get()


def test_refresh_preserves_the_exact_selected_profile_revision(gui):
    profile = gui._AcquisitionGUI__calibration_options["Photodiode r3"]
    gui._AcquisitionGUI__calibration_choice.set("Photodiode r3")
    gui._AcquisitionGUI__apply_calibration_options({"Renamed r3": profile, "Photodiode r4": (profile[0], 4)})
    assert gui._AcquisitionGUI__calibration_choice.get() == "Renamed r3"
    assert json.loads(gui._AcquisitionGUI__diagnostic_calibration_payload())["revision"] == 3

    gui._AcquisitionGUI__apply_calibration_options({"Photodiode r4": (profile[0], 4)})
    assert gui._AcquisitionGUI__calibration_choice.get() == UNCALIBRATED_DIAGNOSTIC


def test_refresh_queues_library_read_and_disables_start_until_loaded(gui):
    gui._AcquisitionGUI__refresh_calibrations()
    assert gui._AcquisitionGUI__work_queue.get_nowait() == ("calibrations", "test-library")
    assert gui._AcquisitionGUI__calibration_loading
    assert gui._AcquisitionGUI__start_button.disabled
    gui._AcquisitionGUI__refresh_calibrations()
    assert gui._AcquisitionGUI__work_queue.empty()


def test_calibration_controls_are_locked_during_capture(gui):
    gui._AcquisitionGUI__status.update(state="diagnostic_running", diagnostic_mode="continuous")
    gui._AcquisitionGUI__render_controls()
    assert gui._AcquisitionGUI__calibration_combo.disabled
    assert gui._AcquisitionGUI__calibration_refresh_button.disabled
    assert gui._AcquisitionGUI__start_button.disabled
    assert not gui._AcquisitionGUI__stop_button.disabled


def test_worker_delivers_profile_errors_without_touching_selection(gui, monkeypatch):
    gui._AcquisitionGUI__ui_queue = queue.Queue()
    gui._AcquisitionGUI__stop_event = threading.Event()
    gui._AcquisitionGUI__poll_pending_events = lambda _pending: gui._AcquisitionGUI__stop_event.set()
    gui._AcquisitionGUI__work_queue.put(("calibrations", "test-library"))

    def fail(_path):
        raise OSError("Library unavailable")

    monkeypatch.setattr(acquisition, "diagnostic_calibration_options", fail)
    gui._AcquisitionGUI__worker_loop()
    assert gui._AcquisitionGUI__ui_queue.get_nowait() == ("calibrations_error", "Library unavailable")


def test_library_options_include_saved_revisions_and_close_on_error(tmp_path, monkeypatch):
    profile = CalibrationProfile(
        profile_id=uuid.uuid4(), revision=1, name="Photodiode", created_at=1.0,
        algorithm_version="dose-v1", signal_polarity=1, load_resistance_ohms=50.0,
        photodiode_responsivity_a_per_w=0.14, illuminated_area_cm2=0.05,
    )
    repository = CalibrationRepository(tmp_path)
    repository.create(profile)
    repository.save_revision(profile.revised(created_at=2.0))
    repository.close()
    options = acquisition.diagnostic_calibration_options(str(tmp_path))
    assert set(options.values()) == {(profile.profile_id, 1), (profile.profile_id, 2)}
    assert all(str(profile.profile_id) in label for label in options)

    closed = []
    def fail():
        raise ValueError("Unreadable profile")
    monkeypatch.setattr(acquisition, "CalibrationRepository", lambda _path: SimpleNamespace(list_all=fail, close=lambda: closed.append(True)))
    with pytest.raises(ValueError, match="Unreadable profile"):
        acquisition.diagnostic_calibration_options(str(tmp_path))
    assert closed == [True]


def test_actual_tk_selector_builds_and_stays_readonly(monkeypatch):
    import tkinter as tk

    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"Tk display unavailable: {exc}")
    root.withdraw()
    panel = None
    monkeypatch.setattr(acquisition, "PhosphorScopeTk", lambda *_args, **_kwargs: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(acquisition, "CaptureCadenceChart", lambda *_args, **_kwargs: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(AcquisitionGUI, "_AcquisitionGUI__setup_client", lambda *_args: None)
    monkeypatch.setattr(AcquisitionGUI, "_AcquisitionGUI__worker_loop", lambda *_args: None)
    try:
        panel = AcquisitionGUI(root)
        panel._AcquisitionGUI__data_path = "test-library"
        panel._AcquisitionGUI__status = {
            "state": "idle", "capture_connected": True,
            "configured_source_kind": "red_pitaya", "configured_source_id": "red-pitaya",
        }
        panel._AcquisitionGUI__dds_connected = True
        profile_id = uuid.uuid4()
        panel._AcquisitionGUI__apply_calibration_options({"Photodiode r2": (profile_id, 2)})
        panel._AcquisitionGUI__render_controls()
        combo = panel._AcquisitionGUI__calibration_combo
        assert combo.instate(["readonly", "!disabled"])
        assert tuple(combo.cget("values")) == (UNCALIBRATED_DIAGNOSTIC, "Photodiode r2")
        combo.current(1)
        combo.event_generate("<<ComboboxSelected>>")
        root.update_idletasks()
        assert json.loads(panel._AcquisitionGUI__diagnostic_calibration_payload())["profile_id"] == str(profile_id)
    finally:
        if panel is not None:
            panel.close()
        root.destroy()
