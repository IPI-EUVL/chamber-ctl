"""Source GUI client lifecycle tests using actual retained ECS completions."""
import json
from types import SimpleNamespace
import uuid

import pytest

from ipi_ecs.core.completion import Completion
from ipi_ecs.dds.magics import EVENT_OK, EVENT_PENDING, EVENT_REJ
from chamber_ctl.interfaces.source_controller_interface import SourceControlInterface
from chamber_ctl.subsystems import uuids
from chamber_ctl.subsystems.laser import LaserSyncStatus
from chamber_ctl.subsystems.target_controller import TargetMotionControllerState


def done(value=None):
    completion = Completion()
    completion.call(value)
    return completion


class Event:
    def __init__(self, owner, name, payload, scope):
        self.owner, self.name, self.payload, self.scope = owner, name, payload, scope
        self.result = None
        self.state = EVENT_PENDING
        self.completion = Completion()
        self.cancellation = Completion()
        self.cancelled = 0

    def after(self): return self.completion
    def get_state(self, target): return self.state
    def get_result(self, target): return self.result
    def is_in_progress(self): return self.state == EVENT_PENDING
    def succeed(self, value=b"OK"):
        self.state, self.result = EVENT_OK, value
        self.completion.call(self)
    def fail(self, reason=b"Rejected"):
        self.state, self.result = EVENT_REJ, reason
        self.completion.call(self)
    def cancel(self, reason):
        self.cancelled += 1
        if self.owner.auto_cancel:
            self.finish_cancel()
        return self.cancellation
    def finish_cancel(self):
        self.fail(b"Cancelled")
        self.cancellation.call(self)


class Scope:
    def __init__(self, owner, mode):
        self.owner, self.mode = owner, mode
        self.state = "new"
        self.acquired = Completion()
        self.released = None
        self.release_calls = []
        self.reconciliations = 0

    def get_state(self): return self.state
    def is_active(self): return self.state == "active" and self.owner.connected
    def acquire(self):
        self.state = "acquiring"
        if self.owner.auto_acquire:
            self.finish_acquire()
        return self.acquired
    def finish_acquire(self):
        self.state = "active"
        self.acquired.call(self)
    def call(self, provider, payload, target):
        if self.state == "new":
            self.acquire()
        event = Event(self.owner, provider, json.loads(payload), self)
        self.owner.events.append(event)
        return event
    def release(self, reason=b""):
        self.release_calls.append(reason)
        if self.released is None:
            self.released = Completion()
            self.state = "releasing"
            if self.owner.auto_release:
                self.finish_release()
        return self.released
    def finish_release(self, error=None):
        if self.released is None:
            self.released = Completion()
        self.state = "failed" if error else "released"
        if error:
            self.released.throw(reason=error)
        else:
            self.released.call(self)
        self.acquired.throw(reason=b"Acquisition cancelled")
    def reconcile(self):
        self.reconciliations += 1
        result = Completion()
        if self.owner.reconciled:
            self.state = "released"
            result.call(self)
        else:
            result.throw(reason=b"Previous claims remain in cleanup_failed")
        return result


class Remote:
    def on_new_data_received(self, callback): self.callback = callback
    def publish(self, value): self.callback(value)


class Subsystem:
    def __init__(self): self.remotes = {}
    def add_event_provider(self, name): return name.decode()
    def add_remote_kv(self, provider, descriptor):
        remote = Remote()
        self.remotes[provider, descriptor.get_key()] = remote
        return remote


class DDS:
    def __init__(self):
        self.connected = True
        self.closed = False
        self.listeners = []
        self.subsystem = Subsystem()
        self.events, self.scopes = [], []
        self.auto_acquire = self.auto_release = self.auto_cancel = True
        self.reconciled = False
    def is_ready(self): return self.connected
    def when_ready(self): return done()
    def add_connection_epoch_listener(self, callback, replay_current=True):
        self.listeners.append(callback)
        if replay_current:
            callback(SimpleNamespace(ready=self.connected))
        return lambda: self.listeners.remove(callback)
    def register_subsystem(self, *args, **kwargs): return self.subsystem
    def scope(self, handle, resources, mode, purpose):
        assert resources == [(uuids.UUID_SOURCE_CONTROLLER, b"control")]
        scope = Scope(self, mode)
        self.scopes.append(scope)
        return scope
    def connection(self, ready):
        self.connected = ready
        for callback in list(self.listeners):
            callback(SimpleNamespace(ready=ready))
    def close(self): self.closed = True


