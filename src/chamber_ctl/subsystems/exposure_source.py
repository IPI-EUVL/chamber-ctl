"""Source ownership and beam permissions for the exposure procedure.

The helper serializes lifecycle jobs; a separate, bounded heartbeat keeps only
the current run's permission alive. Neither thread constructs device drivers.
"""
from __future__ import annotations

import json
import queue
import threading
import time
import uuid
import segment_bytes

from ipi_ecs.core.completion import Completion
from ipi_ecs.dds.magics import EVENT_OK, EVENT_PENDING, EVENT_REJ, OP_OK
from ipi_ecs.dds.resource_session import ResourceSession

from chamber_ctl.subsystems import uuids


class _Task:
    def __init__(self, name, work):
        self.name, self.work = name, work
        self.cancelled = threading.Event()
        self.completed = Completion()
        self.state, self.reason = EVENT_PENDING, b""
        self.started = time.time()
        self.updated = self.started

    def check_active(self):
        self.updated = time.time()
        if self.cancelled.is_set():
            raise RuntimeError("Exposure source operation was cancelled.")

    def finish(self, error=None):
        self.state = EVENT_OK if error is None else EVENT_REJ
        self.reason = b"" if error is None else str(error).encode()
        self.updated = time.time()
        self.completed.call(self)

    def cancel(self, reason=b"Cancelled"):
        self.cancelled.set()
        return self.after()

    def abort(self): return self.cancel()
    def after(self): return self.completed.get_handle()
    def is_in_progress(self): return self.state == EVENT_PENDING
    def get_event_state(self): return self.state
    def get_reason(self): return self.reason
    def get_states(self): return {}
    def get_time_initiated(self): return self.started
    def get_last_update(self): return self.updated, None


