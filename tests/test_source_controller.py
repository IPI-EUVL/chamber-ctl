import json
import threading
from types import SimpleNamespace
import uuid

import pytest

from ipi_ecs.core.completion import Completion
from ipi_ecs.dds.magics import EVENT_OK, EVENT_PENDING, EVENT_REJ
from ipi_ecs.dds.resource_client import _CommandContext
from ipi_ecs.dds.resources import RESOURCE_ACTIVITY, RESOURCE_OPERATOR

from chamber_ctl.backends import Backend
from chamber_ctl.subsystems.source_controller import SourceController
from chamber_ctl.subsystems.source_state import SourceAction, SourceStateMachine
from chamber_ctl.subsystems import uuids
from ipi_ecs.dds.command_watchdog import CommandHeartbeat


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


class SourceFixture:
    def __init__(self):
        self.clock = Clock()
        self.core = SourceStateMachine(clock=self.clock)
        self.owner = uuid.uuid4()
        self.laser = dict(laser_on=False, laser_warming_up=False, chopper_on=False,
                          chopper_starting_up=False, chopper_at_target=False, chopper_settled=False,
                          waveform_connected=True, chopper_connected=True, current_phase=-3.0,
                          target_phase=-3.0, preinit_phase=10.0, configured_target_phase=30.0)
        self.target = dict(is_running=False, is_homing=False, is_jogging=False, is_moving_to_start=False)
        self.commands = []
        self.refresh()

    def refresh(self):
        self.core.update_laser(self.laser)
        self.core.update_target(self.target)

    def apply(self, action):
        self.commands.append(action.kind)
        if action.kind == "laser_off":
            self.laser.update(laser_on=False, laser_warming_up=False, current_phase=-3.0)
        elif action.kind == "block":
            self.laser["target_phase"] = self.laser["preinit_phase"]
            if self.laser["laser_on"]:
                self.laser["current_phase"] = self.laser["preinit_phase"]
        elif action.kind == "target_start":
            self.target["is_running"] = True
        elif action.kind == "target_stop":
            self.target["is_running"] = False
        elif action.kind == "chopper_on":
            self.laser.update(chopper_on=True, chopper_at_target=True, chopper_settled=True)
        elif action.kind == "chopper_off":
            self.laser.update(chopper_on=False, chopper_at_target=False, chopper_settled=False)
        elif action.kind == "laser_on":
            self.laser.update(laser_on=True, current_phase=self.laser["preinit_phase"],
                              target_phase=self.laser["preinit_phase"])
        elif action.kind == "open":
            self.laser.update(current_phase=self.laser["configured_target_phase"],
                              target_phase=self.laser["configured_target_phase"])
        if action.kind != "cancel":
            self.core.complete(action.id, True)

    def tick(self, *, apply=True):
        self.clock.now += 0.1
        self.refresh()
        self.core.tick()
        actions = self.core.take_actions()
        if apply:
            for action in actions:
                self.apply(action)
        return actions

    def until(self, predicate, limit=100):
        for _ in range(limit):
            if predicate():
                return
            self.tick()
        raise AssertionError(self.core.status())

    def ready(self):
        self.core.start(self.owner)
        self.until(lambda: self.core.state == "ready")
        return self.core.session_id


def test_startup_orders_off_block_motion_settled_chopper_then_laser():
    f = SourceFixture()
    f.ready()
    assert f.commands == ["acquire", "laser_off", "block", "target_start", "chopper_on", "laser_on"]
    assert f.core.status()["phase_at_blocked"]


def test_chopper_fault_retains_output_frequency_evidence_after_shutdown():
    f = SourceFixture()
    f.ready()
    f.laser.update(chopper_at_target=False, chopper_settled=False,
                   chopper_frequency_hz=193.5, expected_output_frequency_hz=190.0,
                   output_frequency_tolerance_hz=2.0)
    f.tick()
    assert f.core.reason == "Chopper output frequency 193.5 Hz is outside 190 +/- 2 Hz."
    f.until(lambda: not f.core._stopping)
    snapshot = f.core.status()["fault_observation"]
    assert snapshot["laser"]["chopper_frequency_hz"] == 193.5
    assert snapshot["target"]["is_running"] is True
    assert f.target["is_running"] is False
    f.laser.update(chopper_at_target=True, chopper_settled=True)
    f.refresh()
    f.core.start(f.owner)
    assert f.core.status()["fault_observation"] is None


