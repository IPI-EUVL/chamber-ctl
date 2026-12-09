import queue
import threading
import uuid
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from ipi_ecs.dds import magics
from ipi_ecs.core.completion import Completion
from ipi_ecs.dds.command_watchdog import CommandHeartbeat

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
    gui._LaserSyncTestGUI__source_interface = None
    gui._LaserSyncTestGUI__source_lock = threading.RLock()
    gui._LaserSyncTestGUI__source_closed = False
    gui._LaserSyncTestGUI__on_open_source = None
    gui._LaserSyncTestGUI__source_error = None
    gui._LaserSyncTestGUI__heartbeat_lock = threading.RLock()
    gui._LaserSyncTestGUI__heartbeat_nonce = None
    gui._LaserSyncTestGUI__heartbeat_sequence = 0
    gui._LaserSyncTestGUI__heartbeat_pending = False
    gui._LaserSyncTestGUI__heartbeat_last = 0.0
    gui._LaserSyncTestGUI__heartbeat_allowed = False
    gui._LaserSyncTestGUI__heartbeat_kv = object()
    return gui


def test_front_panel_running_chopper_is_on_without_software_request():
    text = format_chopper_status(_status(desired_chopper_on=False))

    assert text.startswith("ON (at target)")
    assert "outside target tolerance" not in text
    assert "measured 190.00 Hz, controller target 190 Hz" in text


def test_running_outside_tolerance_is_on_with_separate_readiness():
    text = format_chopper_status(_status(chopper_at_target=False, target_chopper_frequency_hz=200))

    assert text.startswith("ON (outside target tolerance)")


def test_in_tolerance_chopper_still_displays_pending_settling():
    assert format_chopper_status(_status(chopper_settled=False)).startswith("ON (settling)")


@pytest.mark.parametrize("value", ["-1", "nan", "inf", "invalid"])
def test_invalid_chopper_settling_time_is_not_sent(value):
    gui = _gui()
    gui._LaserSyncTestGUI__chopper_settling_entry = _Entry(value)
    gui._LaserSyncTestGUI__on_set_chopper_settling_time()
    assert gui._LaserSyncTestGUI__cmd_queue.empty()


def test_chopper_settling_editor_uses_existing_control_command_queue():
    gui = _gui()
    gui._LaserSyncTestGUI__chopper_settling_entry = _Entry("2.5")
    gui._LaserSyncTestGUI__on_set_chopper_settling_time()
    assert gui._LaserSyncTestGUI__cmd_queue.get_nowait() == ("set_chopper_settling_time", 2.5)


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


def test_central_source_controls_only_navigate_without_creating_another_owner(monkeypatch):
    gui = _gui()
    opened = []
    gui._LaserSyncTestGUI__on_open_source = lambda: opened.append(True)
    widgets = []

    def widget(_parent, **kwargs):
        widgets.append(kwargs)
        return SimpleNamespace(pack=lambda **_kwargs: None, grid=lambda **_kwargs: None)

    for name in ("LabelFrame", "Label", "Button"):
        monkeypatch.setattr(laser_sync_gui.tk, name, widget)
    monkeypatch.setattr(laser_sync_gui, "SourceControlInterface",
                        lambda: pytest.fail("Navigation must not create a source owner"))
    gui._LaserSyncTestGUI__build_source_controls(object())
    commands = [item for item in widgets if "command" in item]
    assert [item["text"] for item in commands] == ["Open source control"]
    commands[0]["command"]()
    assert opened == [True]
    with pytest.raises(RuntimeError, match="Source tab"):
        gui._LaserSyncTestGUI__call_preinit()


def test_standalone_source_start_is_lazy_shared_and_does_not_block_stop(monkeypatch):
    gui = _gui()
    calls = []
    pending_start = Completion()
    pending_stop = Completion()
    interface = SimpleNamespace(
        snapshot=lambda: {"connected": True},
        start=lambda: calls.append("start") or pending_start,
        stop=lambda: calls.append("stop") or pending_stop,
    )
    monkeypatch.setattr(laser_sync_gui, "SourceControlInterface", lambda: calls.append("create") or interface)
    gui._LaserSyncTestGUI__refresh_control_authority()
    assert calls == []
    gui._LaserSyncTestGUI__call_preinit()
    gui._LaserSyncTestGUI__call_stop()
    assert calls == ["create", "start", "stop"]
    assert gui._LaserSyncTestGUI__source_interface is interface
    messages = list(gui._LaserSyncTestGUI__ui_queue.queue)
    assert messages == [("result", "Source ready requested."), ("result", "Source off requested.")]
    pending_stop.call({"owned": False})
    assert gui._LaserSyncTestGUI__ui_queue.get_nowait() == messages[0]
    assert gui._LaserSyncTestGUI__ui_queue.get_nowait() == messages[1]
    assert gui._LaserSyncTestGUI__ui_queue.get_nowait() == ("result", "Source off complete.")


