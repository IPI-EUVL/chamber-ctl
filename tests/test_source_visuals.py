"""Observation semantics for the schematic, independent of Tk or DDS I/O."""
from types import SimpleNamespace

import pytest

from chamber_ctl.gui.source_visuals import COLORS, source_display
from chamber_ctl.subsystems.laser import LaserSyncStatus


def observed(**laser_changes):
    fields = dict(laser_on=True, laser_warming_up=False, chopper_on=True,
        chopper_starting_up=False, current_phase=10.0, target_phase=10.0,
        preinit_phase=10.0, configured_target_phase=30.0, chopper_frequency_hz=192.0,
        waveform_connected=True, chopper_connected=True, chopper_spinning=True,
        chopper_at_target=True, chopper_settled=True)
    fields.update(laser_changes)
    return dict(fresh=dict(source=True, laser=True, target=True),
        source=dict(state="ready", laser_on=True, laser_warming_up=False,
            laser_status_fresh=True, target_status_fresh=True, target_running=True,
            phase_at_blocked=True, phase_at_commanded=True, reason=""),
        laser=LaserSyncStatus(**fields), target=SimpleNamespace(is_running=True,
            is_homing=False, is_jogging=False, is_moving_to_start=False))


def test_ready_blocked_uses_fresh_device_phase_not_aggregate_flag():
    snapshot = observed()
    snapshot["source"]["phase_at_blocked"] = False
    view = source_display(snapshot)
    assert view["firing"] is True and view["phase"] == "blocked"
    assert view["downstream"] is False and view["chopper_ready"] is True
    assert view["title"] == "Ready - EUV blocked" and view["color"] == COLORS["good"]


@pytest.mark.parametrize("warming", [False, True])
def test_manual_corrected_open_phase_remains_visible_without_permit_even_during_warmup(warming):
    snapshot = observed(current_phase=44.0, target_phase=44.0, laser_warming_up=warming)
    snapshot["source"].update(beam_permitted=False, state="warming" if warming else "ready")
    view = source_display(snapshot)
    assert view["phase"] == "open" and view["downstream"] is True
    assert view["laser_ready"] is not warming
    assert view["laser"] == ("Warming up" if warming else "Firing")


@pytest.mark.parametrize("connection", ["waveform_connected", "chopper_connected"])
def test_disconnected_device_never_animates_downstream_from_cached_phase(connection):
    view = source_display(observed(current_phase=30, target_phase=30, **{connection: False}))
    assert view["phase"] == "unknown" and view["downstream"] is None
    if connection == "waveform_connected":
        assert view["firing"] is None  # An aggregate cannot override a newer disconnect.
    else:
        assert view["chopper_running"] is None and view["frequency"] == "N/A"


def test_stale_source_keeps_independent_fresh_device_evidence_but_not_workflow_title():
    snapshot = observed(current_phase=30, target_phase=30)
    snapshot["fresh"]["source"] = False
    view = source_display(snapshot)
    assert view["state"] == "unknown" and view["title"] == "Source unavailable"
    assert view["phase"] == "open" and view["downstream"] is True


def test_stale_laser_can_fallback_to_fresh_source_output_but_cannot_assert_phase():
    snapshot = observed(current_phase=30, target_phase=30)
    snapshot["fresh"]["laser"] = False
    view = source_display(snapshot)
    assert view["firing"] is True
    assert view["phase"] == "unknown" and view["downstream"] is None
    snapshot["source"]["laser_status_fresh"] = False
    assert source_display(snapshot)["firing"] is None


def test_unknown_all_does_not_become_stopped_or_blocked():
    view = source_display({})
    assert view["firing"] is view["moving"] is view["chopper_running"] is view["downstream"] is None
    assert view["phase"] == "unknown"


def test_output_off_prevents_downstream_even_at_open_phase():
    view = source_display(observed(laser_on=False, current_phase=30, target_phase=30))
    assert view["phase"] == "open" and view["downstream"] is False
    assert view["laser"] == "Off"


@pytest.mark.parametrize("spinning", [None, False])
def test_enabled_chopper_without_running_evidence_does_not_assert_euv(spinning):
    view = source_display(observed(current_phase=30, target_phase=30, chopper_spinning=spinning))
    assert view["downstream"] is None and not view["chopper_ready"]


def test_coasting_chopper_still_reveals_inferred_euv():
    view = source_display(observed(current_phase=30, target_phase=30, chopper_on=False))
    assert view["chopper"] == "Coasting" and not view["chopper_ready"]
    assert view["downstream"] is True


@pytest.mark.parametrize("flag,label", [("is_homing", "Homing"), ("is_jogging", "Jogging"),
                                        ("is_moving_to_start", "Moving to start")])
def test_positioning_is_not_profile_readiness(flag, label):
    snapshot = observed()
    setattr(snapshot["target"], flag, True)
    view = source_display(snapshot)
    assert view["moving"] is False and view["target"] == label
    assert view["color"] != COLORS["good"]


@pytest.mark.parametrize("value", [None, float("nan"), float("inf"), True])
@pytest.mark.parametrize("field", ["current_phase", "preinit_phase"])
def test_missing_or_nonfinite_phase_cannot_assert_blocked_or_open(field, value):
    view = source_display(observed(**{field: value}))
    assert view["phase"] == "unknown" and view["downstream"] is None


def test_phase_in_transit_does_not_assert_euv_absent():
    view = source_display(observed(current_phase=20, target_phase=30))
    assert view["phase"] == "moving" and view["downstream"] is None


def test_blocked_precedence_when_configured_open_equals_blocked():
    view = source_display(observed(configured_target_phase=10))
    assert view["phase"] == "blocked" and view["downstream"] is False


def test_reported_fault_changes_workflow_color_without_hiding_firing_readback():
    snapshot = observed(current_phase=30, target_phase=30)
    snapshot["source"].update(state="faulted", reason="Target stopped")
    view = source_display(snapshot)
    assert view["color"] == COLORS["fault"] and view["reason"] == "Target stopped"
    assert view["firing"] is True and view["downstream"] is True
