from dataclasses import replace
import json

import pytest

from chamber_ctl.subsystems.vacuum_runtime import PressureRuntime, SourceInterlock, MBAR_TO_MTORR
from chamber_ctl.subsystems.vacuum_sim import SimulatedVacuumProvider, simulation_pressure_settings
from chamber_ctl.subsystems.vacuum_settings import PressureSettingsStore
from chamber_ctl.subsystems.vacuum_control import PressureControlSettings


class Clock:
    value = 1000.0

    def __call__(self):
        return self.value


def runtime(two_mfcs=False, settings=None):
    clock = Clock()
    provider = SimulatedVacuumProvider(clock=clock, wall_clock=clock)
    if two_mfcs:
        config = replace(provider.config, mfcs=provider.config.mfcs + (
            replace(provider.config.mfcs[0], channel_id="gas_2", address="B"),))
        provider = SimulatedVacuumProvider(config, clock=clock, wall_clock=clock)
    provider.start()
    # Policy tests use fixed boundaries, independent of demonstration tuning.
    if settings is None:
        settings = PressureControlSettings(gauge_id="chamber", mfc_id="gas_1", setpoint_mtorr=20,
            pressure_min_mtorr=1, pressure_max_mtorr=100,
            flow_min_sccm=0, flow_max_sccm=5000, pressure_alarm_margin_mtorr=.5,
            flow_alarm_margin_sccm=0, kp=30, ki=800, kd=15)
    model = PressureRuntime(provider, settings=settings, clock=clock, wall_clock=clock)
    return model, provider, clock


def observe(model, provider, clock, pressure=20.0, flow=1000.0, *, connected=True, stamp=None):
    state = provider.get_hardware_status()
    stamp = clock() if stamp is None else stamp
    gauge = replace(state.gauges[0], pressure_mbar=None if pressure is None else pressure / MBAR_TO_MTORR,
                    connected=connected, last_sample_time=stamp)
    mfc = replace(state.mfcs[0], measured_flow=flow / 1000, last_sample_time=clock())
    return replace(state, gauges=(gauge,), mfcs=(mfc,) + state.mfcs[1:])


def confirm_source_stop(model, clock):
    report = dict(boot_id="fixture-source", running=False, safe_to_stop_flow=True,
                  shutdown_request_id=model.shutdown_request_id)
    sequence = (model.source.sequence or 0) + 1
    model.source.observe({**report, "sequence": sequence}, clock())
    model.source.observe({**report, "sequence": sequence + 1}, clock())


def test_configuration_does_not_arm_or_write_but_monitors_ranges():
    model, provider, clock = runtime()
    provider.set_mfc_setpoint("gas_1", 1)
    model.tick(observe(model, provider, clock, pressure=200))
    assert not model.owns_output
    assert model.state["mode"] == "monitor"
    assert model.state["faults"] == ["pressure_high"]
    assert provider.get_hardware_status().mfcs[0].setpoint == 1


@pytest.mark.parametrize("pressure,connected,stamp_delta", [(101, True, 0), (None, False, 0), (20, True, -4), (0, True, 0)])
def test_pressure_trip_zeroes_every_inlet_and_recovers_without_latch(pressure, connected, stamp_delta):
    model, provider, clock = runtime(two_mfcs=True)
    for item in provider.config.mfcs:
        provider.set_mfc_setpoint(item.channel_id, 1)
    model.enable(provider.get_hardware_status())
    state = model.tick(observe(model, provider, clock, pressure, connected=connected, stamp=clock()+stamp_delta))
    assert state["mode"] == "pressure_trip" and state["alarm_active"]
    assert all(item.setpoint == 0 for item in provider.get_hardware_status().mfcs)
    assert model.blocks_manual("gas_2")
    clock.value += .5
    state = model.tick(observe(model, provider, clock, pressure=10))
    assert state["mode"] == "regulating" and model.regulator.enabled
    assert not model.blocks_manual("gas_2")
    clock.value += .5
    model.tick(observe(model, provider, clock, pressure=10))
    assert provider.get_hardware_status().mfcs[0].setpoint > 0


