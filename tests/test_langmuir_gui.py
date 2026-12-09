from collections import deque
import json
import time
import tkinter as tk
import uuid

import pytest

from ipi_ecs.dds import client, magics
from chamber_ctl.gui.langmuir import (
    FIELD_GROUPS,
    TEST_FIELDS,
    CALIBRATION_FIELDS,
    UNCALIBRATED_INTENSITY,
    LangmuirControllerGUI,
    LangmuirPresets,
    LangmuirStatusInterface,
    langmuir_intensity_metric,
    langmuir_status_text,
    settings_from_fields,
    waveform_storage_text,
)
from chamber_ctl.langmuir import LangmuirSettings
from chamber_ctl.subsystems.uuids import UUID_EUV_ACQUISITION_CONTROLLER, UUID_LANGMUIR_CONTROLLER


class Transaction:
    def __init__(self, state=client.TRANSOP_STATE_OK, reason=None):
        self.state, self.reason = state, reason

    def get_state(self):
        return self.state

    def get_reason(self):
        return self.reason


class Event:
    def __init__(self, state=magics.EVENT_OK, result=b"", pending=False):
        self.state, self.result, self.pending = state, result, pending
        self.cancelled = False

    def is_in_progress(self):
        return self.pending

    def get_state(self, _target):
        return self.state

    def get_result(self, _target):
        return self.result

    def cancel(self, _reason):
        self.cancelled = True


class Interface:
    def __init__(self):
        self.writes = []
        self.starts = 0
        self.stops = 0
        self.active = False
        self.owner = None
        self.closed = False
        self.transaction = Transaction()
        self.start_result = Event()
        self.stopped = deque()

    def set_kw(self, key, value, _mode):
        self.writes.append((key, value))
        return self.transaction

    def start_experiment(self):
        self.starts += 1
        return self.start_result

    def stop_experiment(self, _reason):
        self.stops += 1
        return Event()

    def get_stopped_run(self):
        return self.stopped.popleft() if self.stopped else None

    def get_experiment_uuid(self):
        return "test-run" if self.active else None

    def get_automation_owner(self):
        return self.owner

    def close(self):
        self.closed = True


class Status:
    def __init__(self):
        self.value = dict(connected=True, backend="simulation", state="idle")
        self.closed = False
        self.recovered = 0
        self.discoveries = []
        self.discovery_result = Event(pending=True)
        self.previews = deque()

    def snapshot(self):
        return dict(self.value)

    def drain_previews(self):
        previews = list(self.previews)
        self.previews.clear()
        return previews

    def recover(self):
        self.recovered += 1
        return Event()

    def close(self):
        self.closed = True

    def discover_instruments(self, kind, settings):
        self.discoveries.append((kind, dict(settings.data)))
        return self.discovery_result


@pytest.fixture(scope="module")
def tk_host():
    root = tk.Tk()
    root.withdraw()
    yield root
    root.destroy()


@pytest.fixture
def gui(tk_host):
    root = tk.Toplevel(tk_host)
    root.withdraw()
    root.attributes("-alpha", 0)
    interface, status = Interface(), Status()
    app = LangmuirControllerGUI(root, own_window=False, interface=interface, status_interface=status)
    yield app, root, interface, status
    app.close()
    root.destroy()


def test_every_setting_has_a_form_field_and_blank_limit_is_preserved():
    keys = [key for _, fields in FIELD_GROUPS for key, _ in fields] + [key for key, _ in TEST_FIELDS]
    assert len(keys) == len(set(keys))
    assert set(keys) | {"acquisition_mode", *CALIBRATION_FIELDS} == set(LangmuirSettings().data)
    value = settings_from_fields({"current_limit_a": "", "current_sign": "-1", "voltage_channel": "0"})
    assert value.current_limit_a is None
    assert value.data["current_sign"] == -1
    assert value.data["voltage_channel"] == 0
    with pytest.raises(ValueError, match="Captures per bias"):
        settings_from_fields({"captures_per_bias": "1.5"})


