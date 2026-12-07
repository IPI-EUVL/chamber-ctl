"""Capture ownership and cancellation through the public Source panel client."""
import json
import threading
from types import SimpleNamespace
import uuid

import pytest
from ipi_ecs.core.completion import Completion
from ipi_ecs.dds.magics import EVENT_OK, EVENT_PENDING, EVENT_REJ
from chamber_ctl.data.calibration import SourceCalibrationBinding, SourceKey
from chamber_ctl.interfaces.source_capture_interface import SourceCaptureInterface
from chamber_ctl.subsystems import uuids


def complete(value=None):
    result = Completion()
    result.call(value)
    return result


class Outcome:
    def __init__(self, result):
        self.values, self.errors = [], []
        result.then(lambda value: self.values.append(value)).catch(
            lambda **kwargs: self.errors.append(kwargs["reason"]))


class Event:
    def __init__(self, owner, name, payload):
        self.owner, self.name, self.payload = owner, name, payload
        self.state, self.result = EVENT_PENDING, None
        self.completion, self.cancellation = Completion(), Completion()
        self.cancelled = False
    def after(self): return self.completion
    def get_state(self, target): return self.state
    def get_result(self, target): return self.result
    def succeed(self, value=b"OK"):
        self.state, self.result = EVENT_OK, value
        self.completion.call(self)
    def fail(self, reason=b"Rejected"):
        self.state, self.result = EVENT_REJ, reason
        self.completion.call(self)
    def cancel(self, reason):
        self.cancelled = True
        if self.owner.auto_cancel: self.finish_cancel()
        return self.cancellation
    def finish_cancel(self):
        self.fail(b"Cancelled")
        self.cancellation.call(self)


class Scope:
    def __init__(self, owner):
        self.owner, self.state = owner, "new"
        self.acquired, self.released = Completion(), None
        self.release_calls = 0
    def get_state(self): return self.state
    def is_active(self): return self.state == "active" and self.owner.connected
    def acquire(self):
        self.state = "acquiring"
        if self.owner.auto_acquire: self.finish_acquire()
        return self.acquired
    def finish_acquire(self, error=None):
        self.state = "failed" if error else "active"
        self.acquired.throw(reason=error) if error else self.acquired.call(self)
    def call(self, provider, payload, target):
        assert self.is_active()
        assert target == [uuids.UUID_EUV_ACQUISITION_CONTROLLER]
        event = Event(self.owner, provider, payload)
        self.owner.events.append(event)
        return event
    def release(self, reason=b""):
        self.release_calls += 1
        if self.released is None:
            self.state, self.released = "releasing", Completion()
            if self.owner.auto_release: self.finish_release()
        return self.released
    def finish_release(self, error=None):
        self.state = "failed" if error else "released"
        self.released.throw(reason=error) if error else self.released.call(self)
    def reconcile(self):
        result = Completion()
        if self.owner.reconciled:
            self.state = "released"
            result.call(self)
        else:
            result.throw(reason=b"cleanup_failed")
        return result


class Remote:
    def on_new_data_received(self, callback): self.callback = callback
    def publish(self, value): self.callback(json.dumps(value).encode())


class DDS:
    def __init__(self):
        self.connected, self.closed = True, False
        self.events, self.scopes, self.listeners, self.registrations = [], [], [], []
        self.remote = Remote()
        self.auto_acquire = self.auto_release = self.auto_cancel = True
        self.reconciled = False
    def is_ready(self): return self.connected
    def when_ready(self): return complete()
    def add_connection_epoch_listener(self, listener, replay_current=True):
        self.listeners.append(listener)
        if replay_current: listener(SimpleNamespace(ready=self.connected))
        return lambda: self.listeners.remove(listener)
    def register_subsystem(self, name, identity, temporary):
        self.registrations.append((name, identity, temporary))
        return self
    def add_event_provider(self, name): return name
    def add_remote_kv(self, provider, descriptor):
        assert provider == uuids.UUID_EUV_ACQUISITION_CONTROLLER
        assert descriptor.get_key() == b"acquisition_status"
        return self.remote
    def scope(self, handle, resources, mode, purpose):
        assert handle is self
        assert resources == [(uuids.UUID_EUV_ACQUISITION_CONTROLLER, b"control")]
        assert mode == b"activity"
        result = Scope(self)
        self.scopes.append(result)
        return result
    def connection(self, ready):
        self.connected = ready
        for callback in list(self.listeners): callback(SimpleNamespace(ready=ready))
    def close(self): self.closed = True


