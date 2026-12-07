import io
import json
import math
import os
import queue
import struct
import threading
from types import SimpleNamespace
import wave

import pytest
from ipi_ecs.dds import client

from chamber_ctl import vacuum_alarm
from chamber_ctl.gui import vacuum_alarm as alarm_gui
from chamber_ctl.vacuum_alarm import AlarmMonitor, AlarmTone, alarm_audio_mode, alarm_wave_bytes


def state(sequence=1, *, boot="boot-1", alarm=False, faults=None, enabled=True):
    return {
        "backend": "simulation", "gauges": [], "mfcs": [],
        "heartbeat": {"boot_id": boot, "sequence": sequence},
        "control": {
            "configured": True, "enabled": enabled, "mode": "regulating",
            "pressure_mtorr": 25.0, "setpoint_mtorr": 30.0, "effective_setpoint_mtorr": 30.0,
            "flow_sccm": 12.0, "command_sccm": 15.0, "alarm_active": alarm,
            "alarms": ["Near lower pressure limit"] if alarm else [], "faults": faults or [],
            "shutdown_requested": False,
        },
    }


def monitor():
    clock = SimpleNamespace(now=100.0)
    result = AlarmMonitor(5.0, clock=lambda: clock.now)
    result.start()
    return result, clock


def test_no_initial_heartbeat_alarms_from_connect_deadline():
    alarm, clock = monitor()
    assert not alarm.snapshot().healthy and not alarm.snapshot().alarm_active
    clock.now += 5.0
    snapshot = alarm.snapshot()
    assert snapshot.alarm_active and snapshot.state is None
    assert "heartbeat lost" in snapshot.reason
    assert snapshot.regulation_enabled is None
    assert alarm_audio_mode(snapshot) == "alarm"


@pytest.mark.parametrize("fault", ["pressure_low", "pressure_high", "flow_high", "Pressure reading unavailable"])
def test_known_disabled_control_keeps_diagnostics_but_silences_automatic_audio(fault):
    alarm, clock = monitor()
    alarm.observe(state(1, enabled=False, alarm=True, faults=[fault]))
    alarm.observe(state(2, enabled=False, alarm=True, faults=[fault]))
    snapshot = alarm.snapshot()
    assert snapshot.alarm_active and fault in snapshot.reason
    assert snapshot.regulation_enabled is False
    assert alarm_audio_mode(snapshot) == "off"
    assert alarm_audio_mode(snapshot, test=True) == "alarm"
    clock.now += 6
    assert alarm.snapshot().alarm_active and not alarm.snapshot().healthy
    assert alarm_audio_mode(alarm.snapshot()) == "off"
    alarm.disconnect()
    assert alarm_audio_mode(alarm.snapshot()) == "off"


def test_enabled_state_survives_loss_and_untrusted_disable_until_fresh_confirmation():
    alarm, clock = monitor()
    alarm.observe(state(1))
    alarm.observe(state(2))
    assert alarm.snapshot().regulation_enabled is True
    # A repeated or reordered disable cannot mute the previous active state.
    alarm.observe(state(2, enabled=False))
    alarm.observe(state(1, enabled=False))
    assert alarm.snapshot().regulation_enabled is True
    clock.now += 6
    assert alarm_audio_mode(alarm.snapshot()) == "alarm"
    alarm.invalidate("Malformed status")
    alarm.observe(state(2, enabled=False))
    assert alarm_audio_mode(alarm.snapshot()) == "alarm"
    alarm.disconnect()
    alarm.observe(state(20, enabled=False, boot="restarted"))
    assert alarm.snapshot().regulation_enabled is True
    assert alarm_audio_mode(alarm.snapshot()) == "alarm"
    alarm.observe(state(21, enabled=False, boot="restarted"))
    assert alarm.snapshot().regulation_enabled is False
    assert alarm_audio_mode(alarm.snapshot()) == "off"


def test_missing_legacy_enabled_state_is_unknown_and_does_not_silence_watchdog():
    alarm, clock = monitor()
    alarm.observe(state(1, enabled=False))
    alarm.observe(state(2, enabled=False))
    legacy = state(3)
    del legacy["control"]["enabled"]
    alarm.observe(legacy)
    assert alarm.snapshot().regulation_enabled is None
    clock.now += 6
    assert alarm_audio_mode(alarm.snapshot()) == "alarm"