def test_requested_frequency_is_applied_after_off_before_chopper_and_laser():
    f = SourceFixture()
    f.core.start(f.owner, frequency_hz=180.0)
    f.until(lambda: f.core.state == "ready")
    assert f.commands.index("laser_off") < f.commands.index("configure") < f.commands.index("chopper_on") < f.commands.index("laser_on")
    assert f.core.status()["requested_chopper_frequency_hz"] == 180.0
    assert not f.core.status()["beam_permitted"]
    assert f.core.status()["pressure_monitoring"] == "not_monitored"
    assert f.core.status()["output_evidence"] == "device_reported_not_optical"


def test_laser_enable_waits_for_settled_chopper_after_target_is_running():
    f = SourceFixture()
    f.core.start(f.owner)
    while "chopper_on" not in f.commands:
        f.tick()
    f.laser["chopper_settled"] = False
    for _ in range(10):
        f.tick()
    assert "laser_on" not in f.commands
    f.laser["chopper_settled"] = True
    f.until(lambda: f.core.state == "ready")


def starting_at(stage):
    f = SourceFixture()
    f.core.start(f.owner)
    f.until(lambda: f.core._stage == stage)
    return f


def test_finite_target_exhaustion_before_chopper_settles_aborts_without_laser_on():
    f = starting_at("wait_ready")
    assert "frequency to stabilize" in f.core.status()["startup_detail"]
    f.laser["chopper_settled"] = False
    f.target.update(is_running=False, profile_completed=True)
    before = f.clock()
    f.refresh()
    assert f.core._stopping and f.core.fault_latched
    assert f.clock() == before  # The observation itself detects the halt.
    assert "completed all configured repetitions during source startup" in f.core.reason
    assert "laser_on" not in f.commands
    f.until(lambda: not f.core.claims_held and f.core.pending is None)
    assert "laser_on" not in f.commands and f.core.state == "faulted"


def test_target_exhaustion_during_laser_warmup_aborts_immediately():
    f = starting_at("warming")
    f.laser["laser_warming_up"] = True
    f.refresh()
    f.target.update(is_running=False, profile_completed=True)
    f.refresh()
    assert f.core._stopping and "Target profile completed" in f.core.reason
    f.until(lambda: not f.core.claims_held and f.core.pending is None)
    assert not f.laser["laser_on"]


def test_initial_move_to_start_is_allowed_before_first_running_report():
    f = SourceFixture()
    f.core.start(f.owner)
    for _ in range(100):
        actions = f.tick(apply=False)
        if actions and actions[0].kind == "target_start": break
        for action in actions: f.apply(action)
    f.target.update(is_running=False, is_moving_to_start=True)
    f.core.complete(actions[0].id, True)
    for _ in range(20): f.tick()
    assert f.core._stage == "wait_target" and not f.core.fault_latched
    assert "chopper_on" not in f.commands and "laser_on" not in f.commands
    f.target.update(is_running=True, is_moving_to_start=False)
    f.until(lambda: f.core.state == "ready")


def test_brief_running_and_stopped_reports_between_worker_ticks_are_not_lost():
    f = SourceFixture()
    f.core.start(f.owner)
    for _ in range(100):
        actions = f.tick(apply=False)
        if actions and actions[0].kind == "target_start": break
        for action in actions: f.apply(action)
    f.core.update_target(dict(f.target, is_running=True))
    f.core.update_target(dict(f.target, is_running=False))
    assert f.core.fault_latched and f.core._stopping
    assert "Target profile stopped during source startup" in f.core.reason


def test_completed_profile_metadata_detects_halt_even_if_running_report_was_missed():
    f = SourceFixture()
    f.core.start(f.owner)
    for _ in range(100):
        actions = f.tick(apply=False)
        if actions and actions[0].kind == "target_start": break
        for action in actions: f.apply(action)
    f.core.complete(actions[0].id, True)
    f.target.update(is_running=False, profile_completed=True)
    f.refresh()
    assert f.core.fault_latched and "completed all configured repetitions" in f.core.reason