def test_managed_start_waits_for_manual_laser_release_before_source_start(monkeypatch):
    gui = _gui()
    calls = []
    interface = SimpleNamespace(snapshot=lambda: {"connected": True},
                                start=lambda: calls.append("source start") or _complete({}))
    gui._LaserSyncTestGUI__source_interface = interface
    gui._LaserSyncTestGUI__activity_session = SimpleNamespace(
        release=lambda _reason: calls.append("release manual") or _complete(True))
    gui._LaserSyncTestGUI__heartbeat_nonce = uuid.uuid4()
    gui._LaserSyncTestGUI__call_preinit()
    assert calls == ["release manual", "source start"]
    assert gui._LaserSyncTestGUI__activity_session is None
    assert gui._LaserSyncTestGUI__heartbeat_nonce is None


def test_failed_manual_cleanup_does_not_start_managed_source():
    gui = _gui()
    gui._LaserSyncTestGUI__source_interface = SimpleNamespace(
        start=lambda: pytest.fail("Cannot start while manual ownership cleanup is unconfirmed"))
    failed = Completion()
    failed.throw(state=magics.TRANSOP_STATE_REJ, reason=b"Cleanup unconfirmed")
    old_session = SimpleNamespace(release=lambda _reason: failed)
    gui._LaserSyncTestGUI__activity_session = old_session
    with pytest.raises(RuntimeError, match="Cleanup unconfirmed"):
        gui._LaserSyncTestGUI__call_preinit()
    assert gui._LaserSyncTestGUI__activity_session is old_session


def test_transmit_uses_shared_validation_and_reports_failure_without_replacing_interface():
    gui = _gui()
    failure = Completion()
    failure.throw(state=magics.TRANSOP_STATE_REJ, reason=b"Wait for source readiness")
    interface = SimpleNamespace(allow_transmission=lambda: failure)
    gui._LaserSyncTestGUI__source_interface = interface
    gui._LaserSyncTestGUI__call_init()
    assert gui._LaserSyncTestGUI__source_interface is interface
    assert gui._LaserSyncTestGUI__ui_queue.get_nowait() == ("result", "Transmit requested.")
    assert gui._LaserSyncTestGUI__ui_queue.get_nowait() == ("result", "Transmit failed: Wait for source readiness")


def _complete(value):
    result = Completion()
    result.call(value)
    return result


def test_manual_gui_heartbeat_uses_its_activity_only_and_never_operator_session():
    gui = _gui()
    sent = []
    gui._LaserSyncTestGUI__operator_session = SimpleNamespace(set=lambda *args: pytest.fail("Operator cannot renew"))
    gui._LaserSyncTestGUI__activity_session = SimpleNamespace(is_active=lambda: True,
        set=lambda kv, payload: sent.append(CommandHeartbeat.decode(payload)) or _complete(magics.OP_OK))
    gui._LaserSyncTestGUI__heartbeat_nonce = nonce = uuid.uuid4()
    gui._LaserSyncTestGUI__heartbeat_allowed = True
    gui._LaserSyncTestGUI__refresh_control_authority()
    assert len(sent) == 1 and sent[0].session_id == nonce and sent[0].sequence == 1
    assert sent[0].allowed
    gui._LaserSyncTestGUI__heartbeat_last = 0.0
    gui._LaserSyncTestGUI__heartbeat_allowed = False
    gui._LaserSyncTestGUI__refresh_control_authority()
    assert sent[-1].session_id == nonce and not sent[-1].allowed


def test_manual_gui_failed_heartbeat_does_not_rearm_on_next_tick():
    gui = _gui()
    pending = Completion()
    sent = []
    gui._LaserSyncTestGUI__activity_session = SimpleNamespace(is_active=lambda: True,
        set=lambda *args: sent.append(args) or pending)
    gui._LaserSyncTestGUI__heartbeat_nonce = uuid.uuid4()
    gui._LaserSyncTestGUI__refresh_control_authority()
    gui._LaserSyncTestGUI__heartbeat_last = 0.0
    gui._LaserSyncTestGUI__refresh_control_authority()
    assert len(sent) == 1  # Do not pile up queued heartbeat packets.
    pending.throw(reason=b"expired")
    gui._LaserSyncTestGUI__refresh_control_authority()
    assert len(sent) == 1
    assert gui._LaserSyncTestGUI__heartbeat_nonce is None


