import json
import queue
import threading
import time
from types import SimpleNamespace

import pytest

from ipi_ecs.dds import client, magics

import chamber_ctl.gui.vacuum as vacuum_gui
from chamber_ctl.gui.vacuum import (
    VacuumControlGUI,
    coalesce_vacuum_ui_updates,
    decode_setpoint_result,
    decode_vacuum_state,
    follow_setpoint_readback,
    format_channel_status,
    format_flow,
    format_pressure,
    mfc_write_available,
    validate_mfc_setpoint,
    vacuum_state_is_fresh,
)


def _mfc(**changes):
    return dict(channel_id="hydrogen", name="Hydrogen", address="A", units="SLPM", full_scale=20.0,
                measured_flow=2.4, setpoint=2.5, connected=True, last_sample_time=100.0,
                reported_gas="H2", writes_enabled=True, error=None) | changes


def _state(**changes):
    control = dict(gas_flow_enabled=True, gas_generation=7, gas_stop_confirmed=False, gas_faults=[])
    control.update(changes.pop("control", {}))
    return dict(backend="simulation", gauges=[dict(channel_id="chamber", name="Chamber", address=1,
                pressure_mbar=1.2e-5, connected=True, last_sample_time=100.0, error=None)],
                mfcs=[_mfc()], error=None, control=control) | changes


class _Entry:
    def __init__(self, text="", focused=False):
        self.text = text
        self.focused = focused

    def get(self):
        return self.text

    def focus_get(self):
        return self if self.focused else None

    def delete(self, *_args):
        self.text = ""

    def insert(self, _index, text):
        self.text = text


class _Value:
    def __init__(self, value="", **_kwargs):
        self.text = value

    def set(self, value):
        self.text = value


def _gui():
    gui = object.__new__(VacuumControlGUI)
    gui._VacuumControlGUI__state = _state()
    gui._VacuumControlGUI__received_at = time.monotonic()
    gui._VacuumControlGUI__dds_connected = True
    gui._VacuumControlGUI__generation = 1
    gui._VacuumControlGUI__pending_channels = set()
    gui._VacuumControlGUI__pressure_pending = False
    gui._VacuumControlGUI__gas_pending = set()
    gui._VacuumControlGUI__mfc_rows = {"hydrogen": SimpleNamespace(entry=_Entry("3"), displayed_text="2.5")}
    gui._VacuumControlGUI__result_text = _Value()
    gui._VacuumControlGUI__ui_queue = queue.Queue()
    gui._VacuumControlGUI__work_queue = queue.Queue()
    gui._VacuumControlGUI__render_state = lambda: None
    return gui


def test_state_decoder_accepts_dds_bytes_and_byte_lists():
    encoded = json.dumps(_state()).encode()
    assert decode_vacuum_state(encoded) == _state()
    assert decode_vacuum_state(list(encoded)) == _state()


@pytest.mark.parametrize("payload", [b"[]", b"null", b"{}", b"not json", b'{"backend":"hardware","gauges":[],"mfcs":{}}',
                                     json.dumps(_state(mfcs=[_mfc(), _mfc()])).encode()])
def test_state_decoder_rejects_missing_or_ambiguous_channels(payload):
    with pytest.raises(ValueError):
        decode_vacuum_state(payload)


def test_pressure_formatting_does_not_misrepresent_disconnected_or_stale_readings():
    gauge = _state()["gauges"][0]
    assert format_pressure(gauge, fresh=True) == "0.00900074 mTorr"
    assert format_pressure(gauge, fresh=False) == "N/A mTorr"
    assert format_pressure(gauge | {"connected": False}, fresh=True) == "N/A mTorr"
    assert format_pressure(gauge | {"pressure_mbar": float("nan")}, fresh=True) == "N/A mTorr"
    assert format_channel_status(gauge, fresh=True, now=101.4) == "Live · 1.4 s ago"
    assert "Offline · timeout" in format_channel_status(gauge | {"connected": False, "error": "timeout"}, fresh=True, now=102)


def test_flow_formatting_separates_measured_flow_and_confirmed_setpoint():
    assert format_flow(_mfc(), "measured_flow", fresh=True) == "2400 SCCM"
    assert format_flow(_mfc(), "setpoint", fresh=True) == "2500 SCCM"
    assert format_flow(_mfc(), "setpoint", fresh=False) == "N/A SCCM"


def test_transient_pressure_failure_shows_last_good_reading_and_its_true_age():
    gauge = _state()["gauges"][0] | {"error": "timeout", "communication_error": "timeout"}
    assert format_pressure(gauge, fresh=True) != "N/A mTorr"
    assert format_channel_status(gauge, fresh=True, now=101.4) == \
        "Last good reading · 1.4 s ago · communication retry: timeout"


def test_gauge_health_is_separate_from_pressure_freshness():
    gauge = _state()["gauges"][0] | dict(health_code="Wrn001", health_severity="warning",
        health_message="Filament 1 defective; automatic fallback to filament 2", health_sample_time=100)
    health = vacuum_gui.format_gauge_health(gauge, fresh=True, now=104)
    assert "Wrn001" in health and "filament 2" in health and "4.0 s ago" in health
    assert format_pressure(gauge, fresh=True) != "N/A mTorr"
    assert "unavailable" in vacuum_gui.format_gauge_health(gauge, fresh=True, now=116)
    assert "unavailable" in vacuum_gui.format_gauge_health(gauge, fresh=True, now=99)
    assert "unavailable" in vacuum_gui.format_gauge_health(gauge | {"health_error": "timeout"}, fresh=True, now=101)
    assert vacuum_gui.format_gauge_health(gauge, fresh=False, now=101) == ""


