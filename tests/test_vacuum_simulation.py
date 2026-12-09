import json
from dataclasses import FrozenInstanceError, replace

import pytest

from chamber_ctl.subsystems.vacuum_provider import status_to_bytes, status_to_dict
from chamber_ctl.subsystems.vacuum_sim import SimulatedVacuumProvider, simulation_config


class Clock:
    value = 1000.0

    def __call__(self):
        return self.value


def simulation():
    clock = Clock()
    provider = SimulatedVacuumProvider(clock=clock, wall_clock=clock)
    provider.start()
    return provider, clock


def test_simulation_starts_at_zero_with_only_accessible_chamber_gauge():
    provider, clock = simulation()
    state = provider.get_hardware_status()
    assert state.backend == "simulation"
    assert len(state.gauges) == 1 and len(state.mfcs) == 1
    mfc = state.mfcs[0]
    assert (mfc.measured_flow, mfc.setpoint, mfc.full_scale, mfc.units) == (0, 0, 20, "SLPM")
    assert mfc.reported_gas == "H2" and mfc.writes_enabled
    assert mfc.last_sample_time == clock()
    with pytest.raises(FrozenInstanceError):
        mfc.setpoint = 1


def test_manual_flow_changes_then_pressure_responds_and_decays():
    provider, clock = simulation()
    initial = provider.get_hardware_status()
    assert provider.set_mfc_setpoint("gas_1", .035)[0]
    assert provider.get_hardware_status().mfcs[0].setpoint == .035
    assert provider.get_hardware_status().mfcs[0].measured_flow == 0
    clock.value += 1
    rising = provider.refresh_hardware_status()
    assert 0 < rising.mfcs[0].measured_flow < .035
    assert rising.gauges[0].pressure_mbar > initial.gauges[0].pressure_mbar
    clock.value += 20
    stable = provider.refresh_hardware_status()
    assert stable.mfcs[0].measured_flow == pytest.approx(.035)
    assert stable.gauges[0].pressure_mbar * 750.061683 == pytest.approx(1000, abs=.1)
    assert provider.set_mfc_setpoint("gas_1", 0)[0]
    clock.value += 20
    falling = provider.refresh_hardware_status()
    assert falling.mfcs[0].measured_flow < 1e-6
    assert falling.gauges[0].pressure_mbar < stable.gauges[0].pressure_mbar
    # Previously published snapshots cannot mutate underneath a subscriber.
    assert initial.mfcs[0].setpoint == 0


@pytest.mark.parametrize("units,full_scale,demand,unit_code", [
    ("SLPM", 20, .035, 7), ("SLPM", 1, .035, 7), ("SCCM", 100, 35, 12),
])
def test_operating_pressure_depends_on_standard_flow_not_mfc_capacity(units, full_scale, demand, unit_code):
    config = simulation_config()
    mfc = replace(config.mfcs[0], units=units, full_scale=full_scale, unit_code=unit_code,
                  measurement_units=units, frame_setpoint_units=units)
    clock = Clock()
    provider = SimulatedVacuumProvider(replace(config, mfcs=(mfc,)), clock=clock, wall_clock=clock)
    provider.start()
    assert provider.set_mfc_setpoint(mfc.channel_id, demand)[0]
    for _ in range(120):
        clock.value += .5
        state = provider.refresh_hardware_status()
    assert state.gauges[0].pressure_mbar * 750.061683 == pytest.approx(1000, abs=.01)


@pytest.mark.parametrize("value", [-1, 20.01, float("nan"), float("inf"), True, "1"])
def test_simulation_rejects_bad_setpoints_without_changing_state(value):
    provider, _ = simulation()
    assert not provider.set_mfc_setpoint("gas_1", value)[0]
    assert provider.get_hardware_status().mfcs[0].setpoint == 0
    assert not provider.set_mfc_setpoint("missing", 1)[0]


def test_stop_disables_readings_and_commands():
    provider, _ = simulation()
    provider.stop()
    state = provider.refresh_hardware_status()
    assert not state.mfcs[0].connected
    assert state.gauges[0].pressure_mbar is None
    assert not provider.set_mfc_setpoint("gas_1", 10)[0]


def test_publication_invalidates_stale_readings_and_produces_strict_json():
    provider, clock = simulation()
    fresh = provider.get_hardware_status()
    assert status_to_dict(fresh, now=clock())["mfcs"][0]["connected"]
    stale = status_to_dict(fresh, now=clock() + 4)
    assert stale["gauges"][0]["pressure_mbar"] is None
    assert stale["mfcs"][0]["setpoint"] is None
    assert not stale["mfcs"][0]["writes_enabled"]
    invalid = replace(fresh, gauges=(replace(fresh.gauges[0], pressure_mbar=float("nan")),))
    encoded = status_to_bytes(invalid, now=clock())
    assert b"NaN" not in encoded
    assert json.loads(encoded)["gauges"][0]["error"] == "Invalid reading"