def test_progress_preserves_reasonable_units_and_recovery_state():
    text = langmuir_status_text(dict(state="capturing", bias_v=-150, bias_index=1, bias_total=211,
                                     captured=20, requested=500))
    assert "Bias -150 V" in text
    assert "1 / 211" in text
    assert "20 / 500" in text
    assert "Recovery required" in langmuir_status_text(dict(recovery_required=True))
    assert "OFF confirmed" in langmuir_status_text(dict(output_off_confirmed=True))
    assert "stale" in langmuir_status_text(dict(connected=False, state="capturing"))


def test_pressure_and_intensity_status_do_not_present_stale_pressure_as_live():
    state = dict(pressure=dict(fresh=True, state=dict(gauges=[
        dict(channel_id="chamber", pressure_mbar=1., fresh=True)])),
        intensity=dict(state="running", report_count=4, calibrated=False))
    text = langmuir_status_text(state)
    assert "EUV recording: running, 4 reports, raw integrals (dose N/A)" in text
    assert "chamber: 750.062 mTorr" in text
    state["pressure"]["fresh"] = False
    assert "Pressure N/A" in langmuir_status_text(state)
    assert "750.062" not in langmuir_status_text(state)


def live_intensity_snapshot(rate=.04):
    return dict(connected=True, state="capturing", run_id="lp-run",
        intensity=dict(session_id="photodiode-session", state="running"),
        intensity_live=dict(connected=True, state="diagnostic_running", run_id="lp-run",
            session_id="photodiode-session", diagnostic_dose_calibrated=True,
            dose_rate_mj_cm2_s=rate, dose_rate_window_seconds=.5,
            last_pulse_age_seconds=.02, status_age_seconds=.03))


@pytest.mark.parametrize("rate,per_minute", [(.04, "2.400"), (3.5 / 60, "3.500"), (0., "0.000")])
def test_live_intensity_shows_consistent_minute_and_second_units(rate, per_minute):
    primary, detail = langmuir_intensity_metric(live_intensity_snapshot(rate))
    assert primary == f"{per_minute} mJ/cm²/min"
    assert f"{rate:.5g} mJ/cm²/s" in detail
    assert "500 ms rolling" in detail and "live photodiode rate" in detail


@pytest.mark.parametrize("field,value,reason", [
    ("connected", False, "unavailable or stale"),
    ("run_id", None, "this run's"),
    ("run_id", "manual-run", "this run's"),
    ("session_id", "previous-session", "this run's"),
    ("state", "diagnostic_finalizing", "not running"),
    ("diagnostic_dose_calibrated", False, "Uncalibrated"),
    ("status_age_seconds", 6., "fresh"),
    ("status_age_seconds", .49, "fresh"),
    ("last_pulse_age_seconds", .6, "fresh"),
    ("last_pulse_age_seconds", None, "fresh"),
    ("dose_rate_window_seconds", 0., "fresh"),
    ("dose_rate_mj_cm2_s", None, "valid calibrated"),
    ("dose_rate_mj_cm2_s", True, "valid calibrated"),
    ("dose_rate_mj_cm2_s", float("nan"), "valid calibrated"),
    ("dose_rate_mj_cm2_s", float("inf"), "valid calibrated"),
    ("dose_rate_mj_cm2_s", 1e308, "valid calibrated"),
    ("dose_rate_mj_cm2_s", -1., "valid calibrated"),
])
def test_live_intensity_rejects_unrelated_or_invalid_values(field, value, reason):
    snapshot = live_intensity_snapshot()
    snapshot["intensity_live"][field] = value
    primary, detail = langmuir_intensity_metric(snapshot)
    assert primary == "N/A" and reason in detail


@pytest.mark.parametrize("state", ["idle", "completed", "failed", "cancelled", "captured"])
def test_finished_lp_run_does_not_display_an_old_intensity_as_live(state):
    snapshot = live_intensity_snapshot()
    snapshot["state"] = state
    assert langmuir_intensity_metric(snapshot) == ("N/A", "No active Langmuir acquisition")
    snapshot["state"], snapshot["connected"] = "capturing", False
    assert "unavailable or status stale" in langmuir_intensity_metric(snapshot)[1]