def test_poll_timing_displays_achieved_rate_separately_from_requested_rate():
    assert vacuum_gui.format_poll_timing({}) == ""
    timing = dict(actual_rate_hz=3.1, configured_interval_s=0.2, overrun=True)
    text = vacuum_gui.format_poll_timing(timing)
    assert "3.1 Hz actual / 5 Hz requested" in text and "exceeds" in text
    assert format_flow(_mfc(connected=False), "setpoint", fresh=True) == "N/A SCCM"


@pytest.mark.parametrize("text", ["nan", "inf", "-inf", "-1", "20000.1", "abc", ""])
def test_setpoint_validation_rejects_nonfinite_negative_and_out_of_range_values(text):
    with pytest.raises(ValueError):
        validate_mfc_setpoint(text, _mfc())


def test_setpoint_validation_accepts_zero_fractional_flow_and_full_scale():
    assert validate_mfc_setpoint("0", _mfc()) == 0
    assert validate_mfc_setpoint("0.025", _mfc()) == 0.025
    assert validate_mfc_setpoint("20000", _mfc()) == 20000
    with pytest.raises(ValueError, match="range is unavailable"):
        validate_mfc_setpoint("1", _mfc(full_scale=None))


def test_writes_require_connected_commissioned_device_and_fresh_state():
    assert mfc_write_available(_mfc(), fresh=True)
    assert not mfc_write_available(_mfc(connected=False), fresh=True)
    assert not mfc_write_available(_mfc(writes_enabled=False), fresh=True)
    assert not mfc_write_available(_mfc(full_scale=float("inf")), fresh=True)
    assert not mfc_write_available(_mfc(), fresh=False)
    assert vacuum_state_is_fresh(100, 101)
    assert not vacuum_state_is_fresh(None, 101)
    assert not vacuum_state_is_fresh(100, 111)


@pytest.mark.parametrize("pressure_mbar,expected", [
    (1000 / 750.061683, "1000 mTorr"),
    (0.000288, "0.216018 mTorr"),
    (1000000 / 750.061683, "1e+06 mTorr"),
])
def test_pressure_always_uses_mtorr_at_vacuum_operating_and_atmospheric_ranges(pressure_mbar, expected):
    gauge = _state()["gauges"][0] | {"pressure_mbar": pressure_mbar}
    assert format_pressure(gauge, fresh=True) == expected


@pytest.mark.parametrize("units", [None, "", "NCCM", "LPM", 7])
def test_unverified_standard_flow_conversion_is_unavailable_and_cannot_write(units):
    channel = _mfc(units=units)
    assert format_flow(channel, "measured_flow", fresh=True) == "N/A SCCM"
    assert vacuum_gui.format_flow_range(channel) == "N/A SCCM"
    assert not mfc_write_available(channel, fresh=True)
    with pytest.raises(ValueError, match="flow units"):
        validate_mfc_setpoint("35", channel)


def test_sccm_channels_are_not_scaled_again():
    channel = _mfc(units="SCCM", full_scale=20000, measured_flow=35, setpoint=35)
    assert format_flow(channel, "setpoint", fresh=True) == "35 SCCM"
    assert vacuum_gui.format_flow_range(channel) == "0–20000 SCCM"
    assert validate_mfc_setpoint("35", channel) == 35


def test_slpm_row_readbacks_range_and_requested_entry_use_sccm_without_mutating_telemetry():
    class Widget:
        def __init__(self):
            self.options = {}
        def configure(self, **options):
            self.options.update(options)
        def grid_remove(self):
            pass
    gui = _gui()
    channel = _mfc(measured_flow=.0349, setpoint=.035)
    row = SimpleNamespace(widgets=(), name=Widget(), gas=Widget(), flow=Widget(), setpoint=Widget(),
                          range_label=Widget(), button=Widget(), status=Widget(), entry=_Entry(), displayed_text="")
    gui._VacuumControlGUI__mfc_rows = {"hydrogen": row}
    gui._VacuumControlGUI__no_mfcs = Widget()
    gui._VacuumControlGUI__render_mfcs([channel], True)
    assert row.flow.options["text"] == "34.9 SCCM"
    assert row.setpoint.options["text"] == "35 SCCM"
    assert row.range_label.options["text"] == "0–20000 SCCM"
    assert row.entry.text == row.displayed_text == "35"
    assert channel["setpoint"] == .035 and channel["units"] == "SLPM"
    row.entry.text = "36"
    gui._VacuumControlGUI__render_mfcs([channel | {"setpoint": .034}], True)
    assert row.entry.text == "36" and row.displayed_text == "35"


@pytest.mark.parametrize("connected,error", [
    (False, "Alicat LS and ordinary-frame setpoints disagree"),
    (True, "Setpoint writes are disabled until this MFC is commissioned"),
])
def test_mfc_status_preserves_actual_write_failure_without_inventing_a_configuration_cause(connected, error):
    class Widget:
        def __init__(self):
            self.options = {}
        def configure(self, **options):
            self.options.update(options)
        def grid_remove(self):
            pass
    gui = _gui()
    channel = _mfc(connected=connected, writes_enabled=False, error=error)
    row = SimpleNamespace(widgets=(), name=Widget(), gas=Widget(), flow=Widget(), setpoint=Widget(),
                          range_label=Widget(), button=Widget(), status=Widget(), entry=_Entry(), displayed_text="")
    gui._VacuumControlGUI__mfc_rows = {"hydrogen": row}
    gui._VacuumControlGUI__no_mfcs = Widget()
    gui._VacuumControlGUI__render_mfcs([channel], True)
    status = row.status.options["text"]
    assert error in status
    assert "writes unavailable" in status
    assert "writes disabled in configuration" not in status
    assert row.button.options["state"] == vacuum_gui.tk.DISABLED