@pytest.mark.parametrize("stage,expected", [
    ("wait_target", "Target did not finish moving"),
    ("wait_ready", "Chopper did not report stable frequency"),
    ("warming", "Laser warmup did not finish"),
])
def test_startup_wait_deadlines_report_the_specific_unfinished_stage(stage, expected):
    if stage == "wait_target":
        f = SourceFixture()
        f.core.start(f.owner)
        for _ in range(100):
            actions = f.tick(apply=False)
            if actions and actions[0].kind == "target_start": break
            for action in actions: f.apply(action)
        f.core.complete(actions[0].id, True)
        f.target.update(is_running=False, is_moving_to_start=True)
    else:
        f = starting_at(stage)
        if stage == "wait_ready": f.laser["chopper_settled"] = False
        else:
            f.laser["laser_warming_up"] = True
            f.refresh()
            f.core.tick()  # Observe ON, while warmup is still in progress.
    f.clock.now = (f.core._started + f.core.startup_seconds if stage == "wait_target"
                   else f.core._wait_deadline) + .01
    f.refresh()
    f.core.tick()
    assert f.core.fault_latched and expected in f.core.reason


def test_long_fresh_travel_to_start_retains_original_startup_budget():
    f = SourceFixture()
    f.core.start(f.owner)
    for _ in range(100):
        actions = f.tick(apply=False)
        if actions and actions[0].kind == "target_start": break
        for action in actions: f.apply(action)
    f.core.complete(actions[0].id, True)
    f.target.update(is_running=False, is_moving_to_start=True)
    for elapsed in (30.0, 60.0):
        f.clock.now = f.core._started + elapsed
        f.refresh()
        f.core.tick()
        assert f.core._stage == "wait_target" and not f.core.fault_latched
        assert f.core._wait_deadline <= f.core._started + f.core.startup_seconds
    f.target.update(is_running=True, is_moving_to_start=False)
    f.until(lambda: f.core.state == "ready")


def test_idle_target_without_running_confirmation_keeps_short_bounded_wait():
    f = SourceFixture()
    f.core.start(f.owner)
    for _ in range(100):
        actions = f.tick(apply=False)
        if actions and actions[0].kind == "target_start": break
        for action in actions: f.apply(action)
    f.core.complete(actions[0].id, True)
    f.clock.now = f.core._wait_deadline + .01
    f.refresh()
    f.core.tick()
    assert f.core.fault_latched
    assert "Target profile did not report running" in f.core.reason


def test_valid_long_warmup_is_not_restricted_to_a_command_timeout():
    f = starting_at("warming")
    f.laser["laser_warming_up"] = True
    f.clock.now += f.core.command_seconds + 1
    f.refresh()
    f.core.tick()
    assert f.core.state == "warming" and not f.core.fault_latched
    f.laser["laser_warming_up"] = False
    f.tick()
    assert f.core.state == "ready"


def test_settling_duration_reported_after_enable_ack_extends_wait_within_startup_cap():
    f = starting_at("wait_ready")
    f.laser.update(chopper_settled=False, chopper_settling_remaining=40.0)
    f.tick()
    assert f.core._wait_deadline > f.clock() + f.core.command_seconds
    f.clock.now += f.core.command_seconds + 1
    f.laser["chopper_settling_remaining"] = 14.0
    f.refresh()
    f.core.tick()
    assert not f.core.fault_latched and f.core._stage == "wait_ready"
    assert f.core._wait_deadline <= f.core._started + f.core.startup_seconds
    f.laser.update(chopper_settled=True, chopper_settling_remaining=0.0)
    f.until(lambda: f.core.state == "ready")


def test_primary_startup_fault_survives_cleanup_failure_and_later_timeout():
    f = starting_at("wait_ready")
    f.target.update(is_running=False, profile_completed=True)
    f.refresh()
    primary = f.core.reason
    off, = f.tick(apply=False)
    assert off.kind == "laser_off"
    f.core.complete(off.id, False, "Waveform OFF failed")
    assert f.core.reason == primary
    assert f.core.cleanup_reason == "Waveform OFF failed"
    f.core.stop("Generic later timeout", fault=True)
    assert f.core.reason == primary
    f.until(lambda: f.core._stage == "release")
    release, = f.tick(apply=False)
    f.core.complete(release.id, False, "Resource release failed")
    assert f.core.reason == primary and f.core.cleanup_failed
    assert f.core.cleanup_reason == "Resource release failed"


def test_startup_target_fault_allows_explicit_restart_only_after_cleanup_and_profile_reset():
    f = starting_at("wait_ready")
    f.target.update(is_running=False, profile_completed=True)
    f.refresh()
    with pytest.raises(ValueError, match="busy|cleanup"):
        f.core.start(f.owner)
    f.until(lambda: f.core.pending is None and not f.core.claims_held)
    with pytest.raises(ValueError, match="completed all configured repetitions"):
        f.core.start(f.owner)
    old_session = f.core.session_id
    f.target["profile_completed"] = False
    f.refresh()
    f.core.start(f.owner)
    f.until(lambda: f.core.state == "ready")
    assert f.core.session_id != old_session and not f.core.fault_latched
    assert f.core.reason == f.core.cleanup_reason == ""