class Harness:
    def __init__(self):
        self.now = 10.0
        self.dds = DDS()
        self.ui = SourceControlInterface(client_factory=lambda *a, **k: self.dds,
            session_factory=self.dds.scope, clock=lambda: self.now, start_worker=False)
        self.pump()
        self.source(state="off", session_id=None, run_id=None)

    def pump(self, count=3):
        for _ in range(count): self.ui.process_once()
    def source(self, **changes):
        value = dict(state="ready", session_id=self.ui.snapshot()["session_id"],
                     run_id=self.ui.snapshot()["run_id"], phase_at_blocked=True, beam_permitted=False)
        value.update(changes)
        self.dds.subsystem.remotes[uuids.UUID_SOURCE_CONTROLLER, b"status"].publish(json.dumps(value).encode())
        self.pump()
    def advance(self, seconds): self.now += seconds
    def last(self, name): return next(event for event in reversed(self.dds.events) if event.name == name)
    def started(self):
        result = self.ui.start()
        self.pump()
        session_id = str(uuid.uuid4())
        self.last("source_on").succeed(json.dumps({"session_id": session_id}).encode())
        self.pump()
        self.advance(.01)
        self.source(session_id=session_id)
        return result
    def allowed(self):
        result = self.ui.allow_transmission()
        self.pump()
        self.last("source_permit").succeed(b"Beam permission updated.")
        self.pump()
        self.advance(.01)
        self.source(state="transmitting", phase_at_blocked=False, beam_permitted=True)
        return result


class Outcome:
    def __init__(self, completion):
        self.values, self.errors = [], []
        completion.then(lambda value: self.values.append(value)).catch(
            lambda **kwargs: self.errors.append(kwargs["reason"]))


def test_start_owns_source_activity_and_finishes_blocked():
    h = Harness()
    result = Outcome(h.started())
    assert result.values and not result.errors
    assert h.dds.scopes[0].mode == b"activity"
    assert h.last("source_on").payload == {}
    state = h.ui.snapshot()
    assert state["owned"] and not state["permitted"]
    assert state["session_id"] and state["run_id"] is None


@pytest.mark.parametrize("method,kind", [("start", "start"), ("allow_transmission", "allow"),
                                         ("block", "block"), ("stop", "stop")])
def test_request_reports_queued_action_immediately_before_worker_admission(method, kind):
    h = Harness()
    h.ui._error = "Previous request failed"
    getattr(h.ui, method)()
    snapshot = h.ui.snapshot()
    assert snapshot["busy"] == kind
    assert "requested" in snapshot["status"]
    assert snapshot["error"] is None


def test_failed_start_and_failed_cleanup_preserve_both_causes_until_reconciliation():
    h = Harness()
    h.dds.auto_release = False
    result = Outcome(h.ui.start())
    h.pump()
    h.last("source_on").fail(b"Target profile stopped before startup completed")
    h.pump()
    h.last("source_off").succeed()
    h.pump()
    h.dds.scopes[0].finish_release(b"cleanup_failed")
    h.pump()
    assert result.errors and b"Target profile stopped" in result.errors[0] and b"cleanup_failed" in result.errors[0]
    assert h.ui.snapshot()["owned"] and h.ui.snapshot()["busy"] is None
    assert "Target profile stopped" in h.ui.snapshot()["error"]
    h.dds.auto_release = True
    h.dds.reconciled = True
    assert Outcome(h.started()).values


def test_failed_admission_cleans_scope_without_source_commands_and_allows_explicit_retry():
    h = Harness()
    h.dds.auto_acquire = False
    result = Outcome(h.ui.start())
    h.pump()
    scope = h.dds.scopes[0]
    scope.state = "failed"
    scope.acquired.throw(reason=b"Another activity owns source control")
    h.pump()
    assert not h.dds.events and not h.ui.snapshot()["owned"]
    assert result.errors == [b"Another activity owns source control"]
    h.dds.auto_acquire = True
    assert Outcome(h.started()).values