def test_cached_first_sample_does_not_prove_liveness_or_extend_startup_deadline():
    alarm, clock = monitor()
    clock.now += 4.9
    alarm.observe(state())
    assert not alarm.snapshot().healthy
    clock.now += 0.2
    alarm.observe(state())
    assert alarm.snapshot().alarm_active
    alarm.observe(state(2))
    assert alarm.snapshot().healthy and not alarm.snapshot().alarm_active


def test_republishing_frozen_control_state_cannot_feed_watchdog():
    alarm, clock = monitor()
    alarm.observe(state(8))
    alarm.observe(state(9))
    assert alarm.snapshot().healthy
    for _ in range(6):
        clock.now += 1
        alarm.observe(state(9))
        alarm.observe(state(8))
    snapshot = alarm.snapshot()
    assert snapshot.alarm_active and not snapshot.healthy and snapshot.state is None


def test_reordered_state_does_not_clear_newer_alarm():
    alarm, _ = monitor()
    alarm.observe(state(1))
    alarm.observe(state(2, alarm=True))
    alarm.observe(state(1))
    alarm.observe(state(2))
    assert alarm.snapshot().alarm_active
    alarm.observe(state(3))
    assert not alarm.snapshot().alarm_active


def test_equal_sequence_can_escalate_alarm_without_replacing_readings_or_feeding_watchdog():
    alarm, clock = monitor()
    alarm.observe(state(1))
    alarm.observe(state(2))
    clock.now += 4
    update = state(2, alarm=True, faults=["I/O worker failed", "I/O worker failed"])
    update["control"]["pressure_mtorr"] = 123
    alarm.observe(update)
    snapshot = alarm.snapshot()
    assert snapshot.healthy and snapshot.alarm_active
    assert snapshot.state["control"]["pressure_mtorr"] == 25
    assert snapshot.state["control"]["faults"] == ["I/O worker failed"]
    assert "I/O worker failed" in snapshot.reason
    alarm.observe(state(2))
    assert alarm.snapshot().alarm_active
    clock.now += 1
    alarm.observe(update)
    assert alarm.snapshot().alarm_active and not alarm.snapshot().healthy
    assert alarm.snapshot().state is None
    alarm.observe(state(3))
    assert alarm.snapshot().healthy and not alarm.snapshot().alarm_active


def test_old_sequence_fault_cannot_poison_newer_state_and_equal_sequence_cannot_prove_liveness():
    alarm, clock = monitor()
    alarm.observe(state(5))
    alarm.observe(state(5, faults=["Fault during startup"]))
    assert alarm.snapshot().alarm_active and not alarm.snapshot().healthy
    alarm.observe(state(6))
    alarm.observe(state(5, alarm=True, faults=["Old failure"]))
    assert alarm.snapshot().healthy and not alarm.snapshot().alarm_active
    assert not alarm.snapshot().state["control"]["faults"]
    clock.now += 6
    alarm.observe(state(6, faults=["Publisher discovered timeout"]))
    assert not alarm.snapshot().healthy


def test_equal_sequence_invalidates_stale_measurements_without_reviving_them_or_feeding_watchdog():
    alarm, clock = monitor()
    alarm.observe(state(1))
    alarm.observe(state(2))
    clock.now += 3
    expired = state(2)
    expired["control"]["readings_valid"] = False
    alarm.observe(expired)
    snapshot = alarm.snapshot()
    assert snapshot.healthy
    assert snapshot.state["control"]["readings_valid"] is False
    for field in ("pressure_mtorr", "flow_sccm", "command_sccm"):
        assert snapshot.state["control"][field] is None
    # Even explicitly valid duplicate data cannot restore expired measurements.
    duplicate = state(2)
    duplicate["control"]["readings_valid"] = True
    alarm.observe(duplicate)
    assert alarm.snapshot().state["control"]["pressure_mtorr"] is None
    assert alarm.snapshot().state["control"]["readings_valid"] is False
    assert alarm.snapshot().state["control"]["setpoint_mtorr"] == 30
    clock.now += 2
    assert not alarm.snapshot().healthy and alarm.snapshot().alarm_active
    fresh = state(3)
    fresh["control"]["readings_valid"] = True
    alarm.observe(fresh)
    assert alarm.snapshot().healthy and not alarm.snapshot().alarm_active
    assert alarm.snapshot().state["control"]["readings_valid"] is True
    assert alarm.snapshot().state["control"]["pressure_mtorr"] == 25