def test_target_reports_after_ordinary_source_off_do_not_create_a_new_fault():
    f = SourceFixture()
    f.ready()
    f.core.stop()
    f.until(lambda: f.core.state == "off")
    f.refresh()
    assert f.core.state == "off" and not f.core.fault_latched


def test_laser_ack_before_status_update_does_not_fault_or_finish_warmup():
    f = SourceFixture()
    f.core.start(f.owner)
    while True:
        actions = f.tick(apply=False)
        if actions and actions[0].kind == "laser_on":
            pending = actions[0]
            break
        for action in actions:
            f.apply(action)
    f.core.complete(pending.id, True)
    f.tick()
    assert f.core.state == "warming"
    assert not f.core.fault_latched
    f.laser.update(laser_on=True, laser_warming_up=True, current_phase=10.0)
    f.tick()
    assert f.core.state == "warming"
    f.laser["laser_warming_up"] = False
    f.tick()
    assert f.core.state == "ready"


def test_permission_heartbeat_never_reasserts_manual_phase_adjustment():
    f = SourceFixture()
    session = f.ready()
    run = uuid.uuid4()
    f.core.permit(session, run, True, f.owner)
    f.until(lambda: f.core.state == "transmitting")
    f.laser.update(current_phase=44.0, target_phase=44.0)
    count = len(f.commands)
    for _ in range(20):
        f.core.permit(session, run, True, f.owner)
        f.tick()
    assert len(f.commands) == count
    assert f.core.status()["current_phase"] == 44.0
    assert not f.core.status()["phase_at_blocked"]
    assert not f.core.status()["phase_at_target"]
    assert f.core.status()["phase_at_commanded"]


def test_withdraw_then_new_run_keeps_source_warm_and_retires_old_permission():
    f = SourceFixture()
    session, run = f.ready(), uuid.uuid4()
    f.core.permit(session, run, True, f.owner)
    f.until(lambda: f.core.state == "transmitting")
    f.core.permit(session, run, False, None)  # Operator may withdraw.
    f.until(lambda: f.core.state == "ready")
    assert f.laser["laser_on"] and f.target["is_running"] and f.laser["chopper_on"]
    assert f.commands.count("laser_on") == 1
    with pytest.raises(ValueError, match="retired"):
        f.core.permit(session, run, True, f.owner)
    new_run = uuid.uuid4()
    f.core.permit(session, new_run, True, f.owner)
    with pytest.raises(ValueError, match="current run"):
        f.core.permit(session, run, False, None)
    assert f.core.run_id == new_run
    f.until(lambda: f.core.state == "transmitting")
    f.until(lambda: f.core.state == "ready", limit=40)  # No heartbeat: closes.
    assert f.commands.count("laser_on") == 1


def test_only_current_activity_claim_can_grant_and_old_session_never_replays():
    f = SourceFixture()
    session = f.ready()
    with pytest.raises(ValueError, match="activity owner"):
        f.core.permit(session, uuid.uuid4(), True, uuid.uuid4())
    f.core.stop()
    f.until(lambda: f.core.state == "off")
    f.refresh()
    f.core.start(f.owner)
    assert f.core.session_id != session
    with pytest.raises(ValueError, match="current source session"):
        f.core.permit(session, uuid.uuid4(), True, f.owner)


def test_withdraw_during_pending_open_cancels_and_drains_before_blocking():
    f = SourceFixture()
    session, run = f.ready(), uuid.uuid4()
    f.core.permit(session, run, True, f.owner)
    opening, = f.tick(apply=False)
    assert opening.kind == "open"
    f.core.permit(session, run, False, None)
    cancelled, = f.tick(apply=False)
    assert cancelled.kind == "cancel" and cancelled.id == opening.id
    assert not f.tick(apply=False)
    f.core.complete(opening.id, False, "Cancelled")
    closing, = f.tick(apply=False)
    assert closing.kind == "block"
    f.apply(closing)
    f.until(lambda: f.core.state == "ready")
    assert not f.core.fault_latched


