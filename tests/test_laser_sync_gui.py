import queue
from types import SimpleNamespace

import pytest

from ipi_ecs.dds import magics

import chamber_ctl.gui.laser_sync as laser_sync_gui
from chamber_ctl.gui.laser_sync import LaserSyncTestGUI, format_chopper_status


def _status(**changes):
    values = dict(
        chopper_connected=True,
        chopper_enabled=True,
        chopper_on=True,
        chopper_at_target=True,
        chopper_spinning=True,
        chopper_starting_up=False,
        chopper_frequency_hz=190.0,
        target_chopper_frequency_hz=190,
        desired_chopper_on=None,
        requested_chopper_frequency_hz=None,
    )
    values.update(changes)
    return SimpleNamespace(**values)


class _Entry:
    def __init__(self, text=""):
        self.text = text
        self.focused = False

    def get(self):
        return self.text

    def focus_get(self):
        return self if self.focused else None

    def delete(self, *_args):
        self.text = ""

    def insert(self, _index, text):
        self.text = text


class _Label:
    def __init__(self):
        self.text = None

    def config(self, *, text):
        self.text = text


def _gui():
    gui = object.__new__(LaserSyncTestGUI)
    gui._LaserSyncTestGUI__chopper_frequency_entry = _Entry()
    gui._LaserSyncTestGUI__chopper_frequency_displayed_text = ""
    gui._LaserSyncTestGUI__chopper_frequency_value = None
    gui._LaserSyncTestGUI__ui_queue = queue.Queue()
    gui._LaserSyncTestGUI__cmd_queue = queue.Queue()
    gui._LaserSyncTestGUI__result_label = _Label()
    gui._LaserSyncTestGUI__run = False
    gui._LaserSyncTestGUI__operator_session = SimpleNamespace(set=lambda kv, value: kv.try_set(value))
    gui._LaserSyncTestGUI__activity_session = None
    return gui


def test_front_panel_running_chopper_is_on_without_software_request():
    text = format_chopper_status(_status(desired_chopper_on=False))

    assert text.startswith("ON (at target)")
    assert "outside target tolerance" not in text
    assert "measured 190.00 Hz, controller target 190 Hz" in text


def test_running_outside_tolerance_is_on_with_separate_readiness():
    text = format_chopper_status(_status(chopper_at_target=False, target_chopper_frequency_hz=200))

    assert text.startswith("ON (outside target tolerance)")


def test_disabled_but_spinning_is_coasting_not_outside_tolerance():
    text = format_chopper_status(_status(chopper_enabled=False, chopper_on=False, chopper_at_target=False))

    assert text.startswith("OFF (coasting)")
    assert "outside target tolerance" not in text


def test_disconnect_hides_stale_readback_and_does_not_claim_off():
    text = format_chopper_status(_status(chopper_connected=False))

    assert text == "UNKNOWN (controller disconnected) [measured N/A, controller target N/A]"


def test_unknown_enable_readback_does_not_infer_enabled_from_frequency():
    text = format_chopper_status(_status(chopper_enabled=None, chopper_at_target=None))

    assert text.startswith("UNKNOWN")


def test_unavailable_measured_output_does_not_claim_wheel_is_stopped():
    text = format_chopper_status(_status(
        chopper_at_target=None,
        chopper_frequency_hz=None,
        chopper_spinning=False,
    ))

    assert text.startswith("ON (readiness unavailable)")
    assert "not spinning" not in text
    assert "outside target tolerance" not in text


def test_unknown_active_target_is_not_reported_outside_tolerance():
    text = format_chopper_status(_status(chopper_at_target=None, target_chopper_frequency_hz=None))

    assert text.startswith("ON (readiness unavailable)")
    assert "controller target N/A" in text


def test_pending_requested_target_does_not_replace_controller_target():
    text = format_chopper_status(_status(requested_chopper_frequency_hz=200))

    assert "controller target 190 Hz" in text
    assert "requested target 200 Hz" in text


def test_target_entry_tracks_hardware_changes_and_clears_unknown():
    gui = _gui()
    update = gui._LaserSyncTestGUI__update_chopper_frequency_entry

    update(190)
    assert gui._LaserSyncTestGUI__chopper_frequency_entry.get() == "190"
    update(195)
    assert gui._LaserSyncTestGUI__chopper_frequency_entry.get() == "195"
    update(None)
    assert gui._LaserSyncTestGUI__chopper_frequency_entry.get() == ""


def test_live_readback_preserves_focused_and_unsent_edits():
    gui = _gui()
    entry = gui._LaserSyncTestGUI__chopper_frequency_entry
    update = gui._LaserSyncTestGUI__update_chopper_frequency_entry
    update(190)
    entry.focused = True
    update(191)
    assert entry.get() == "190"
    entry.text = "200"
    entry.focused = False
    update(192)
    assert entry.get() == "200"
    assert gui._LaserSyncTestGUI__chopper_frequency_value == 192