def test_readback_follows_device_but_keeps_focused_or_unsent_edits():
    entry = _Entry()
    displayed = follow_setpoint_readback(entry, "", 2.5)
    assert (entry.text, displayed) == ("2.5", "2.5")
    entry.text = "4"
    assert follow_setpoint_readback(entry, displayed, 3.5) == "2.5"
    assert entry.text == "4"
    entry.text, entry.focused = "2.5", True
    assert follow_setpoint_readback(entry, displayed, 3.5) == "2.5"
    entry.focused = False
    assert follow_setpoint_readback(entry, displayed, None) == ""
    assert entry.text == ""


def test_tk_focus_lookup_failure_does_not_interrupt_readback_updates():
    def fail():
        raise KeyError("popdown")
    entry = _Entry("4")
    entry.focus_get = fail
    assert follow_setpoint_readback(entry, "2.5", 3.5) == "2.5"
    assert entry.text == "4"


def test_state_coalescing_preserves_connection_and_result_order():
    updates = [("state", 1), ("state", 2), ("connection", False), ("result", "failed"), ("state", 3), ("state", 4)]
    assert coalesce_vacuum_ui_updates(updates) == (("state", 2), ("connection", False), ("result", "failed"), ("state", 4))


def test_command_result_requires_explicit_device_confirmation():
    assert decode_setpoint_result(magics.OP_OK + b'{"ok":true,"message":"confirmed 3"}') == (True, "confirmed 3")
    assert decode_setpoint_result(magics.OP_OK + b'{"ok":false,"message":"wrong gas"}') == (False, "wrong gas")
    assert decode_setpoint_result(b"operation refused") == (False, "operation refused")
    assert decode_setpoint_result(None)[0] is False
    assert decode_setpoint_result(magics.OP_OK)[0] is False
    assert decode_setpoint_result(b'{"message":"done"}')[0] is False


def test_applying_setpoint_queues_work_without_optimistic_readback():
    gui = _gui()
    gui._VacuumControlGUI__queue_setpoint("hydrogen")
    assert gui._VacuumControlGUI__work_queue.get_nowait() == ("setpoint", ("hydrogen", 3, "3", 1, 7))
    assert gui._VacuumControlGUI__state["mfcs"][0]["setpoint"] == 2.5
    assert gui._VacuumControlGUI__pending_channels == {"hydrogen"}
    assert "requesting 3 SCCM" in gui._VacuumControlGUI__result_text.text
    gui._VacuumControlGUI__queue_setpoint("hydrogen")
    assert gui._VacuumControlGUI__work_queue.empty()


@pytest.mark.parametrize("change", ["stale", "offline", "uncommissioned", "bad_value"])
def test_unavailable_or_invalid_write_never_leaves_gui(change):
    gui = _gui()
    if change == "stale":
        gui._VacuumControlGUI__received_at = time.monotonic() - 100
    elif change == "offline":
        gui._VacuumControlGUI__state["mfcs"][0]["connected"] = False
    elif change == "uncommissioned":
        gui._VacuumControlGUI__state["mfcs"][0]["writes_enabled"] = False
    else:
        gui._VacuumControlGUI__mfc_rows["hydrogen"].entry.text = "nan"
    gui._VacuumControlGUI__queue_setpoint("hydrogen")
    assert gui._VacuumControlGUI__work_queue.empty()


def test_confirmed_write_resumes_readback_without_erasing_a_later_edit():
    gui = _gui()
    row = gui._VacuumControlGUI__mfc_rows["hydrogen"]
    gui._VacuumControlGUI__pending_channels.add("hydrogen")
    gui._VacuumControlGUI__apply_result("hydrogen", "3", True, "confirmed")
    assert row.displayed_text == "3"
    assert not gui._VacuumControlGUI__pending_channels
    row.entry.text = "4"
    gui._VacuumControlGUI__apply_result("hydrogen", "3", True, "confirmed")
    assert (row.entry.text, row.displayed_text) == ("4", "3")


def test_rejected_command_keeps_user_request_and_confirmed_readback():
    gui = _gui()
    gui._VacuumControlGUI__apply_result("hydrogen", "3", False, "controller rejected")
    row = gui._VacuumControlGUI__mfc_rows["hydrogen"]
    assert (row.entry.text, row.displayed_text) == ("3", "2.5")
    assert gui._VacuumControlGUI__state["mfcs"][0]["setpoint"] == 2.5
    assert "Failed" in gui._VacuumControlGUI__result_text.text


def test_command_timeout_cancels_request_and_does_not_confirm():
    gui = _gui()
    cancelled = []
    handle = SimpleNamespace(is_in_progress=lambda: True, cancel=cancelled.append)
    pending = [vacuum_gui._PendingSetpoint("hydrogen", 3, "3", handle, 0)]
    gui._VacuumControlGUI__poll_commands(pending)
    assert not pending and cancelled
    kind, result = gui._VacuumControlGUI__ui_queue.get_nowait()
    assert kind == "result" and result[:3] == ("hydrogen", "3", False)
    assert "timed out" in result[3] and "readback" in result[3]


def test_gui_construction_defers_all_dds_work_to_worker(monkeypatch):
    monkeypatch.setattr(vacuum_gui.tk, "StringVar", _Value)
    monkeypatch.setattr(VacuumControlGUI, "_VacuumControlGUI__build_ui", lambda self: None)
    monkeypatch.setattr(vacuum_gui.client, "DDSClient", lambda *_a, **_k: pytest.fail("DDS started on the Tk thread"))
    workers = []
    def thread(**kwargs):
        workers.append(kwargs)
        return SimpleNamespace(start=lambda: None, join=lambda **_kwargs: None)
    monkeypatch.setattr(vacuum_gui.threading, "Thread", thread)
    scheduled = []
    root = SimpleNamespace(after=lambda *args: scheduled.append(args), after_cancel=lambda _: None)
    gui = VacuumControlGUI(root, own_window=False)
    assert len(workers) == 1 and workers[0]["name"] == "vacuum-gui-worker"
    assert scheduled
    gui.close()


