"""Independent, owned diagnostic capture for the Source panel.

The existing acquisition service owns capture and temporary artifact cleanup.
This client owns only its DDS identity, activity scope, and read-only telemetry.
"""
from __future__ import annotations

from collections import deque
from copy import deepcopy
from dataclasses import dataclass, field
import json
import re
import threading
import time
import uuid

import mt_events
from ipi_ecs.core.completion import Completion
from ipi_ecs.dds import client, subsystem, types
from ipi_ecs.dds.magics import EVENT_OK, TRANSOP_STATE_REJ
from ipi_ecs.dds.resource_session import ResourceSession

from chamber_ctl import ECS_IP, ECS_PORT
from chamber_ctl.data.calibration import CalibrationRepository, SourceCalibrationBinding, SourceKey
from chamber_ctl.subsystems import uuids


_TARGET = uuids.UUID_EUV_ACQUISITION_CONTROLLER
_EVENTS = {"start": b"acquisition_test_start", "one_shot": b"acquisition_test_one_shot",
           "stop": b"acquisition_test_stop"}


def _text(value):
    return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else str(value)


def _source(value, *, configured=True):
    if not isinstance(value, dict):
        return None
    pairs = (("configured_source_kind", "configured_source_id"), ("source_kind", "source_id"))
    for kind, identity in pairs if configured else pairs[1:]:
        try:
            return SourceKey(value[kind], value[identity])
        except (KeyError, ValueError):
            pass
    return None


class _Wait:
    def __init__(self, completion, event=None):
        self.done = threading.Event()
        self.ok, self.value, self.error = False, None, ""
        self.event = event
        completion.then(self._success).catch(self._failure)

    def _success(self, *args, **kwargs):
        if self.event is not None and self.event.get_state(_TARGET) != EVENT_OK:
            self._failure(reason=self.event.get_result(_TARGET) or "Capture command failed.")
            return
        self.value = self.event.get_result(_TARGET) if self.event is not None else args[0] if args else kwargs
        self.ok = True
        self.done.set()

    def _failure(self, *args, **kwargs):
        self.error = _text(kwargs.get("reason", args[-1] if args else "Capture command failed."))
        self.done.set()


@dataclass
class _Operation:
    kind: str
    deadline: float
    waiters: list = field(default_factory=list)
    stage: str = ""
    pending: _Wait | None = None
    event: object = None
    cancellations: list = field(default_factory=list)
    payload: bytes = b""
    error: str | None = None