def test_live_intensity_metric_is_next_to_preview_and_independent_of_held_trace(gui):
    app, root, _, status = gui
    status.value.update(live_intensity_snapshot())
    app._tick()
    app._notebook.select(app._live)
    root.geometry("900x760")
    root.deiconify()
    root.update()
    assert app._intensity_rate_label["text"] == "2.400 mJ/cm²/min"
    assert "0.04 mJ/cm²/s" in app._intensity_rate_detail["text"]
    assert app._intensity_rate_label.winfo_rooty() < app._live._selector.winfo_rooty()
    assert app._live._latest is None
    status.value["intensity_live"]["dose_rate_mj_cm2_s"] = 3.5 / 60
    app._tick()
    assert app._intensity_rate_label["text"] == "3.500 mJ/cm²/min"
    assert app._live._latest is None
    status.value["intensity_live"]["state"] = "diagnostic_finalizing"
    app._tick()
    assert app._intensity_rate_label["text"] == "N/A"
    root.withdraw()


def test_intensity_mode_choices_preserve_optional_single_point_recording():
    assert settings_from_fields({"intensity_mode": "Full sweeps only"}).data["intensity_mode"] == "sweep"
    value = settings_from_fields({"intensity_mode": "Sweeps and single-point tests"})
    value.data["acquisition_mode"] = "single_point"
    assert value.record_intensity
    assert not settings_from_fields({"intensity_mode": "Off"}).record_intensity


def test_calibration_selection_binds_observed_source_and_changed_source_blocks_start(gui):
    app, _, interface, status = gui
    profile = uuid.uuid4()
    status.value["intensity_source"] = dict(source_kind="red_pitaya", source_id="pd")
    app._tick()
    app._preset_result.put(("Calibrations", {"Photodiode r2": (profile, 2)}, None))
    app._poll_presets()
    assert app._calibration_choice.get() == UNCALIBRATED_INTENSITY
    app._calibration_choice.set("Photodiode r2")
    app._select_calibration()
    settings = app._settings()
    assert settings.data["euv_calibration_profile_id"] == str(profile)
    assert settings.data["euv_calibration_revision"] == 2
    assert settings.data["euv_source_id"] == "pd"
    status.value["intensity_source"]["source_id"] = "different-pd"
    app._tick()
    app._start()
    assert "source changed" in app._feedback_text
    assert not app._apply_queue and not interface.starts
    assert app._settings().data["euv_source_id"] == "pd"
    # Only an explicit selection permits rebinding to the new source.
    app._select_calibration()
    assert app._settings().data["euv_source_id"] == "different-pd"
    app._start()
    assert app._apply_queue


def test_calibration_refresh_and_preset_load_preserve_binding(gui):
    app, _, _, status = gui
    profile = uuid.uuid4()
    settings = LangmuirSettings()
    settings.data.update(euv_calibration_profile_id=str(profile), euv_calibration_revision=3,
        euv_source_kind="red_pitaya", euv_source_id="original-pd", intensity_mode="always", source_kind="simulated")
    app._preset_result.put(("Load", settings, None))
    app._poll_presets()
    assert app._values["intensity_mode"].get() == "Sweeps and single-point tests"
    assert "Saved calibration" in app._calibration_choice.get()
    status.value["intensity_source"] = dict(source_kind="red_pitaya", source_id="other-pd")
    app._tick()
    app._preset_result.put(("Calibrations", {"Stored photodiode": (profile, 3)}, None))
    app._poll_presets()
    assert app._calibration_choice.get() == "Stored photodiode"
    assert app._settings().data["euv_source_id"] == "original-pd"
    app._start("single_point")
    assert "source changed" in app._feedback_text
    app._calibration_choice.set(UNCALIBRATED_INTENSITY)
    app._select_calibration()
    assert app._settings().intensity_calibration() is None
    assert app._settings().data["euv_source_id"] == ""


def test_calibration_loading_is_asynchronous_and_keeps_ui_available(gui, monkeypatch):
    import threading
    app, _, _, _ = gui
    gate = threading.Event()
    caller = threading.get_ident()
    thread_ids = []
    def load(_path):
        thread_ids.append(threading.get_ident())
        gate.wait(2)
        return {"PD": (uuid.uuid4(), 1)}
    monkeypatch.setattr("chamber_ctl.gui.langmuir.diagnostic_calibration_options", load)
    app._data_path = "test-library"
    app._refresh_calibrations()
    try:
        app._tick()
        assert app._preset_busy
        assert str(app._start_button["state"]) == "disabled"
        assert not thread_ids or thread_ids[0] != caller
    finally:
        gate.set()
    deadline = time.monotonic() + 2
    while app._preset_result.empty() and time.monotonic() < deadline:
        time.sleep(.01)
    app._poll_presets()
    assert not app._preset_busy and "PD" in app._calibration_choice["values"]