@pytest.mark.parametrize("stop_before_ready", [False, True])
def test_subscription_waits_for_dds_readiness_and_delivers_real_remote_property_updates(monkeypatch, stop_before_ready):
    # Exercise DDS's real subscriber retention and byte decoding. Registering
    # before ready drops the subscription, so the old startup fails this test.
    dds = object.__new__(client.DDSClient)
    dds._DDSClient__is_ready = False
    dds._DDSClient__active_subscribers = {}
    packets = []
    dds._DDSClient__socket = SimpleNamespace(put=packets.append)
    attached, subscribed = threading.Event(), threading.Event()
    listeners, registrations, properties = [], [], []
    def listen(callback):
        listeners.append(callback)
        attached.set()
        return lambda: None
    dds.add_connection_epoch_listener = listen
    def remote(target, descriptor):
        prop = client._RemoteProperty.from_descriptor(descriptor, SimpleNamespace(get_client=lambda: dds), target)
        properties.append(prop)
        return prop.get_handle()
    def event(_name):
        subscribed.set()
        return object()
    def register(*args, **kwargs):
        registrations.append((args, kwargs))
        return SimpleNamespace(add_remote_kv=remote, add_event_provider=event)
    dds.register_subsystem = register
    monkeypatch.setattr(vacuum_gui.client, "DDSClient", lambda *_args, **_kwargs: dds)
    gui = _gui()
    gui._VacuumControlGUI__stop_event = threading.Event()
    gui._VacuumControlGUI__subsystem = None
    gui._VacuumControlGUI__operator_session = None
    gui._VacuumControlGUI__dds_ip = "unused"
    closed = []
    gui._VacuumControlGUI__close_connection = lambda: closed.append(True)
    worker = threading.Thread(target=gui._VacuumControlGUI__worker_loop)
    worker.start()
    try:
        assert attached.wait(timeout=1)
        assert not registrations and not dds._DDSClient__active_subscribers
        if not stop_before_ready:
            dds._DDSClient__is_ready = True
            listeners[0](SimpleNamespace(ready=True))
            assert subscribed.wait(timeout=1)
            assert len(registrations) == 1
            assert dds._DDSClient__active_subscribers[vacuum_gui.uuids.UUID_VACUUM_CONTROLLER] == properties
            assert packets
            properties[0].remote_set(json.dumps(_state()).encode())
            kind, _payload = gui._VacuumControlGUI__ui_queue.get(timeout=1)
            assert kind == "connection"
            kind, payload = gui._VacuumControlGUI__ui_queue.get(timeout=1)
            assert kind == "state" and payload[0] == _state()
    finally:
        gui._VacuumControlGUI__stop_event.set()
        worker.join(timeout=2)
    assert not worker.is_alive() and closed == [True]


def _pressure_settings():
    return dict(gauge_id="chamber", mfc_id="hydrogen", setpoint_mtorr=20,
                pressure_min_mtorr=5, pressure_max_mtorr=50,
                flow_min_sccm=0, flow_max_sccm=100, pressure_alarm_margin_mtorr=2,
                flow_alarm_margin_sccm=2, kp=1, ki=0.2, kd=0.1,
                derivative_filter_s=1, sample_timeout_s=3)


def test_pressure_settings_editor_uses_controller_validation_and_explicit_units():
    values = {key: str(value) for key, value in _pressure_settings().items()}
    assert vacuum_gui.parse_pressure_settings(values) == _pressure_settings()
    units = {key: unit for key, _label, unit in vacuum_gui.PRESSURE_SETTING_FIELDS}
    assert "safety_pressure_mtorr" not in units
    assert units["ki"] == "SCCM / (mTorr · min)"
    assert units["kd"] == "SCCM · s / mTorr"
    for changes in ({"pressure_max_mtorr": "3"}, {"ki": "nan"}, {"setpoint_mtorr": ""}):
        with pytest.raises(ValueError):
            vacuum_gui.parse_pressure_settings(values | changes)


def test_pressure_ownership_blocks_manual_apply_without_changing_device_readback():
    gui = _gui()
    gui._VacuumControlGUI__state["control"] = {
        "configured": True, "owns_output": True, "settings": _pressure_settings()}
    gui._VacuumControlGUI__queue_setpoint("hydrogen")
    assert gui._VacuumControlGUI__work_queue.empty()
    assert "owns this MFC" in gui._VacuumControlGUI__result_text.text
    assert gui._VacuumControlGUI__state["mfcs"][0]["setpoint"] == 2.5
    assert not vacuum_gui.pressure_owns_mfc(gui._VacuumControlGUI__state, "other")


@pytest.mark.parametrize("channel_id", ["hydrogen", "other"])
def test_pressure_trip_blocks_manual_apply_for_every_mfc(channel_id):
    gui = _gui()
    gui._VacuumControlGUI__state["mfcs"].append(_mfc(channel_id="other"))
    gui._VacuumControlGUI__mfc_rows["other"] = SimpleNamespace(entry=_Entry("3"))
    gui._VacuumControlGUI__state["control"] = {
        "mode": "pressure_trip", "owns_output": False, "settings": _pressure_settings()}
    assert "all MFCs" in vacuum_gui.manual_flow_block_reason(gui._VacuumControlGUI__state, channel_id)
    gui._VacuumControlGUI__queue_setpoint(channel_id)
    assert gui._VacuumControlGUI__work_queue.empty()
    assert "Pressure trip active" in gui._VacuumControlGUI__result_text.text