def test_boot_change_and_reconnect_require_new_progress_without_resetting_deadline():
    alarm, clock = monitor()
    alarm.observe(state(8))
    alarm.observe(state(9))
    clock.now += 4
    alarm.observe(state(0, boot="new"))
    assert not alarm.snapshot().healthy
    clock.now += 1
    assert alarm.snapshot().alarm_active
    alarm.observe(state(1, boot="new"))
    assert alarm.snapshot().healthy
    alarm.disconnect()
    assert alarm.snapshot().alarm_active
    alarm.observe(state(1, boot="new"))
    assert not alarm.snapshot().healthy and alarm.snapshot().alarm_active
    alarm.observe(state(2, boot="new"))
    assert alarm.snapshot().healthy


@pytest.mark.parametrize("bad", [None, {}, {"heartbeat": None},
    {**state(), "heartbeat": {"boot_id": "", "sequence": 1}},
    {**state(), "heartbeat": {"boot_id": "x", "sequence": True}},
    {**state(), "control": {"alarm_active": False, "alarms": "bad", "faults": []}},
    {**state(), "control": {**state()["control"], "enabled": "false"}},
])
def test_malformed_status_alarms_and_cannot_be_cleared_by_old_cache(bad):
    alarm, _ = monitor()
    alarm.observe(state(1))
    alarm.observe(state(2))
    alarm.observe(bad)
    alarm.observe(state(2))
    assert alarm.snapshot().alarm_active and alarm.snapshot().state is None
    alarm.observe(state(3))
    assert alarm.snapshot().healthy


def test_reported_alarm_or_fault_sounds_even_on_unproven_first_sample():
    for sample in (state(alarm=True), state(faults=["Pressure above maximum"])):
        alarm, _ = monitor()
        alarm.observe(sample)
        assert alarm.snapshot().alarm_active
        alarm.stop()
        assert not alarm.snapshot().armed and not alarm.snapshot().alarm_active


def test_observed_and_returned_state_do_not_allow_external_mutation():
    alarm, _ = monitor()
    alarm.observe(state(1))
    sample = state(2)
    alarm.observe(sample)
    sample["control"]["alarm_active"] = True
    returned = alarm.snapshot()
    returned.state["control"]["alarm_active"] = True
    assert not alarm.snapshot().alarm_active


def test_alarm_wave_is_1500_hz_with_one_second_tone_and_one_second_silence():
    with wave.open(io.BytesIO(alarm_wave_bytes()), "rb") as wav:
        assert wav.getnchannels() == 1 and wav.getsampwidth() == 2
        assert wav.getframerate() == 24000 and wav.getnframes() == 48000
        samples = struct.unpack("<48000h", wav.readframes(48000))
    assert max(samples[:24000]) > 10000
    assert all(value == 0 for value in samples[24000:])
    # Away from edge fades, the samples match a sine with a 16-sample period.
    expected = [round(0.35 * 32767 * math.sin(2 * math.pi * 1500 * index / 24000)) for index in range(240, 480)]
    assert list(samples[240:480]) == expected


def test_audio_activates_on_edges_only_and_cleans_up_without_real_playback():
    calls, active, stopped = [], threading.Event(), threading.Event()
    def player(path):
        calls.append(path)
        if path is None:
            stopped.set()
        else:
            assert os.path.exists(path)
            active.set()
    tone = AlarmTone(player=player)
    try:
        tone.set_active(True)
        assert active.wait(2)
        tone.set_active(True)
        tone.set_active(False)
        assert stopped.wait(2)
    finally:
        tone.close()
        tone._worker.join(2)
    assert not tone._worker.is_alive()
    assert len(calls) == 2 and calls[1] is None
    assert not os.path.exists(calls[0]) and tone.error is None


def test_audio_failure_is_visible_and_close_is_nonblocking():
    attempted = threading.Event()
    def player(_path):
        attempted.set()
        raise RuntimeError("no speaker")
    tone = AlarmTone(player=player)
    tone.set_active(True)
    assert attempted.wait(2)
    tone.close()
    tone._worker.join(2)
    assert "no speaker" in tone.error