def test_pressure_trip_attempts_zero_despite_unavailable_actuator(monkeypatch):
    model, provider, clock = runtime(two_mfcs=True)
    model.enable(provider.get_hardware_status())
    state = observe(model, provider, clock, None, connected=False)
    state = replace(state, mfcs=tuple(replace(mfc, connected=False, pid_ready=False) for mfc in state.mfcs))
    attempts = []
    monkeypatch.setattr(provider, "stop_mfc_flow", lambda name: (attempts.append(name) or False, "Disconnected"))
    result = model.tick(state)
    assert attempts == ["gas_1", "gas_2"]
    assert result["shutdown_requested"] and result["alarm_active"]
    assert sum("Cannot confirm zero" in item for item in result["faults"]) == 2


def test_source_unknown_stop_preserves_regulation_until_fresh_matching_confirmation():
    model, provider, clock = runtime()
    model.enable(provider.get_hardware_status())
    model.disable()
    state = model.tick(observe(model, provider, clock))
    request = state["shutdown_request_id"]
    assert state["mode"] == "protecting" and model.owns_output
    assert state["effective_setpoint_mtorr"] == 20
    report = dict(boot_id="source-a", sequence=1, running=False, safe_to_stop_flow=True,
                  shutdown_request_id=request)
    model.source.observe(report, clock())
    clock.value += .1
    assert model.tick(observe(model, provider, clock))["mode"] == "protecting"
    model.source.observe({**report, "sequence": 2, "shutdown_request_id": "old-request"}, clock())
    clock.value += .1
    assert model.tick(observe(model, provider, clock))["mode"] == "protecting"
    model.source.observe({**report, "sequence": 3}, clock())
    state = model.tick(observe(model, provider, clock))
    assert state["mode"] == "stopped" and not model.owns_output
    assert provider.get_hardware_status().mfcs[0].setpoint == 0


@pytest.mark.parametrize("source_state", ["running", "unknown", "stale", "stopped_unconfirmed"])
@pytest.mark.parametrize("protection", ["stop", "flow_fault"])
def test_protective_runtime_keeps_main_target_and_applies_retuning(source_state, protection):
    model, provider, clock = runtime()
    model.configure(replace(model.settings, kp=30, ki=0, kd=0), persist=False)
    if source_state != "unknown":
        report = dict(boot_id="source-a", running=source_state != "stopped_unconfirmed",
                      safe_to_stop_flow=False, shutdown_request_id=None)
        model.source.observe({**report, "sequence": 1}, clock())
        model.source.observe({**report, "sequence": 2}, clock())
        if source_state == "stale":
            clock.value += 4
            provider.refresh_hardware_status()
    model.enable(provider.get_hardware_status())
    normal = model.tick(observe(model, provider, clock, pressure=10))
    assert normal["effective_setpoint_mtorr"] == 20
    assert normal["command_sccm"] == pytest.approx(300)
    if protection == "stop":
        model.disable()
    flow = 6000 if protection == "flow_fault" else 1000
    clock.value += .1
    protected = model.tick(observe(model, provider, clock, pressure=10, flow=flow))
    assert protected["mode"] == "protecting" and protected["shutdown_requested"]
    assert protected["effective_setpoint_mtorr"] == protected["setpoint_mtorr"] == 20
    assert protected["command_sccm"] == pytest.approx(300)
    assert protected["source_state"] == ("running" if source_state == "running" else "unknown")
    request = protected["shutdown_request_id"]
    model.configure(replace(model.settings, setpoint_mtorr=30), persist=False)
    clock.value += .1
    updated = model.tick(observe(model, provider, clock, pressure=10, flow=flow))
    assert updated["mode"] == "protecting" and model.owns_output
    assert updated["effective_setpoint_mtorr"] == updated["setpoint_mtorr"] == 30
    assert updated["command_sccm"] == pytest.approx(600)
    assert updated["shutdown_request_id"] == request
    assert updated["enabled"] is (protection == "flow_fault")


