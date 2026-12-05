from types import SimpleNamespace

import pytest

from ipi_ecs.dds import magics
from ipi_ecs.dds.subsystem import StatusItem
from chamber_ctl.subsystems.laser import LaserSyncStatus, LaserSyncSubsystem
from chamber_ctl.subsystems.laser_provider import LaserSyncProviderStatus


def hardware_status(**changes):
    values = dict(
        desired_laser_on=False, laser_on=False, desired_chopper_on=False,
        chopper_on=True, chopper_starting_up=False, chopper_spinning=True,
        target_chopper_frequency_hz=190, measured_chopper_frequency_hz=190.0,
        chopper_connected=True, waveform_connected=True,
        chopper_enabled=True, chopper_at_target=True, frequency_tolerance_hz=2.0,
    )
    values.update(changes)
    return LaserSyncProviderStatus(**values)


def subsystem_with_status(status):
    subsystem = object.__new__(LaserSyncSubsystem)
    items = {}
    fields = {
        "sync": SimpleNamespace(
            refresh_hardware_status=lambda: status,
            get_hardware_status=lambda: status,
            get_laser_warming_up=lambda: False,
            get_current_phase=lambda: 10.0,
            get_target_phase=lambda: 10.0,
        ),
        "subsystem": SimpleNamespace(
            put_status_item=lambda item: items.update({item.get_code(): item}),
            get_status_item_exists=lambda code: code in items,
            clear_status_item=lambda code: items.pop(code, None),
        ),
        "status_item_cache": {}, "watchdog_alarm_context": None,
        "preinit_phase": 0.0, "target_phase": 10.0,
        "logger": SimpleNamespace(log=lambda *args, **kwargs: None),
    }
    for name, value in fields.items():
        setattr(subsystem, f"_LaserSyncSubsystem__{name}", value)
    return subsystem, items


def test_external_190_hz_chopper_is_reported_on_and_at_target():
    subsystem, items = subsystem_with_status(hardware_status())
    status = subsystem._LaserSyncSubsystem__get_status()
    subsystem._LaserSyncSubsystem__update_status_items()

    assert status.chopper_on is True
    assert status.chopper_enabled is True
    assert status.chopper_at_target is True
    assert status.target_chopper_frequency_hz == status.chopper_frequency_hz == 190
    assert items[0].get_message() == "Chopper on"
    assert items[1].get_message() == "Chopper on"
    assert 100 not in items


@pytest.mark.parametrize("at_target,connected,expected", [
    (True, True, True), (False, True, False), (None, True, False), (True, False, False),
])
def test_acquisition_timing_requires_readiness_not_enable(at_target, connected, expected):
    subsystem, items = subsystem_with_status(hardware_status(
        laser_on=True, chopper_at_target=at_target, chopper_connected=connected,
    ))
    timing = subsystem._LaserSyncSubsystem__get_timing_status()
    subsystem._LaserSyncSubsystem__update_status_items()

    assert timing.chopper_on is expected
    assert timing.triggers_enabled is expected
    assert timing.euv_transmitting() is expected
    assert (100 in items) is (not expected)


def test_out_of_tolerance_is_warning_without_falsely_reporting_off():
    subsystem, items = subsystem_with_status(hardware_status(
        chopper_at_target=False, measured_chopper_frequency_hz=180.0,
    ))
    subsystem._LaserSyncSubsystem__update_status_items()

    assert items[0].get_severity() == StatusItem.STATE_WARN
    assert items[0].get_message() == "Chopper not at target frequency"
    assert items[1].get_message() == "Chopper on"


def test_new_readback_fields_survive_transport_and_legacy_messages_decode():
    subsystem, _items = subsystem_with_status(hardware_status())
    status = subsystem._LaserSyncSubsystem__get_status()
    decoded = LaserSyncStatus.decode(status.encode())
    assert decoded.chopper_enabled is True
    assert decoded.chopper_at_target is True
    assert decoded.frequency_tolerance_hz == 2.0

    for name in ("chopper_enabled", "chopper_at_target", "frequency_tolerance_hz",
                 "requested_chopper_frequency_hz"):
        delattr(status, name)
    decoded = LaserSyncStatus.decode(status.encode())
    assert decoded.chopper_at_target is None
    assert subsystem._LaserSyncSubsystem__chopper_ready(decoded) is True


def test_target_read_refreshes_controller_and_rejects_unknown():
    subsystem, _items = subsystem_with_status(hardware_status())
    subsystem._LaserSyncSubsystem__sync.get_hardware_status = lambda: hardware_status(
        target_chopper_frequency_hz=192,
    )
    assert subsystem._LaserSyncSubsystem__on_chopper_frequency_read(None) == (
        magics.TRANSOP_STATE_OK, 190.0,
    )
    subsystem._LaserSyncSubsystem__sync.refresh_hardware_status = lambda: hardware_status(
        target_chopper_frequency_hz=None, chopper_connected=False,
    )
    assert subsystem._LaserSyncSubsystem__on_chopper_frequency_read(None)[0] == magics.TRANSOP_STATE_REJ


def test_controller_rejection_reaches_manual_target_client():
    subsystem, _items = subsystem_with_status(hardware_status())
    for name in ("experiment_active", "preinit_handle", "start_handle", "stop_handle"):
        setattr(subsystem, f"_LaserSyncSubsystem__{name}", None)
    subsystem._LaserSyncSubsystem__sync.set_chopper_frequency_hz = lambda value: (
        False, "Controller target readback remained 190 Hz.",
    )
    result, reason = subsystem._LaserSyncSubsystem__on_chopper_frequency_write(None, None, 200)
    assert result == magics.TRANSOP_STATE_REJ
    assert b"readback remained 190" in reason


def test_diagnostic_readiness_remains_false_for_enabled_chopper_outside_tolerance():
    subsystem, _items = subsystem_with_status(hardware_status(laser_on=True, chopper_at_target=False))
    events = []
    subsystem._LaserSyncSubsystem__diagnostic_stream = object()
    subsystem._LaserSyncSubsystem__diagnostic_phase = "RUNNING"
    subsystem._LaserSyncSubsystem__last_diagnostic_fingerprint = None
    subsystem._LaserSyncSubsystem__emit_diagnostic_event = lambda name, payload: events.append(payload) or True

    subsystem._LaserSyncSubsystem__record_diagnostic_state(subsystem._LaserSyncSubsystem__get_status())

    assert events[0]["gate_ready"] is False
    assert events[0]["blockers"] == ["chopper_not_at_target"]
    assert events[0]["chopper"]["on"] is True
    assert events[0]["chopper"]["ready"] is False