def test_default_sweep_estimate_counts_every_shot_and_both_channels():
    text = waveform_storage_text(LangmuirSettings())
    assert "105,500 waveforms per channel" in text
    assert "8.44–16.88 GB" in text


def test_average_storage_counts_saved_records_and_explains_acquisitions():
    settings = settings_from_fields({"waveform_mode": "Scope average"})
    assert settings.data["waveform_mode"] == "average"
    text = waveform_storage_text(settings)
    assert "211 averaged waveforms per channel" in text
    assert "0.02–0.03 GB" in text
    assert "from 500 acquisitions" in text
    assert "Individual acquisitions are not saved" in text
    settings.data.update(acquisition_mode="single_point", test_captures=50)
    text = waveform_storage_text(settings)
    assert "1 averaged waveform per channel" in text
    assert "from 50 acquisitions" in text
    assert settings_from_fields({"waveform_mode": "Individual waveforms"}).data["waveform_mode"] == "individual"


def test_average_progress_separates_stored_waveforms_from_confirmed_acquisitions():
    snapshot = dict(state="capturing", waveform_mode="average", requested=1, captured=0,
                    averaging_count_requested=50, averaging_count_confirmed=None)
    text = langmuir_status_text(snapshot)
    assert "Averaged waveforms 0 / 1" in text
    assert "50 acquisitions requested; count awaiting confirmation" in text
    snapshot.update(captured=1, averaging_count_confirmed=48)
    text = langmuir_status_text(snapshot)
    assert "Last average: 48 acquisitions confirmed (50 requested)" in text
    assert "50 acquisitions confirmed" not in text


def test_average_selection_and_preset_load_use_friendly_labels(gui):
    app, _, _, _ = gui
    field = app._field_entries["waveform_mode"]
    assert tuple(field["values"]) == ("Individual waveforms", "Scope average")
    assert app._values["waveform_mode"].get() == "Individual waveforms"
    app._values["waveform_mode"].set("Scope average")
    assert app._settings().data["waveform_mode"] == "average"
    assert "211 averaged waveforms" in app._estimate_label["text"]
    settings = LangmuirSettings()
    settings.data["waveform_mode"] = "average"
    app._preset_result.put(("Load", settings, None))
    app._poll_presets()
    assert app._values["waveform_mode"].get() == "Scope average"
    legacy = dict(settings.data)
    del legacy["waveform_mode"]
    app._preset_result.put(("Load", LangmuirSettings.decode(json.dumps(legacy)), None))
    app._poll_presets()
    assert app._values["waveform_mode"].get() == "Individual waveforms"


def test_simulation_status_selects_simulated_backend_without_touching_hardware(gui):
    app, _, interface, _ = gui
    assert app._values["source_kind"].get() == "simulated"
    assert app._values["current_limit_a"].get() == ""
    assert not interface.writes
    assert not interface.starts


def test_local_acquisition_disables_remote_address_fields_and_explains_managed_startup(gui):
    app, _, _, _ = gui
    assert app._values["acquisition_deployment"].get() == "local"
    for key in ("acquisition_host", "acquisition_control_port", "acquisition_artifact_port"):
        assert str(app._field_entries[key]["state"]) == "disabled"
    assert "starts automatically" in app._acquisition_note["text"]
    app._values["acquisition_deployment"].set("remote")
    app._tick()
    for key in ("acquisition_host", "acquisition_control_port", "acquisition_artifact_port"):
        assert str(app._field_entries[key]["state"]) == "normal"
    assert "existing service" in app._acquisition_note["text"]


def test_selecting_red_pitaya_selects_remote_deployment(gui):
    app, _, _, _ = gui
    app._values["source_kind"].set("red_pitaya")
    assert app._values["acquisition_deployment"].get() == "remote"
    app._values["acquisition_deployment"].set("local")
    assert app._values["acquisition_deployment"].get() == "remote"


def test_local_discovery_identifies_the_subsystem_host_and_carries_source_identity(gui):
    app, _, status = hardware_discovery(gui)
    assert "acquisition subsystem's computer" in app._feedback_text
    assert status.discoveries[0][1]["acquisition_deployment"] == "local"


