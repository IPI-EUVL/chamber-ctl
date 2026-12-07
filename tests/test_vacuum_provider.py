from dataclasses import replace

import pytest

from chamber_ctl.subsystems.vacuum_provider import (
    MFCConfig, MFCStatus, VacuumStatus, convert_flow_units, status_to_dict,
)


def test_standard_flow_conversion_does_not_assume_normal_or_actual_flow_units():
    assert convert_flow_units(1.5, "SLPM", "SCCM") == 1500
    assert convert_flow_units(250, "sccm", "slpm") == 0.25
    with pytest.raises(ValueError, match="Cannot convert"):
        convert_flow_units(1, "NCCM", "SCCM")
    with pytest.raises(ValueError, match="Cannot convert"):
        convert_flow_units(1, "LPM", "SLPM")


@pytest.mark.parametrize("metadata", [
    {"measurement_units": ""}, {"measurement_units": 12},
    {"measurement_units": "NCCM"}, {"frame_setpoint_units": "LPM"},
])
def test_incompatible_commissioned_frame_units_fail_configuration(metadata):
    with pytest.raises(ValueError):
        MFCConfig("gas", "Gas", "N", 20000, "SCCM", unit_code=12, **metadata)


def test_pid_readiness_is_hidden_with_stale_disconnected_or_invalid_observations():
    mfc = MFCStatus("gas", "Gas", "N", "SCCM", 20000, measured_flow=100,
                    setpoint=100, connected=True, last_sample_time=1000,
                    writes_enabled=True, pid_ready=True)
    state = VacuumStatus("hardware", (), (mfc,))
    assert status_to_dict(state, now=1000)["mfcs"][0]["pid_ready"]
    assert not status_to_dict(state, now=1004)["mfcs"][0]["pid_ready"]
    for invalid in (replace(mfc, connected=False), replace(mfc, measured_flow=float("nan"))):
        assert not status_to_dict(replace(state, mfcs=(invalid,)), now=1000)["mfcs"][0]["pid_ready"]