def test_source_repeated_cached_reports_expire_and_restarts_require_progress():
    source = SourceInterlock(timeout_s=3)
    report = dict(boot_id="a", sequence=1, running=False, safe_to_stop_flow=True, shutdown_request_id=None)
    source.observe(report, 0)
    assert source.state(0, None) == (None, False)
    source.observe({**report, "sequence": 2}, 1)
    assert source.state(2, None) == (False, True)
    source.observe({**report, "sequence": 2}, 4)
    assert source.state(4.1, None) == (None, False)
    source.observe({**report, "boot_id": "b", "sequence": 50}, 5)
    assert source.state(5, None) == (None, False)


def test_retired_source_boot_and_cached_ack_cannot_restore_gas_release_permission():
    source = SourceInterlock()
    report = dict(boot_id="old", sequence=1, running=False, safe_to_stop_flow=True, shutdown_request_id="request")
    source.observe(report, 0)
    source.observe({**report, "sequence": 2}, 0.1)
    assert source.state(0.1, "request") == (False, True)
    source.observe({**report, "boot_id": "new", "sequence": 0}, 0.2)
    source.observe({**report, "sequence": 3}, 0.3)
    source.observe({**report, "sequence": 4}, 0.4)
    assert source.state(0.4, "request") == (None, False)
    source.observe({**report, "boot_id": "new", "sequence": 1}, 0.5)
    assert source.state(0.5, "request") == (False, True)
    assert source.state(0.5, None) == (False, False)
    source.invalidate(connected=False)
    source.observe({**report, "boot_id": "new", "sequence": 2}, 0.6)
    assert source.state(0.6, "request") == (None, False)
    source.invalidate(connected=True)
    source.observe({**report, "boot_id": "new", "sequence": 1}, 0.7)
    assert source.state(0.7, "request") == (None, False)
    source.observe({**report, "boot_id": "new", "sequence": 2}, 0.8)
    assert source.state(0.8, "request") == (False, True)


def test_cached_unsafe_source_report_withdraws_permission_without_refreshing_progress():
    source = SourceInterlock()
    report = dict(boot_id="source", sequence=1, running=False, safe_to_stop_flow=True, shutdown_request_id=None)
    source.observe(report, 0)
    source.observe({**report, "sequence": 2}, 1)
    source.observe({**report, "sequence": 2, "running": True, "safe_to_stop_flow": False}, 2)
    source.observe({**report, "sequence": 2}, 2.5)
    assert source.state(2.5, None) == (None, False)


def test_simulated_stop_protect_requires_ack_for_new_request_even_with_cached_idle_source():
    model, provider, clock = runtime()
    confirm_source_stop(model, clock)
    assert model.source.state(clock(), None) == (False, True)
    model.enable(provider.get_hardware_status())
    model.tick(observe(model, provider, clock, pressure=10))
    model.disable()
    request = model.shutdown_request_id
    assert request is not None
    state = model.tick(observe(model, provider, clock, pressure=10))
    assert state["mode"] == "protecting" and model.owns_output
    assert state["shutdown_request_id"] == request
    confirm_source_stop(model, clock)
    state = model.tick(observe(model, provider, clock, pressure=10))
    assert state["mode"] == "stopped" and not model.owns_output


def test_controller_fault_shutdown_request_stays_stable_without_arming_pressure_or_gas():
    model, provider, clock = runtime()
    model.set_controller_fault(True)
    identity = model.shutdown_request_id
    for _ in range(3):
        state = model.tick(observe(model, provider, clock))
        assert state["shutdown_requested"] and state["shutdown_request_id"] == identity
        assert not model.owns_output and provider.get_hardware_status().mfcs[0].setpoint == 0
        clock.value += .1
    model.set_controller_fault(False)
    assert not model.tick(observe(model, provider, clock))["shutdown_requested"]


