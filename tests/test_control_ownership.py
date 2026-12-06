"""Ownership regressions with inert providers; these tests never open hardware."""
import queue
import threading
import uuid
from types import SimpleNamespace

import pytest

from ipi_ecs.dds.magics import OP_OK, TRANSOP_STATE_OK
from ipi_ecs.dds.resources import RESOURCE_ACTIVITY, RESOURCE_OPERATOR
from ipi_ecs.subsystems.experiment_client import ExperimentClient, _LifecycleHandle
from chamber_ctl.subsystems.laser import LaserSyncSubsystem
from chamber_ctl.subsystems.sample_motion import SampleMotionSubsystem, PiStageController, STATE_IDLE, STATE_MOVING
from chamber_ctl.subsystems.target_controller import TargetController, TargetMotionController


class Context:
    def __init__(self, cancelled=False, claims=()):
        self.cancelled = cancelled
        self.started = False
        self.claims = claims

    def get_wire(self): return SimpleNamespace(get_claims=lambda: self.claims)

    def check_active(self):
        if self.cancelled:
            raise RuntimeError("Claim was revoked")

    def begin(self):
        self.check_active()
        assert not self.started
        self.started = True


class Handle:
    def __init__(self, context=None):
        self.context = context
        self.result = None
        self.error = None

    def get_context(self): return self.context
    def ret(self, value=OP_OK): self.result = value
    def fail(self, reason): self.error = reason
    def feedback(self, _reason): pass


class Steps:
    def __init__(self, count): self.count = count
    def run(self):
        self.count -= 1
        return self.count >= 0


def claim(mode):
    identifier = uuid.uuid4()
    return SimpleNamespace(get_uuid=lambda: identifier, get_mode=lambda: mode)


def laser():
    result = object.__new__(LaserSyncSubsystem)
    for name in ("preinit", "start", "stop", "test_preinit", "test_init", "test_stop",
                 "test_laser_on", "test_laser_off", "test_chopper_on", "test_chopper_off",
                 "test_set_phase", "do_timed_exposure", "do_continuous_exposure", "laser_shut"):
        setattr(result, "_LaserSyncSubsystem__" + name + "_handle", None)
    values = dict(control_lock=threading.RLock(), control_claims={}, control_used=set(), setter_queue=queue.Queue(),
                  run=True, experiment_active=False, test_active=False,
                  logger=SimpleNamespace(log=lambda *_a, **_k: None), log=lambda *_a, **_k: None)
    for name, value in values.items(): setattr(result, "_LaserSyncSubsystem__" + name, value)
    return result


def test_operator_release_does_not_stop_surviving_laser_activity():
    provider = laser()
    activity, operator = claim(RESOURCE_ACTIVITY), claim(RESOURCE_OPERATOR)
    provider._LaserSyncSubsystem__control_claims = {c.get_uuid(): c for c in (activity, operator)}
    done = Handle()
    provider._LaserSyncSubsystem__on_control_release(operator, b"GUI closed", done)
    assert done.result == OP_OK
    assert provider._LaserSyncSubsystem__setter_queue.empty()
    assert activity.get_uuid() in provider._LaserSyncSubsystem__control_claims


def test_new_activity_survives_cleanup_queued_by_last_operator():
    provider = laser()
    operator = claim(RESOURCE_OPERATOR)
    provider._LaserSyncSubsystem__control_claims[operator.get_uuid()] = operator
    done = Handle()
    provider._LaserSyncSubsystem__on_control_release(operator, b"GUI closed", done)
    _, payload, _, _ = provider._LaserSyncSubsystem__setter_queue.get_nowait()
    activity = claim(RESOURCE_ACTIVITY)
    provider._LaserSyncSubsystem__control_claims[activity.get_uuid()] = activity
    provider._LaserSyncSubsystem__execute_control_cleanup(payload)
    assert done.result == OP_OK  # No provider exists: any physical stop would fail.


def test_finished_laser_activity_does_not_remain_active_due_to_spinning_chopper():
    provider = laser()
    provider._LaserSyncSubsystem__test_active = True
    provider._LaserSyncSubsystem__sync = SimpleNamespace(
        set_laser_on=lambda _value: (True, b"off"), get_laser_on=lambda: False,
        get_chopper_on=lambda: True)
    done = Handle()
    provider._LaserSyncSubsystem__execute_control_cleanup((done, True))
    assert done.result == OP_OK
    assert not provider._LaserSyncSubsystem__test_active


