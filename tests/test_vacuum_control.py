"""Pressure policy tests use explicit monotonic time and no hardware or DDS."""

from dataclasses import FrozenInstanceError, replace
import math

import pytest

from chamber_ctl.subsystems.vacuum_control import PressureControlSettings, PressureRegulator


def settings(**changes):
    values = dict(
        gauge_id="chamber", mfc_id="hydrogen", setpoint_mtorr=20.0,
        pressure_min_mtorr=5.0,
        pressure_max_mtorr=100.0, flow_min_sccm=2.0, flow_max_sccm=100.0,
        pressure_alarm_margin_mtorr=2.0, flow_alarm_margin_sccm=1.0,
        kp=2.0, ki=0.0, kd=0.0, derivative_filter_s=1.0,
        sample_timeout_s=3.0)
    values.update(changes)
    return PressureControlSettings(**values)


def step(regulator, **changes):
    values = dict(pressure_mtorr=10.0, flow_sccm=20.0,
                  confirmed_command_sccm=20.0, now=0.0,
                  source_running=False, safe_to_stop=True)
    values.update(changes)
    return regulator.step(**values)


def enabled(**changes):
    regulator = PressureRegulator(settings(**changes))
    regulator.enable()
    return regulator


def test_settings_round_trip_and_immutability():
    original = settings()
    assert PressureControlSettings.from_dict(original.to_dict()) == original
    assert "safety_pressure_mtorr" not in original.to_dict()
    with pytest.raises(FrozenInstanceError):
        original.kp = 5


@pytest.mark.parametrize("changes", [
    {"kp": True}, {"ki": "3"}, {"kd": math.nan}, {"kp": math.inf},
    {"kp": -1}, {"ki": -1}, {"kd": -1}, {"kp": 10 ** 1000},
    {"gauge_id": ""}, {"mfc_id": " x "}, {"gauge_id": None},
    {"pressure_min_mtorr": -1}, {"pressure_max_mtorr": 5},
    {"setpoint_mtorr": 4}, {"setpoint_mtorr": 101},
    {"setpoint_mtorr": 0, "pressure_min_mtorr": 0},
    {"flow_min_sccm": -1}, {"flow_max_sccm": 2},
    {"pressure_alarm_margin_mtorr": 47.5}, {"flow_alarm_margin_sccm": 49},
    {"flow_alarm_margin_sccm": -1}, {"derivative_filter_s": -1},
    {"sample_timeout_s": 0}, {"sample_timeout_s": False},
])
def test_invalid_settings_rejected(changes):
    with pytest.raises(ValueError):
        settings(**changes)


@pytest.mark.parametrize("value", [None, [], {}, {"extra": 1}])
def test_settings_dict_errors_are_value_errors(value):
    with pytest.raises(ValueError):
        PressureControlSettings.from_dict(value)


@pytest.mark.parametrize("retired_value", [5, 90, None, "retired"])
def test_legacy_protective_pressure_is_ignored_without_changing_current_settings(retired_value):
    original = settings()
    legacy = {**original.to_dict(), "safety_pressure_mtorr": retired_value}
    loaded = PressureControlSettings.from_dict(legacy)
    assert loaded == original
    assert legacy["safety_pressure_mtorr"] == retired_value
    assert "safety_pressure_mtorr" not in loaded.to_dict()


def test_legacy_compatibility_does_not_accept_other_unknown_settings():
    legacy = {**settings().to_dict(), "safety_pressure_mtorr": 15, "setpiont_mtorr": 30}
    with pytest.raises(ValueError, match="Unknown.*setpiont_mtorr"):
        PressureControlSettings.from_dict(legacy)


def test_initial_monitor_reports_faults_without_taking_control():
    regulator = PressureRegulator(settings())
    decision = step(regulator, pressure_mtorr=None, flow_sccm=None, source_running=None)
    assert decision.mode == "monitor"
    assert decision.command_sccm is None
    assert not regulator.enabled and not regulator.armed and not regulator.owns_output
    assert decision.alarm_active
    assert not decision.shutdown_requested


def test_proportional_only_has_no_hidden_tracking_bias():
    decision = step(enabled(kp=3), pressure_mtorr=10, confirmed_command_sccm=1)
    assert decision.command_sccm == 30
    assert decision.p_term_sccm == 30
    assert decision.i_term_sccm == 0