def test_failed_zero_does_not_release_protective_ownership(monkeypatch):
    model, provider, clock = runtime()
    model.enable(provider.get_hardware_status())
    model.disable()
    confirm_source_stop(model, clock)
    monkeypatch.setattr(provider, "stop_mfc_flow", lambda name: (False, "Uncertain acknowledgement"))
    state = model.tick(observe(model, provider, clock))
    assert model.owns_output and state["alarm_active"]


def test_ordinary_unverified_flow_cannot_arm_controller():
    model, provider, _ = runtime()
    state = provider.get_hardware_status()
    state = replace(state, mfcs=(replace(state.mfcs[0], pid_ready=False),))
    with pytest.raises(ValueError, match="measurement units"):
        model.enable(state)
    assert not model.owns_output


def test_active_settings_cannot_disable_all_pid_gains():
    model, provider, _ = runtime()
    model.enable(provider.get_hardware_status())
    original = model.settings
    with pytest.raises(ValueError, match="gain"):
        model.configure(replace(original, kp=0, ki=0, kd=0))
    assert model.settings == original and model.owns_output


def test_repeated_wall_timestamp_does_not_advance_pid_history_during_clock_drift():
    model, provider, clock = runtime()
    model.enable(provider.get_hardware_status())
    original = observe(model, provider, clock, pressure=15)
    model.tick(original)
    first = model.state["i_term_sccm"]
    original_stamp = model._sample_monotonic
    clock.value += .5
    model.wall_clock = lambda: clock() + .01
    model.tick(original)
    assert model._sample_monotonic == original_stamp
    assert model.state["i_term_sccm"] == first


def test_missed_pressure_poll_holds_flow_then_expires_without_refreshing_last_good_time(monkeypatch):
    model, provider, clock = runtime()
    model.enable(provider.get_hardware_status())
    good = observe(model, provider, clock, pressure=15)
    model.tick(good)
    history = (model.regulator._sample_time, model.regulator._integral, model.regulator._derivative)
    gauge = replace(good.gauges[0], communication_error="Serial timeout", error="Serial timeout")
    calls = []
    monkeypatch.setattr(provider, "set_mfc_setpoint", lambda *args: calls.append(args))
    clock.value += .5
    held = replace(observe(model, provider, clock, pressure=15), gauges=(gauge,))
    state = model.tick(held)
    assert state["mode"] == "communication_hold" and not state["shutdown_requested"]
    assert state["pressure_mtorr"] == pytest.approx(15)
    assert state["communication_errors"] and not state["alarm_active"] and not state["faults"]
    assert not calls
    assert history == (model.regulator._sample_time, model.regulator._integral, model.regulator._derivative)
    clock.value += 3
    state = model.tick(replace(observe(model, provider, clock), gauges=(gauge,)))
    assert state["mode"] == "pressure_trip" and state["shutdown_requested"]
    assert "pressure_unavailable" in state["faults"]


