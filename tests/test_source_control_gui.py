from types import SimpleNamespace

import pytest

from chamber_ctl.gui.source_control import CALIBRATION_PROMPT, COLORS, SourceControlGUI, draw_source, source_display, source_dose_rate
from chamber_ctl.data.calibration import SourceKey
import uuid
from ipi_ecs.core.completion import Completion


def observed(**source_changes):
    source = dict(state="ready", laser_on=True, laser_status_fresh=True, target_status_fresh=True,
                  target_running=True, phase_at_blocked=True, phase_at_commanded=True,
                  beam_permitted=False, cleanup_failed=False, device_claims_held=True)
    source.update(source_changes)
    return dict(connected=True, owned=True, busy=None, error=None, source=source,
                fresh=dict(source=True, laser=True, target=True, acquisition=True, vacuum=True),
                laser=SimpleNamespace(laser_on=True, laser_warming_up=False, waveform_connected=True,
                    chopper_connected=True, chopper_on=True, chopper_spinning=True, chopper_starting_up=False,
                    chopper_at_target=True, chopper_settled=True, chopper_frequency_hz=192.0,
                    current_phase=0.0 if source["phase_at_blocked"] else 180.0,
                    preinit_phase=0.0, target_phase=0.0 if source["phase_at_blocked"] else 180.0),
                target=SimpleNamespace(is_running=True, is_homing=False, is_jogging=False),
                acquisition={}, vacuum={})


class Canvas:
    def __init__(self): self.items = []
    def delete(self, *_args): self.items.clear()
    def __getattr__(self, name):
        if name.startswith("create_"):
            return lambda *coords, **options: self.items.append((name, coords, options))
        raise AttributeError(name)


def test_blocked_diagram_keeps_ablation_but_blocks_both_downstream_paths():
    canvas = Canvas()
    view = draw_source(canvas, observed(), 940, 440)
    assert view["firing"] is True and view["phase"] == "blocked"
    paths = [item for item in canvas.items if item[2].get("tags") in ("laser_beam", "euv_arrow")]
    assert len(paths) == 3
    assert sum(item[2]["fill"] == COLORS["laser"] for item in paths) == 1
    assert sum(item[2]["fill"] == COLORS["euv"] for item in paths) == 0


def test_open_diagram_shows_both_filtered_paths_and_only_linear_rotary_sample_motion():
    canvas = Canvas()
    draw_source(canvas, observed(state="transmitting", phase_at_blocked=False), 940, 440)
    paths = [item for item in canvas.items if item[0] == "create_line" and item[2].get("arrow") == "last"]
    assert sum(item[2]["fill"] == COLORS["euv"] for item in paths) == 2
    labels = [item[2].get("text", "") for item in canvas.items]
    assert "Sample: linear / rotary" in labels
    assert not any("vertical" in label.lower() for label in labels)


def test_stale_source_never_displays_cached_ready_or_open_state():
    state = observed(state="transmitting", phase_at_blocked=False)
    state["fresh"]["source"] = False
    view = source_display(state)
    assert view["state"] == "unknown" and view["phase"] == "open"
    assert view["firing"] is True  # Independent fresh device readback is still useful.


@pytest.mark.parametrize("motion", ["is_homing", "is_jogging"])
def test_home_or_jog_is_not_shown_as_running_target_profile(motion):
    state = observed()
    setattr(state["target"], motion, True)
    assert source_display(state)["moving"] is False


def test_disconnected_waveform_readback_does_not_light_laser_or_plasma():
    state = observed()
    state["laser"].waveform_connected = False
    assert source_display(state)["firing"] is None


class Widget:
    def __init__(self): self.options = {}
    def configure(self, **options): self.options.update(options)


def render_fixture():
    gui = object.__new__(SourceControlGUI)
    for name in ("_state_label", "_ownership", "_rate", "_measurement", "_pressure", "_vacuum_state", "_feedback"):
        setattr(gui, name, Widget())
    gui._buttons = {name: Widget() for name in ("start", "allow_transmission", "block", "stop")}
    gui._readiness = {name: Widget() for name in ("laser", "target", "chopper", "phase")}
    gui._redraw = lambda: None
    return gui


def test_another_owner_cannot_be_transmitted_by_gui_but_can_be_stopped_or_blocked():
    gui, state = render_fixture(), observed(state="transmitting", beam_permitted=True, phase_at_blocked=False)
    state["source"].update(session_id="source-session", run_id="exposure-run")
    state["owned"] = False
    gui._render(state)
    assert gui._buttons["start"].options["state"] == "disabled"
    assert gui._buttons["allow_transmission"].options["state"] == "disabled"
    assert gui._buttons["block"].options["state"] == "normal"
    assert gui._buttons["stop"].options["state"] == "normal"


