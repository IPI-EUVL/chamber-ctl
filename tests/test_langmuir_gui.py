from collections import deque
import json
import time
import tkinter as tk

import pytest

from ipi_ecs.dds import client, magics
from chamber_ctl.gui.langmuir import (
    FIELD_GROUPS,
    LangmuirControllerGUI,
    LangmuirPresets,
    LangmuirStatusInterface,
    langmuir_status_text,
    settings_from_fields,
    waveform_storage_text,
)
from chamber_ctl.langmuir import LangmuirSettings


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

    def is_in_progress(self):
        return self.pending

    def get_state(self, _target):
        return self.state

    def get_result(self, _target):
        return self.result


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

    def snapshot(self):
        return dict(self.value)

    def recover(self):
        self.recovered += 1
        return Event()

    def close(self):
        self.closed = True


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
    keys = [key for _, fields in FIELD_GROUPS for key, _ in fields]
    assert len(keys) == len(set(keys))
    assert set(keys) == set(LangmuirSettings().data)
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


def test_default_sweep_estimate_counts_every_shot_and_both_channels():
    text = waveform_storage_text(LangmuirSettings())
    assert "105,500 waveforms per channel" in text
    assert "8.44–16.88 GB" in text


def test_simulation_status_selects_simulated_backend_without_touching_hardware(gui):
    app, _, interface, _ = gui
    assert app._values["source_kind"].get() == "simulated"
    assert app._values["current_limit_a"].get() == ""
    assert not interface.writes
    assert not interface.starts


def test_start_waits_for_every_setting_acknowledgement(gui):
    app, _, interface, _ = gui
    app._start()
    for _ in range(len(LangmuirSettings().data)):
        assert interface.starts == 0
        app._poll_requests()
    assert interface.starts == 0
    app._poll_requests()
    assert interface.starts == 1
    assert dict(interface.writes)["current_limit_a"] == ""
    assert dict(interface.writes)["source_kind"] == "simulated"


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