def test_pressure_commands_wait_for_confirmation_and_require_live_configured_state():
    gui = _gui()
    assert not gui._VacuumControlGUI__queue_pressure({"action": "enable"})
    gui._VacuumControlGUI__state["control"].update(configured=True, enabled=False)
    assert gui._VacuumControlGUI__queue_pressure({"action": "enable"})
    assert gui._VacuumControlGUI__work_queue.get_nowait() == ("pressure", ({"action": "enable", "gas_generation": 7}, 1))
    assert not gui._VacuumControlGUI__state["control"]["enabled"]
    assert not gui._VacuumControlGUI__queue_pressure({"action": "enable"})
    gui._VacuumControlGUI__pressure_pending = False
    gui._VacuumControlGUI__received_at -= 100
    assert not gui._VacuumControlGUI__queue_pressure({"action": "disable"})


@pytest.mark.parametrize("reconnect", [False, True])
def test_pressure_worker_uses_operator_resource_session_and_rejects_old_generation(monkeypatch, reconnect):
    gui = _gui()
    gui._VacuumControlGUI__stop_event = threading.Event()
    gui._VacuumControlGUI__operator_session = None
    gui._VacuumControlGUI__subsystem = object()
    gui._VacuumControlGUI__pressure_event = object()
    gui._VacuumControlGUI__client = SimpleNamespace(is_ready=lambda: True)
    calls = []
    handle = SimpleNamespace(is_in_progress=lambda: False,
                             get_result=lambda _: magics.OP_OK + b'{"ok":true,"message":"pressure enabled"}',
                             get_state=lambda _: client.EVENT_OK)
    def session(*args, **kwargs):
        assert args[1] == [(vacuum_gui.uuids.UUID_VACUUM_CONTROLLER, b"control")]
        assert kwargs["mode"] == b"operator"
        return SimpleNamespace(call=lambda event, payload, **_kwargs: (calls.append((event, json.loads(payload))), handle)[1],
                               get_state=lambda: "active", close=lambda: None)
    monkeypatch.setattr(vacuum_gui, "ResourceSession", session)
    def connect():
        gui._VacuumControlGUI__work_queue.put(("connection", True))
        if reconnect:
            gui._VacuumControlGUI__work_queue.put(("connection", False))
            gui._VacuumControlGUI__work_queue.put(("connection", True))
        gui._VacuumControlGUI__work_queue.put(("state", (_state(control={"configured": True}), time.monotonic())))
        gui._VacuumControlGUI__work_queue.put(("pressure", ({"action": "enable", "gas_generation": 7}, 1)))
    gui._VacuumControlGUI__connect = connect
    gui._VacuumControlGUI__close_connection = lambda: None
    worker = threading.Thread(target=gui._VacuumControlGUI__worker_loop)
    worker.start()
    try:
        result = None
        deadline = time.monotonic() + 2
        while result is None and time.monotonic() < deadline:
            kind, payload = gui._VacuumControlGUI__ui_queue.get(timeout=1)
            if kind == "pressure_result":
                result = payload
        assert result is not None and result[0] is (not reconnect)
        assert calls == ([] if reconnect else [(gui._VacuumControlGUI__pressure_event, {"action": "enable", "gas_generation": 7})])
    finally:
        gui._VacuumControlGUI__stop_event.set()
        worker.join(timeout=2)
    assert not worker.is_alive()


def test_pressure_command_timeout_is_reported_as_pressure_result():
    gui = _gui()
    cancelled = []
    handle = SimpleNamespace(is_in_progress=lambda: True, cancel=cancelled.append)
    pending = [vacuum_gui._PendingSetpoint("", 0.0, "", handle, 0, "pressure")]
    gui._VacuumControlGUI__poll_commands(pending)
    kind, result = gui._VacuumControlGUI__ui_queue.get_nowait()
    assert kind == "pressure_result" and result[0] is False and cancelled


def test_pressure_render_shows_one_requested_target_faults_and_disabled_controls_when_stale():
    gui = _gui()
    gui._VacuumControlGUI__pressure_text = _Value()
    gui._VacuumControlGUI__pressure_detail = _Value()
    buttons = []
    for name in ("settings", "start", "stop", "clear_fault"):
        options = {}
        button = SimpleNamespace(configure=lambda _options=options, **kwargs: _options.update(kwargs))
        setattr(gui, f"_VacuumControlGUI__{name}_button", button)
        buttons.append(options)
    gui._VacuumControlGUI__state["control"] = dict(
        configured=True, enabled=True, owns_output=True, pressure_mtorr=19,
        effective_setpoint_mtorr=10, setpoint_mtorr=20, flow_sccm=10, command_sccm=12,
        mode="regulating", source_state="unknown", alarms=[], faults=["low pressure"], shutdown_requested=True)
    gui._VacuumControlGUI__render_pressure_control(True)
    assert "19 mTorr" in gui._VacuumControlGUI__pressure_text.text
    assert "target: 20 mTorr" in gui._VacuumControlGUI__pressure_text.text
    assert "Requested:" not in gui._VacuumControlGUI__pressure_detail.text
    assert "20 mTorr" not in gui._VacuumControlGUI__pressure_detail.text
    assert "Safe source shutdown requested" in gui._VacuumControlGUI__pressure_detail.text
    assert buttons[1]["state"] == vacuum_gui.tk.DISABLED
    assert buttons[3]["state"] == vacuum_gui.tk.DISABLED
    gui._VacuumControlGUI__state["control"].update(
        controller_fault_latched=True, controller_fault="Pressure control failed: disconnected")
    gui._VacuumControlGUI__render_pressure_control(True)
    assert buttons[3]["state"] == vacuum_gui.tk.NORMAL
    assert "Controller fault is latched; clear explicitly" in gui._VacuumControlGUI__pressure_detail.text
    gui._VacuumControlGUI__state["control"]["low_pressure_bypass"] = True
    gui._VacuumControlGUI__render_pressure_control(True)
    assert "Building pressure — low-pressure warning temporarily bypassed" in gui._VacuumControlGUI__pressure_detail.text
    assert "low pressure" in gui._VacuumControlGUI__pressure_detail.text
    gui._VacuumControlGUI__state["control"]["low_pressure_bypass"] = False
    gui._VacuumControlGUI__render_pressure_control(True)
    assert "temporarily bypassed" not in gui._VacuumControlGUI__pressure_detail.text
    gui._VacuumControlGUI__render_pressure_control(False)
    assert "N/A mTorr" in gui._VacuumControlGUI__pressure_text.text
    assert all(button["state"] == vacuum_gui.tk.DISABLED for button in buttons)


