import json
import threading
import time
import uuid
from types import SimpleNamespace

import pytest
import segment_bytes

from ipi_ecs.core.completion import Completion
from ipi_ecs.dds.magics import EVENT_OK, EVENT_PENDING, EVENT_REJ
from chamber_ctl.subsystems import uuids
from chamber_ctl.subsystems.exposure_source import ExposureSource


def completed(value=None):
    result = Completion()
    result.call(value)
    return result.get_handle()


class Event:
    def __init__(self, result=b"OK", pending=False):
        self.result = result
        self.state = EVENT_PENDING if pending else EVENT_OK
        self.cancelled = threading.Event()

    def is_in_progress(self): return self.state == EVENT_PENDING
    def get_state(self, _target): return self.state
    def get_result(self, _target): return self.result
    def cancel(self, _reason): self.cancelled.set()


def wait(task, *, error=None):
    done = threading.Event()
    task.after().then(lambda _task: done.set())
    assert done.wait(3), task.name
    if error:
        assert task.get_event_state() == EVENT_REJ
        assert error in task.get_reason().decode()
    else:
        assert task.get_event_state() == EVENT_OK, task.get_reason()


class Fixture:
    def __init__(self):
        self.commands = []
        self.sessions = []
        self.acquisition = {}
        self.sample_ready = True
        self.hold_start = False
        self.start_event = None
        self.started = threading.Event()
        self.state = {"state": "off", "session_id": None, "laser_on": False,
                      "laser_status_fresh": True, "device_claims_held": False,
                      "phase_at_blocked": True, "beam_permitted": False}
        fixture = self

        class Session:
            def __init__(self, handle, identities, **kwargs):
                assert handle is fixture.handle
                assert identities == [(uuids.UUID_SOURCE_CONTROLLER, b"control")]
                assert kwargs["mode"] == b"activity"
                self.state = "new"
                self.release = Completion()
                self.delay_release = False
                fixture.sessions.append(self)

            def acquire(self):
                self.state = "active"
                return completed(self)

            def is_active(self): return self.state == "active"
            def get_state(self): return self.state

            def call(self, name, payload, target):
                assert target == [uuids.UUID_SOURCE_CONTROLLER]
                assert self.is_active()
                body = json.loads(payload)
                fixture.commands.append((name, body))
                if name == b"source_on":
                    fixture.state.update(state="ready", session_id=str(uuid.uuid4()), laser_on=True,
                                         device_claims_held=True, phase_at_blocked=True, beam_permitted=False)
                    result = json.dumps({"session_id": fixture.state["session_id"]}).encode()
                    fixture.start_event = Event(result, pending=fixture.hold_start)
                    fixture.started.set()
                    return fixture.start_event
                if name == b"source_monitor":
                    assert fixture.state["phase_at_blocked"] and not fixture.state["beam_permitted"]
                elif name == b"source_permit":
                    assert body["session_id"] == fixture.state["session_id"]
                    fixture.state.update(state="transmitting" if body["allowed"] else "ready",
                        run_id=body["run_id"], beam_permitted=body["allowed"],
                        phase_at_blocked=not body["allowed"], phase_at_commanded=True)
                elif name == b"source_off":
                    fixture.state.update(state="off", laser_on=False, device_claims_held=False,
                                         beam_permitted=False, phase_at_blocked=True)
                return Event()

            def close(self):
                if not self.delay_release:
                    self.state = "released"
                    self.release.call(self)
                return self.release.get_handle()

            def reconcile(self):
                self.state = "released"
                return completed(self)

        self.handle = SimpleNamespace(add_event_provider=lambda name: name, get_kv=self.get)
        self.source = ExposureSource(lambda: self.handle, session_factory=Session)

    def run(self):
        run_id = uuid.uuid4()
        self.acquisition = {"state": "running", "run_id": str(run_id), "capture_connected": True,
                            "session_id": str(uuid.uuid4()), "source_kind": "test_capture", "source_id": "selected"}
        return SimpleNamespace(get_uuid=lambda: run_id,
            get_settings=lambda: SimpleNamespace(get_chopper_frequency_hz=lambda: 192.0))

    def get(self, target, key):
        if target == uuids.UUID_SOURCE_CONTROLLER:
            assert key == b"status"
            return completed(json.dumps(self.state).encode())
        if target == uuids.UUID_SAMPLE_MOTION_CONTROLLER:
            assert key == b"exp_state"
            return completed(segment_bytes.encode([bytes([int(self.sample_ready)]), b"Sample moved"]))
        assert (target, key) == (uuids.UUID_EUV_ACQUISITION_CONTROLLER, b"acquisition_status")
        return completed(json.dumps(self.acquisition).encode())

    def close(self):
        if self.start_event is not None:
            self.start_event.state = EVENT_REJ if self.start_event.cancelled.is_set() else EVENT_OK
        for session in self.sessions:
            session.delay_release = False
            session.release.call(session)
        wait(self.source.close())
        self.source._worker.join(1)
        self.source._heartbeat.join(1)


@pytest.fixture
def source_fixture():
    fixture = Fixture()
    try:
        yield fixture
    finally:
        fixture.close()