def test_uncertain_mfc_write_waits_for_reads_and_does_not_replay_or_request_shutdown(monkeypatch):
    model, provider, clock = runtime()
    model.configure(replace(model.settings, ki=0, kd=0), persist=False)
    model.enable(provider.get_hardware_status())
    snapshot = [observe(model, provider, clock, pressure=10)]
    calls = []

    def timeout(*args):
        calls.append(args)
        snapshot[0] = replace(snapshot[0], mfcs=(replace(snapshot[0].mfcs[0],
            connected=False, measured_flow=None, setpoint=None, writes_enabled=False,
            pid_ready=False, error="Write timed out", communication_error="Write timed out"),))
        return False, "Write timed out; outcome unconfirmed"

    monkeypatch.setattr(provider, "set_mfc_setpoint", timeout)
    monkeypatch.setattr(provider, "get_hardware_status", lambda: snapshot[0])
    state = model.tick(snapshot[0])
    assert state["mode"] == "communication_hold" and state["command_sccm"] is None
    assert state["communication_errors"] and not state["shutdown_requested"] and not state["faults"]
    clock.value += .5
    state = model.tick(snapshot[0])
    assert state["mode"] == "communication_hold" and len(calls) == 1
    assert not state["shutdown_requested"]
    # A new read proves the command reached the device, without replaying it.
    snapshot[0] = replace(snapshot[0],
        gauges=(replace(snapshot[0].gauges[0], last_sample_time=clock()),),
        mfcs=(replace(snapshot[0].mfcs[0], measured_flow=.3, setpoint=.3, connected=True,
                      last_sample_time=clock(), pid_ready=True, writes_enabled=True,
                      error=None, communication_error=None),))
    state = model.tick(snapshot[0])
    assert state["mode"] == "regulating" and state["command_sccm"] == pytest.approx(300)
    assert not state["communication_errors"] and not state["shutdown_requested"]
    assert len(calls) == 1


def test_mfc_communication_grace_expires_to_shutdown_without_zeroing_good_pressure(monkeypatch):
    model, provider, clock = runtime()
    model.enable(provider.get_hardware_status())
    good = observe(model, provider, clock)
    missing = replace(good.mfcs[0], connected=False, measured_flow=None, setpoint=None,
                      writes_enabled=False, pid_ready=False, communication_error="Serial timeout")
    calls = []
    monkeypatch.setattr(provider, "set_mfc_setpoint", lambda *args: calls.append(args))
    monkeypatch.setattr(provider, "stop_mfc_flow", lambda *args: calls.append(args))
    clock.value += 3.1
    state = model.tick(replace(observe(model, provider, clock), mfcs=(missing,)))
    assert state["mode"] == "fault_hold" and state["shutdown_requested"]
    assert "flow_unavailable" in state["faults"] and "command_unavailable" in state["faults"]
    assert not calls


@pytest.mark.parametrize("kind", ["gauges", "mfcs"])
def test_communication_recovery_is_required_before_new_regulation_start(kind):
    model, provider, clock = runtime()
    snapshot = observe(model, provider, clock)
    channels = getattr(snapshot, kind)
    snapshot = replace(snapshot, **{kind: (replace(channels[0], communication_error="Serial timeout"),)})
    with pytest.raises(ValueError):
        model.enable(snapshot)
    assert not model.owns_output


def test_lowering_active_pressure_limit_trips_immediately():
    model, provider, clock = runtime(two_mfcs=True)
    model.enable(provider.get_hardware_status())
    model.configure(replace(model.settings, pressure_max_mtorr=30), persist=False)
    state = model.tick(observe(model, provider, clock, pressure=31))
    assert state["mode"] == "pressure_trip"
    assert all(item.setpoint == 0 for item in provider.get_hardware_status().mfcs)


def test_settings_library_round_trip_does_not_persist_enable(tmp_path):
    store = PressureSettingsStore(tmp_path)
    assert store.load() is None
    settings = simulation_pressure_settings()
    store.save(settings)
    assert store.load() == settings
    model, provider, clock = runtime()
    model.configure(store.load(), persist=False)
    assert not model.owns_output


@pytest.mark.parametrize("retired_target", [850, 1150])
def test_saved_legacy_profile_preserves_main_target_gains_and_limits_and_saves_without_retired_field(tmp_path, retired_target):
    store = PressureSettingsStore(tmp_path)
    settings = replace(simulation_pressure_settings(), setpoint_mtorr=1050,
        pressure_min_mtorr=850, pressure_max_mtorr=1250, flow_min_sccm=20,
        flow_max_sccm=50, kp=.017, ki=.45, kd=.009)
    store.save(settings)
    legacy = {**settings.to_dict(), "safety_pressure_mtorr": retired_target}
    db = store._library()
    try:
        record = db.query({"name": store.RECORD, "limit": 1})[0]
        with record.resource("pressure_config.json", "Pressure Config", "wb") as stream:
            stream.write(json.dumps(legacy).encode())
    finally:
        db.close()
    loaded = store.load()
    assert loaded == settings
    model, provider, clock = runtime()
    model.configure(legacy, persist=False)
    assert model.settings == settings and not model.owns_output
    store.save(loaded)
    db = store._library()
    try:
        record = db.query({"name": store.RECORD, "limit": 1})[0]
        with record.resource("pressure_config.json", "Pressure Config", "rb") as stream:
            saved = json.loads(stream.read())
    finally:
        db.close()
    assert saved == settings.to_dict()
    assert "safety_pressure_mtorr" not in saved