def test_permits_renew_only_from_tick_and_never_rearm_after_gui_stall():
    h = Harness()
    h.started()
    h.allowed()
    h.advance(.5)
    h.pump()
    assert len(h.dds.events) == 2  # Worker alone does not keep the permit alive.
    h.ui.tick()
    h.pump()
    assert len(h.dds.events) == 3
    h.last("source_permit").succeed()
    h.pump()
    h.advance(1.1)
    h.source(state="ready", run_id=None)
    h.ui.tick()
    h.pump()
    assert not h.ui.snapshot()["permitted"]
    count = len(h.dds.events)
    h.advance(.5)
    h.ui.tick()
    h.pump()
    assert len(h.dds.events) == count
    assert "explicitly" in h.ui.snapshot()["error"]


def test_expired_run_in_fresh_status_stops_refresh_without_waiting_for_rejection():
    h = Harness()
    h.started()
    h.allowed()
    h.advance(.2)
    h.source(state="blocking", run_id=None)
    h.ui.tick()
    h.pump()
    assert not h.ui.snapshot()["permitted"]
    assert len(h.dds.events) == 2


def test_queued_tick_cannot_send_after_responsive_gui_interval_has_expired():
    h = Harness()
    h.started()
    h.allowed()
    h.advance(.5)
    h.ui.tick()
    h.advance(2)
    h.pump()
    assert len(h.dds.events) == 2


def test_start_rejection_rolls_back_owned_activity():
    h = Harness()
    result = Outcome(h.ui.start())
    h.pump()
    h.last("source_on").fail(b"Target unavailable")
    h.pump()
    assert h.last("source_off")
    h.last("source_off").succeed(b"Source off")
    h.pump()
    assert result.errors == [b"Target unavailable"]
    assert h.dds.scopes[0].release_calls
    assert not h.ui.snapshot()["owned"]
    assert h.ui.snapshot()["busy"] is None
    assert h.ui.snapshot()["error"] == "Target unavailable"
    assert "Target unavailable" in h.ui.snapshot()["status"]
    assert Outcome(h.started()).values
    assert h.ui.snapshot()["error"] is None


@pytest.mark.parametrize("detail", [None, "Waiting for the chopper to reach its configured frequency."])
def test_start_timeout_retains_stage_reason_and_waits_for_cancel_drain(detail):
    h = Harness()
    h.dds.auto_cancel = False
    result = Outcome(h.ui.start())
    h.pump()
    on = h.last("source_on")
    h.source(state="starting", startup_stage="wait_ready", startup_detail=detail)
    h.advance(h.ui.START_TIMEOUT + .1)
    h.pump()
    assert on.cancelled == 1
    h.last("source_off").succeed()
    h.pump()
    assert not h.dds.scopes[0].release_calls and not result.errors
    on.finish_cancel()
    h.pump()
    expected = detail or "wait_ready"
    assert result.errors and expected.encode() in result.errors[0]
    assert expected in h.ui.snapshot()["error"]
    assert h.ui.snapshot()["busy"] is None and not h.ui.snapshot()["owned"]


def test_connection_binding_exception_keeps_worker_usable_for_explicit_retry():
    h = Harness()
    h.ui._subsystem = None
    register = h.dds.register_subsystem
    h.dds.register_subsystem = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("registration unavailable"))
    h.dds.connection(True)
    h.pump()
    assert "registration unavailable" in h.ui.snapshot()["error"]
    h.dds.register_subsystem = register
    assert Outcome(h.started()).values


def test_disconnect_cleanup_exception_completes_pending_start_and_keeps_retry_available():
    h = Harness()
    result = Outcome(h.ui.start())
    h.pump()
    scope = h.dds.scopes[0]
    release = scope.release
    scope.release = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("release unavailable"))
    h.dds.connection(False)
    h.pump()
    assert result.errors
    assert h.ui.snapshot()["busy"] is None
    assert "release unavailable" in h.ui.snapshot()["error"]
    scope.release = release
    scope.state = "invalid"
    h.dds.reconciled = True
    h.dds.connection(True)
    h.pump()
    assert Outcome(h.started()).values


def test_completed_event_with_unreadable_result_fails_instead_of_hanging_start():
    h = Harness()
    result = Outcome(h.ui.start())
    h.pump()
    on = h.last("source_on")
    on.get_result = lambda *_: (_ for _ in ()).throw(RuntimeError("result unavailable"))
    on.succeed()
    h.pump()
    h.last("source_off").succeed()
    h.pump()
    assert result.errors and b"result unavailable" in result.errors[0]
    assert not h.ui.snapshot()["owned"]