class SourceCaptureInterface:
    FRESH_SECONDS = 2.0
    START_TIMEOUT = 45.0
    ONE_SHOT_TIMEOUT = 75.0
    STOP_TIMEOUT = 40.0

    def __init__(self, data_path=None, *, client_factory=client.DDSClient,
                 session_factory=ResourceSession, clock=time.monotonic,
                 repository_factory=CalibrationRepository, start_worker=True):
        self._clock, self._session_factory = clock, session_factory
        self._data_path, self._repository_factory = data_path, repository_factory
        self._lock, self._wake = threading.RLock(), threading.Event()
        self._messages, self._requests = deque(), deque()
        self._changed = mt_events.Event()
        self._connected = self._closed = self._closing = False
        self._close_result = self._handle = self._scope = self._operation = None
        self._providers = {}
        self._telemetry = self._received = self._session_id = self._expected_source = None
        self._command_started = self._previous_session = None
        self._status, self._error = "Connecting to capture service.", None
        self._calibrations, self._calibration_waiters = {}, []
        self._calibrations_loading, self._calibration_error = False, None
        self._client = client_factory(uuid.uuid4(), ip=ECS_IP, port=ECS_PORT)
        self._remove_listener = self._client.add_connection_epoch_listener(
            lambda event: self._post("connection", bool(event.ready)), replay_current=True)
        self._client.when_ready().then(lambda *args, **kwargs: self._post("connection", True))
        if start_worker:
            threading.Thread(target=self._work, name="SourceCaptureInterface", daemon=True).start()

    def on_data(self):
        return self._changed

    def snapshot(self):
        with self._lock:
            connected = self._connected and self._client.is_ready() and not self._closed
            age = None if self._received is None else max(0.0, self._clock() - self._received)
            fresh = connected and age is not None and age < self.FRESH_SECONDS
            value = self._telemetry or {}
            own_active = self._scope is not None and self._scope.is_active()
            matches = (fresh and own_active and self._session_id is not None
                       and value.get("session_id") == self._session_id
                       and _source(value, configured=False) == self._expected_source)
            running = bool(matches and value.get("state") == "diagnostic_running"
                           and value.get("capture_connected") is True)
            foreign = bool(fresh and value.get("session_id") and not matches
                           and value.get("state") not in ("idle", "recovery_required"))
            return dict(connected=connected, closed=self._closed,
                busy=None if self._operation is None else self._operation.kind,
                owned=self._scope is not None, running=running, foreign_capture=foreign,
                status=self._status, error=self._error, acquisition=deepcopy(self._telemetry),
                fresh=fresh, age=age, session_id=self._session_id, source_key=_source(value) if fresh else None,
                measurement=deepcopy(value) if running else None,
                calibration_options=dict(self._calibrations), calibrations_loading=self._calibrations_loading,
                calibration_error=self._calibration_error)

    def start(self, calibration=None):
        return self._request("start", calibration)

    def one_shot(self, calibration=None):
        return self._request("one_shot", calibration)

    def stop(self):
        return self._request("stop")

    def close(self):
        with self._lock:
            if self._close_result is None:
                self._close_result = Completion()
                self._closing = True
                self._requests.appendleft(("close", None, self._close_result))
                self._wake.set()
            return self._close_result

    def refresh_calibrations(self):
        """Read the library off the command worker, so Stop remains responsive."""
        result = Completion()
        with self._lock:
            if self._closing or self._closed:
                self._complete(result, "Capture controls are closing.")
            elif self._data_path is None:
                self._calibration_error = "Calibration library is unavailable."
                self._complete(result, self._calibration_error)
            else:
                self._calibration_waiters.append(result)
                if not self._calibrations_loading:
                    self._calibrations_loading = True
                    self._calibration_error = None
                    threading.Thread(target=self._load_calibrations, name="SourceCaptureCalibrations", daemon=True).start()
        return result

    def _load_calibrations(self):
        try:
            repository = self._repository_factory(self._data_path)
            try:
                options = {f"{p.name} r{p.revision} | {p.profile_id}": (p.profile_id, p.revision)
                           for p in repository.list_all()}
            finally:
                repository.close()
            self._post("calibrations", options, None)
        except Exception as exc:
            self._post("calibrations", {}, _text(exc))

    def _request(self, kind, payload=None):
        result = Completion()
        with self._lock:
            if self._closing or self._closed:
                self._complete(result, "Capture controls are closing.")
            else:
                request = (kind, payload, result)
                self._requests.appendleft(request) if kind == "stop" else self._requests.append(request)
                self._wake.set()
        return result

    def _post(self, kind, *values):
        with self._lock:
            if not self._closed:
                self._messages.append((kind, *values))
                self._wake.set()

    def _bind(self):
        if self._handle is not None:
            return
        self._handle = self._client.register_subsystem("__source_capture_gui", uuid.uuid4(), temporary=True)
        self._providers = {key: self._handle.add_event_provider(value) for key, value in _EVENTS.items()}
        remote = self._handle.add_remote_kv(_TARGET,
            subsystem.KVDescriptor(types.ByteTypeSpecifier(), b"acquisition_status", True, True, False))
        remote.on_new_data_received(lambda payload: self._post("status", payload, self._clock()))

    def _observe(self, payload, received):
        try:
            value = json.loads(bytes(payload))
            if not isinstance(value, dict) or not isinstance(value.get("state"), str):
                return
        except (ValueError, TypeError, UnicodeError):
            return
        self._telemetry, self._received = value, received
        # One-shot does not acknowledge until its preview is complete. Its
        # unique activity claim plus a new observed session identifies it early.
        op = self._operation
        if (op is not None and op.kind == "one_shot" and op.stage == "event"
                and self._scope.is_active() and received >= self._command_started
                and value.get("session_id") != self._previous_session
                and _source(value, configured=False) == self._expected_source
                and value.get("state", "").startswith("diagnostic_")):
            try:
                self._session_id = str(uuid.UUID(value["session_id"]))
            except (ValueError, TypeError, KeyError):
                pass

    def _complete(self, result, error=None):
        if error:
            result.throw(state=TRANSOP_STATE_REJ, reason=_text(error).encode())
        else:
            result.call(self.snapshot())

    def _dispatch(self, op, kind):
        op.event = self._scope.call(self._providers[kind], op.payload if kind != "stop" else b"", target=[_TARGET])
        op.pending = _Wait(op.event.after(), op.event)

    def _begin(self, kind, calibration, result):
        if kind in ("stop", "close"):
            self._stop(result)
            return
        if self._operation is not None:
            raise ValueError("Wait for capture to finish, or press Stop capture.")
        state = self.snapshot()
        if not state["connected"] or not state["fresh"]:
            raise ValueError("Wait for fresh acquisition service status before starting capture.")
        if state["source_key"] is None:
            raise ValueError("The capture source identity is unavailable.")
        binding = calibration
        if binding is not None and not isinstance(binding, SourceCalibrationBinding):
            binding = SourceCalibrationBinding.from_dict(binding)
        if binding is not None and binding.source_key != state["source_key"]:
            raise ValueError("The capture source changed; select its calibration again.")
        if self._scope is not None and self._scope.get_state() not in ("failed", "invalid", "released"):
            raise ValueError("This panel already owns a capture. Stop it before starting another.")
        self._error, self._status = None, "Starting source-check capture."
        self._expected_source = state["source_key"]
        op = self._operation = _Operation(kind, self._clock() + (
            self.START_TIMEOUT if kind == "start" else self.ONE_SHOT_TIMEOUT), [(result, None)],
            payload=b"" if binding is None else json.dumps(binding.to_dict()).encode())
        if self._scope is not None:
            op.stage, op.pending = "reconcile", _Wait(self._scope.reconcile())
        else:
            self._acquire(op)

    def _acquire(self, op):
        self._scope = self._session_factory(self._handle, [(_TARGET, b"control")],
            mode=b"activity", purpose="Source panel diagnostic capture")
        self._session_id = None
        op.stage, op.pending = "acquire", _Wait(self._scope.acquire())

    def _stop(self, result=None, *, error=None):
        previous = self._operation
        if previous is not None and previous.kind == "stop":
            if result is not None:
                previous.waiters.append((result, error))
            return
        op = self._operation = _Operation("stop", self._clock() + self.STOP_TIMEOUT,
            [] if result is None else [(result, error)], stage="cancel")
        self._status = "Stopping this panel's capture and releasing control."
        if previous is not None:
            for waiter, original in previous.waiters:
                if error:
                    op.waiters.append((waiter, error or original))
                else:
                    self._complete(waiter, "Capture request was cancelled by Stop.")
            if previous.event is not None:
                op.cancellations.append(_Wait(previous.event.cancel(b"Source panel capture stopped.")))
        if self._scope is None:
            self._finish(op, error)
        elif previous is None and self._scope.is_active() and self._session_id is not None and self._connected:
            op.stage = "stop_event"
            self._dispatch(op, "stop")

    def _release(self, op):
        op.stage = "release"
        op.pending = _Wait(self._scope.release(b"Source panel capture ended; drain and clean its diagnostic session."))

    def _finish(self, op, error=None):
        if self._operation is not op:
            return
        self._operation = None
        request_error = next((original for _waiter, original in op.waiters if original), None)
        self._error = error or request_error
        self._status = ("Capture cleanup needs attention." if error else
                        "Capture request failed; owned control released." if request_error else
                        "Source-check capture stopped; control released.")
        if self._closing:
            self._closed, self._connected = True, False
            for cleanup in (self._remove_listener, self._client.close):
                try:
                    cleanup()
                except Exception as exc:
                    error = error or _text(exc)
            self._error = error
            self._status = "Closed; capture cleanup remains unconfirmed." if error else "Closed."
            for waiter in self._calibration_waiters:
                self._complete(waiter, "Capture controls closed before calibration loading finished.")
            self._calibration_waiters.clear()
            self._calibrations_loading = False
        for waiter, original in op.waiters:
            self._complete(waiter, error or original)
        if self._closing:
            self._complete(self._close_result, error)

    def _advance(self):
        op = self._operation
        if op is None:
            return
        if self._clock() >= op.deadline:
            if op.kind != "stop":
                self._stop(error="Capture request timed out.")
            else:
                if self._scope is not None:
                    self._scope.release(b"Capture cleanup timed out; final state is unconfirmed.")
                self._finish(op, "Capture cleanup timed out; final state is unconfirmed.")
            return
        if op.kind == "stop":
            if op.stage == "cancel" and all(wait.done.is_set() for wait in op.cancellations):
                self._release(op)
            if op.stage == "stop_event" and op.pending.done.is_set():
                # An already-ended diagnostic can reject Stop; resource cleanup
                # still verifies idle and is the final ownership barrier.
                self._release(op)
            if op.stage == "release" and op.pending.done.is_set():
                if op.pending.ok:
                    self._scope, self._session_id = None, None
                    self._finish(op)
                else:
                    self._finish(op, "Capture ownership cleanup remains unconfirmed: " + op.pending.error)
            return
        if not op.pending.done.is_set():
            return
        if not op.pending.ok:
            self._stop(error=op.pending.error)
        elif op.stage == "reconcile":
            self._scope = None
            self._acquire(op)
        elif op.stage == "acquire":
            state = self.snapshot()
            if not state["fresh"] or state["source_key"] != self._expected_source:
                self._stop(error="The capture source changed or became stale while acquiring control.")
                return
            self._previous_session = (self._telemetry or {}).get("session_id")
            self._command_started = self._clock()
            op.stage = "event"
            self._dispatch(op, op.kind)
        elif op.kind == "one_shot":
            # Its completion already confirms preview and diagnostic cleanup;
            # release only our activity, without sending a redundant Stop.
            self._operation = _Operation("stop", self._clock() + self.STOP_TIMEOUT,
                op.waiters, stage="cancel")
        else:
            match = re.search(r"Started continuous acquisition diagnostic ([0-9a-fA-F-]{36})\.", _text(op.pending.value))
            if match is None:
                self._stop(error="Capture start reply did not identify its diagnostic session.")
                return
            self._session_id = str(uuid.UUID(match.group(1)))
            self._operation = None
            self._status = "Source-check capture armed; waiting for matching live measurements."
            for waiter, _ in op.waiters:
                self._complete(waiter)

    def _exception(self, exc, result=None):
        error = "Capture control failed: " + _text(exc)
        op = self._operation
        if op is not None and op.kind != "stop" and not self._closing:
            try:
                self._stop(error=error)
                return
            except Exception as cleanup:
                error += "; cleanup could not be requested: " + _text(cleanup)
        op = self._operation or _Operation("stop", self._clock())
        self._operation = op
        if result is not None and all(waiter is not result for waiter, _ in op.waiters):
            op.waiters.append((result, None))
        if self._closing and self._scope is not None:
            try:
                self._scope.release(b"Capture panel is closing after a cleanup error.")
            except Exception:
                pass
        self._finish(op, error)

    def process_once(self):
        with self._lock:
            if self._closed:
                return
            while self._messages:
                kind, *values = self._messages.popleft()
                try:
                    if kind == "connection":
                        self._connected = values[0]
                        if self._connected:
                            self._bind()
                            self._status = "Capture service connected."
                        else:
                            self._received = None
                            self._error = "Capture connection lost; prior ownership must be reconciled."
                            if self._scope is not None:
                                self._stop(error=self._error)
                    elif kind == "status":
                        self._observe(*values)
                    elif kind == "calibrations":
                        self._calibrations, self._calibration_error = values
                        self._calibrations_loading = False
                        for waiter in self._calibration_waiters:
                            self._complete(waiter, self._calibration_error)
                        self._calibration_waiters.clear()
                except Exception as exc:
                    self._exception(exc)
            for _ in range(min(64, len(self._requests))):
                kind, payload, result = self._requests.popleft()
                if self._closing and kind != "close":
                    self._complete(result, "Capture controls are closing.")
                    continue
                try:
                    previous = self._operation
                    self._begin(kind, payload, result)
                except Exception as exc:
                    if self._operation is previous and kind not in ("stop", "close"):
                        self._error = _text(exc)
                        self._complete(result, self._error)
                    else:
                        self._exception(exc, result)
            try:
                self._advance()
            except Exception as exc:
                self._exception(exc)
        self._changed.call()

    def _work(self):
        while not self._closed:
            self._wake.wait(.05)
            self._wake.clear()
            self.process_once()