@pytest.mark.parametrize("mode,label", [("individual", "Individual waveforms"), ("average", "Scope average")])
def test_start_waits_for_every_setting_acknowledgement(gui, mode, label):
    app, _, interface, _ = gui
    app._values["waveform_mode"].set(label)
    app._start()
    for _ in range(len(LangmuirSettings().data)):
        assert interface.starts == 0
        app._poll_requests()
    assert interface.starts == 0
    app._poll_requests()
    assert interface.starts == 1
    assert dict(interface.writes)["current_limit_a"] == ""
    assert dict(interface.writes)["source_kind"] == "simulated"
    assert dict(interface.writes)["waveform_mode"] == mode


def test_single_point_uses_normal_saved_run_without_changing_sweep_form(gui):
    app, _, interface, _ = gui
    app._values["test_bias_v"].set("-20")
    app._values["test_captures"].set("12")
    original = {key: value.get() for key, value in app._values.items()}
    app._start("single_point")
    assert app._notebook.select() == str(app._live)
    assert "EUV source operation is unchanged" in app._feedback_text
    for _ in range(len(LangmuirSettings().data) + 1):
        app._poll_requests()
    applied = settings_from_fields(dict(interface.writes))
    assert interface.starts == 1
    assert applied.bias_voltages() == (-20.0,)
    assert applied.captures_per_point == 12
    assert applied.data["acquisition_mode"] == "single_point"
    assert "single point -20 V" in applied.data["name"]
    assert {key: value.get() for key, value in app._values.items()} == original
    interface.writes.clear()
    app._start()
    for _ in range(len(LangmuirSettings().data) + 1):
        app._poll_requests()
    assert dict(interface.writes)["acquisition_mode"] == "sweep"
    assert dict(interface.writes)["name"] == original["name"]


def test_single_point_requires_valid_voltage_and_existing_control_permissions(gui):
    app, _, interface, status = gui
    app._values["test_bias_v"].set("invalid")
    app._start("single_point")
    assert "Test bias v" in app._feedback_text
    assert not app._apply_queue and not interface.starts
    app._values["test_bias_v"].set("0")
    status.value["recovery_required"] = True
    app._tick()
    assert str(app._single_button["state"]) == "disabled"
    app._start("single_point")
    assert "recovery" in app._feedback_text
    assert not app._apply_queue


def test_setting_rejection_keeps_reason_visible_and_never_starts(gui):
    app, _, interface, _ = gui
    interface.transaction = Transaction(client.TRANSOP_STATE_REJ, b"Settings owned by another activity")
    app._start()
    app._poll_requests()
    app._poll_requests()
    assert interface.starts == 0
    assert "Settings owned by another activity" in app._feedback_text
    assert not app._apply_queue


def test_pending_settings_timeout_is_visible_and_does_not_start(gui):
    app, _, interface, _ = gui
    interface.transaction = Transaction(client.TRANSOP_STATE_PENDING)
    app._start()
    app._poll_requests()
    app._setting_started = time.monotonic() - 16
    app._poll_requests()
    assert interface.starts == 0
    assert "did not complete" in app._feedback_text


def test_stop_cancels_queued_start_even_with_pending_setting_write(gui):
    app, _, interface, _ = gui
    interface.transaction = Transaction(client.TRANSOP_STATE_PENDING)
    app._start()
    app._poll_requests()
    app._stop()
    assert interface.stops == 1
    interface.transaction.state = client.TRANSOP_STATE_OK
    app._poll_requests()
    assert interface.starts == 0
    assert not app._apply_queue


def test_stop_remains_available_while_start_is_pending(gui):
    app, _, interface, _ = gui
    interface.start_result = Event(pending=True)
    app._event("Start", interface.start_experiment)
    app._tick()
    assert str(app._start_button["state"]) == "disabled"
    assert str(app._stop_button["state"]) == "normal"
    app._stop()
    assert interface.stops == 1


def test_start_request_rejection_is_visible(gui):
    app, _, interface, _ = gui
    interface.start_result = Event(state=b"failed", result=b"Source owned by laser test")
    app._event("Start", interface.start_experiment)
    app._poll_requests()
    assert "Source owned by laser test" in app._feedback_text