def test_notification_failure_does_not_kill_pending_operation_or_hide_reason():
    h = Harness()
    def failed_notification():
        raise RuntimeError("observer unavailable")
    h.ui._changed.call = failed_notification
    result = Outcome(h.started())
    assert result.values
    assert h.ui.snapshot()["busy"] is None
    assert "observer unavailable" in h.ui.snapshot()["error"]


def test_stop_preempts_start_and_waits_for_cancel_drain_before_releasing():
    h = Harness()
    h.dds.auto_cancel = h.dds.auto_release = False
    started = Outcome(h.ui.start())
    h.pump()
    on = h.last("source_on")
    stopped = Outcome(h.ui.stop())
    h.pump()
    assert on.cancelled == 1
    assert started.errors
    off = h.last("source_off")
    assert off.payload == {}  # Startup has not returned its session ID yet.
    off.succeed(b"OFF")
    h.pump()
    assert not h.dds.scopes[0].release_calls
    assert not stopped.values
    on.finish_cancel()
    h.pump()
    assert h.dds.scopes[0].release_calls
    assert h.ui.snapshot()["owned"]
    h.dds.scopes[0].finish_release()
    h.pump()
    assert stopped.values and not h.ui.snapshot()["owned"]


def test_stop_during_admission_cancels_acquisition_without_sending_on_or_off():
    h = Harness()
    h.dds.auto_acquire = h.dds.auto_release = False
    started = Outcome(h.ui.start())
    h.pump()
    stopped = Outcome(h.ui.stop())
    h.pump()
    assert started.errors and not h.dds.events
    scope = h.dds.scopes[0]
    assert scope.release_calls
    scope.finish_release()
    h.pump()
    assert stopped.values
    scope.finish_acquire()  # Late stale admission callback cannot dispatch ON.
    h.pump()
    assert not h.dds.events


def test_operator_block_is_scoped_and_close_does_not_stop_another_owner():
    h = Harness()
    session_id, run_id = str(uuid.uuid4()), str(uuid.uuid4())
    h.source(state="transmitting", session_id=session_id, run_id=run_id,
             phase_at_blocked=False, beam_permitted=True)
    result = Outcome(h.ui.block())
    h.pump()
    event = h.last("source_permit")
    assert event.scope.mode == b"operator"
    assert event.payload == dict(session_id=session_id, run_id=run_id, allowed=False)
    event.succeed()
    h.pump()
    assert not result.values  # Acceptance is not confirmation of blocked phase.
    h.advance(.1)
    h.source(session_id=session_id, run_id=None)
    assert result.values and not h.ui.snapshot()["owned"]
    closed = Outcome(h.ui.close())
    h.pump()
    assert closed.values and h.dds.closed
    assert all(event.name != "source_off" for event in h.dds.events)


def test_operator_can_stop_other_owner_but_cannot_allow_transmission():
    h = Harness()
    session_id = str(uuid.uuid4())
    h.source(session_id=session_id)
    denied = Outcome(h.ui.allow_transmission())
    h.pump()
    assert denied.errors and not h.dds.events
    stopped = Outcome(h.ui.stop())
    h.pump()
    off = h.last("source_off")
    assert off.scope.mode == b"operator" and off.payload == {"session_id": session_id}
    off.succeed()
    h.pump()
    assert stopped.values


def test_owned_off_rejection_remains_visible_after_successful_claim_release():
    h = Harness()
    h.started()
    result = Outcome(h.ui.stop())
    h.pump()
    h.last("source_off").fail(b"OFF command was rejected")
    h.pump()
    assert result.errors == [b"OFF command was rejected"] and not result.values
    assert h.ui.snapshot()["busy"] is None and not h.ui.snapshot()["owned"]
    assert h.ui.snapshot()["error"] == "OFF command was rejected"
    assert "control released" in h.ui.snapshot()["status"]
    retried = Outcome(h.ui.stop())
    h.pump()
    h.last("source_off").succeed()
    h.pump()
    assert retried.values and h.ui.snapshot()["error"] is None