@pytest.mark.parametrize("fault", ["target", "chopper", "laser", "connection", "stale"])
def test_faults_latch_shutdown_and_never_restart_automatically(fault):
    f = SourceFixture()
    f.ready()
    if fault == "target":
        f.target["is_running"] = False
    elif fault == "chopper":
        f.laser["chopper_settled"] = False
    elif fault == "laser":
        f.laser["laser_on"] = False
    elif fault == "connection":
        f.laser["waveform_connected"] = False
    else:
        f.clock.now += 3
        f.core.tick()
    f.tick()
    assert f.core.fault_latched
    f.laser["waveform_connected"] = True
    f.until(lambda: not f.core.claims_held and f.core.pending is None)
    assert f.core.state == "faulted"
    commands = list(f.commands)
    for _ in range(10):
        f.tick()
    assert f.commands == commands


def test_shutdown_stops_devices_independently_without_off_readback_barrier():
    f = SourceFixture()
    f.ready()
    f.core.stop()
    off, = f.tick(apply=False)
    assert off.kind == "laser_off"
    f.core.complete(off.id, True)
    stop, = f.tick(apply=False)
    assert stop.kind == "target_stop"
    f.apply(stop)
    f.until(lambda: f.core.state == "off")
    assert f.commands[-3:] == ["target_stop", "chopper_off", "release"]


def test_failed_off_still_stops_other_devices_and_releases_ownership():
    f = SourceFixture()
    f.ready()
    f.core.stop()
    off, = f.tick(apply=False)
    f.core.complete(off.id, False, "No OFF acknowledgment")
    assert f.core.fault_latched and not f.core.cleanup_failed and f.core.claims_held
    assert f.core.owner_claim == f.owner
    f.until(lambda: not f.core.claims_held)
    assert f.core.state == "faulted"
    assert f.core.reason == "No OFF acknowledgment"
    assert not f.target["is_running"]
    assert f.commands[-3:] == ["target_stop", "chopper_off", "release"]


def test_cancel_before_acquire_completion_drains_late_claims_without_starting():
    f = SourceFixture()
    f.core.start(f.owner)
    acquire, = f.core.take_actions()
    f.core.stop("Cancelled")
    cancel, = f.core.take_actions()
    assert cancel.kind == "cancel"
    f.core.complete(acquire.id, True)
    f.until(lambda: f.core.state == "off")
    assert "laser_on" not in f.commands
    assert "target_start" not in f.commands
    assert f.commands[-1] == "release"


def test_failed_partial_acquisition_preserves_owner_cleanup_barrier():
    f = SourceFixture()
    f.core.start(f.owner)
    acquire, = f.core.take_actions()
    f.core.complete(acquire.id, False, "Rollback failed", cleanup_safe=False)
    assert f.core.claims_held and f.core.cleanup_failed
    assert f.core.owner_claim == f.owner
    f.core.reconciled()
    assert not f.core.claims_held and not f.core.cleanup_failed
    assert f.core.owner_claim is None


def test_start_requires_fresh_status_before_any_mutations():
    f = SourceFixture()
    f.clock.now += 3
    with pytest.raises(ValueError, match="Fresh"):
        f.core.start(f.owner)
    assert not f.core.take_actions()


@pytest.mark.parametrize("value", [0, -1, float("nan"), float("inf")])
def test_timeouts_must_be_finite_and_positive(value):
    with pytest.raises(ValueError):
        SourceStateMachine(permit_seconds=value)


class Incoming:
    def __init__(self, context=None):
        self.context = context
        self.result = self.error = None
        self.feedbacks = []

    def get_context(self):
        return self.context

    def ret(self, value=b"OK"):
        self.result = value
        if self.context:
            self.context.finish()

    def fail(self, reason):
        self.error = reason
        if self.context:
            self.context.finish()

    def feedback(self, value):
        self.feedbacks.append(value)


def adapter_fixture():
    ready = Completion()
    client = SimpleNamespace(when_ready=lambda: ready.get_handle(), ok=lambda: True, close=lambda: None)
    clock = Clock()
    service = SourceController(dds_client=client, clock=clock, backend=Backend.SIMULATION, start_worker=False)
    fixture = SourceFixture()
    fixture.clock = clock
    fixture.core.clock = clock
    service._SourceController__core = fixture.core
    owner = SimpleNamespace(lock=threading.RLock(), is_ready=lambda: True, context_active=lambda _wire: True,
                            command_finished=lambda _context: None)

    def incoming(mode=RESOURCE_ACTIVITY, claim_id=fixture.owner):
        claim = SimpleNamespace(get_uuid=lambda: claim_id, get_mode=lambda: mode)
        wire = SimpleNamespace(get_operation_id=uuid.uuid4, get_claims=lambda: (claim,))
        return Incoming(_CommandContext(owner, wire)), claim

    return service, fixture, incoming


