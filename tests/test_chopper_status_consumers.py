from types import SimpleNamespace

import numpy as np
import pytest

from chamber_ctl.gui.exposure_controller import ExposureControllerGUI
from chamber_ctl.subsystems.laser import LaserSyncStatus
from chamber_ctl.subsystems.oscilloscope import DummyOscilloscope


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({}, "Running (at target)"),
        ({"chopper_at_target": False}, "Running (outside target tolerance)"),
        ({"chopper_at_target": None}, "Enabled (readiness unknown)"),
        ({"chopper_at_target": None, "chopper_spinning": False}, "Enabled (readiness unknown)"),
        ({"chopper_connected": False}, "Unknown (disconnected)"),
        ({"chopper_spinning": False, "chopper_at_target": False}, "Enabled (not spinning)"),
        ({"chopper_enabled": False, "chopper_on": False}, "Stopping"),
        (
            {"chopper_enabled": False, "chopper_on": False, "chopper_spinning": False},
            "Inactive",
        ),
        ({"chopper_starting_up": True, "chopper_at_target": False}, "Starting Up"),
    ],
)
def test_exposure_chopper_label_separates_hardware_state_and_readiness(changes, expected):
    values = dict(
        chopper_on=True,
        chopper_enabled=True,
        chopper_at_target=True,
        chopper_connected=True,
        chopper_spinning=True,
        chopper_starting_up=False,
    )
    values.update(changes)

    assert ExposureControllerGUI._ExposureControllerGUI__format_chopper_status(
        SimpleNamespace(**values)
    ) == expected


def test_exposure_chopper_label_accepts_older_status_publishers():
    legacy = SimpleNamespace(chopper_on=True, chopper_starting_up=False)

    assert ExposureControllerGUI._ExposureControllerGUI__format_chopper_status(legacy) == "Active"


@pytest.mark.parametrize(
    ("at_target", "connected", "pulses_expected"),
    [(True, True, True), (False, True, False), (True, False, False), (None, True, False)],
)
def test_dummy_scope_requires_ready_chopper_even_when_controller_reports_on(
    at_target, connected, pulses_expected
):
    scope = DummyOscilloscope()
    status = LaserSyncStatus(
        laser_on=True,
        laser_warming_up=False,
        chopper_on=True,
        chopper_starting_up=False,
        current_phase=10.0,
        target_phase=10.0,
        preinit_phase=0.0,
        configured_target_phase=10.0,
        chopper_frequency_hz=190.0,
    )
    status.chopper_enabled = True
    status.chopper_at_target = at_target
    status.chopper_connected = connected
    scope._DummyOscilloscope__on_laser_status(status.encode())

    _time, waveform, _timestamp = scope.dummy_wf()

    assert bool(np.ptp(waveform) > 0.3) is pulses_expected