def test_manual_run_owns_source_until_off_and_release_confirmed(source_fixture):
    f = source_fixture
    run = f.run()
    wait(f.source.prepare(run))
    assert f.state["phase_at_blocked"]
    wait(f.source.start(run))
    monitor = next(body for name, body in f.commands if name == b"source_monitor")
    assert monitor["capture_session_id"] == f.acquisition["session_id"]
    assert monitor["source_kind"] == "test_capture" and monitor["source_id"] == "selected"
    wait(f.source.before_stop(run))
    assert f.state["phase_at_blocked"] and f.state["laser_on"]
    f.sessions[0].delay_release = True
    cleanup = f.source.cleanup(run)
    deadline = time.monotonic() + 2
    while f.state["state"] != "off" and time.monotonic() < deadline:
        time.sleep(0.005)
    assert f.state["state"] == "off" and cleanup.is_in_progress()
    f.sessions[0].state = "released"
    f.sessions[0].release.call(f.sessions[0])
    wait(cleanup)
    assert f.source._session is None


def test_batch_keeps_one_warm_source_session_between_distinct_runs(source_fixture):
    f = source_fixture
    owner = uuid.uuid4()
    wait(f.source.acquire_automation(owner))
    assert not f.commands, "Reserving batch ownership must not turn on the source"
    ids = []
    for _ in range(2):
        run = f.run()
        ids.append(str(run.get_uuid()))
        wait(f.source.prepare(run))
        wait(f.source.start(run))
        wait(f.source.before_stop(run))
        wait(f.source.cleanup(run))
        assert f.state["phase_at_blocked"] and f.state["laser_on"]
        assert f.sessions[0].is_active()
    assert [name for name, _ in f.commands].count(b"source_on") == 1
    bindings = [body for name, body in f.commands if name == b"source_monitor"]
    assert [body["run_id"] for body in bindings] == ids
    assert len({body["session_id"] for body in bindings}) == 1
    wait(f.source.release_automation(owner))
    assert f.state["state"] == "off" and f.source._session is None


@pytest.mark.parametrize("fault", ["sample", "capture_run", "capture_session"])
def test_no_permit_before_sample_and_current_capture_are_ready(source_fixture, fault):
    f = source_fixture
    run = f.run()
    wait(f.source.prepare(run))
    if fault == "sample":
        f.sample_ready = False
    elif fault == "capture_run":
        f.acquisition["run_id"] = str(uuid.uuid4())
    else:
        f.acquisition["session_id"] = None
    wait(f.source.start(run), error="Sample is not ready" if fault == "sample" else "not armed")
    assert all(name != b"source_permit" for name, _ in f.commands)
    wait(f.source.cleanup(run))


def test_cancelled_start_drains_before_cleanup_and_cannot_open_a_later_run(source_fixture):
    f = source_fixture
    first = f.run()
    f.hold_start = True
    start = f.source.prepare(first)
    assert f.started.wait(1)
    start.cancel()
    assert f.start_event.cancelled.wait(1)
    cleanup = f.source.cleanup(first)
    assert start.is_in_progress() and cleanup.is_in_progress()
    assert [name for name, _ in f.commands] == [b"source_on"]
    f.start_event.state = EVENT_OK  # Late success must not proceed after cancellation.
    wait(start, error="cancelled")
    wait(cleanup)
    assert f.state["state"] == "off" and f.source._session is None
    f.hold_start = False
    second = f.run()
    wait(f.source.prepare(second))
    wait(f.source.start(second))
    grants = [body for name, body in f.commands if name == b"source_permit" and body["allowed"]]
    assert all(body["run_id"] == str(second.get_uuid()) for body in grants)


def test_sample_motion_during_run_stops_permission_renewal_and_reports_failure(source_fixture):
    f = source_fixture
    run = f.run()
    wait(f.source.prepare(run))
    wait(f.source.start(run))
    f.sample_ready = False
    deadline = time.monotonic() + 2
    while f.source.continue_run(run)[0] and time.monotonic() < deadline:
        time.sleep(0.01)
    healthy, reason = f.source.continue_run(run)
    assert not healthy and "Sample is not ready" in reason
    assert f.source._permit_run is None


def test_old_run_cleanup_cannot_withdraw_new_run_permission(source_fixture):
    f = source_fixture
    first = f.run()
    wait(f.source.prepare(first))
    wait(f.source.cleanup(first))
    second = f.run()
    wait(f.source.prepare(second))
    wait(f.source.start(second))
    commands = len(f.commands)
    wait(f.source.cleanup(first), error="earlier exposure run")
    assert len(f.commands) == commands
    assert f.source._permit_run == str(second.get_uuid()) and f.state["beam_permitted"]


@pytest.mark.parametrize("condition", ["disabled", "unhomed", "moving"])
def test_sample_lifecycle_readiness_requires_stationary_homed_enabled_stage(condition):
    from chamber_ctl.subsystems.sample_motion import SampleMotionSubsystem, STATE_IDLE, STATE_MOVING
    sample = object.__new__(SampleMotionSubsystem)
    values = dict(preinit_handle=None, start_handle=None, stop_handle=None, exp_active=True,
                  exp_selected_slot=0, stage=SimpleNamespace(
                      is_enabled=lambda: condition != "disabled",
                      is_linear_homed=lambda: condition != "unhomed",
                      get_state=lambda: STATE_MOVING if condition == "moving" else STATE_IDLE))
    for name, value in values.items():
        setattr(sample, "_SampleMotionSubsystem__" + name, value)
    sample._SampleMotionSubsystem__resolve_current_slot = lambda: 0
    assert not sample._on_continue_state()[0]