def test_saved_legacy_profile_still_rejects_unknown_settings(tmp_path):
    store = PressureSettingsStore(tmp_path)
    settings = simulation_pressure_settings()
    store.save(settings)
    legacy = {**settings.to_dict(), "safety_pressure_mtorr": 850, "setpiont_mtorr": 1100}
    db = store._library()
    try:
        record = db.query({"name": store.RECORD, "limit": 1})[0]
        with record.resource("pressure_config.json", "Pressure Config", "wb") as stream:
            stream.write(json.dumps(legacy).encode())
    finally:
        db.close()
    with pytest.raises(ValueError, match="Unknown.*setpiont_mtorr"):
        store.load()


@pytest.mark.parametrize("use_saved_limits", [False, True])
@pytest.mark.parametrize("poll_interval", [.2, .5])
def test_closed_loop_simulation_converges_and_stop_leaves_zero(use_saved_limits, poll_interval):
    settings = simulation_pressure_settings()
    if use_saved_limits:
        settings = replace(settings, pressure_min_mtorr=850,
                           pressure_max_mtorr=1150, flow_min_sccm=20, flow_max_sccm=50)
    model, provider, clock = runtime(settings=settings)
    provider.config = replace(provider.config, poll_interval_s=poll_interval)
    model.enable(provider.get_hardware_status())
    started = clock()
    settled = []
    # Compare both rates over the same 200 seconds of physical plant time.
    for index in range(1, round(200 / poll_interval) + 1):
        clock.value = started + index * poll_interval
        model.tick(provider.refresh_hardware_status())
        assert model.state["mode"] != "pressure_trip"
        if clock() - started >= 190:
            settled.append(model.state["pressure_mtorr"])
    assert model.state["pressure_mtorr"] == pytest.approx(1000, abs=.1)
    assert max(abs(value - 1000) for value in settled) < .1
    assert model.state["flow_sccm"] == pytest.approx(35, abs=.01)
    assert not model.state["faults"]
    assert not model.state["low_pressure_bypass"]
    model.disable()
    confirm_source_stop(model, clock)
    model.tick(provider.refresh_hardware_status())
    assert not model.owns_output and model.state["command_sccm"] == 0


def test_startup_bypass_is_published_and_active_retuning_cannot_restart_it():
    settings = simulation_pressure_settings()
    model, provider, clock = runtime(settings=settings)
    model.enable(provider.get_hardware_status())
    state = model.tick(observe(model, provider, clock, pressure=500, flow=35))
    assert state["low_pressure_bypass"] and not state["alarm_active"]
    assert not state["shutdown_requested"]
    model.configure(replace(settings, kp=.016), persist=False)
    clock.value += .5
    state = model.tick(observe(model, provider, clock, pressure=500, flow=35))
    assert state["low_pressure_bypass"]
    clock.value += .5
    state = model.tick(observe(model, provider, clock, pressure=1000, flow=35))
    assert not state["low_pressure_bypass"]
    model.configure(replace(settings, ki=.43), persist=False)
    clock.value += .5
    state = model.tick(observe(model, provider, clock, pressure=500, flow=35))
    assert not state["low_pressure_bypass"] and "pressure_low" in state["faults"]
    assert state["alarm_active"]