class Harness:
    def __init__(self, **kwargs):
        self.now, self.dds = 10.0, DDS()
        self.ui = SourceCaptureInterface(client_factory=lambda *a, **k: self.dds,
            session_factory=self.dds.scope, clock=lambda: self.now, start_worker=False, **kwargs)
        self.pump()
        self.status()
    def pump(self, count=4):
        for _ in range(count): self.ui.process_once()
    def status(self, **kwargs):
        value = dict(state="idle", capture_connected=True,
            configured_source_kind="simulated", configured_source_id="isolated",
            source_kind="simulated", source_id="isolated", session_id=None)
        value.update(kwargs)
        self.dds.remote.publish(value)
        self.pump()
    def start(self, calibration=None):
        result = self.ui.start(calibration)
        self.pump()
        session_id = str(uuid.uuid4())
        self.dds.events[-1].succeed(f"Started continuous acquisition diagnostic {session_id}.".encode())
        self.pump()
        self.status(state="diagnostic_running", session_id=session_id,
                    diagnostic_dose_calibrated=calibration is not None, dose_rate_mj_cm2_s=1.5)
        return result


def test_own_identity_and_activity_bound_to_existing_diagnostic_event():
    h = Harness()
    binding = SourceCalibrationBinding("simulated", "isolated", uuid.uuid4(), 2)
    result = Outcome(h.start(binding))
    assert result.values and not result.errors
    assert h.dds.registrations[0][0] == "__source_capture_gui"
    assert h.dds.registrations[0][2] is True
    event = h.dds.events[0]
    assert event.name == b"acquisition_test_start"
    assert json.loads(event.payload) == binding.to_dict()
    state = h.ui.snapshot()
    assert state["owned"] and state["running"] and not state["foreign_capture"]
    assert state["measurement"]["dose_rate_mj_cm2_s"] == 1.5


def test_measurements_require_own_exact_capture_session_and_source():
    h = Harness()
    other = str(uuid.uuid4())
    h.status(state="diagnostic_running", session_id=other, dose_rate_mj_cm2_s=4)
    assert h.ui.snapshot()["foreign_capture"] and h.ui.snapshot()["measurement"] is None
    h.start()
    own = h.ui.snapshot()["session_id"]
    h.status(state="diagnostic_running", session_id=other, dose_rate_mj_cm2_s=9)
    assert h.ui.snapshot()["measurement"] is None
    h.status(state="diagnostic_running", session_id=own, source_id="different")
    assert h.ui.snapshot()["measurement"] is None
    h.status(state="diagnostic_running", session_id=own, dose_rate_mj_cm2_s=2)
    snapshot = h.ui.snapshot()
    snapshot["measurement"]["dose_rate_mj_cm2_s"] = 99
    assert h.ui.snapshot()["measurement"]["dose_rate_mj_cm2_s"] == 2
    h.now += 2.1
    assert h.ui.snapshot()["measurement"] is None


def test_conflicting_activity_failure_never_stops_foreign_capture():
    h = Harness()
    h.dds.auto_acquire = False
    started = Outcome(h.ui.start())
    h.pump()
    h.dds.scopes[0].finish_acquire(b"Another activity owns acquisition")
    h.pump()
    assert started.errors and not h.dds.events
    assert "Another activity owns" in h.ui.snapshot()["error"]
    assert not h.ui.snapshot()["owned"]
    closed = Outcome(h.ui.close())
    h.pump()
    assert closed.values and not h.dds.events