def test_cancelled_laser_kv_never_calls_its_setter():
    provider = laser()
    called = []
    done = Handle(Context(cancelled=True))
    provider._LaserSyncSubsystem__execute_control_kv((lambda *_a: called.append(True), uuid.uuid4(), 12, done))
    assert not called
    assert b"revoked" in done.error


def test_queued_laser_command_cannot_attach_to_replacement_handle():
    provider = laser()
    original, replacement = Handle(Context()), Handle(Context())
    provider._LaserSyncSubsystem__test_set_phase_handle = original
    provider._LaserSyncSubsystem__enqueue_setter_job("test_set_phase", 12)
    original.context.cancelled = True
    provider._LaserSyncSubsystem__discard_cancelled_handles()
    provider._LaserSyncSubsystem__test_set_phase_handle = replacement
    provider._LaserSyncSubsystem__execute_test_set_phase_setters = lambda _phase: pytest.fail("Stale job executed")
    provider._LaserSyncSubsystem__setter_worker_thread(Steps(1))
    assert original.error is not None
    assert replacement.result is None and replacement.error is None


def test_operator_on_cannot_restart_laser_after_activity_release():
    provider = laser()
    enabled = []
    provider._LaserSyncSubsystem__sync = SimpleNamespace(
        set_laser_on=lambda value: (enabled.append(value) or True, b"changed"),
        set_chopper_on=lambda _value: (True, b"changed"))
    done = Handle(Context())
    ok, reason = provider._LaserSyncSubsystem__provider_set(done, "Laser ON", provider._LaserSyncSubsystem__sync.set_laser_on, True)
    assert not ok and b"live activity" in reason
    assert enabled == []
    activity = claim(RESOURCE_ACTIVITY)
    provider._LaserSyncSubsystem__control_claims[activity.get_uuid()] = activity
    ok, _reason = provider._LaserSyncSubsystem__provider_set(done, "Laser ON", provider._LaserSyncSubsystem__sync.set_laser_on, True)
    assert ok and enabled == [True]


def test_live_operator_phase_change_needs_no_second_activity():
    provider = laser()
    phases = []
    provider._LaserSyncSubsystem__sync = SimpleNamespace(set_target_phase=lambda value: (phases.append(value) or True, b"applied"))
    ok, _ = provider._LaserSyncSubsystem__provider_set(Handle(Context()), "Phase", provider._LaserSyncSubsystem__sync.set_target_phase, 13.2)
    assert ok and phases == [13.2]


def test_cancelled_sample_move_never_reaches_stage():
    provider = object.__new__(SampleMotionSubsystem)
    provider._SampleMotionSubsystem__run = True
    provider._SampleMotionSubsystem__op_queue = queue.Queue()
    provider._SampleMotionSubsystem__log = lambda *_a, **_k: None
    done = Handle(Context(cancelled=True))
    provider._SampleMotionSubsystem__op_queue.put(("goto", (1, 2), done))
    provider._SampleMotionSubsystem__worker_thread(Steps(1))
    assert b"revoked" in done.error  # No stage exists: any physical move would fail.


def test_sample_offset_context_remains_live_through_physical_drain():
    provider = object.__new__(SampleMotionSubsystem)
    provider._SampleMotionSubsystem__run = True
    provider._SampleMotionSubsystem__op_queue = queue.Queue()
    provider._SampleMotionSubsystem__log = lambda *_a, **_k: None
    done = Handle(Context())
    effects = []
    provider._SampleMotionSubsystem__on_offset_write = lambda *_args: (effects.append("move") or TRANSOP_STATE_OK, OP_OK)
    def wait_idle(**_kwargs):
        assert done.result is None
        effects.append("drain")
        done.context.cancelled = True
        return True
    provider._SampleMotionSubsystem__wait_for_idle = wait_idle
    provider._SampleMotionSubsystem__on_offset_request(uuid.uuid4(), [1, 2], done)
    provider._SampleMotionSubsystem__worker_thread(Steps(1))
    assert effects == ["move", "drain"]
    assert done.result is None and b"revoked" in done.error