def test_disconnected_start_is_not_silently_ignored(gui):
    app, _, interface, status = gui
    status.value["connected"] = False
    app._tick()
    app._start()
    assert interface.starts == 0
    assert "unavailable or stale" in app._feedback_text
    assert str(app._start_button["state"]) == "disabled"


def test_recovery_requires_explicit_button_and_automation_owner_is_shown(gui):
    app, _, interface, status = gui
    status.value.update(recovery_required=True, reason="Keithley output state unknown")
    app._tick()
    assert str(app._start_button["state"]) == "disabled"
    assert str(app._recovery_button["state"]) == "normal"
    assert status.recovered == 0
    app._recover()
    assert status.recovered == 1
    interface.owner = "Test activity"
    app._tick()
    assert "Test activity" in app._status_label["text"]


def test_controls_and_status_stay_outside_scrollable_body(gui):
    app, root, _, _ = gui
    root.geometry("760x480")
    root.deiconify()
    root.update_idletasks()
    app._canvas.yview_moveto(1)
    root.update_idletasks()
    for widget in (app._start_button, app._stop_button, app._status_label, app._feedback):
        assert widget.winfo_y() >= 0
        relative_y = widget.winfo_rooty() - root.winfo_rooty()
        assert relative_y + widget.winfo_height() <= root.winfo_height()
    assert app._canvas.yview()[0] > 0
    root.withdraw()


def test_close_disconnects_both_clients_without_waiting_on_tk(gui):
    app, _, interface, status = gui
    completion = app.close()
    assert completion is app.close()
    deadline = time.monotonic() + 1
    while not (interface.closed and status.closed) and time.monotonic() < deadline:
        time.sleep(0.001)
    assert interface.closed and status.closed


def test_preset_roundtrip_uses_supplied_library_and_preserves_scaling(tmp_path):
    path = tmp_path / "simulation-datasets"
    repository = LangmuirPresets(str(path))
    settings = LangmuirSettings()
    settings.data.update(name="Sweep A", source_kind="simulated", current_waveform_scale=50.0,
                         voltage_channel=0, current_limit_a="")
    identity = repository.save(settings)
    assert repository.list() == [(identity, "Sweep A")]
    restored = repository.load(identity)
    assert restored.data == settings.data
    assert (path / "library.sqlite3").is_file()


def test_status_interface_ignores_bad_payload_and_marks_old_data_stale():
    interface = object.__new__(LangmuirStatusInterface)
    import threading
    interface._lock = threading.Lock()
    interface._snapshot, interface._received = {}, 0.0
    interface._receive(b"not json")
    assert not interface.snapshot()["connected"]
    interface._receive(json.dumps({"state": "capturing"}).encode())
    assert interface.snapshot()["connected"]
    interface._received -= 6
    assert not interface.snapshot()["connected"]


def test_intensity_source_uses_configured_identity_and_expires():
    import threading
    interface = object.__new__(LangmuirStatusInterface)
    interface._lock = threading.Lock()
    interface._snapshot, interface._received = {}, 0.0
    interface._receive_acquisition(json.dumps(dict(configured_source_kind="red_pitaya", configured_source_id="photodiode",
                                                 source_kind="mxo", source_id="waveforms")).encode())
    assert interface.snapshot()["intensity_source"] == dict(source_kind="red_pitaya", source_id="photodiode")
    interface._intensity_received -= 6
    assert interface.snapshot()["intensity_source"] is None
    interface._receive_acquisition(b"invalid")
    assert interface.snapshot()["intensity_source"] is None


def test_acquisition_readout_tracks_payload_age_and_transport_disconnect(monkeypatch):
    import threading
    from types import SimpleNamespace
    interface = object.__new__(LangmuirStatusInterface)
    interface._lock = threading.Lock()
    interface._snapshot, interface._received = {}, 0.
    now, ready = [100.], [True]
    monkeypatch.setattr("chamber_ctl.gui.langmuir.time.monotonic", lambda: now[0])
    interface._client = SimpleNamespace(is_ready=lambda: ready[0])
    snapshot = live_intensity_snapshot()
    interface._receive(json.dumps(snapshot).encode())
    live = snapshot["intensity_live"]
    interface._receive_acquisition(json.dumps(live).encode())
    now[0] += .2
    result = interface.snapshot()
    assert result["intensity_live"]["status_age_seconds"] == pytest.approx(.2)
    assert langmuir_intensity_metric(result)[0] == "2.400 mJ/cm²/min"
    ready[0] = False
    result = interface.snapshot()
    assert not result["connected"] and not result["intensity_live"]["connected"]
    assert langmuir_intensity_metric(result)[0] == "N/A"
    ready[0] = True
    interface._receive_acquisition(b"not json")
    assert interface.snapshot()["intensity_live"] is None