def test_close_viewer_and_stop_without_scope_do_not_issue_commands():
    h = Harness()
    h.status(state="diagnostic_running", session_id=str(uuid.uuid4()))
    stopped = Outcome(h.ui.stop())
    h.pump()
    assert stopped.values and not h.dds.events and not h.dds.scopes
    closed = Outcome(h.ui.close())
    h.pump()
    assert closed.values and h.dds.closed and not h.dds.events


def test_close_pending_start_waits_cancel_then_owned_cleanup_before_disconnect():
    h = Harness()
    h.dds.auto_cancel = h.dds.auto_release = False
    started = Outcome(h.ui.start())
    h.pump()
    event = h.dds.events[0]
    closed = Outcome(h.ui.close())
    h.pump()
    assert event.cancelled and started.errors
    assert not h.dds.scopes[0].release_calls and not h.dds.closed
    event.finish_cancel()
    h.pump()
    assert h.dds.scopes[0].release_calls and not h.dds.closed
    h.dds.scopes[0].finish_release()
    h.pump()
    assert closed.values and h.dds.closed
    assert len(h.dds.events) == 1  # No fallback operator STOP.


def test_close_pending_admission_cannot_start_after_late_grant():
    h = Harness()
    h.dds.auto_acquire = h.dds.auto_release = False
    h.ui.start()
    h.pump()
    closed = Outcome(h.ui.close())
    h.pump()
    scope = h.dds.scopes[0]
    assert scope.release_calls and not h.dds.events
    scope.finish_release()
    h.pump()
    scope.finish_acquire()
    h.pump()
    assert closed.values and not h.dds.events


def test_stop_continuous_uses_own_scope_and_waits_release_barrier():
    h = Harness()
    h.start()
    h.dds.auto_release = False
    stopped = Outcome(h.ui.stop())
    h.pump()
    assert h.dds.events[-1].name == b"acquisition_test_stop"
    h.dds.events[-1].succeed()
    h.pump()
    assert h.ui.snapshot()["owned"] and not stopped.values
    h.dds.scopes[0].finish_release()
    h.pump()
    assert stopped.values and not h.ui.snapshot()["owned"]
    assert h.ui.snapshot()["measurement"] is None


def test_cleanup_failed_scope_is_retained_until_explicit_reconciliation():
    h = Harness()
    h.start()
    h.dds.auto_release = False
    stopped = Outcome(h.ui.stop())
    h.pump()
    h.dds.events[-1].succeed()
    h.pump()
    h.dds.scopes[0].finish_release(b"cleanup_failed")
    h.pump()
    assert stopped.errors and h.ui.snapshot()["owned"]
    restarted = Outcome(h.ui.start())
    h.pump()
    assert restarted.errors and len(h.dds.scopes) == 1
    h.dds.reconciled = True
    h.ui.start()
    h.pump()
    assert len(h.dds.scopes) == 2


def test_stale_or_changed_calibration_source_rejected_before_hardware_dispatch():
    h = Harness()
    binding = SourceCalibrationBinding("simulated", "other", uuid.uuid4(), 1)
    rejected = Outcome(h.ui.start(binding))
    h.pump()
    assert rejected.errors and not h.dds.events and not h.dds.scopes
    h.dds.auto_acquire = False
    started = Outcome(h.ui.start())
    h.pump()
    h.status(configured_source_id="changed")
    h.dds.scopes[0].finish_acquire()
    h.pump()
    assert started.errors and not h.dds.events
    h.now += 3
    rejected = Outcome(h.ui.start())
    h.pump()
    assert rejected.errors and len(h.dds.scopes) == 1


def test_second_start_rejection_does_not_cancel_first_pending_start():
    h = Harness()
    first = Outcome(h.ui.start())
    h.pump()
    second = Outcome(h.ui.start())
    h.pump()
    assert second.errors and not first.errors
    assert not h.dds.events[0].cancelled and len(h.dds.events) == 1