def test_adapter_start_uses_actual_command_context_and_waits_for_cancel_cleanup():
    service, f, incoming = adapter_fixture()
    handle, claim = incoming()
    service._SourceController__claims[f.owner] = claim
    service._SourceController__command(b"source_on", b"{}", handle)
    assert handle.error is None and service._SourceController__start_handle is handle
    f.core.take_actions()  # Model a lower acquisition already in progress.
    handle.context._cancel()
    service._SourceController__message(("cancel_start", handle))
    service._SourceController__settle_handles()
    assert handle.error is None and handle.result is None
    f.core.complete(f.core.pending.id, False, "Cancelled before acquiring", cleanup_safe=True)
    service._SourceController__settle_handles()
    assert handle.error is not None and handle.result is None


def test_adapter_completed_start_context_is_not_reused_for_beam_permission():
    service, f, incoming = adapter_fixture()
    start, claim = incoming()
    service._SourceController__claims[f.owner] = claim
    service._SourceController__command(b"source_on", b"", start)
    f.until(lambda: f.core.state == "ready")
    service._SourceController__settle_handles()
    assert uuid.UUID(json.loads(start.result)["session_id"]) == f.core.session_id
    with pytest.raises(RuntimeError, match="no longer active"):
        start.context.check_active()
    permit, _ = incoming()
    service._SourceController__command(b"source_permit", json.dumps(
        {"session_id": str(f.core.session_id), "run_id": str(uuid.uuid4()), "allowed": True}).encode(), permit)
    assert permit.result is not None and permit.error is None


def test_adapter_operator_cannot_grant_and_unrelated_operator_release_keeps_activity():
    service, f, incoming = adapter_fixture()
    f.ready()
    operator, claim = incoming(RESOURCE_OPERATOR, uuid.uuid4())
    service._SourceController__command(b"source_permit", json.dumps(
        {"session_id": str(f.core.session_id), "run_id": str(uuid.uuid4()), "allowed": True}).encode(), operator)
    assert b"activity owner" in operator.error
    release = Incoming()
    service._SourceController__message(("release_owner", claim, b"Operator closed", release))
    assert release.result and f.core.state == "ready"


def test_adapter_unused_recovery_does_not_claim_or_command_devices():
    service, f, _incoming = adapter_fixture()
    recovery = Incoming()
    service._SourceController__message(("recover", recovery))
    assert recovery.result and not f.core.take_actions()
    assert service.get_status()["backend"] == "simulation"
    assert f.core.state == "off" and not f.core.fault_latched


def test_run_monitor_reuses_subscription_and_replaces_old_capture_callback():
    service, f, incoming = adapter_fixture()
    f.ready()
    subscriptions, callbacks = [], []
    remote = SimpleNamespace(on_new_data_received=callbacks.append)
    service._SourceController__subsystem = SimpleNamespace(
        add_remote_kv=lambda *args: subscriptions.append(args) or remote)
    for _ in range(2):
        handle, claim = incoming()
        service._SourceController__claims[f.owner] = claim
        service._SourceController__command(b"source_monitor", json.dumps({
            "session_id": str(f.core.session_id), "run_id": str(uuid.uuid4()),
            "capture_session_id": str(uuid.uuid4()),
            "provider_id": str(uuids.UUID_EUV_ACQUISITION_CONTROLLER),
            "source_kind": "simulated", "source_id": "test",
        }).encode(), handle)
        assert handle.result and not handle.error
    assert len(subscriptions) == 1 and len(callbacks) == 2
    callbacks[0](b"Old queued callback")
    service._SourceController__message(service._SourceController__queue.get_nowait())
    assert service._SourceController__monitor._health is None
    assert not f.core.fault_latched


def heartbeat_fixture():
    service, f, incoming = adapter_fixture()
    f.ready()
    writes, calls = [], []

    def write(remote, value):
        completion = Completion()
        writes.append((remote, CommandHeartbeat.decode(value), completion))
        return completion.get_handle()

    event = SimpleNamespace(is_in_progress=lambda: True)
    session = SimpleNamespace(is_active=lambda: True, set=write,
                              call=lambda *args: (calls.append(args), event)[1])
    service._SourceController__session = session
    service._SourceController__heartbeat_kvs = {
        uuids.UUID_LASER_CONTROLLER: "laser", uuids.UUID_TARGET_CONTROLLER: "target",
    }
    service._SourceController__providers = {"laser_on": "enable_laser"}
    return service, f, incoming, writes, calls