def test_integral_uses_minutes_and_starts_from_confirmed_command():
    regulator = enabled(kp=2, ki=6, sample_timeout_s=61)
    first = step(regulator, pressure_mtorr=10, confirmed_command_sccm=30)
    assert first.command_sccm == 30
    assert first.i_term_sccm == 10
    second = step(regulator, pressure_mtorr=10, confirmed_command_sccm=30, now=30)
    assert second.i_term_sccm == 40
    assert second.command_sccm == 60


def test_derivative_is_negative_measured_slope_and_filtered():
    regulator = enabled(kp=0, kd=4)
    first = step(regulator, pressure_mtorr=20)
    assert first.d_term_sccm == 0
    second = step(regulator, pressure_mtorr=18, now=1)
    assert second.d_term_sccm == 4  # slope -2, alpha 1/(1+1)
    third = step(regulator, pressure_mtorr=18, now=2)
    assert third.d_term_sccm == 2


def test_source_state_change_preserves_target_without_derivative_kick():
    regulator = enabled(setpoint_mtorr=10, kp=0, kd=4)
    before = step(regulator, pressure_mtorr=10)
    decision = step(regulator, pressure_mtorr=10, now=1, source_running=True)
    assert before.effective_setpoint_mtorr == decision.effective_setpoint_mtorr == 10
    assert decision.d_term_sccm == 0


def test_duplicate_sample_does_not_advance_pid_history():
    regulator = enabled(kp=0, ki=60)
    step(regulator)
    second = step(regulator, now=1, sample_time=1)
    repeated = step(regulator, now=2, sample_time=1)
    assert second.i_term_sccm == repeated.i_term_sccm == 30
    assert second.command_sccm == repeated.command_sccm


@pytest.mark.parametrize("pending", ["pressure_pending", "flow_pending"])
def test_transient_communication_holds_output_without_advancing_pid(pending):
    regulator = enabled(kp=2, ki=60, kd=3)
    step(regulator)
    step(regulator, now=.5, pressure_mtorr=12)
    history = (regulator._sample_time, regulator._pressure, regulator._integral, regulator._derivative)
    values = {pending: True, "now": 1, "sample_time": .5}
    if pending == "flow_pending":
        values.update(flow_sccm=None, confirmed_command_sccm=None)
    held = step(regulator, **values)
    assert held.mode == "communication_hold" and held.command_sccm is None
    assert not held.faults and not held.shutdown_requested
    assert history == (regulator._sample_time, regulator._pressure, regulator._integral, regulator._derivative)


@pytest.mark.parametrize("pressure,sample_time", [(101, 0), (10, -4), (None, 0)])
def test_communication_hold_never_masks_pressure_trip(pressure, sample_time):
    decision = step(enabled(), pressure_mtorr=pressure, sample_time=sample_time,
                    pressure_pending=True, flow_pending=True, flow_sccm=None)
    assert decision.mode == "pressure_trip" and decision.command_sccm == 0


def test_communication_hold_keeps_real_low_pressure_shutdown_request():
    regulator = enabled()
    step(regulator, pressure_mtorr=20)
    decision = step(regulator, pressure_mtorr=4, now=.5, flow_sccm=None,
                    confirmed_command_sccm=None, flow_pending=True,
                    source_running=True, safe_to_stop=False)
    assert decision.mode == "communication_hold" and decision.command_sccm is None
    assert decision.shutdown_requested and "pressure_low" in decision.faults


def test_long_sample_gap_reinitializes_from_confirmed_output():
    regulator = enabled(ki=60)
    step(regulator)
    decision = step(regulator, now=20, confirmed_command_sccm=30)
    assert decision.command_sccm == 30
    assert decision.d_term_sccm == 0


def test_upper_saturation_does_not_wind_up_and_can_unwind():
    regulator = enabled(kp=0, ki=60)
    step(regulator, confirmed_command_sccm=95)
    for tick in range(1, 20):
        decision = step(regulator, now=tick, confirmed_command_sccm=95)
        assert decision.command_sccm == 100
        assert decision.i_term_sccm == 100
    inward = step(regulator, now=20, pressure_mtorr=30, confirmed_command_sccm=95)
    assert inward.command_sccm == 90