def hardware_discovery(gui, kind="scope"):
    app, _, interface, status = gui
    status.value.update(backend="hardware")
    app._values["source_kind"].set("mxo")
    app._tick()
    app._discover(kind)
    return app, interface, status


def discovery_response(resources, *, selected=None, supported=True, host="PROCESS-PC"):
    return json.dumps(dict(resources=resources, selected_resource=selected,
                           selection_supported=supported, host=host)).encode()


@pytest.mark.parametrize("kind,field", [("smu", "smu_resource"), ("scope", "acquisition_visa_resource")])
def test_discovery_populates_editable_choices_without_selecting_an_instrument(gui, kind, field):
    app, interface, status = hardware_discovery(gui, kind)
    resources = ["USB0::KEITHLEY::2450::INSTR", "TCPIP0::scope::INSTR"]
    status.discovery_result.result = discovery_response(resources)
    status.discovery_result.pending = False
    app._tick()
    assert tuple(app._visa_choices[kind]["values"]) == tuple(resources)
    assert str(app._visa_choices[kind]["state"]) == "normal"
    assert app._values[field].get() == ""
    assert "PROCESS-PC" in app._feedback_text
    assert "Select the intended instrument" in app._feedback_text
    assert not interface.writes and not interface.starts
    app._values[field].set(resources[0])
    assert app._settings().data[field] == resources[0]


def test_scope_discovery_retains_fixed_service_selection_without_overwriting_form(gui):
    app, _, status = hardware_discovery(gui)
    status.discovery_result.result = discovery_response([], selected="TCPIP0::configured::INSTR", supported=False)
    status.discovery_result.pending = False
    app._poll_discovery()
    assert tuple(app._visa_choices["scope"]["values"]) == ("TCPIP0::configured::INSTR",)
    assert app._values["acquisition_visa_resource"].get() == ""
    assert "No VISA instruments" in app._feedback_text
    assert "uses its configured scope" in app._feedback_text


def test_discovery_keeps_pending_scan_responsive_and_blocks_start_or_preset_load(gui):
    app, interface, status = hardware_discovery(gui)
    app._tick()
    assert str(app._start_button["state"]) == "disabled"
    assert str(app._stop_button["state"]) == "normal"
    assert all(str(button["state"]) == "disabled" for button in app._discovery_buttons.values())
    assert all(str(entry["state"]) == "disabled" for entry, _ in app._entries)
    app._start()
    assert "request is already in progress" in app._feedback_text
    called = []
    app._preset_job("Load", lambda: called.append(True))
    assert not called and not app._preset_busy
    app._stop()
    assert interface.stops == 1 and not interface.starts
    assert len(status.discoveries) == 1


def test_discovery_error_and_empty_reply_are_visible_without_changing_manual_selection(gui):
    app, _, _, status = gui
    app._values["smu_resource"].set("USB0::previous::INSTR")
    app, _, status = hardware_discovery(gui, "smu")
    status.discovery_result.pending = False
    status.discovery_result.state = magics.EVENT_REJ
    status.discovery_result.result = b"VISA library is unavailable on PROCESS-PC"
    app._poll_discovery()
    assert "VISA library is unavailable" in app._feedback_text
    assert app._values["smu_resource"].get() == "USB0::previous::INSTR"
    status.discovery_result = Event(result=discovery_response([]))
    app._discover("smu")
    app._poll_discovery()
    assert "No VISA instruments" in app._feedback_text
    assert app._values["smu_resource"].get() == "USB0::previous::INSTR"
    assert not app._visa_choices["smu"]["values"]