def test_stage_reports_queued_operation_as_busy_before_worker_starts():
    stage = object.__new__(PiStageController)
    physical_motion = [False]
    stage._PiStageController__client = SimpleNamespace(is_online=lambda: True, is_moving=lambda: physical_motion[0])
    stage._PiStageController__state = STATE_IDLE
    stage._PiStageController__busy = False
    stage._PiStageController__opqueue = queue.Queue()
    stage._PiStageController__opqueue.put((None, ()))
    assert stage.get_state() == STATE_MOVING
    stage._PiStageController__opqueue.get_nowait()
    stage._PiStageController__busy = True
    assert stage.get_state() == STATE_MOVING
    stage._PiStageController__busy = False
    assert stage.get_state() == STATE_IDLE
    physical_motion[0] = True
    assert stage.get_state() == STATE_MOVING


def test_sample_cleanup_fails_closed_when_motion_cannot_drain():
    provider = object.__new__(SampleMotionSubsystem)
    provider._SampleMotionSubsystem__run = True
    provider._SampleMotionSubsystem__op_queue = queue.Queue()
    provider._SampleMotionSubsystem__log = lambda *_a, **_k: None
    waited = []
    provider._SampleMotionSubsystem__wait_for_idle = lambda **kwargs: waited.append(kwargs) or False
    done = Handle()
    provider._SampleMotionSubsystem__op_queue.put(("control_cleanup", None, done))
    provider._SampleMotionSubsystem__worker_thread(Steps(1))
    assert done.result is None and b"remains unavailable" in done.error
    assert waited == [{"timeout": 25.0}]


def test_sample_cleanup_reports_offline_without_claiming_a_stop():
    provider = object.__new__(SampleMotionSubsystem)
    provider._SampleMotionSubsystem__run = True
    provider._SampleMotionSubsystem__op_queue = queue.Queue()
    provider._SampleMotionSubsystem__log = lambda *_a, **_k: None
    def offline(**_kwargs): raise ConnectionError("stage offline")
    provider._SampleMotionSubsystem__wait_for_idle = offline
    done = Handle()
    provider._SampleMotionSubsystem__op_queue.put(("control_cleanup", None, done))
    provider._SampleMotionSubsystem__worker_thread(Steps(1))
    assert done.result is None and b"offline" in done.error


@pytest.mark.parametrize("activity_cleanup", [False, True])
def test_sample_operator_cleanup_keeps_surviving_experiment_state(activity_cleanup):
    provider = object.__new__(SampleMotionSubsystem)
    provider._SampleMotionSubsystem__run = True
    provider._SampleMotionSubsystem__op_queue = queue.Queue()
    provider._SampleMotionSubsystem__log = lambda *_a, **_k: None
    provider._SampleMotionSubsystem__wait_for_idle = lambda **_kwargs: True
    provider._SampleMotionSubsystem__exp_active = True
    provider._SampleMotionSubsystem__exp_selected_slot = 2
    done = Handle()
    provider._SampleMotionSubsystem__op_queue.put(("control_cleanup", activity_cleanup, done))
    provider._SampleMotionSubsystem__worker_thread(Steps(1))
    assert done.result == OP_OK
    assert provider._SampleMotionSubsystem__exp_active is not activity_cleanup
    assert provider._SampleMotionSubsystem__exp_selected_slot == (None if activity_cleanup else 2)


def test_target_stop_clears_future_jog_intent():
    controller = object.__new__(TargetMotionController)
    controller._TargetMotionController__jog_speed = (2.0, 3.0)
    stopped = []
    controller._TargetMotionController__motion = SimpleNamespace(stop=lambda: stopped.append(True))
    controller.stop()
    assert stopped == [True]
    assert not controller.is_jogging()


def test_target_operator_release_preserves_surviving_activity():
    provider = object.__new__(TargetController)
    provider._TargetController__control_lock = threading.RLock()
    provider._TargetController__control_cleanup_queue = queue.Queue()
    provider._TargetController__control_used = set()
    activity, operator = claim(RESOURCE_ACTIVITY), claim(RESOURCE_OPERATOR)
    provider._TargetController__control_claims = {c.get_uuid(): c for c in (activity, operator)}
    done = Handle()
    provider._TargetController__on_control_release(operator, b"GUI closed", done)
    assert done.result == OP_OK and provider._TargetController__control_cleanup_queue.empty()