def test_startup_tone_wave_and_mode_switches_use_distinct_cached_files_without_real_audio():
    updates = queue.Queue()
    def player(path):
        if path is None:
            updates.put((None, None))
        else:
            with wave.open(path, "rb") as wav:
                assert wav.getframerate() == 24000
                count = wav.getnframes()
                updates.put((path, struct.unpack(f"<{count}h", wav.readframes(count))))
    tone = AlarmTone(player=player)
    paths = set()
    try:
        tone.set_mode("startup")
        startup_path, startup = updates.get(timeout=2)
        paths.add(startup_path)
        assert len(startup) == 24000
        assert max(startup[:3600]) > 10000
        assert all(value == 0 for value in startup[3600:])
        expected = [round(0.35 * 32767 * math.sin(2 * math.pi * 1000 * index / 24000)) for index in range(240, 480)]
        assert list(startup[240:480]) == expected
        tone.set_mode("startup")
        tone.set_mode("alarm")
        alarm_path, alarm = updates.get(timeout=2)
        paths.add(alarm_path)
        assert alarm_path != startup_path and len(alarm) == 48000
        tone.set_mode("startup")
        assert updates.get(timeout=2)[0] == startup_path
        tone.set_mode("off")
        assert updates.get(timeout=2) == (None, None)
        with pytest.raises(ValueError, match="Audio mode"):
            tone.set_mode("invalid")
    finally:
        tone.close()
        tone._worker.join(2)
    assert updates.empty() and not tone._worker.is_alive()
    assert all(not os.path.exists(path) for path in paths)


@pytest.mark.parametrize("stop_before_ready", [False, True])
def test_dds_registration_waits_for_readiness_and_receives_real_property_updates(monkeypatch, stop_before_ready):
    # Use DDS's real retained subscriber/property implementation. Registering
    # early silently loses the subscription and fails this regression test.
    dds = object.__new__(client.DDSClient)
    dds._DDSClient__is_ready = False
    dds._DDSClient__active_subscribers = {}
    packets = []
    dds._DDSClient__socket = SimpleNamespace(put=packets.append)
    attached, subscribed, closed = threading.Event(), threading.Event(), threading.Event()
    listeners, registrations, properties = [], [], []
    def listen(callback):
        listeners.append(callback)
        attached.set()
        return lambda: None
    dds.add_connection_epoch_listener = listen
    dds.close = closed.set
    def remote(target, descriptor):
        prop = client._RemoteProperty.from_descriptor(descriptor, SimpleNamespace(get_client=lambda: dds), target)
        properties.append(prop)
        handle = prop.get_handle()
        def attach(callback):
            prop.on_new_data_received(callback)
            subscribed.set()
        # The handle forwards callback registration to the underlying property.
        return SimpleNamespace(on_new_data_received=attach)
    def register(*args, **kwargs):
        registrations.append((args, kwargs))
        return SimpleNamespace(add_remote_kv=remote)
    dds.register_subsystem = register
    arguments = []
    def factory(*args, **kwargs):
        arguments.append(kwargs)
        return dds
    monkeypatch.setattr(alarm_gui.client, "DDSClient", factory)
    updates = queue.Queue()
    subscription = alarm_gui.AlarmSubscription("192.0.2.10", 11751, lambda kind, data: updates.put((kind, data)))
    try:
        assert attached.wait(1)
        assert not registrations and not dds._DDSClient__active_subscribers
        assert arguments[0]["ip"] == "192.0.2.10" and arguments[0]["port"] == 11751
        if not stop_before_ready:
            dds._DDSClient__is_ready = True
            listeners[0](SimpleNamespace(ready=True))
            assert subscribed.wait(1)
            assert len(registrations) == 1
            assert dds._DDSClient__active_subscribers[alarm_gui.uuids.UUID_VACUUM_CONTROLLER] == properties
            assert packets
            properties[0].remote_set(json.dumps(state()).encode())
            assert updates.get(timeout=1) == ("connection", True)
            assert updates.get(timeout=1) == ("state", state())
            dds._DDSClient__is_ready = False
            listeners[0](SimpleNamespace(ready=False))
            assert updates.get(timeout=1) == ("connection", False)
            dds._DDSClient__is_ready = True
            listeners[0](SimpleNamespace(ready=True))
            assert updates.get(timeout=1) == ("connection", True)
            assert len(registrations) == 1
    finally:
        subscription.close()
        subscription._worker.join(2)
    assert not subscription._worker.is_alive() and closed.is_set()


class Value:
    def __init__(self, value="", **_kwargs):
        self.value = value
    def set(self, value):
        self.value = value
    def get(self):
        return self.value


def fake_gui(monkeypatch):
    monkeypatch.setattr(alarm_gui.tk, "StringVar", Value)
    monkeypatch.setattr(alarm_gui.VacuumAlarmGUI, "_build_ui", lambda self: setattr(
        self, "_status_label", SimpleNamespace(configure=lambda **_kwargs: None)))
    tone = SimpleNamespace(set_active=lambda active: None, set_mode=lambda mode: None, close=lambda: None, error=None)
    monkeypatch.setattr(alarm_gui, "AlarmTone", lambda: tone)
    root = SimpleNamespace(after=lambda *_args: "job", after_cancel=lambda *_args: None, destroy=lambda: None)
    return alarm_gui.VacuumAlarmGUI(root)