def test_clear_fault_uses_existing_protected_pressure_command_without_requiring_configuration():
    gui = _gui()
    gui._VacuumControlGUI__state["control"].update(configured=False, controller_fault_latched=True)
    assert gui._VacuumControlGUI__queue_pressure({"action": "clear_fault"})
    assert gui._VacuumControlGUI__work_queue.get_nowait() == ("pressure", ({"action": "clear_fault"}, 1))


def test_remote_alarm_gui_has_one_pressure_setpoint_row_and_uses_the_requested_target(monkeypatch):
    from chamber_ctl.gui import vacuum_alarm as alarm_gui

    labels = []
    def widget(*_args, **kwargs):
        if "text" in kwargs:
            labels.append(kwargs["text"])
        return SimpleNamespace(grid=lambda **_: None, pack=lambda **_: None,
                               columnconfigure=lambda *_a, **_k: None, configure=lambda **_: None)
    for name in ("Frame", "LabelFrame", "Label", "Entry", "Button"):
        monkeypatch.setattr(alarm_gui.ttk, name, widget)
    monkeypatch.setattr(alarm_gui.tk, "StringVar", _Value)
    monkeypatch.setattr(alarm_gui, "AlarmTone", lambda: SimpleNamespace(
        set_mode=lambda _: None, close=lambda: None, error=None))
    monkeypatch.setattr(alarm_gui, "AlarmSubscription", lambda *_a, **_k: pytest.fail("Unexpected DDS connection"))
    root = SimpleNamespace(**{name: lambda *_a, **_k: None for name in
                              ("title", "geometry", "minsize", "protocol", "after", "after_cancel", "destroy")})
    gui = alarm_gui.VacuumAlarmGUI(root)
    try:
        assert labels.count("Pressure setpoint") == 1
        assert "Requested pressure" not in labels and "Effective pressure target" not in labels
        assert not hasattr(gui, "_effective")
        gui._monitor.start()
        for sequence in (1, 2):
            gui._monitor.observe(dict(backend="simulation", heartbeat=dict(boot_id="boot", sequence=sequence),
                control=dict(configured=True, enabled=True, setpoint_mtorr=1000,
                             effective_setpoint_mtorr=500, pressure_mtorr=999,
                             alarm_active=False, alarms=[], faults=[])))
        gui._render()
        assert gui._pressure.text == "999 mTorr"
        assert gui._setpoint.text == "1000 mTorr"
    finally:
        gui.close()


@pytest.mark.parametrize("fail_initialization", [False, True])
def test_central_vacuum_tab_embeds_component_and_contains_initialization_errors(monkeypatch, fail_initialization):
    import chamber_ctl.gui.central as central
    tabs, built, registered, errors = [], [], [], []
    notebook = SimpleNamespace(add=lambda tab, **kwargs: tabs.append((tab, kwargs)))
    monkeypatch.setattr(central.ttk, "Frame", lambda parent: SimpleNamespace(parent=parent))
    component = object()
    def build(root, **kwargs):
        built.append((root, kwargs))
        if fail_initialization:
            raise RuntimeError("connection unavailable")
        return component
    monkeypatch.setattr(central, "VacuumControlGUI", build)
    gui = object.__new__(central.CentralGUI)
    gui._CentralGUI__notebook = notebook
    gui._CentralGUI__register_component = lambda *args: registered.append(args)
    gui._CentralGUI__add_error_content = lambda *args: errors.append(args)
    gui._CentralGUI__build_vacuum_tab()
    assert len(tabs) == 1 and tabs[0][1] == {"text": "Vacuum"}
    assert built == [(tabs[0][0], {"own_window": False})]
    if fail_initialization:
        assert not registered and len(errors) == 1
        assert errors[0][:2] == (tabs[0][0], "Vacuum")
    else:
        assert registered == [("Vacuum", component, "close")] and not errors