def test_manual_open_phase_is_not_reported_as_blocked_or_eligible_for_transmit():
    gui, state = render_fixture(), observed(phase_at_blocked=False)
    gui._render(state)
    assert gui._state_label.options["text"] == "Ready - open phase"
    assert gui._buttons["allow_transmission"].options["state"] == "disabled"
    # No permit exists to withdraw; direct phase correction remains in Laser Sync.
    assert gui._buttons["block"].options["state"] == "disabled"


def test_stop_available_while_startup_pending_and_failure_reason_visible():
    gui, state = render_fixture(), observed(state="starting")
    state.update(busy="start", error="Laser activity is held by another operator test.")
    gui._render(state)
    assert gui._buttons["stop"].options["state"] == "normal"
    assert gui._buttons["allow_transmission"].options["state"] == "disabled"
    assert state["error"] in gui._feedback.options["text"]


def test_startup_wait_detail_and_cleanup_failure_remain_visible_near_controls():
    gui, state = render_fixture(), observed(state="starting")
    state["source"]["startup_detail"] = "Waiting for the chopper to stabilize and finish settling."
    state["status"] = "Starting source with transmission blocked."
    gui._render(state)
    assert gui._feedback.options["text"] == state["source"]["startup_detail"]
    state["source"].update(state="faulted", reason="Target profile stopped during source startup.",
        cleanup_reason="Target OFF could not be confirmed.")
    gui._render(state)
    assert "Target profile stopped" in gui._feedback.options["text"]
    assert "Target OFF could not be confirmed" in gui._feedback.options["text"]


def test_vacuum_request_disables_start_and_shows_why_before_a_rejected_command():
    gui, state = render_fixture(), observed(state="off", device_claims_held=False)
    state["owned"] = False
    state["source"]["vacuum"] = dict(shutdown_requested=True,
        reason="Vacuum controller requested source shutdown: controller fault remains latched")
    gui._render(state)
    assert gui._buttons["start"].options["state"] == "disabled"
    assert "controller fault remains latched" in gui._feedback.options["text"]
    assert gui._buttons["stop"].options["state"] == "normal"


def test_vacuum_manual_off_failure_is_visible_in_source_panel():
    gui, state = render_fixture(), observed(state="off", device_claims_held=False)
    state["source"]["vacuum"] = dict(shutdown_requested=True,
        reason="Vacuum controller requested source shutdown",
        shutdown_error="Vacuum-requested laser OFF failed: controller disconnected")
    gui._render(state)
    assert "laser OFF failed: controller disconnected" in gui._feedback.options["text"]


def test_stale_vacuum_and_acquisition_values_are_not_shown_as_current():
    gui, state = render_fixture(), observed()
    state["acquisition"] = {"dose_rate_mj_cm2_s": 25.0}
    state["vacuum"] = {"control": {"pressure_mtorr": 50.0}}
    state["fresh"].update(acquisition=False, vacuum=False)
    gui._render(state)
    assert gui._rate.options["text"] == "N/A"
    assert gui._pressure.options["text"] == "N/A"


def test_invalid_vacuum_readings_and_uncalibrated_diagnostic_rate_are_unavailable():
    gui, state = render_fixture(), observed()
    state["vacuum"] = {"control": {"pressure_mtorr": 50.0, "readings_valid": False}}
    state["acquisition"] = dict(dose_rate_mj_cm2_s=25.0, diagnostic_dose_calibrated=False,
                                source_kind="simulated", source_id="test-source")
    gui._render(state)
    assert gui._pressure.options["text"] == "N/A"
    assert gui._rate.options["text"] == "N/A"
    assert "simulated/test-source" in gui._measurement.options["text"]


def test_central_close_waits_for_asynchronous_source_cleanup():
    from chamber_ctl.gui.central import CentralGUI
    closing = Completion()
    scheduled, destroyed = [], []
    gui = object.__new__(CentralGUI)
    gui._CentralGUI__root = SimpleNamespace(after=lambda delay, callback: scheduled.append(callback),
                                            destroy=lambda: destroyed.append(True))
    gui._CentralGUI__on_status_canvas_leave = lambda: None
    gui._CentralGUI__status_update_job = None
    gui._CentralGUI__components = [("Source", SimpleNamespace(close=lambda: closing), "close")]
    gui.on_close()
    assert not destroyed and len(scheduled) == 1
    gui.on_close()  # Closing twice does not start a second release.
    assert len(scheduled) == 1
    closing.call(None)
    scheduled.pop()()
    assert destroyed == [True]