class ExposureSource:
    def __init__(self, get_subsystem, *, session_factory=ResourceSession):
        self._get_subsystem = get_subsystem
        self._session_factory = session_factory
        self._session = None
        self._session_id = None
        self._frequency = None
        self._automation_owner = None
        self._providers = {}
        self._permit_lock = threading.RLock()
        self._permit_run = None
        self._run_id = None
        self._error = None
        self._queue = queue.Queue()
        self._closed = threading.Event()
        self._worker = threading.Thread(target=self._work, name="Exposure source lifecycle", daemon=True)
        self._heartbeat = threading.Thread(target=self._heartbeats, name="Exposure beam permission", daemon=True)
        self._worker.start()
        self._heartbeat.start()

    def _submit(self, name, work):
        task = _Task(name, work)
        if self._closed.is_set():
            task.finish(RuntimeError("Exposure source helper has closed."))
        else:
            self._queue.put(task)
        return task

    def _work(self):
        while not self._closed.is_set():
            try:
                task = self._queue.get(timeout=0.1)
            except queue.Empty:
                continue
            try:
                task.check_active()
                task.work(task)
            except Exception as exc:
                task.finish(exc)
            else:
                task.finish()

    @staticmethod
    def _await(operation, task, deadline, label):
        done, result, failure = threading.Event(), [], []
        operation.then(lambda value=None, **_kw: (result.append(value), done.set())).catch(
            lambda state=None, reason=b"Request failed": (failure.append(reason), done.set()))
        while not done.wait(0.02):
            task.check_active()
            if time.monotonic() >= deadline:
                raise TimeoutError(label + " timed out.")
        task.check_active()
        if failure:
            raise RuntimeError(label + ": " + bytes(failure[0]).decode(errors="replace"))
        return result[0]

    def _event(self, name, payload, task, *, timeout=30.0):
        if self._session is None:
            raise RuntimeError("Exposure does not own a source activity.")
        task.check_active()
        if name not in self._providers:
            self._providers[name] = self._get_subsystem().add_event_provider(name)
        operation = self._session.call(self._providers[name], json.dumps(payload).encode(),
                                       target=[uuids.UUID_SOURCE_CONTROLLER])
        deadline = time.monotonic() + timeout
        cancelling = False
        while operation.is_in_progress():
            task.updated = time.time()
            if task.cancelled.is_set() and not cancelling:
                operation.cancel(b"Exposure lifecycle cancelled.")
                cancelling = True
                deadline = min(deadline, time.monotonic() + 30.0)
            if time.monotonic() >= deadline:
                operation.cancel(b"Exposure source request timed out.")
                raise TimeoutError(name.decode() + " did not drain before its deadline.")
            time.sleep(0.02)
        task.check_active()
        if operation.get_state(uuids.UUID_SOURCE_CONTROLLER) != EVENT_OK:
            raise RuntimeError(name.decode() + ": " + str(operation.get_result(uuids.UUID_SOURCE_CONTROLLER)))
        return operation.get_result(uuids.UUID_SOURCE_CONTROLLER)

    def _read(self, provider, key, task, *, timeout=2.0):
        raw = self._await(self._get_subsystem().get_kv(provider, key), task,
                          time.monotonic() + timeout, key.decode())
        value = json.loads(bytes(raw) if isinstance(raw, list) else raw)
        if not isinstance(value, dict):
            raise RuntimeError(key.decode() + " must contain a JSON object.")
        return value

    def _state(self, task, *, timeout=2.0):
        return self._read(uuids.UUID_SOURCE_CONTROLLER, b"status", task, timeout=timeout)

    def _check_sample(self, task, *, timeout=2.0):
        raw = self._await(self._get_subsystem().get_kv(uuids.UUID_SAMPLE_MOTION_CONTROLLER, b"exp_state"),
                          task, time.monotonic() + timeout, "Sample readiness")
        ready, reason = segment_bytes.decode(bytes(raw) if isinstance(raw, list) else raw)
        if not bool.from_bytes(ready, "big"):
            raise RuntimeError("Sample is not ready for beam permission: " + reason.decode(errors="replace"))

    def _wait_state(self, task, predicate, label, *, timeout=30.0):
        deadline = time.monotonic() + timeout
        while True:
            task.check_active()
            state = self._state(task)
            if predicate(state):
                return state
            if state.get("cleanup_failed"):
                raise RuntimeError("Source cleanup failed: " + str(state.get("reason")))
            if time.monotonic() >= deadline:
                raise TimeoutError(label + ": " + str(state.get("reason") or state.get("state")))
            time.sleep(0.05)

    def _acquire(self, task):
        if self._session is None:
            handle = self._get_subsystem()
            if handle is None:
                raise RuntimeError("Exposure DDS identity is not connected.")
            self._session = self._session_factory(handle, [(uuids.UUID_SOURCE_CONTROLLER, b"control")],
                mode=b"activity", purpose="Exposure source session")
            self._providers.clear()
        self._await(self._session.acquire(), task, time.monotonic() + 15.0, "Source ownership")

    def acquire_automation(self, owner):
        def acquire(task):
            self._acquire(task)
            self._automation_owner = owner
        return self._submit("Acquire automation source ownership", acquire)

    def release_automation(self, owner):
        def release(task):
            if self._automation_owner not in (None, owner):
                raise RuntimeError("Automation cleanup belongs to an earlier owner.")
            self._close_scope(task)
            self._automation_owner = None
        return self._submit("Release automation source ownership", release)

    def prepare(self, run):
        def prepare(task):
            if self._permit_run is not None:
                raise RuntimeError("A previous exposure still has beam permission.")
            self._run_id = str(run.get_uuid())
            self._acquire(task)
            frequency = run.get_settings().get_chopper_frequency_hz()
            state = self._state(task)
            if self._session_id is not None and state.get("state") == "ready":
                if frequency != self._frequency:
                    raise ValueError("Cannot change source frequency within a warm automation scope.")
                if state.get("phase_at_blocked") is not True or state.get("beam_permitted"):
                    raise RuntimeError("Source is not confirmed blocked before sample preparation.")
                self._error = None
                return
            raw = self._event(b"source_on", {"chopper_frequency_hz": frequency}, task, timeout=130.0)
            raw = bytes(raw) if isinstance(raw, (list, bytearray)) else raw
            if isinstance(raw, bytes) and raw.startswith(OP_OK):
                raw = raw[len(OP_OK):]
            self._session_id = str(uuid.UUID(json.loads(raw)["session_id"]))
            self._frequency = frequency
            state = self._wait_state(task, lambda value: value.get("session_id") == self._session_id
                and value.get("state") == "ready" and value.get("phase_at_blocked") is True
                and value.get("beam_permitted") is False, "Warm blocked source", timeout=10.0)
            self._error = None
        return self._submit("Prepare warm blocked source", prepare)

    def start(self, run):
        def start(task):
            run_id = str(run.get_uuid())
            if run_id != self._run_id:
                raise RuntimeError("Beam permission belongs to an earlier exposure run.")
            acquisition = self._read(uuids.UUID_EUV_ACQUISITION_CONTROLLER, b"acquisition_status", task)
            if (acquisition.get("run_id") != run_id or acquisition.get("state") != "running"
                    or not acquisition.get("capture_connected") or not acquisition.get("session_id")):
                raise RuntimeError("Acquisition is not armed for the current exposure run.")
            self._event(b"source_monitor", {
                "session_id": self._session_id, "run_id": run_id,
                "provider_id": str(uuids.UUID_EUV_ACQUISITION_CONTROLLER),
                "source_kind": acquisition["source_kind"], "source_id": acquisition["source_id"],
                "capture_session_id": acquisition["session_id"],
                "timeout_seconds": 0.25, "grace_seconds": 5.0, "health_timeout_seconds": 1.0,
            }, task)
            with self._permit_lock:
                self._check_sample(task)
                self._event(b"source_permit", self._permit_payload(run_id, True), task)
                self._permit_run = run_id
                self._error = None
            self._wait_state(task, lambda value: value.get("session_id") == self._session_id
                and value.get("run_id") == run_id and value.get("state") == "transmitting"
                and value.get("phase_at_commanded") is True, "Source transmission")
        return self._submit("Permit prepared exposure", start)

    def _permit_payload(self, run_id, allowed):
        return {"session_id": self._session_id, "run_id": run_id, "allowed": allowed}

    def _block(self, task, run):
        if run is not None and self._run_id is not None and str(run.get_uuid()) != self._run_id:
            raise RuntimeError("Source cleanup belongs to an earlier exposure run.")
        with self._permit_lock:
            run_id, self._permit_run = self._permit_run, None
            if run_id is not None and self._session is not None and self._session.is_active():
                # A source fault retires permission itself. Do not make its old
                # run token a prerequisite for confirming OFF during cleanup.
                state = self._state(task)
                if not state.get("fault_latched"):
                    self._event(b"source_permit", self._permit_payload(run_id, False), task)
        if self._session_id is None:
            if self._session is not None and self._session.is_active():
                self._event(b"source_off", {}, task)
            return
        state = self._state(task)
        if state.get("fault_latched"):
            self._event(b"source_off", {"session_id": self._session_id}, task)
        self._wait_state(task, lambda value: (
            value.get("state") == "ready" and value.get("phase_at_blocked") is True
            and value.get("beam_permitted") is False
        ) or (value.get("state") in ("off", "faulted") and value.get("laser_on") is False
              and value.get("laser_status_fresh") is True and not value.get("device_claims_held")),
            "Source blocking before participant stop")

    def before_stop(self, run):
        return self._submit("Block source before stopping capture", lambda task: self._block(task, run))

    def cleanup(self, run):
        def cleanup(task):
            self._block(task, run)
            if self._automation_owner is None:
                self._close_scope(task)
        return self._submit("Finish exposure source cleanup", cleanup)

    def _close_scope(self, task):
        with self._permit_lock:
            self._permit_run = None
        if self._session is None:
            return
        if self._session.get_state() in ("failed", "invalid"):
            self._await(self._session.reconcile(), task, time.monotonic() + 15.0, "Source ownership reconciliation")
            self._session = None
            self._session_id = None
            self._frequency = None
            self._error = None
            return
        if self._session.is_active():
            self._event(b"source_off", {}, task, timeout=35.0)
        self._await(self._session.close(), task, time.monotonic() + 35.0, "Source ownership release")
        self._session = None
        self._session_id = None
        self._frequency = None
        self._error = None

    def _heartbeats(self):
        while not self._closed.wait(0.4):
            with self._permit_lock:
                if self._permit_run is None:
                    continue
                task = _Task("Refresh exposure beam permission", None)
                try:
                    self._check_sample(task, timeout=0.4)
                    state = self._state(task, timeout=0.6)
                    if (state.get("session_id") != self._session_id or state.get("fault_latched")
                            or state.get("state") not in ("ready", "opening", "transmitting")):
                        raise RuntimeError("Source readiness was lost: " + str(state.get("reason") or state.get("state")))
                    self._event(b"source_permit", self._permit_payload(self._permit_run, True), task, timeout=0.6)
                except Exception as exc:
                    self._error = str(exc)
                    run_id = self._permit_run
                    self._permit_run = None
                    try:
                        self._event(b"source_permit", self._permit_payload(run_id, False), task, timeout=0.6)
                    except Exception:
                        pass  # Expiry remains the fallback when withdrawal cannot be delivered.

    def continue_run(self, run):
        if self._error:
            return False, self._error
        if self._session is None or not self._session.is_active():
            return False, "Exposure source ownership was lost."
        return True, None

    def close(self):
        def close(task):
            self._close_scope(task)
            self._closed.set()
        return self._submit("Close exposure source session", close)