def test_discovery_timeout_cancels_request_and_ignores_a_late_success(gui):
    app, _, status = hardware_discovery(gui)
    kind, handle, target, _, context = app._discovery
    app._discovery = (kind, handle, target, time.monotonic() - 26, context)
    app._poll_discovery()
    assert status.discovery_result.cancelled
    assert app._discovery is None and "timed out" in app._feedback_text
    status.discovery_result.pending = False
    status.discovery_result.result = discovery_response(["USB0::late::INSTR"])
    app._poll_discovery()
    assert not app._visa_choices["scope"]["values"]


def test_changing_acquisition_endpoint_discards_inflight_discovery(gui):
    app, _, status = hardware_discovery(gui)
    app._values["acquisition_host"].set("another-server")
    status.discovery_result.pending = False
    status.discovery_result.result = discovery_response(["USB0::old-server::INSTR"])
    app._poll_discovery()
    assert status.discovery_result.cancelled and app._discovery is None
    assert not app._visa_choices["scope"]["values"]
    assert "discover again" in app._feedback_text


def test_close_cancels_discovery_without_waiting_for_service(gui):
    app, _, status = hardware_discovery(gui, "smu")
    app.close()
    assert status.discovery_result.cancelled and app._discovery is None
    status.discovery_result.pending = False
    status.discovery_result.result = discovery_response(["USB0::late::INSTR"])
    app._poll_discovery()
    assert not app._visa_choices["smu"]["values"]


@pytest.mark.parametrize("condition", ["simulation", "active", "recovery", "automation", "disconnected"])
def test_discovery_does_not_dispatch_when_hardware_controls_are_unavailable(gui, condition):
    app, _, interface, status = gui
    status.value["backend"] = "simulation" if condition == "simulation" else "hardware"
    interface.active = condition == "active"
    interface.owner = "Other activity" if condition == "automation" else None
    status.value["recovery_required"] = condition == "recovery"
    status.value["connected"] = condition != "disconnected"
    app._values["source_kind"].set("mxo")
    app._tick()
    app._discover("smu")
    assert not status.discoveries
    assert str(app._discovery_buttons["smu"]["state"]) == "disabled"


def test_discovery_uses_dedicated_publishers_and_targets_instrument_hosts():
    class Provider:
        def __init__(self):
            self.calls = []

        def call(self, payload, targets):
            self.calls.append((json.loads(payload), targets))
            return "event"

    interface = object.__new__(LangmuirStatusInterface)
    smu, scope = Provider(), Provider()
    interface._discovery_providers = {"smu": smu, "scope": scope}
    settings = LangmuirSettings()
    settings.data.update(acquisition_deployment="remote", acquisition_host="scope-pc", acquisition_control_port=12345,
                         acquisition_artifact_port=12346)
    assert interface.discover_instruments("smu", settings) == "event"
    assert smu.calls == [({}, [UUID_LANGMUIR_CONTROLLER])]
    assert interface.discover_instruments("scope", settings) == "event"
    assert scope.calls == [(dict(host="scope-pc", control_port=12345, artifact_port=12346,
                                source_kind="mxo", source_id="", deployment="remote"), [UUID_EUV_ACQUISITION_CONTROLLER])]


def test_local_discovery_payload_selects_managed_worker_without_changing_source_id():
    calls = []
    class Provider:
        def call(self, payload, targets):
            calls.append((json.loads(payload), targets))
    interface = object.__new__(LangmuirStatusInterface)
    interface._discovery_providers = {"scope": Provider()}
    value = LangmuirSettings()
    value.data["source_id"] = "probe-scope"
    interface.discover_instruments("scope", value)
    assert calls[0][0]["deployment"] == "local"
    assert calls[0][0]["source_id"] == "probe-scope"


@pytest.mark.parametrize("response", [b"not json", b"[]", b'{"resources": "USB0::wrong::INSTR"}'])
def test_malformed_discovery_reply_is_visible_and_does_not_change_choices(gui, response):
    app, _, status = hardware_discovery(gui)
    status.discovery_result.pending = False
    status.discovery_result.result = response
    app._poll_discovery()
    assert app._discovery is None
    assert "VISA discovery failed" in app._feedback_text
    assert not app._visa_choices["scope"]["values"]


def test_smu_discovery_does_not_require_a_complete_sweep_form(gui):
    app, _, _, status = gui
    app._values["bias_start_v"].set("-")
    app, _, status = hardware_discovery(gui, "smu")
    assert len(status.discoveries) == 1