def test_device_enable_waits_for_its_owned_heartbeat_acknowledgment():
    service, f, _incoming, writes, calls = heartbeat_fixture()
    action = SourceAction(999, "laser_on")
    f.core.pending = action
    f.core._deadline = f.clock() + 25
    service._SourceController__action(action)
    assert calls == []
    service._SourceController__publish_commands()
    assert len(writes) == 2 and all(frame.allowed for _, frame, _ in writes)
    assert all(frame.session_id == f.core.session_id for _, frame, _ in writes)
    for _, _, completed in writes:
        completed.call(b"OK")
    service.process_once()
    assert len(calls) == 1 and calls[0][0] == "enable_laser"


def test_late_heartbeat_ack_cannot_dispatch_a_cancelled_enable():
    service, f, _incoming, writes, calls = heartbeat_fixture()
    action = SourceAction(999, "laser_on")
    f.core.pending = action
    f.core._deadline = f.clock() + 25
    service._SourceController__action(action)
    service._SourceController__publish_commands()
    f.core.stop()
    for cancel in f.core.take_actions():
        service._SourceController__action(cancel)
    for _, _, completed in writes:
        completed.call(b"OK")
    while not service._SourceController__queue.empty():
        service._SourceController__message(service._SourceController__queue.get_nowait())
    assert calls == []
    assert service._SourceController__waiting_commands == {}
    assert f.core._stopping


def test_source_fault_publishes_denied_permission_to_both_device_watchdogs():
    service, f, _incoming, writes, _calls = heartbeat_fixture()
    f.core.stop("Target profile stopped", fault=True)
    service._SourceController__publish_commands()
    assert len(writes) == 2
    assert not any(frame.allowed for _, frame, _ in writes)


def test_monitor_fault_in_dispatch_tick_cancels_queued_open_before_device_call():
    service, f, _incoming, writes, calls = heartbeat_fixture()
    run = uuid.uuid4()
    f.core.permit(f.core.session_id, run, True, f.owner)
    service._SourceController__providers["open"] = "open_beam"
    service._SourceController__monitor = SimpleNamespace(
        binding=SimpleNamespace(run_id=run), check=lambda **_kwargs: "Pulse reports stopped")
    service.process_once()
    assert f.core.fault_latched and f.core._stopping
    assert calls == []
    assert not any(frame.allowed for _, frame, _ in writes)
    while not service._SourceController__queue.empty():
        service._SourceController__message(service._SourceController__queue.get_nowait())
    assert f.core.pending is None and f.core._stage == "stop_off"


def test_adapter_outer_owner_release_fails_if_lower_rollback_unconfirmed():
    service, f, incoming = adapter_fixture()
    _, claim = incoming()
    f.core.start(f.owner)
    acquire, = f.core.take_actions()
    f.core.complete(acquire.id, False, "Rollback failed", cleanup_safe=False)
    release = Incoming()
    service._SourceController__message(("release_owner", claim, b"Done", release))
    service._SourceController__settle_handles()
    assert release.error == b"Rollback failed" and release.result is None


def test_repeated_off_during_shutdown_never_cancels_cleanup_commands():
    f = SourceFixture()
    f.ready()
    f.core.stop()
    for _ in range(60):
        actions = f.tick(apply=False)
        for action in actions:
            assert action.kind != "cancel"
            f.core.stop("Repeated operator OFF")
            assert not f.core.take_actions()
            f.apply(action)
        if f.core.state == "off":
            break
    assert f.core.state == "off" and not f.core.cleanup_failed


def test_new_run_cannot_skip_blocked_boundary_after_same_tick_withdrawal():
    f = SourceFixture()
    session, run = f.ready(), uuid.uuid4()
    f.core.permit(session, run, True, f.owner)
    f.until(lambda: f.core.state == "transmitting")
    f.core.permit(session, run, False, None)
    with pytest.raises(ValueError, match="ready"):
        f.core.permit(session, uuid.uuid4(), True, f.owner)
    f.until(lambda: f.core.state == "ready")
    f.core.permit(session, uuid.uuid4(), True, f.owner)


def test_adapter_rechecks_cancellation_before_returning_ready():
    service, f, incoming = adapter_fixture()
    start, claim = incoming()
    service._SourceController__claims[f.owner] = claim
    service._SourceController__command(b"source_on", b"", start)
    f.until(lambda: f.core.state == "ready")
    start.context._cancel()
    service._SourceController__settle_handles()
    assert start.result is None and start.error is None
    assert f.core._stopping
    f.until(lambda: f.core.state == "off")
    service._SourceController__settle_handles()
    assert start.error is not None and start.result is None