def test_manual_gui_initial_authority_is_acknowledged_before_raw_on():
    gui = _gui()
    effects = []
    session = SimpleNamespace()
    session.acquire = lambda: effects.append("acquire") or _complete(session)
    session.set = lambda kv, payload: effects.append(CommandHeartbeat.decode(payload)) or _complete(magics.OP_OK)
    gui._LaserSyncTestGUI__arm_manual_authority(session)
    assert effects[0] == "acquire"
    assert effects[1].sequence == 0 and effects[1].allowed
    assert not gui._LaserSyncTestGUI__heartbeat_pending


def test_gui_tick_renews_shared_source_and_reports_permission_error_once():
    gui = _gui()
    calls = []
    gui._LaserSyncTestGUI__source_interface = SimpleNamespace(
        tick=lambda: calls.append("tick"), snapshot=lambda: {"error": "Source permission expired"})
    gui._LaserSyncTestGUI__refresh_control_authority()
    gui._LaserSyncTestGUI__refresh_control_authority()
    assert calls == ["tick", "tick"]
    assert list(gui._LaserSyncTestGUI__ui_queue.queue) == [("result", "Source permission expired")]


@pytest.mark.parametrize("owned", [False, True])
def test_block_uses_shared_source_only_when_owned_otherwise_raw_device_control(owned):
    gui = _gui()
    calls = []
    gui._LaserSyncTestGUI__source_interface = SimpleNamespace(
        snapshot=lambda: {"owned": owned}, block=lambda: calls.append("managed block") or _complete({}))
    gui._LaserSyncTestGUI__laser_shut_event = object()
    gui._LaserSyncTestGUI__run_event_with_feedback = lambda *args, **kwargs: calls.append("raw block")
    gui._LaserSyncTestGUI__call_laser_shut()
    assert calls == ["managed block" if owned else "raw block"]


def test_close_leaves_shared_interface_to_finish_its_async_shutdown():
    gui = _gui()
    calls = []
    pending = Completion()
    gui._LaserSyncTestGUI__source_interface = SimpleNamespace(close=lambda: calls.append("source close") or pending)
    gui._LaserSyncTestGUI__operator_session = SimpleNamespace(close=lambda: calls.append("operator close"))
    gui._LaserSyncTestGUI__close_progress_dialog = lambda: None
    gui._LaserSyncTestGUI__daemon = SimpleNamespace(stop=lambda: calls.append("worker stop"))
    gui._LaserSyncTestGUI__client = SimpleNamespace(close=lambda: calls.append("laser client close"))
    gui._LaserSyncTestGUI__logger_sock = None
    gui.close()
    assert calls == ["source close", "operator close", "worker stop", "laser client close"]
    with pytest.raises(RuntimeError, match="closing or closed"):
        gui._LaserSyncTestGUI__call_preinit()


@contextmanager
def _native_layout(own_window):
    """Build widgets only: no DDS, hardware, logger, or control worker."""
    try:
        root = laser_sync_gui.tk.Tk()
    except laser_sync_gui.tk.TclError as exc:
        pytest.skip(f"Native Tk is unavailable: {exc}")
    root.withdraw()
    try:
        gui = _gui()
        gui._LaserSyncTestGUI__own_window = own_window
        parent = root
        if not own_window:
            parent = laser_sync_gui.tk.Frame(root)
            parent.pack(fill="both", expand=True)
            gui._LaserSyncTestGUI__on_open_source = lambda: None
        gui._LaserSyncTestGUI__build_ui(parent)
        root.geometry("760x480")
        root.attributes("-alpha", 0.0)
        root.deiconify()
        root.update()
        yield root, gui
    finally:
        root.destroy()