def test_lower_saturation_does_not_wind_up_and_can_unwind():
    regulator = enabled(kp=0, ki=60)
    step(regulator, pressure_mtorr=30, confirmed_command_sccm=5)
    for tick in range(1, 20):
        decision = step(regulator, pressure_mtorr=30, now=tick, confirmed_command_sccm=2)
        assert decision.command_sccm == 2
        assert decision.i_term_sccm == 2
    assert step(regulator, now=20, confirmed_command_sccm=2).command_sccm == 12


def test_output_clamps_both_bounds():
    assert step(enabled(kp=100)).command_sccm == 100
    assert step(enabled(kp=100), pressure_mtorr=30).command_sccm == 2


@pytest.mark.parametrize("bad_pressure", [None, math.nan, math.inf, -1, 0, True, "10"])
@pytest.mark.parametrize("source", [None, True, False])
def test_invalid_pressure_always_zero_even_with_running_source(bad_pressure, source):
    decision = step(enabled(), pressure_mtorr=bad_pressure, source_running=source)
    assert decision.mode == "pressure_trip"
    assert decision.command_sccm == 0
    assert "pressure_unavailable" in decision.faults
    assert decision.alarm_active


@pytest.mark.parametrize("now,sample_time", [(5, 0), (0, 1), (0, math.nan), (math.nan, 0)])
def test_stale_or_invalid_sample_time_always_zero(now, sample_time):
    decision = step(enabled(), now=now, sample_time=sample_time, source_running=True)
    assert decision.command_sccm == 0
    assert "pressure_unavailable" in decision.faults


def test_backwards_clock_or_sample_is_rejected():
    regulator = enabled()
    step(regulator, now=2)
    assert step(regulator, now=1).mode == "pressure_trip"
    step(regulator, now=3)
    assert step(regulator, now=4, sample_time=2).mode == "pressure_trip"


def test_high_pressure_trip_automatically_recovers_and_overrides_flow_minimum():
    regulator = enabled(flow_min_sccm=10)
    trip = step(regulator, pressure_mtorr=101, source_running=True)
    assert trip.mode == "pressure_trip" and trip.command_sccm == 0
    assert trip.shutdown_requested and "pressure_high" in trip.faults
    recovered = step(regulator, pressure_mtorr=10, source_running=True, now=1)
    assert recovered.mode == "regulating" and recovered.command_sccm == 20
    assert "pressure_high" not in recovered.faults


def test_pressure_loss_recovers_without_a_latch():
    regulator = enabled()
    assert step(regulator, pressure_mtorr=None).command_sccm == 0
    assert step(regulator, now=1).command_sccm == 20


@pytest.mark.parametrize("source,safe", [(None, False), (None, True), (True, False),
                                         (True, True), (False, False)])
def test_disable_requires_fresh_explicit_safe_stop(source, safe):
    regulator = enabled(setpoint_mtorr=40)
    regulator.disable()
    decision = step(regulator, source_running=source, safe_to_stop=safe)
    assert decision.mode == "protecting"
    assert decision.effective_setpoint_mtorr == 40
    assert decision.command_sccm == 60
    assert decision.shutdown_requested
    assert regulator.armed and regulator.owns_output and not regulator.enabled


def test_disable_safe_stopped_zero_and_retains_output_ownership():
    regulator = enabled()
    regulator.disable()
    decision = step(regulator)
    assert decision.mode == "stopped" and decision.command_sccm == 0
    assert decision.effective_setpoint_mtorr is None
    assert not decision.shutdown_requested
    assert regulator.armed


@pytest.mark.parametrize("source,safe", [(None, False), (True, False), (False, False), (False, True)])
def test_enabled_regulation_uses_one_target_for_every_source_state(source, safe):
    decision = step(enabled(setpoint_mtorr=30), source_running=source, safe_to_stop=safe)
    assert decision.effective_setpoint_mtorr == 30
    assert decision.command_sccm == 40
    assert decision.mode == "regulating"