def test_close_owned_activity_waits_for_off_and_release_then_disconnects():
    h = Harness()
    h.started()
    h.dds.auto_release = False
    result = Outcome(h.ui.close())
    h.pump()
    assert not h.dds.closed and h.ui.snapshot()["owned"]
    h.last("source_off").succeed()
    h.pump()
    assert not result.values and not h.dds.closed
    h.dds.scopes[0].finish_release()
    h.pump()
    assert h.dds.closed and h.ui.snapshot()["closed"]
    assert result.values and not result.errors


def test_cleanup_failure_retains_scope_and_explicit_start_requires_reconciliation():
    h = Harness()
    h.started()
    h.dds.auto_release = False
    result = Outcome(h.ui.stop())
    h.pump()
    h.last("source_off").succeed()
    h.pump()
    h.dds.scopes[0].finish_release(b"cleanup_failed")
    h.pump()
    assert result.errors and h.ui.snapshot()["owned"]
    next_start = Outcome(h.ui.start())
    h.pump()
    assert next_start.errors and len(h.dds.scopes) == 1
    h.dds.reconciled = True
    h.ui.start()
    h.pump()
    assert len(h.dds.scopes) == 2
    assert h.dds.scopes[0].reconciliations == 2


def test_close_timeout_reports_unconfirmed_cleanup_without_waiting_for_start_timeout():
    h = Harness()
    h.dds.auto_cancel = h.dds.auto_release = False
    h.ui.start()
    h.pump()
    result = Outcome(h.ui.close())
    h.pump()
    assert h.last("source_on").cancelled
    h.advance(h.ui.STOP_TIMEOUT + .1)
    h.pump()
    assert result.errors and not result.values
    assert h.dds.closed and h.ui.snapshot()["closed"]
    assert "unconfirmed" in h.ui.snapshot()["status"]


def test_disconnect_makes_cached_telemetry_stale_and_never_rearms_after_reconnect():
    h = Harness()
    h.started()
    h.allowed()
    h.dds.connection(False)
    h.pump()
    state = h.ui.snapshot()
    assert not state["connected"] and not state["fresh"]["source"]
    assert not state["permitted"] and state["source"] is not None
    count = len(h.dds.events)
    h.dds.connection(True)
    h.pump()
    h.ui.tick()
    h.pump()
    assert len(h.dds.events) == count
    assert not h.ui.snapshot()["permitted"]


def test_stale_ready_status_cannot_authorize_transmission_and_snapshot_is_detached():
    h = Harness()
    h.started()
    snapshot = h.ui.snapshot()
    snapshot["source"]["state"] = "changed externally"
    assert h.ui.snapshot()["source"]["state"] == "ready"
    h.advance(2.1)
    result = Outcome(h.ui.allow_transmission())
    h.pump()
    assert result.errors and len(h.dds.events) == 1


def test_telemetry_decoders_and_vacuum_worker_heartbeat_freshness():
    h = Harness()
    remotes = h.dds.subsystem.remotes
    remotes[uuids.UUID_LASER_CONTROLLER, b"status"].publish(LaserSyncStatus(True, False, True, False, 2, 2).encode())
    target = TargetMotionControllerState((1, 2), (3, 4), True, False, False, False, 0, 0, (0, 0))
    remotes[uuids.UUID_TARGET_CONTROLLER, b"status"].publish([target.encode(), b"unused"])
    remotes[uuids.UUID_EUV_ACQUISITION_CONTROLLER, b"acquisition_status"].publish(b'{"dose_rate_mj_cm2_s":1.2}')
    vacuum = remotes[uuids.UUID_VACUUM_CONTROLLER, b"state"]
    value = dict(heartbeat=dict(boot_id="boot-a", sequence=1), control=dict(pressure_mtorr=2.5))
    vacuum.publish(json.dumps(value).encode())
    h.pump()
    state = h.ui.snapshot()
    assert state["laser"].laser_on and state["target"].is_running
    assert state["acquisition"]["dose_rate_mj_cm2_s"] == 1.2
    assert not state["fresh"]["vacuum"]  # First heartbeat is only a baseline.
    value["heartbeat"]["sequence"] = 2
    vacuum.publish(json.dumps(value).encode())
    h.pump()
    assert h.ui.snapshot()["fresh"]["vacuum"]
    h.advance(3.1)
    vacuum.publish(json.dumps(value).encode())
    h.pump()
    assert not h.ui.snapshot()["fresh"]["vacuum"]
    value["heartbeat"]["sequence"] = 3
    vacuum.publish(json.dumps(value).encode())
    h.pump()
    assert h.ui.snapshot()["fresh"]["vacuum"]
    value["heartbeat"] = dict(boot_id="boot-b", sequence=0)
    vacuum.publish(json.dumps(value).encode())
    h.pump()
    h.advance(3.1)
    value["heartbeat"] = dict(boot_id="boot-a", sequence=99)
    vacuum.publish(json.dumps(value).encode())
    h.pump()
    assert not h.ui.snapshot()["fresh"]["vacuum"]