@pytest.mark.parametrize("reconnect", [False, True])
@pytest.mark.parametrize("native_units,full_scale,native_setpoint", [("SLPM", 20, .035), ("SCCM", 20000, 35)])
@pytest.mark.parametrize("permission_changed", [False, True])
def test_worker_uses_operator_session_and_rejects_requests_queued_before_reconnect(
        monkeypatch, reconnect, native_units, full_scale, native_setpoint, permission_changed):
    gui = _gui()
    gui._VacuumControlGUI__stop_event = threading.Event()
    gui._VacuumControlGUI__operator_session = None
    gui._VacuumControlGUI__dds_ip = "unused"
    gui._VacuumControlGUI__subsystem = object()
    gui._VacuumControlGUI__setpoint_event = object()
    gui._VacuumControlGUI__client = SimpleNamespace(is_ready=lambda: True)
    calls, closed = [], []
    handle = SimpleNamespace(is_in_progress=lambda: False,
                             get_result=lambda _: magics.OP_OK + b'{"ok":true,"message":"confirmed"}',
                             get_state=lambda _: client.EVENT_OK)
    def session(*_args, **kwargs):
        assert kwargs["mode"] == b"operator"
        return SimpleNamespace(call=lambda _event, payload, **_kwargs: (calls.append(json.loads(payload)), handle)[1],
                               get_state=lambda: "active", close=lambda: None)
    monkeypatch.setattr(vacuum_gui, "ResourceSession", session)
    def connect():
        gui._VacuumControlGUI__work_queue.put(("connection", True))
        if reconnect:
            gui._VacuumControlGUI__work_queue.put(("connection", False))
            gui._VacuumControlGUI__work_queue.put(("connection", True))
        gui._VacuumControlGUI__work_queue.put(("state", (
            _state(mfcs=[_mfc(units=native_units, full_scale=full_scale)],
                   control={"gas_generation": 8 if permission_changed else 7}), time.monotonic())))
        gui._VacuumControlGUI__work_queue.put(("setpoint", ("hydrogen", 35, "35", 1, 7)))
    gui._VacuumControlGUI__connect = connect
    gui._VacuumControlGUI__close_connection = lambda: closed.append(True)
    worker = threading.Thread(target=gui._VacuumControlGUI__worker_loop)
    worker.start()
    try:
        result = None
        deadline = time.monotonic() + 2
        while result is None and time.monotonic() < deadline:
            kind, payload = gui._VacuumControlGUI__ui_queue.get(timeout=1)
            if kind == "result":
                result = payload
        assert result is not None
        rejected = reconnect or permission_changed
        assert result[2] is (not rejected)
        assert calls == ([] if rejected else [{"channel_id": "hydrogen", "value": native_setpoint, "gas_generation": 7}])
        if not rejected:
            assert result[3] == "Setpoint request confirmed: 35 SCCM."
    finally:
        gui._VacuumControlGUI__stop_event.set()
        worker.join(timeout=2)
    assert not worker.is_alive() and closed == [True]


def test_positive_flow_and_regulation_require_explicit_gas_permission_but_zero_is_allowed():
    gui = _gui()
    gui._VacuumControlGUI__state["control"].update(configured=True, gas_flow_enabled=False, gas_stop_confirmed=True)
    gui._VacuumControlGUI__queue_setpoint("hydrogen")
    assert gui._VacuumControlGUI__work_queue.empty()
    assert "Enable gas flow" in gui._VacuumControlGUI__result_text.text
    assert not gui._VacuumControlGUI__queue_pressure({"action": "enable"})
    gui._VacuumControlGUI__mfc_rows["hydrogen"].entry.text = "0"
    gui._VacuumControlGUI__queue_setpoint("hydrogen")
    assert gui._VacuumControlGUI__work_queue.get_nowait() == ("setpoint", ("hydrogen", 0, "0", 1, 7))
    assert gui._VacuumControlGUI__state["control"]["gas_flow_enabled"] is False


def test_gas_enable_only_queues_permission_and_requires_confirmed_zero_setpoints():
    gui = _gui()
    gui._VacuumControlGUI__state["control"].update(gas_flow_enabled=False, gas_stop_confirmed=False)
    assert not gui._VacuumControlGUI__queue_gas("gas_enable")
    gui._VacuumControlGUI__state["control"]["gas_stop_confirmed"] = True
    assert gui._VacuumControlGUI__queue_gas("gas_enable")
    assert gui._VacuumControlGUI__work_queue.get_nowait() == (
        "pressure", ({"action": "gas_enable", "gas_generation": 7}, 1))
    assert gui._VacuumControlGUI__work_queue.empty()
    assert gui._VacuumControlGUI__state["control"]["gas_flow_enabled"] is False
    assert not gui._VacuumControlGUI__pressure_pending


def test_gas_off_bypasses_other_pending_controls_and_immediately_blocks_new_positive_requests():
    gui = _gui()
    gui._VacuumControlGUI__pressure_pending = True
    gui._VacuumControlGUI__gas_pending.add("gas_enable")
    assert gui._VacuumControlGUI__queue_gas("gas_disable")
    assert gui._VacuumControlGUI__work_queue.get_nowait() == ("pressure", ({"action": "gas_disable"}, 1))
    assert gui._VacuumControlGUI__pressure_pending
    gui._VacuumControlGUI__queue_setpoint("hydrogen")
    assert gui._VacuumControlGUI__work_queue.empty()
    assert gui._VacuumControlGUI__state["control"]["gas_flow_enabled"] is True