@pytest.mark.parametrize("source", [None, True, False])
def test_stop_protect_preserves_pid_trajectory_until_safe_confirmation(source):
    reference = enabled(kp=2, ki=60, kd=4)
    stopping = enabled(kp=2, ki=60, kd=4)
    for regulator in (reference, stopping):
        step(regulator, pressure_mtorr=10, confirmed_command_sccm=30,
             source_running=source, safe_to_stop=False)
        step(regulator, pressure_mtorr=11, now=1, confirmed_command_sccm=30,
             source_running=source, safe_to_stop=False)
    stopping.disable()
    expected = step(reference, pressure_mtorr=12, now=2, confirmed_command_sccm=30,
                    source_running=source, safe_to_stop=False)
    actual = step(stopping, pressure_mtorr=12, now=2, confirmed_command_sccm=30,
                  source_running=source, safe_to_stop=False)
    assert actual.mode == "protecting" and actual.shutdown_requested
    assert actual.effective_setpoint_mtorr == expected.effective_setpoint_mtorr == 20
    assert actual.command_sccm == pytest.approx(expected.command_sccm)
    assert actual.p_term_sccm == pytest.approx(expected.p_term_sccm)
    assert actual.i_term_sccm == pytest.approx(expected.i_term_sccm)
    assert actual.d_term_sccm == pytest.approx(expected.d_term_sccm)


@pytest.mark.parametrize("source", [None, True, False])
def test_reconfigure_while_waiting_for_shutdown_uses_updated_main_target(source):
    regulator = enabled(setpoint_mtorr=20)
    regulator.disable()
    before = step(regulator, source_running=source, safe_to_stop=False)
    regulator.reconfigure(replace(regulator.settings, setpoint_mtorr=30))
    after = step(regulator, now=1, source_running=source, safe_to_stop=False)
    assert before.mode == after.mode == "protecting"
    assert before.effective_setpoint_mtorr == 20
    assert before.command_sccm == 20
    assert after.effective_setpoint_mtorr == 30
    assert after.command_sccm == 40
    assert after.shutdown_requested and regulator.armed and not regulator.enabled


@pytest.mark.parametrize("values,expected", [
    ({"pressure_mtorr": 4}, "pressure_low"),
    ({"flow_sccm": 1}, "flow_low"),
    ({"flow_sccm": 101}, "flow_high"),
])
@pytest.mark.parametrize("source", [None, True, False])
def test_other_limit_faults_request_shutdown_without_killing_protective_flow(values, expected, source):
    regulator = enabled(setpoint_mtorr=30)
    step(regulator)  # Establish pressure above the startup low alarm band.
    decision = step(regulator, now=1, source_running=source, safe_to_stop=False, **values)
    assert expected in decision.faults
    assert decision.alarm_active and decision.shutdown_requested
    assert decision.mode == "protecting"
    assert decision.effective_setpoint_mtorr == 30
    assert decision.command_sccm == 2 * (30 - values.get("pressure_mtorr", 10))


def test_missing_flow_holds_confirmed_output_and_freezes_integral():
    regulator = enabled(ki=60)
    step(regulator)
    hold = step(regulator, now=1, flow_sccm=None, confirmed_command_sccm=17, source_running=True)
    assert hold.mode == "fault_hold" and hold.command_sccm == 17
    assert hold.shutdown_requested and "flow_unavailable" in hold.faults
    resumed = step(regulator, now=2, confirmed_command_sccm=17)
    assert resumed.command_sccm == 17


def test_missing_command_does_not_invent_actuator_state():
    decision = step(enabled(), confirmed_command_sccm=None)
    assert decision.mode == "fault_hold" and decision.command_sccm is None
    assert "command_unavailable" in decision.faults


def test_pressure_trip_precedes_missing_flow_or_command():
    decision = step(enabled(), pressure_mtorr=None, flow_sccm=None, confirmed_command_sccm=None)
    assert decision.command_sccm == 0
    assert decision.mode == "pressure_trip"


def test_reset_history_keeps_enabled_and_armed_and_retracks_actual_command():
    regulator = enabled(ki=60)
    step(regulator)
    step(regulator, now=1)
    regulator.reset_history()
    assert regulator.enabled and regulator.armed
    decision = step(regulator, now=2, confirmed_command_sccm=7)
    assert decision.command_sccm == 7


@pytest.mark.parametrize("pressure,flow,alarm", [
    (7, 20, "pressure_near_low"), (98, 20, "pressure_near_high"),
    (20, 3, "flow_near_low"), (20, 99, "flow_near_high"),
])
def test_alarm_margin_boundaries_are_inclusive(pressure, flow, alarm):
    regulator = enabled()
    step(regulator)
    decision = step(regulator, now=1, pressure_mtorr=pressure, flow_sccm=flow)
    assert alarm in decision.alarms and decision.alarm_active
    assert not decision.faults
    assert not decision.shutdown_requested