def test_recovery_releases_surviving_claims_without_cross_device_off_check():
    service, f, _incoming = adapter_fixture()
    released, reconciled = Completion(), Completion()
    calls = []
    session = SimpleNamespace(is_active=lambda: False,
        release=lambda _reason: calls.append("release") or released.get_handle(),
        reconcile=lambda: calls.append("reconcile") or reconciled.get_handle())
    service._SourceController__session = session
    f.core.claims_held = f.core.cleanup_failed = f.core.fault_latched = True
    f.core.state = "faulted"
    f.laser["laser_on"] = True
    f.refresh()
    recovery = Incoming()
    service._SourceController__message(("recover", recovery))
    service._SourceController__settle_handles()
    assert calls == ["release"] and recovery.error is None and recovery.result is None
    released.throw(reason=b"One lost provider still needs recovery")
    service.process_once()
    assert calls == ["release", "reconcile"]
    assert recovery.error is None
    reconciled.call(session)
    service.process_once()
    assert recovery.result and not f.core.claims_held and not f.core.cleanup_failed


@pytest.mark.parametrize("during_open", [False, True])
def test_manual_shut_is_observed_without_automatic_reopening(during_open):
    f = SourceFixture()
    session, run = f.ready(), uuid.uuid4()
    f.core.permit(session, run, True, f.owner)
    if during_open:
        opening, = f.tick(apply=False)
        f.core.complete(opening.id, True)
    else:
        f.until(lambda: f.core.state == "transmitting")
    f.laser.update(current_phase=10.0, target_phase=10.0)
    f.tick()
    assert f.core.state == "operator_blocked"
    assert f.core.status()["phase_at_blocked"] and not f.core.status()["phase_at_target"]
    commands = list(f.commands)
    for _ in range(10):
        f.core.permit(session, run, True, f.owner)
        f.tick()
    assert f.commands == commands
    assert not f.core.fault_latched
    f.core.permit(session, run, False, None)
    f.until(lambda: f.core.state == "ready")
    f.core.permit(session, uuid.uuid4(), True, f.owner)
    f.until(lambda: f.core.state == "transmitting")


def test_pending_shutdown_command_has_bounded_cancel_and_drain_deadline():
    f = SourceFixture()
    f.ready()
    f.core.stop()
    off, = f.tick(apply=False)
    assert off.kind == "laser_off"
    f.clock.now += f.core.command_seconds
    f.core.tick()
    cancel, = f.core.take_actions()
    assert cancel.kind == "cancel" and cancel.id == off.id
    assert not f.core.cleanup_failed
    f.clock.now += f.core.command_seconds
    f.core.tick()
    assert f.core.cleanup_failed and f.core.claims_held
    assert f.core.pending is off
    assert not f.core.take_actions()
    assert f.target["is_running"]


def test_pending_release_timeout_retains_unconfirmed_operation_and_claims():
    f = SourceFixture()
    f.ready()
    f.core.stop()
    for _ in range(60):
        actions = f.tick(apply=False)
        if actions and actions[0].kind == "release":
            release, = actions
            break
        for action in actions:
            f.apply(action)
    else:
        pytest.fail("Did not reach device release")
    f.clock.now += f.core.command_seconds
    f.core.tick()
    assert f.core.cleanup_failed and f.core.claims_held
    assert f.core.pending is release
    assert not f.core.take_actions()  # A release is never pretended cancelled.


def test_explicit_recovery_clears_late_confirmed_release_barrier_without_restarting():
    service, f, _incoming = adapter_fixture()
    f.ready()
    f.core.stop()
    for _ in range(60):
        actions = f.tick(apply=False)
        if actions and actions[0].kind == "release":
            release, = actions
            break
        for action in actions:
            f.apply(action)
    else:
        pytest.fail("Did not reach device release")
    f.clock.now += f.core.command_seconds
    f.core.tick()
    assert f.core.cleanup_failed and f.core.claims_held
    f.core.complete(release.id, True)
    service._SourceController__settle_handles()
    assert service._SourceController__session is None
    assert f.core.cleanup_failed and not f.core.claims_held and f.core.pending is None
    recovery = Incoming()
    service._SourceController__message(("recover", recovery))
    assert recovery.result and not recovery.error
    assert not f.core.cleanup_failed and f.core.fault_latched
    assert f.core.state == "faulted" and not f.core.take_actions()
