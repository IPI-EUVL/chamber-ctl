"""Real serial provider and pressure runtime, with scripted instrument replies."""

import pytest

from chamber_ctl.subsystems.vacuum_control import PressureControlSettings
from chamber_ctl.subsystems.vacuum_provider import GaugeConfig, SerialBusConfig, VacuumConfig
from chamber_ctl.subsystems.vacuum_runtime import PressureRuntime
from test_vacuum_hardware import Alicat, mfc_config, provider, telegram


def fixture():
    instrument = Alicat()
    instrument.flow = instrument.setpoint = .1
    missed = {"pressure": False, "ack": False}

    def gauge_reply(request):
        parameter = int(request[5:8])
        if parameter == 303:
            return telegram(b"000000", parameter=303)
        return b"" if missed["pressure"] else telegram(b"100020")

    def mfc_reply(request):
        response = instrument(request)
        if missed["ack"] and request.startswith(b"ALS "):
            missed["ack"] = False
            return b""  # The setpoint took effect but the reply did not arrive.
        return response

    config = VacuumConfig(gauge_bus=SerialBusConfig("TEST-GAUGE"),
        mfc_bus=SerialBusConfig("TEST-MFC", baudrate=19200),
        gauges=(GaugeConfig("chamber", "Chamber", 13),),
        mfcs=(mfc_config(measurement_units="SLPM", frame_setpoint_units="SLPM"),))
    hardware, clock, _, _, mfc = provider(gauge_response=gauge_reply, alicat=mfc_reply, config=config)
    hardware.start()
    snapshot = hardware.refresh_hardware_status()
    settings = PressureControlSettings(gauge_id="chamber", mfc_id="hydrogen", setpoint_mtorr=1000,
        pressure_min_mtorr=100, pressure_max_mtorr=2000, flow_min_sccm=0, flow_max_sccm=2000,
        pressure_alarm_margin_mtorr=10, flow_alarm_margin_sccm=0, kp=1, ki=0, kd=0)
    runtime = PressureRuntime(hardware, settings=settings, clock=clock, wall_clock=clock)
    runtime.enable(snapshot)
    return runtime, hardware, clock, mfc, instrument, missed


def setpoint_writes(serial):
    return [request for request in serial.writes if request.startswith(b"ALS ")]


def test_pressure_timeout_holds_real_actuator_until_recovery_and_expires_to_zero():
    runtime, hardware, clock, serial, instrument, missed = fixture()
    runtime.tick(hardware.get_hardware_status())
    flow = instrument.setpoint
    count = len(setpoint_writes(serial))
    missed["pressure"] = True
    clock.value += .5
    snapshot = hardware.refresh_hardware_status()
    assert snapshot.gauges[0].connected and snapshot.gauges[0].communication_error
    state = runtime.tick(snapshot)
    assert state["mode"] == "communication_hold" and not state["shutdown_requested"]
    assert not state["alarm_active"] and len(setpoint_writes(serial)) == count
    assert instrument.setpoint == flow
    missed["pressure"] = False
    clock.value += .5
    state = runtime.tick(hardware.refresh_hardware_status())
    assert state["mode"] == "regulating" and not state["communication_errors"]
    missed["pressure"] = True
    clock.value += 3.1
    state = runtime.tick(hardware.refresh_hardware_status())
    assert state["mode"] == "pressure_trip" and state["shutdown_requested"]
    assert instrument.setpoint == 0


def test_lost_write_ack_is_reconciled_by_next_poll_without_replay_or_zero():
    runtime, hardware, clock, serial, instrument, missed = fixture()
    missed["ack"] = True
    state = runtime.tick(hardware.get_hardware_status())
    expected = instrument.setpoint
    assert expected > 0
    assert state["mode"] == "communication_hold" and state["command_sccm"] is None
    assert not state["shutdown_requested"] and not state["faults"]
    assert len(setpoint_writes(serial)) == 1
    clock.value += .5
    snapshot = hardware.refresh_hardware_status()
    assert snapshot.mfcs[0].connected and not snapshot.mfcs[0].communication_error
    state = runtime.tick(snapshot)
    assert state["mode"] == "regulating" and state["command_sccm"] == pytest.approx(expected * 1000)
    assert len(setpoint_writes(serial)) == 1 and instrument.setpoint == expected