@pytest.mark.parametrize("pressure,flow", [(5, 2), (100, 100)])
def test_hard_limit_boundaries_are_not_out_of_range(pressure, flow):
    decision = step(enabled(), pressure_mtorr=pressure, flow_sccm=flow)
    assert not decision.faults
    assert decision.mode == "regulating"


def test_nonfinite_pid_math_reports_fault_and_holds_confirmed_command():
    decision = step(enabled(kp=1e308), source_running=True)
    assert decision.mode == "fault_hold"
    assert "pid_nonfinite" in decision.faults
    assert decision.command_sccm == 20
    assert decision.shutdown_requested


def test_integral_overflow_reports_numeric_failure():
    regulator = enabled(ki=1e308)
    step(regulator)
    decision = step(regulator, now=1)
    assert decision.mode == "fault_hold"
    assert "pid_nonfinite" in decision.faults
    assert decision.command_sccm == 20


def test_decision_serialization_contains_alarm_and_pid_terms():
    decision = step(enabled())
    assert decision.to_dict()["alarm_active"] is False
    assert decision.to_dict()["command_sccm"] == 20
    assert decision.to_dict()["p_term_sccm"] == 20


def test_unarmed_monitor_does_not_bypass_low_pressure_warnings():
    decision = step(PressureRegulator(settings()), pressure_mtorr=4)
    assert decision.mode == "monitor" and decision.command_sccm is None
    assert not decision.low_pressure_bypass
    assert "pressure_low" in decision.faults
    assert "pressure_near_low" in decision.alarms


def test_initial_pressurization_bypasses_only_low_pressure_and_continues_pid():
    decision = step(enabled(), pressure_mtorr=4, source_running=True)
    assert decision.low_pressure_bypass
    assert decision.mode == "regulating"
    assert decision.command_sccm == 32
    assert "pressure_low" not in decision.faults
    assert "pressure_near_low" not in decision.alarms
    assert not decision.alarm_active and not decision.shutdown_requested
    assert decision.to_dict()["low_pressure_bypass"] is True


def test_startup_bypass_has_no_timeout():
    regulator = enabled()
    assert step(regulator, pressure_mtorr=4).low_pressure_bypass
    later = step(regulator, pressure_mtorr=4, now=1_000_000)
    assert later.low_pressure_bypass and not later.alarm_active
    assert later.command_sccm > 0


def test_startup_requires_pressure_strictly_above_low_alarm_boundary():
    regulator = enabled()
    boundary = settings().pressure_min_mtorr + settings().pressure_alarm_margin_mtorr
    at_boundary = step(regulator, pressure_mtorr=boundary)
    assert at_boundary.low_pressure_bypass
    above_boundary = step(regulator, pressure_mtorr=boundary + 1e-6, now=1)
    assert not above_boundary.low_pressure_bypass
    returned = step(regulator, pressure_mtorr=boundary, now=2)
    assert not returned.low_pressure_bypass
    assert "pressure_near_low" in returned.alarms
    assert "pressure_low" not in returned.faults
    below = step(regulator, pressure_mtorr=4, now=3)
    assert "pressure_low" in below.faults and "pressure_near_low" in below.alarms


def test_first_start_already_above_band_never_gets_a_later_bypass():
    regulator = enabled()
    assert not step(regulator).low_pressure_bypass
    low = step(regulator, pressure_mtorr=4, now=1)
    assert not low.low_pressure_bypass
    assert "pressure_low" in low.faults


@pytest.mark.parametrize("pressure,extra", [
    (None, {}), (float("nan"), {}), (0, {}), (-1, {}),
    (4, {"sample_time": -10}), (4, {"sample_time": 1}),
])
def test_startup_never_masks_invalid_or_stale_pressure(pressure, extra):
    regulator = enabled()
    decision = step(regulator, pressure_mtorr=pressure, source_running=True, **extra)
    assert decision.mode == "pressure_trip" and decision.command_sccm == 0
    assert not decision.low_pressure_bypass
    assert "pressure_unavailable" in decision.faults
    assert decision.alarm_active and decision.shutdown_requested


def test_temporary_pressure_loss_does_not_finish_or_restart_initial_startup():
    regulator = enabled()
    assert step(regulator, pressure_mtorr=4).low_pressure_bypass
    assert step(regulator, pressure_mtorr=None, now=1).command_sccm == 0
    assert step(regulator, pressure_mtorr=4, now=2).low_pressure_bypass
    assert not step(regulator, now=3).low_pressure_bypass
    assert step(regulator, pressure_mtorr=None, now=4).command_sccm == 0
    recovered = step(regulator, pressure_mtorr=4, now=5)
    assert not recovered.low_pressure_bypass
    assert "pressure_low" in recovered.faults