def test_one_shot_observes_only_new_session_and_releases_on_completion():
    h = Harness()
    old = str(uuid.uuid4())
    h.status(session_id=old)
    result = Outcome(h.ui.one_shot())
    h.pump()
    event = h.dds.events[-1]
    assert event.name == b"acquisition_test_one_shot"
    h.status(state="diagnostic_running", session_id=old)
    assert h.ui.snapshot()["measurement"] is None
    new = str(uuid.uuid4())
    h.status(state="diagnostic_running", session_id=new)
    assert h.ui.snapshot()["session_id"] == new
    event.succeed(b"One-shot diagnostic completed.")
    h.pump()
    assert result.values and not h.ui.snapshot()["owned"]
    assert len(h.dds.events) == 1  # Completed preview needs no redundant STOP.


def test_close_timeout_is_bounded_and_reports_unconfirmed_cleanup():
    h = Harness()
    h.dds.auto_cancel = h.dds.auto_release = False
    h.ui.start()
    h.pump()
    closed = Outcome(h.ui.close())
    h.pump()
    h.now += h.ui.STOP_TIMEOUT + .1
    h.pump()
    assert closed.errors and h.ui.snapshot()["closed"] and h.dds.closed
    assert "unconfirmed" in h.ui.snapshot()["status"]


def test_disconnect_invalidates_measurement_and_never_restarts_capture():
    h = Harness()
    h.start()
    h.dds.connection(False)
    h.pump()
    assert h.ui.snapshot()["measurement"] is None
    count = len(h.dds.events)
    h.dds.connection(True)
    h.pump()
    assert len(h.dds.events) == count and not h.ui.snapshot()["running"]


def test_bad_start_reply_cleans_owned_scope_instead_of_adopting_foreign_status():
    h = Harness()
    result = Outcome(h.ui.start())
    h.pump()
    h.dds.events[0].succeed(b"Started.")
    h.pump()
    assert result.errors and not h.ui.snapshot()["owned"]
    assert "did not identify" in h.ui.snapshot()["error"]


def test_calibration_options_load_without_gui_coupling_and_are_detached():
    finished = threading.Event()
    profile = SimpleNamespace(name="Photodiode", revision=3, profile_id=uuid.uuid4())
    class Repository:
        def __init__(self, path): assert path == "isolated-datasets"
        def list_all(self): return [profile]
        def close(self): finished.set()
    h = Harness(data_path="isolated-datasets", repository_factory=Repository)
    result = Outcome(h.ui.refresh_calibrations())
    assert finished.wait(1)
    # The repository is closed before its result is posted to the client.
    for _ in range(100):
        h.pump()
        if result.values: break
        threading.Event().wait(.001)
    assert result.values and not result.errors
    options = h.ui.snapshot()["calibration_options"]
    assert list(options.values()) == [(profile.profile_id, 3)]
    options.clear()
    assert h.ui.snapshot()["calibration_options"]


def test_calibration_loading_does_not_block_close_or_accept_late_results():
    entered, finish = threading.Event(), threading.Event()
    profile = SimpleNamespace(name="Photodiode", revision=1, profile_id=uuid.uuid4())
    class Repository:
        def __init__(self, path): assert path == "isolated-datasets"
        def list_all(self):
            entered.set()
            assert finish.wait(3)
            return [profile]
        def close(self): pass
    h = Harness(data_path="isolated-datasets", repository_factory=Repository)
    loaded = Outcome(h.ui.refresh_calibrations())
    assert entered.wait(1)
    closed = Outcome(h.ui.close())
    h.pump()
    assert closed.values and loaded.errors and h.dds.closed
    finish.set()
    h.pump()
    assert not h.ui.snapshot()["calibration_options"]


@pytest.mark.parametrize("stage", ["dispatch", "release", "close"])
def test_synchronous_cleanup_exception_cannot_leave_close_pending(stage):
    h = Harness()
    h.start()
    def fail(*args, **kwargs): raise RuntimeError("Injected cleanup failure")
    if stage == "dispatch": h.dds.scopes[0].call = fail
    elif stage == "release": h.dds.scopes[0].release = fail
    else: h.dds.close = fail
    closed = Outcome(h.ui.close())
    h.pump()
    if stage != "dispatch":
        h.dds.events[-1].succeed()
        h.pump()
    assert closed.errors and h.ui.snapshot()["closed"]