@pytest.mark.parametrize("error", [KeyError("popdown"), laser_sync_gui.tk.TclError("focus window disappeared")])
def test_unresolvable_dropdown_focus_keeps_status_refresh_running(error):
    gui = _gui()
    entry = gui._LaserSyncTestGUI__chopper_frequency_entry
    gui._LaserSyncTestGUI__update_chopper_frequency_entry(190)
    scheduled = []
    gui._LaserSyncTestGUI__root = SimpleNamespace(after=lambda *args: scheduled.append(args))
    gui._LaserSyncTestGUI__run = True
    for name in ("laser", "chopper", "phase"):
        setattr(gui, "_LaserSyncTestGUI__" + name + "_label", _Label())

    def dropdown_focus():
        raise error

    entry.focus_get = dropdown_focus
    status = _status(
        laser_on=True, laser_warming_up=False, desired_laser_on=True,
        waveform_connected=True, current_phase=10.0, target_phase=10.0,
        chopper_error=None, waveform_error=None,
        chopper_frequency_hz=192.0, target_chopper_frequency_hz=192,
    )
    gui._LaserSyncTestGUI__ui_queue.put(("status", status))

    gui._LaserSyncTestGUI__ui_tick()

    assert entry.get() == "190"
    assert gui._LaserSyncTestGUI__chopper_frequency_value == 192
    assert gui._LaserSyncTestGUI__laser_label.text == "Laser: ON"
    assert "measured 192.00 Hz" in gui._LaserSyncTestGUI__chopper_label.text
    assert scheduled == [(100, gui._LaserSyncTestGUI__ui_tick)]

    entry.focus_get = lambda: None
    gui._LaserSyncTestGUI__ui_queue.put(("status", status))
    gui._LaserSyncTestGUI__ui_tick()
    assert entry.get() == "192"
    assert len(scheduled) == 2


@pytest.mark.parametrize("result", [(None, magics.TRANSOP_STATE_REJ, "controller rejected frequency"), (None, None, None)])
def test_rejected_target_write_reports_failure_without_changing_readback(monkeypatch, result):
    gui = _gui()
    gui._LaserSyncTestGUI__chopper_frequency_value = 190
    sent = []
    gui._LaserSyncTestGUI__chopper_frequency_kv = SimpleNamespace(try_set=lambda value: sent.append(value))
    monkeypatch.setattr(laser_sync_gui, "wait_for", lambda *_args, **_kwargs: result)

    gui._LaserSyncTestGUI__set_chopper_frequency(200)
    gui._LaserSyncTestGUI__ui_tick()

    assert sent == [200.0]
    assert "failed" in gui._LaserSyncTestGUI__result_label.text
    assert gui._LaserSyncTestGUI__chopper_frequency_value == 190


def test_confirmed_write_resumes_readback_without_clobbering_a_new_edit(monkeypatch):
    gui = _gui()
    entry = gui._LaserSyncTestGUI__chopper_frequency_entry
    gui._LaserSyncTestGUI__chopper_frequency_kv = SimpleNamespace(try_set=lambda value: value)
    monkeypatch.setattr(laser_sync_gui, "wait_for", lambda *_args, **_kwargs: (magics.OP_OK, None, None))
    entry.text = "200"

    gui._LaserSyncTestGUI__set_chopper_frequency(200)
    gui._LaserSyncTestGUI__ui_tick()
    gui._LaserSyncTestGUI__update_chopper_frequency_entry(201)
    assert entry.get() == "201"
    assert "confirmed" in gui._LaserSyncTestGUI__result_label.text

    entry.text = "210"
    gui._LaserSyncTestGUI__set_chopper_frequency(210)
    entry.text = "220"
    gui._LaserSyncTestGUI__ui_tick()
    gui._LaserSyncTestGUI__update_chopper_frequency_entry(210)
    assert entry.get() == "220"


def test_target_write_timeout_does_not_claim_success(monkeypatch):
    gui = _gui()
    gui._LaserSyncTestGUI__chopper_frequency_kv = SimpleNamespace(try_set=lambda value: value)

    def timeout(*_args, **_kwargs):
        raise TimeoutError()

    monkeypatch.setattr(laser_sync_gui, "wait_for", timeout)
    gui._LaserSyncTestGUI__set_chopper_frequency(200)
    gui._LaserSyncTestGUI__ui_tick()

    assert "timed out" in gui._LaserSyncTestGUI__result_label.text
    assert gui._LaserSyncTestGUI__chopper_frequency_value is None


@pytest.mark.parametrize("value", ["nan", "inf", "0", "-190", "190.5", "abc"])
def test_invalid_target_is_not_sent(value):
    gui = _gui()
    gui._LaserSyncTestGUI__chopper_frequency_entry.text = value

    gui._LaserSyncTestGUI__on_set_chopper_frequency()

    assert gui._LaserSyncTestGUI__cmd_queue.empty()
    assert gui._LaserSyncTestGUI__result_label.text is not None


@pytest.mark.parametrize("state", ["invalid", "released", "failed"])
def test_new_preinit_retires_failed_activity_before_new_procedure(state):
    gui = _gui()
    closed = []
    gui._LaserSyncTestGUI__activity_session = SimpleNamespace(get_state=lambda: state, close=lambda: closed.append(True))
    gui._LaserSyncTestGUI__preinit_event = object()
    requests = []
    gui._LaserSyncTestGUI__run_event_with_feedback = lambda *_args, **kwargs: requests.append(kwargs)
    gui._LaserSyncTestGUI__call_preinit()
    assert closed == [True]
    assert gui._LaserSyncTestGUI__activity_session is None
    assert requests[0]["activity"] is True


def test_init_does_not_implicitly_replace_interrupted_activity():
    gui = _gui()
    session = SimpleNamespace(get_state=lambda: "invalid", close=lambda: pytest.fail("Init must not replace activity"))
    gui._LaserSyncTestGUI__activity_session = session
    gui._LaserSyncTestGUI__init_event = object()
    gui._LaserSyncTestGUI__run_event_with_feedback = lambda *_args, **_kwargs: None
    gui._LaserSyncTestGUI__call_init()
    assert gui._LaserSyncTestGUI__activity_session is session