@pytest.mark.parametrize("failure_stage", ["off", "release", "connection_close"])
def test_close_synchronous_failure_is_terminal_and_reports_unconfirmed_cleanup(failure_stage):
    h = Harness()
    h.started()
    def fail(*args, **kwargs): raise RuntimeError("Injected cleanup failure")
    if failure_stage == "off":
        h.dds.scopes[0].call = fail
    elif failure_stage == "release":
        h.dds.scopes[0].release = fail
    else:
        h.dds.close = fail
    result = Outcome(h.ui.close())
    h.pump()
    if failure_stage != "off":
        h.last("source_off").succeed()
        h.pump()
    assert h.ui.snapshot()["closed"] and h.ui.snapshot()["busy"] is None
    assert result.errors and not result.values
    assert "unconfirmed" in h.ui.snapshot()["status"]
    assert "Injected cleanup failure" in h.ui.snapshot()["error"]


def test_start_dispatch_exception_still_requests_owned_cleanup():
    h = Harness()
    h.dds.auto_acquire = False
    result = Outcome(h.ui.start())
    h.pump()
    scope = h.dds.scopes[0]
    call = scope.call
    def fail_on(provider, *args, **kwargs):
        if provider == "source_on": raise RuntimeError("ON dispatch failed")
        return call(provider, *args, **kwargs)
    scope.call = fail_on
    scope.finish_acquire()
    h.pump()
    assert h.last("source_off") and not result.errors
    h.last("source_off").succeed()
    h.pump()
    assert result.errors and b"ON dispatch failed" in result.errors[0]
    assert scope.release_calls and not h.ui.snapshot()["owned"]


def test_vacuum_reordering_and_repeated_clear_cannot_replace_newer_fault():
    h = Harness()
    vacuum = h.dds.subsystem.remotes[uuids.UUID_VACUUM_CONTROLLER, b"state"]
    def publish(sequence, **changes):
        control = dict(alarm_active=False, alarms=[], faults=[], readings_valid=True, pressure_mtorr=2.0)
        control.update(changes)
        vacuum.publish(json.dumps(dict(heartbeat=dict(boot_id="a", sequence=sequence), control=control)).encode())
        h.pump()
    publish(1)
    publish(2, alarm_active=True, alarms=["High pressure"], pressure_mtorr=6.0)
    h.advance(.1)
    publish(1, pressure_mtorr=.1)
    publish(2, pressure_mtorr=.2)
    state = h.ui.snapshot()
    assert state["fresh"]["vacuum"]
    assert state["vacuum"]["control"]["alarm_active"]
    assert state["vacuum"]["control"]["pressure_mtorr"] == 6.0
    publish(2, faults=["Readback unavailable"], readings_valid=False)
    state = h.ui.snapshot()
    assert state["vacuum"]["control"]["faults"] == ["Readback unavailable"]
    assert state["vacuum"]["control"]["pressure_mtorr"] is None
    h.advance(3)
    publish(2)
    assert not h.ui.snapshot()["fresh"]["vacuum"]


def test_block_without_managed_run_does_not_claim_manually_open_phase_is_blocked():
    h = Harness()
    h.source(phase_at_blocked=False, run_id=None)
    result = Outcome(h.ui.block())
    h.pump()
    assert result.errors and not result.values
    assert not h.dds.events


def test_malformed_vacuum_heartbeat_cannot_crash_worker_or_appear_fresh():
    h = Harness()
    remote = h.dds.subsystem.remotes[uuids.UUID_VACUUM_CONTROLLER, b"state"]
    remote.publish(b'{"heartbeat":["invalid"],"control":{"pressure_mtorr":1}}')
    h.pump()
    assert not h.ui.snapshot()["fresh"]["vacuum"]
    assert Outcome(h.started()).values