def test_capture_navigation_reuses_existing_workspace():
    from chamber_ctl.gui.central import CentralGUI
    selected = []
    gui = object.__new__(CentralGUI)
    gui._CentralGUI__notebook = SimpleNamespace(select=lambda value: selected.append(value))
    gui._CentralGUI__acquisition_workspace = SimpleNamespace(select=lambda value: selected.append(value))
    gui._CentralGUI__acquisition_tab = "acquisition"
    gui._CentralGUI__diagnostics_tab = "diagnostics"
    gui._CentralGUI__open_diagnostics()
    assert selected == ["acquisition", "diagnostics"]


def items_with_tag(canvas, tag):
    return [item for item in canvas.items if item[2].get("tags") == tag]


def test_animated_activity_changes_with_time_but_stopped_target_remains_still():
    state, first, second = observed(state="transmitting", phase_at_blocked=False), Canvas(), Canvas()
    draw_source(first, state, 940, 440, 0.0)
    draw_source(second, state, 940, 440, 0.6)
    for tag in ("upstream_stripe", "downstream_stripe", "target_stripe"):
        assert items_with_tag(first, tag) != items_with_tag(second, tag)
    assert items_with_tag(first, "laser_beam")[0][2]["fill"] == COLORS["laser"]
    assert items_with_tag(second, "laser_beam")[0][2]["fill"] == COLORS["euv"]
    state["target"].is_running = False
    draw_source(first, state, 940, 440, 0.0)
    draw_source(second, state, 940, 440, 0.6)
    assert items_with_tag(first, "target_stripe") == items_with_tag(second, "target_stripe")
    assert items_with_tag(first, "target_border")[0][2]["outline"] == COLORS["fault"]


def test_filters_are_behind_thick_euv_arrows_and_blocking_stops_downstream_stripes():
    state, canvas = observed(state="transmitting", phase_at_blocked=False), Canvas()
    draw_source(canvas, state, 940, 440)
    assert min(canvas.items.index(item) for item in items_with_tag(canvas, "euv_arrow")) > max(
        canvas.items.index(item) for item in items_with_tag(canvas, "filter"))
    assert all(item[2]["width"] >= 6 for item in items_with_tag(canvas, "euv_arrow"))
    assert items_with_tag(canvas, "chopper")[0][2]["fill"] == COLORS["good"]
    draw_source(canvas, observed(), 940, 440)
    assert not items_with_tag(canvas, "downstream_stripe")
    assert items_with_tag(canvas, "upstream_stripe")
    assert items_with_tag(canvas, "chopper")[0][2]["fill"] == COLORS["fault"]


def test_unknown_device_state_does_not_animate_or_claim_transmission():
    state, canvas = observed(), Canvas()
    state["fresh"].update(laser=False, source=False, target=False)
    draw_source(canvas, state, 940, 440, 0.6)
    assert not items_with_tag(canvas, "upstream_stripe")
    assert not items_with_tag(canvas, "downstream_stripe")
    assert items_with_tag(canvas, "beam_indicator")[0][2]["text"] == "EUV UNCONFIRMED"


def test_pd_rate_is_per_minute_and_missing_stale_or_uncalibrated_data_stays_unavailable():
    state, canvas = observed(), Canvas()
    state["acquisition"] = dict(dose_rate_mj_cm2_s=2.5, diagnostic_dose_calibrated=True)
    assert source_dose_rate(state) == 150.0
    draw_source(canvas, state, 940, 440)
    assert items_with_tag(canvas, "pd_rate")[0][2]["text"] == "150.00"
    for invalid in (None, float("nan"), float("inf"), True, -1):
        state["acquisition"]["dose_rate_mj_cm2_s"] = invalid
        assert source_dose_rate(state) is None
    state["acquisition"]["dose_rate_mj_cm2_s"] = 2.5
    state["fresh"]["acquisition"] = False
    assert source_dose_rate(state) is None


class Variable:
    def __init__(self, value): self.value = value
    def get(self): return self.value
    def set(self, value): self.value = value


def capture_fixture():
    gui = object.__new__(SourceControlGUI)
    gui._calibration_options = {}
    gui._calibration_source = None
    gui._calibration_choice = Variable(CALIBRATION_PROMPT)
    for name in ("_capture_start", "_capture_stop", "_calibration_combo", "_refresh_button", "_capture_feedback"):
        setattr(gui, name, Widget())
    return gui