def test_target_cleanup_waits_for_homing_even_if_moving_readback_is_false():
    provider = object.__new__(TargetController)
    provider._TargetController__control_lock = threading.RLock()
    provider._TargetController__control_cleanup_queue = queue.Queue()
    provider._TargetController__control_cleanups = []
    provider._TargetController__control_claims = {}
    ready = [False]
    stopped = []
    provider._TargetController__motion_controller = SimpleNamespace(
        stop=lambda: stopped.append(True), jog=lambda *_args: None,
        get_motion=lambda: SimpleNamespace(get_status=lambda: (True, "OK")),
        can_modify=lambda: ready[0], is_moving=lambda: False, is_jogging=lambda: False)
    done = Handle()
    provider._TargetController__control_cleanup_queue.put((done, True))
    provider._TargetController__service_control_cleanup()
    assert stopped == [True]
    assert done.result is None and done.error is None
    ready[0] = True
    provider._TargetController__service_control_cleanup()
    assert done.result == OP_OK


def test_unused_laser_activity_release_preserves_operator_work():
    provider = laser()
    activity, operator = claim(RESOURCE_ACTIVITY), claim(RESOURCE_OPERATOR)
    provider._LaserSyncSubsystem__control_claims = {c.get_uuid(): c for c in (activity, operator)}
    done = Handle()
    provider._LaserSyncSubsystem__on_control_release(activity, b"Admission rolled back", done)
    assert done.result == OP_OK
    assert provider._LaserSyncSubsystem__setter_queue.empty()
    assert provider._LaserSyncSubsystem__control_used == set()


def test_unused_laser_activity_stop_does_not_disable_existing_output():
    provider = laser()
    activity = claim(RESOURCE_ACTIVITY)
    done = Handle(Context(claims=(activity,)))
    provider._LaserSyncSubsystem__stop_handle = done
    provider._LaserSyncSubsystem__stop_setup_pending = True
    provider._LaserSyncSubsystem__execute_exp_stop_setters()
    assert provider._LaserSyncSubsystem__stop_without_output
    assert not provider._LaserSyncSubsystem__stop_setup_pending
    assert done.error is None  # No sync provider exists: a physical stop would fail.


def laser_with_pending_startup(stage):
    provider = laser()
    ExperimentClient.__init__(provider, "exposure", "Laser Sync", provider._LaserSyncSubsystem__logger)
    activity = claim(RESOURCE_ACTIVITY)
    provider._LaserSyncSubsystem__control_claims[activity.get_uuid()] = activity
    original = Handle(Context(claims=(activity,)))
    attribute = "_ExperimentClient__" + stage + "_handle"
    pending = _LifecycleHandle(provider, attribute, original)
    setattr(provider, attribute, pending)
    setattr(provider, "_LaserSyncSubsystem__" + stage + "_handle", pending)
    provider._LaserSyncSubsystem__set_diagnostic_phase = lambda _phase: None
    provider._LaserSyncSubsystem__watchdog_alarm_context = None
    provider._LaserSyncSubsystem__target_phase = 10.0
    provider._LaserSyncSubsystem__initial_phase = 0.0
    return provider, activity, original


@pytest.mark.parametrize("stage,job", [("preinit", "exp_preinit"), ("start", "exp_start")])
def test_stopping_queued_laser_startup_retires_lifecycle_without_starting_hardware(stage, job):
    provider, activity, original = laser_with_pending_startup(stage)
    provider._LaserSyncSubsystem__enqueue_setter_job(job)
    stop = Handle(Context(claims=(activity,)))

    provider._on_stop(stop)

    assert original.error is None  # Retirement belongs to the setter queue.
    provider._LaserSyncSubsystem__setter_worker_thread(Steps(3))
    assert original.error == b"Laser startup was interrupted by stop."
    assert getattr(provider, "_ExperimentClient__" + stage + "_handle") is None
    assert provider._LaserSyncSubsystem__stop_without_output
    assert not provider._LaserSyncSubsystem__stop_setup_pending
    # No hardware provider exists: detaching queued startup must skip its work.