def test_gas_state_distinguishes_permission_from_confirmed_zero_setpoints_and_keeps_off_available():
    gui = _gui()
    gui._VacuumControlGUI__gas_text = _Value()
    enabled, off = {}, {}
    gui._VacuumControlGUI__gas_enable_button = SimpleNamespace(configure=lambda **kw: enabled.update(kw))
    gui._VacuumControlGUI__gas_off_button = SimpleNamespace(configure=lambda **kw: off.update(kw))
    gui._VacuumControlGUI__state["control"].update(gas_flow_enabled=False, gas_stop_confirmed=False,
                                                gas_faults=["No acknowledgement"])
    gui._VacuumControlGUI__render_gas_control(True)
    assert "DISABLED" in gui._VacuumControlGUI__gas_text.text
    assert "zero setpoints NOT confirmed" in gui._VacuumControlGUI__gas_text.text
    assert enabled["state"] == vacuum_gui.tk.DISABLED and off["state"] == vacuum_gui.tk.NORMAL
    gui._VacuumControlGUI__state["control"].update(gas_stop_confirmed=True, gas_faults=[])
    gui._VacuumControlGUI__render_gas_control(True)
    assert "zero setpoints confirmed" in gui._VacuumControlGUI__gas_text.text
    assert enabled["state"] == vacuum_gui.tk.NORMAL
    gui._VacuumControlGUI__pressure_pending = True
    gui._VacuumControlGUI__gas_pending.add("gas_disable")
    gui._VacuumControlGUI__render_gas_control(True)
    assert off["state"] == vacuum_gui.tk.NORMAL
    gui._VacuumControlGUI__render_gas_control(False)
    assert "unavailable" in gui._VacuumControlGUI__gas_text.text
    assert off["state"] == vacuum_gui.tk.NORMAL and enabled["state"] == vacuum_gui.tk.DISABLED
    gui._VacuumControlGUI__dds_connected = False
    gui._VacuumControlGUI__render_gas_control(False)
    assert off["state"] == enabled["state"] == vacuum_gui.tk.DISABLED


@pytest.mark.parametrize("missing_state", [False, True])
def test_gas_off_is_available_with_stale_or_missing_status_but_positive_commands_are_blocked(missing_state):
    gui = _gui()
    gui._VacuumControlGUI__state["control"].update(configured=True, gas_stop_confirmed=True)
    if missing_state:
        gui._VacuumControlGUI__state = None
    gui._VacuumControlGUI__received_at = None
    assert not gui._VacuumControlGUI__queue_gas("gas_enable")
    assert not gui._VacuumControlGUI__queue_pressure({"action": "enable"})
    gui._VacuumControlGUI__queue_setpoint("hydrogen")
    assert gui._VacuumControlGUI__work_queue.empty()
    assert gui._VacuumControlGUI__queue_gas("gas_disable")
    assert gui._VacuumControlGUI__work_queue.get_nowait() == ("pressure", ({"action": "gas_disable"}, 1))
    gui._VacuumControlGUI__gas_pending.clear()
    gui._VacuumControlGUI__dds_connected = False
    assert not gui._VacuumControlGUI__queue_gas("gas_disable")
    assert gui._VacuumControlGUI__work_queue.empty()


def test_render_exposes_gas_off_before_the_first_state_snapshot():
    gui = _gui()
    gui._VacuumControlGUI__state = None
    gui._VacuumControlGUI__received_at = None
    gui._VacuumControlGUI__gas_text = _Value()
    enabled, off = {}, {}
    gui._VacuumControlGUI__gas_enable_button = SimpleNamespace(configure=lambda **kw: enabled.update(kw))
    gui._VacuumControlGUI__gas_off_button = SimpleNamespace(configure=lambda **kw: off.update(kw))
    VacuumControlGUI._VacuumControlGUI__render_state(gui)
    assert off["state"] == vacuum_gui.tk.NORMAL
    assert enabled["state"] == vacuum_gui.tk.DISABLED
    assert "unavailable" in gui._VacuumControlGUI__gas_text.text
    gui._VacuumControlGUI__dds_connected = False
    VacuumControlGUI._VacuumControlGUI__render_state(gui)
    assert off["state"] == vacuum_gui.tk.DISABLED


@pytest.mark.parametrize("status", ["fresh", "stale", "missing"])
def test_worker_dispatches_gas_off_with_missing_status_or_while_settings_are_pending(monkeypatch, status):
    gui = _gui()
    gui._VacuumControlGUI__stop_event = threading.Event()
    gui._VacuumControlGUI__operator_session = None
    gui._VacuumControlGUI__subsystem = object()
    gui._VacuumControlGUI__pressure_event = object()
    gui._VacuumControlGUI__client = SimpleNamespace(is_ready=lambda: True)
    calls = []
    waiting = SimpleNamespace(is_in_progress=lambda: True, cancel=lambda *_: None)
    stopped = SimpleNamespace(is_in_progress=lambda: False,
        get_result=lambda _: magics.OP_OK + b'{"ok":true,"message":"All zero setpoints confirmed"}',
        get_state=lambda _: client.EVENT_OK)
    def call(_event, payload, **_kwargs):
        request = json.loads(payload)
        calls.append(request)
        return stopped if request["action"] == "gas_disable" else waiting
    monkeypatch.setattr(vacuum_gui, "ResourceSession", lambda *a, **kw:
        SimpleNamespace(call=call, get_state=lambda: "active", close=lambda: None))
    def connect():
        messages = [("connection", True)]
        if status != "missing":
            messages += [("state", (_state(), time.monotonic())),
                         ("pressure", ({"action": "configure", "settings": {}}, 1))]
        if status == "stale":
            messages.append(("state", (_state(), time.monotonic() - 60)))
        messages.append(("pressure", ({"action": "gas_disable"}, 1)))
        for message in messages:
            gui._VacuumControlGUI__work_queue.put(message)
    gui._VacuumControlGUI__connect = connect
    gui._VacuumControlGUI__close_connection = lambda: None
    worker = threading.Thread(target=gui._VacuumControlGUI__worker_loop)
    worker.start()
    try:
        result = None
        deadline = time.monotonic() + 2
        while result is None and time.monotonic() < deadline:
            kind, payload = gui._VacuumControlGUI__ui_queue.get(timeout=1)
            if kind == "gas_result":
                result = payload
        assert result == ("gas_disable", True, "All zero setpoints confirmed")
        assert [item["action"] for item in calls] == (["configure"] if status != "missing" else []) + ["gas_disable"]
    finally:
        gui._VacuumControlGUI__stop_event.set()
        worker.join(timeout=2)
    assert not worker.is_alive()