def test_capture_control_requires_calibration_and_reselection_after_source_change():
    gui = capture_fixture()
    source = SourceKey("simulated", "one")
    state = dict(connected=True, fresh=True, owned=False, busy=None, source_key=source,
        acquisition={"state": "idle"}, calibration_options={"profile": (uuid.uuid4(), 1)})
    gui._render_capture(state)
    assert gui._capture_start.options["state"] == "disabled"
    gui._calibration_choice.set("profile")
    gui._select_calibration()
    gui._render_capture(state)
    assert gui._capture_start.options["state"] == "normal"
    state["source_key"] = SourceKey("simulated", "two")
    gui._render_capture(state)
    assert gui._calibration_choice.get() == CALIBRATION_PROMPT
    assert gui._capture_start.options["state"] == "disabled"


def test_source_capture_buttons_do_not_allow_stopping_another_capture():
    gui = capture_fixture()
    state = dict(connected=True, fresh=True, owned=False, busy=None,
                 acquisition={"state": "diagnostic_running"}, foreign_capture=True)
    gui._render_capture(state)
    assert gui._capture_start.options["state"] == "disabled"
    assert gui._capture_stop.options["state"] == "disabled"
    assert "another activity" in gui._capture_feedback.options["text"]


def test_display_does_not_relabel_other_capture_rate_as_own_source_reading():
    gui, state = render_fixture(), observed()
    state["acquisition"] = dict(dose_rate_mj_cm2_s=2.5, diagnostic_dose_calibrated=True)
    gui._capture_state = dict(acquisition=state["acquisition"], fresh=True, measurement=None)
    gui._render(state)
    assert gui._rate.options["text"] == "N/A"


def test_capture_disconnect_clears_cached_running_label():
    gui, state = render_fixture(), observed()
    gui._capture_state = dict(acquisition={"state": "diagnostic_running"}, fresh=False, measurement=None)
    gui._render(state)
    assert gui._measurement.options["text"] == "Capture: unavailable"


def test_matching_running_capture_does_not_keep_waiting_message():
    gui = capture_fixture()
    gui._render_capture(dict(connected=True, fresh=True, owned=True, running=True,
        acquisition={"state": "diagnostic_running"}, status="Capture armed; waiting for measurements."))
    assert gui._capture_feedback.options["text"] == "Reading live calibrated dose rate."


def test_close_waits_for_source_and_capture_cleanup_and_returns_same_completion():
    source, capture, closed = Completion(), Completion(), []
    gui = render_fixture()
    gui._interface = SimpleNamespace(close=lambda: source)
    gui._capture = SimpleNamespace(close=lambda: capture)
    gui._close_result, gui._job, gui._own_window = None, None, False
    result = gui.close()
    result.then(lambda *_args: closed.append(True))
    assert gui.close() is result
    source.call(None)
    assert not closed
    capture.call(None)
    assert closed == [True]
    assert all(control.options["state"] == "disabled" for control in gui._buttons.values())


def test_render_failure_shows_error_and_reschedules_without_renewing_transmission(capsys):
    gui = render_fixture()
    scheduled, renewals = [], []
    gui._closed = False
    gui._root = SimpleNamespace(after=lambda delay, callback: scheduled.append(callback))
    gui._interface = SimpleNamespace(snapshot=lambda: observed(), tick=lambda: renewals.append(True))
    gui._capture = SimpleNamespace(snapshot=lambda: {})
    def broken(_state): raise RuntimeError("bad capture display")
    gui._render_capture = broken
    gui._tick()
    assert "bad capture display" in gui._feedback.options["text"]
    assert "bad capture display" in capsys.readouterr().err
    assert gui._buttons["start"].options["state"] == "disabled"
    assert gui._buttons["stop"].options["state"] == "normal"
    assert not renewals and len(scheduled) == 1
    gui._render_capture = lambda _state: None
    scheduled.pop()()
    assert renewals == [True] and len(scheduled) == 1
    assert gui._state_label.options["text"] == "Ready - EUV blocked"


def test_command_dispatch_exception_is_visible_and_keeps_off_available(capsys):
    gui = render_fixture()
    gui._closed = False
    def failed(): raise RuntimeError("Source client unavailable")
    gui._interface = SimpleNamespace(start=failed)
    gui._command("start")
    assert "Source client unavailable" in gui._feedback.options["text"]
    assert "Source client unavailable" in capsys.readouterr().err
    assert gui._buttons["start"].options["state"] == "disabled"
    assert gui._buttons["stop"].options["state"] == "normal"