def test_gui_is_read_only_and_does_not_connect_until_requested(monkeypatch):
    monkeypatch.setattr(alarm_gui, "AlarmSubscription", lambda *_args: pytest.fail("Connected before user request"))
    gui = fake_gui(monkeypatch)
    assert not gui._monitor.snapshot().armed
    assert gui._pressure.get() == "N/A mTorr"
    gui.close()


def test_gui_discards_old_host_messages_and_removes_stale_readings(monkeypatch):
    gui = fake_gui(monkeypatch)
    clock = SimpleNamespace(now=0.0)
    gui._monitor = AlarmMonitor(clock=lambda: clock.now)
    gui._monitor.start()
    gui._queue.put((gui._generation, "connection", True))
    gui._queue.put((gui._generation, "state", state(1)))
    gui._queue.put((gui._generation, "state", state(2)))
    gui._tick()
    assert gui._pressure.get() == "25 mTorr"
    assert gui._setpoint.get() == "30 mTorr"
    clock.now += 6
    gui._queue.put((gui._generation, "state", state(2)))
    gui._tick()
    assert gui._pressure.get() == "N/A mTorr"
    gui._queue.put((gui._generation - 1, "state", state(3)))
    gui._tick()
    assert gui._monitor.snapshot().alarm_active
    gui.disconnect()
    assert "disarmed" in gui._connection.get()
    assert not gui._monitor.snapshot().alarm_active
    gui.close()


def test_remote_startup_beep_is_informational_and_real_alarms_and_watchdog_take_priority(monkeypatch):
    gui = fake_gui(monkeypatch)
    modes = []
    gui._tone.set_mode = modes.append
    clock = SimpleNamespace(now=0.0)
    gui._monitor = AlarmMonitor(clock=lambda: clock.now)
    gui._monitor.start()
    def sample(sequence, *, bypass=True, fault=False):
        result = state(sequence, alarm=fault)
        result["control"]["low_pressure_bypass"] = bypass
        if fault:
            result["control"]["faults"] = ["Flow above maximum"]
        return result
    gui._monitor.observe(sample(1))
    gui._render()
    assert modes[-1] == "off"
    gui._monitor.observe(sample(2))
    gui._render()
    assert modes[-1] == "startup" and not gui._monitor.snapshot().alarm_active
    assert gui._audio_status.get() == "PRESSURE BUILD-UP BEEP"
    assert "low-pressure warning temporarily bypassed" in gui._details.get()
    gui._monitor.observe(sample(3, fault=True))
    gui._render()
    assert modes[-1] == "alarm"
    assert "Flow above maximum" in gui._details.get() and "Building pressure" in gui._details.get()
    gui._monitor.observe(sample(4))
    gui._render()
    assert modes[-1] == "startup"
    clock.now += 6
    gui._render()
    assert modes[-1] == "alarm" and gui._pressure.get() == "N/A mTorr"
    gui._monitor.observe(sample(5, bypass=False))
    gui._render()
    assert modes[-1] == "off" and "Building pressure" not in gui._details.get()
    gui.close()


def test_remote_audio_quiets_on_confirmed_disable_while_diagnostics_and_test_tone_remain(monkeypatch):
    gui = fake_gui(monkeypatch)
    modes = []
    gui._tone.set_mode = modes.append
    gui._monitor.start()
    gui._monitor.observe(state(1))
    gui._monitor.observe(state(2, alarm=True))
    gui._render()
    assert modes[-1] == "alarm"
    gui._monitor.observe(state(3, alarm=True, faults=["pressure_low"], enabled=False))
    gui._render()
    assert modes[-1] == "off"
    assert "pressure_low" in gui._details.get()
    assert gui._audio_status.get() == "Audio quiet — pressure regulation disabled"
    gui._monitor.disconnect()
    gui._render()
    assert modes[-1] == "off" and "disabled" in gui._audio_status.get()
    gui.test_tone()
    assert modes[-1] == "alarm" and gui._audio_status.get() == "Audio test active"
    gui.close()


@pytest.mark.parametrize("value", [None, True, float("nan"), float("inf"), "25"])
def test_invalid_numeric_readings_are_never_displayed_as_live(value):
    assert alarm_gui.format_measurement(value, "mTorr") == "N/A mTorr"