def test_overpressure_during_startup_zeroes_flow_and_cannot_restart_bypass():
    regulator = enabled()
    assert step(regulator, pressure_mtorr=4).low_pressure_bypass
    trip = step(regulator, pressure_mtorr=101, now=1, source_running=True)
    assert trip.command_sccm == 0 and trip.mode == "pressure_trip"
    assert "pressure_high" in trip.faults and "pressure_near_high" in trip.alarms
    assert not trip.low_pressure_bypass
    recovered = step(regulator, pressure_mtorr=4, now=2)
    assert not recovered.low_pressure_bypass
    assert "pressure_low" in recovered.faults


@pytest.mark.parametrize("flow,expected", [(None, "flow_unavailable"),
                                          (1, "flow_low"), (101, "flow_high")])
def test_startup_bypass_does_not_suppress_flow_faults(flow, expected):
    decision = step(enabled(), pressure_mtorr=4, flow_sccm=flow, source_running=True)
    assert decision.low_pressure_bypass
    assert expected in decision.faults
    assert decision.alarm_active and decision.shutdown_requested
    assert "pressure_low" not in decision.faults


@pytest.mark.parametrize("flow,alarm", [(3, "flow_near_low"), (99, "flow_near_high")])
def test_startup_bypass_does_not_suppress_flow_alarm_margins(flow, alarm):
    decision = step(enabled(), pressure_mtorr=4, flow_sccm=flow)
    assert decision.low_pressure_bypass
    assert alarm in decision.alarms and decision.alarm_active


def test_disable_cancels_startup_during_protective_regulation_and_does_not_rearm():
    regulator = enabled()
    assert step(regulator, pressure_mtorr=4).low_pressure_bypass
    regulator.disable()
    protecting = step(regulator, pressure_mtorr=4, source_running=True, now=1)
    assert protecting.mode == "protecting" and protecting.command_sccm > 0
    assert not protecting.low_pressure_bypass
    assert "pressure_low" in protecting.faults
    regulator.enable()
    restarted = step(regulator, pressure_mtorr=4, source_running=True, now=2)
    assert not restarted.low_pressure_bypass and "pressure_low" in restarted.faults


def test_repeated_enable_does_not_rearm_after_successful_startup():
    regulator = enabled()
    step(regulator)
    regulator.enable()
    decision = step(regulator, pressure_mtorr=4, now=1)
    assert not decision.low_pressure_bypass and "pressure_low" in decision.faults


@pytest.mark.parametrize("initial_pressure,expected_bypass", [(4, True), (10, False)])
@pytest.mark.parametrize("change", ["reset_history", "reconfigure"])
def test_pid_reset_or_reconfiguration_preserves_startup_state(initial_pressure, expected_bypass, change):
    regulator = enabled()
    step(regulator, pressure_mtorr=initial_pressure)
    if change == "reset_history":
        regulator.reset_history()
    else:
        regulator.reconfigure(replace(regulator.settings, kp=3))
    decision = step(regulator, pressure_mtorr=4, now=1)
    assert regulator.enabled and regulator.armed and regulator.owns_output
    assert decision.low_pressure_bypass is expected_bypass
    assert ("pressure_low" not in decision.faults) is expected_bypass


def test_reconfigure_does_not_arm_monitor_or_restart_disabled_protection():
    regulator = PressureRegulator(settings())
    regulator.reconfigure(settings(kp=3))
    assert not regulator.enabled and not regulator.armed
    assert not step(regulator, pressure_mtorr=4).low_pressure_bypass
    regulator.enable()
    regulator.disable()
    regulator.reconfigure(settings(kp=4))
    assert not regulator.enabled and regulator.armed
    decision = step(regulator, pressure_mtorr=4, now=1, source_running=True)
    assert not decision.low_pressure_bypass
    assert "pressure_low" in decision.faults


def test_invalid_reconfiguration_preserves_existing_settings():
    regulator = enabled()
    original = regulator.settings
    with pytest.raises(TypeError):
        regulator.reconfigure({"kp": 3})
    assert regulator.settings is original
    assert regulator.enabled and regulator.armed