@pytest.mark.parametrize("own_window", [False, True])
def test_short_window_scrolls_full_panel_and_keeps_off_controls_visible(own_window):
    with _native_layout(own_window) as (root, gui):
        canvas = gui._LaserSyncTestGUI__scroll_canvas
        footer = gui._LaserSyncTestGUI__fixed_controls
        top, bottom = canvas.yview()
        assert top == 0 and bottom < 1, "The full panel must scroll in a 480-pixel-high window"
        assert canvas.winfo_height() > 40
        footer_top = footer.winfo_rooty()
        assert footer_top >= root.winfo_rooty()
        assert footer_top + footer.winfo_height() <= root.winfo_rooty() + root.winfo_height()

        canvas.yview_moveto(1)
        root.update_idletasks()
        status = gui._LaserSyncTestGUI__timing_label
        assert status.winfo_rooty() >= canvas.winfo_rooty()
        assert status.winfo_rooty() + status.winfo_height() <= canvas.winfo_rooty() + canvas.winfo_height()
        assert footer.winfo_rooty() == footer_top
        assert gui._LaserSyncTestGUI__result_label.master is footer

        buttons = [child for child in footer.winfo_children() if isinstance(child, laser_sync_gui.tk.Button)]
        assert [button.cget("text") for button in buttons] == ["Laser OFF", "Chopper OFF", "Block transmission"]
        for button in buttons:
            button.invoke()
        assert list(gui._LaserSyncTestGUI__cmd_queue.queue) == [
            ("laser_off", None), ("chopper_off", None), ("laser_shut", None)]


def test_panel_wheel_and_keyboard_focus_do_not_install_global_bindings():
    with _native_layout(False) as (root, gui):
        canvas = gui._LaserSyncTestGUI__scroll_canvas
        entry = gui._LaserSyncTestGUI__preinit_phase_entry
        assert root.bind_all("<MouseWheel>") == ""
        assert entry.bind("<MouseWheel>")
        assert gui._LaserSyncTestGUI__on_scroll_wheel(SimpleNamespace(delta=-120)) == "break"
        assert canvas.yview()[0] > 0
        canvas.yview_moveto(1)
        root.update_idletasks()
        gui._LaserSyncTestGUI__show_focused_control(SimpleNamespace(widget=entry))
        root.update_idletasks()
        assert canvas.winfo_rooty() <= entry.winfo_rooty()
        assert entry.winfo_rooty() + entry.winfo_height() <= canvas.winfo_rooty() + canvas.winfo_height()


@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf", "invalid"])
def test_invalid_chopper_output_tolerance_is_not_sent(value):
    gui = _gui()
    gui._LaserSyncTestGUI__chopper_output_tolerance_entry = _Entry(value)
    gui._LaserSyncTestGUI__on_set_chopper_output_tolerance()
    assert gui._LaserSyncTestGUI__cmd_queue.empty()


def test_chopper_output_tolerance_editor_uses_existing_control_command_queue():
    gui = _gui()
    gui._LaserSyncTestGUI__chopper_output_tolerance_entry = _Entry("0.5")
    gui._LaserSyncTestGUI__on_set_chopper_output_tolerance()
    assert gui._LaserSyncTestGUI__cmd_queue.get_nowait() == ("set_chopper_output_tolerance", 0.5)


def test_chopper_status_distinguishes_inner_output_and_outer_reference():
    text = format_chopper_status(_status(
        chopper_frequency_hz=191, target_chopper_frequency_hz=9500,
        expected_output_frequency_hz=190, output_frequency_tolerance_hz=2))
    assert "measured 191.00 Hz" in text
    assert "expected output 190 Hz +/- 2 Hz" in text
    assert "controller target 9500 Hz" in text


def test_output_tolerance_readback_preserves_unsent_edit_then_follows_acknowledged_value():
    gui = _gui()
    entry = gui._LaserSyncTestGUI__chopper_output_tolerance_entry = _Entry("0.5")
    gui._LaserSyncTestGUI__chopper_output_tolerance_displayed_text = "2"
    gui._LaserSyncTestGUI__timing_label = _Label()
    gui._LaserSyncTestGUI__ui_queue.put(("timing", (1, 5, 5, 5, 2)))
    gui._LaserSyncTestGUI__ui_tick()
    assert entry.get() == "0.5"
    gui._LaserSyncTestGUI__ui_queue.put(("chopper_output_tolerance_applied", 0.5))
    gui._LaserSyncTestGUI__ui_queue.put(("timing", (1, 5, 5, 5, 0.5)))
    gui._LaserSyncTestGUI__ui_tick()
    assert gui._LaserSyncTestGUI__chopper_output_tolerance_displayed_text == "0.5"
    gui._LaserSyncTestGUI__ui_queue.put(("timing", (1, 5, 5, 5, 1)))
    gui._LaserSyncTestGUI__ui_tick()
    assert entry.get() == "1"