def test_cancelled_stop_still_retires_detached_laser_startup():
    provider, activity, original = laser_with_pending_startup("preinit")
    stop = Handle(Context(claims=(activity,)))
    provider._on_stop(stop)
    stop.context.cancelled = True
    provider._LaserSyncSubsystem__discard_cancelled_handles()

    provider._LaserSyncSubsystem__setter_worker_thread(Steps(2))

    assert original.error == b"Laser startup was interrupted by stop."
    assert provider._ExperimentClient__preinit_handle is None
    assert stop.error is not None


def test_laser_stop_waits_for_inflight_startup_setter_before_retiring_context():
    provider, activity, original = laser_with_pending_startup("start")
    entered, leave = threading.Event(), threading.Event()
    effects = []

    def phase_setter(value):
        if value == 10.0:
            entered.set()
            assert leave.wait(3.0)
            # Stop was accepted, but the physical call has not drained yet.
            assert original.error is None
        effects.append(("phase", value))
        return True, b"applied"

    provider._LaserSyncSubsystem__sync = SimpleNamespace(
        set_target_phase=phase_setter,
        set_current_phase=lambda value: (effects.append(("current", value)) or True, b"applied"),
        set_laser_on=lambda value: (effects.append(("laser", value)) or True, b"applied"),
    )
    provider._LaserSyncSubsystem__enqueue_setter_job("exp_start")
    worker = threading.Thread(target=provider._LaserSyncSubsystem__setter_worker_thread, args=(Steps(3),), daemon=True)
    worker.start()
    try:
        assert entered.wait(2.0)
        provider._on_stop(Handle(Context(claims=(activity,))))
        assert original.error is None
        assert provider._ExperimentClient__start_handle is not None
        leave.set()
        worker.join(2.0)
        assert not worker.is_alive()
    finally:
        leave.set()
        worker.join(2.0)

    assert original.error == b"Laser startup was interrupted by stop."
    assert provider._ExperimentClient__start_handle is None
    assert effects == [("phase", 10.0), ("laser", False), ("phase", 0.0), ("current", 0.0)]
    assert not provider._LaserSyncSubsystem__stop_setup_pending


def test_laser_activity_that_touched_hardware_still_cleans_up_with_operator_present():
    provider = laser()
    activity, operator = claim(RESOURCE_ACTIVITY), claim(RESOURCE_OPERATOR)
    provider._LaserSyncSubsystem__control_claims = {c.get_uuid(): c for c in (activity, operator)}
    assert provider._LaserSyncSubsystem__provider_set(
        Handle(Context(claims=(activity,))), "Configure", lambda _value: (True, b"OK"), 2)[0]
    assert activity.get_uuid() in provider._LaserSyncSubsystem__control_used
    done = Handle()
    provider._LaserSyncSubsystem__on_control_release(activity, b"Run ended", done)
    assert done.result is None
    assert provider._LaserSyncSubsystem__setter_queue.get_nowait()[0] == "control_cleanup"
    assert provider._LaserSyncSubsystem__control_used == set()


def target_for_activity():
    provider = object.__new__(TargetController)
    provider._TargetController__control_lock = threading.RLock()
    provider._TargetController__control_used = set()
    provider._TargetController__control_cleanup_queue = queue.Queue()
    activity, operator = claim(RESOURCE_ACTIVITY), claim(RESOURCE_OPERATOR)
    provider._TargetController__control_claims = {c.get_uuid(): c for c in (activity, operator)}
    return provider, activity, operator


def test_unused_target_activity_stop_and_release_leave_operator_motion_alone():
    provider, activity, _operator = target_for_activity()
    provider._on_stop(Handle(Context(claims=(activity,))))
    assert provider._TargetController__stop_without_motion
    done = Handle()
    provider._TargetController__on_control_release(activity, b"Can begin rejected", done)
    assert done.result == OP_OK
    assert provider._TargetController__control_cleanup_queue.empty()


def test_started_target_activity_still_stops_even_with_surviving_operator():
    provider, activity, _operator = target_for_activity()
    moves = []
    provider._TargetController__motion_controller = SimpleNamespace(continue_move=lambda: moves.append(True))
    provider._on_preinit(Handle(Context(claims=(activity,))))
    assert moves == [True]
    assert activity.get_uuid() in provider._TargetController__control_used
    done = Handle()
    provider._TargetController__on_control_release(activity, b"Run ended", done)
    assert done.result is None
    assert provider._TargetController__control_cleanup_queue.get_nowait() == (done, True)
    assert not provider._TargetController__control_used
