"""Asynchronous operator client for the source service.

Call ``tick`` from the responsive GUI loop. The worker handles DDS completions
and cleanup, but never renews a transmission permit on its own. No hardware
drivers or experiment lifecycle controllers are used by this interface.
"""
from __future__ import annotations

from collections import deque
from copy import deepcopy
from dataclasses import dataclass, field
import json
import threading
import time
import uuid

import mt_events

from ipi_ecs.core.completion import Completion
from ipi_ecs.dds import client, subsystem, types
from ipi_ecs.dds.magics import EVENT_OK, TRANSOP_STATE_REJ
from ipi_ecs.dds.resource_session import ResourceSession

from chamber_ctl import ECS_IP, ECS_PORT
from chamber_ctl.subsystems import uuids
from chamber_ctl.subsystems.laser import LaserSyncStatus
from chamber_ctl.subsystems.target_controller import TargetMotionControllerState


def _text(value):
    return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else str(value)


class _Pending:
    """A retained Completion observer; callback threads do not mutate UI state."""
    def __init__(self, completion, event=None):
        self.done = threading.Event()
        self.ok = False
        self.value = None
        self.error = ""
        self.event = event
        completion.then(self._success).catch(self._failure)

    def _success(self, *args, **kwargs):
        try:
            if self.event is not None and self.event.get_state(uuids.UUID_SOURCE_CONTROLLER) != EVENT_OK:
                self._failure(reason=self.event.get_result(uuids.UUID_SOURCE_CONTROLLER) or "Source command failed.")
                return
            self.value = (self.event.get_result(uuids.UUID_SOURCE_CONTROLLER) if self.event is not None
                          else args[0] if args else kwargs)
        except Exception as exc:
            self._failure(reason="Source command result could not be read: " + _text(exc))
            return
        self.ok = True
        self.done.set()

    def _failure(self, *args, **kwargs):
        self.error = _text(kwargs.get("reason", args[-1] if args else "Source command failed."))
        self.done.set()


@dataclass
class _Operation:
    kind: str
    deadline: float
    waiters: list = field(default_factory=list)
    stage: str = ""
    pending: _Pending | None = None
    event: object = None
    cancels: list = field(default_factory=list)
    scope: object = None
    payload: dict = field(default_factory=dict)
    off_ok: bool = False
    off_error: str | None = None


class SourceControlInterface:
    PERMIT_INTERVAL = 0.5
    UI_GAP_TIMEOUT = 1.0
    SOURCE_FRESH_SECONDS = 2.0
    TELEMETRY_FRESH_SECONDS = 3.0
    # The service owns its 120-second startup budget and bounded cleanup. Give
    # that result time to arrive before using the client's fallback watchdog.
    START_TIMEOUT = 180.0
    STOP_TIMEOUT = 40.0
    COMMAND_TIMEOUT = 15.0
    _NAMES = ("source", "laser", "target", "acquisition", "vacuum")

    def __init__(self, *, client_factory=client.DDSClient, clock=time.monotonic,
                 session_factory=ResourceSession, start_worker=True):
        self._clock = clock
        self._session_factory = session_factory
        self._lock = threading.RLock()
        self._wake = threading.Event()
        self._messages = deque()
        self._requests = deque()
        self._changed = mt_events.Event()
        self._connected = False
        self._closed = False
        self._closing = False
        self._close_result = None
        self._subsystem = None
        self._providers = {}
        self._telemetry = {name: None for name in self._NAMES}
        self._received = {name: None for name in self._NAMES}
        self._vacuum_heartbeat = None
        self._retired_vacuum_boots = set()
        self._activity = None
        self._operator = None
        self._operation = None
        self._renewal = None
        self._renew_queued = False
        self._session_id = None
        self._run_id = None
        self._permitted = False
        self._permit_ack_at = None
        self._next_permit = 0.0
        self._last_tick = self._clock()
        self._status = "Connecting to source control."
        self._error = None
        self._worker = None
        self._client = client_factory(uuid.uuid4(), ip=ECS_IP, port=ECS_PORT)
        self._remove_listener = self._client.add_connection_epoch_listener(
            lambda event: self._post("connection", bool(event.ready)), replay_current=True)
        self._client.when_ready().then(lambda *args, **kwargs: self._post("connection", True))
        if start_worker:
            self._worker = threading.Thread(target=self._work, name="SourceControlInterface", daemon=True)
            self._worker.start()

    def on_data(self):
        return self._changed

    def snapshot(self):
        with self._lock:
            now = self._clock()
            connected = self._connected and self._client.is_ready() and not self._closed
            ages = {name: None if receipt is None else max(0.0, now - receipt)
                    for name, receipt in self._received.items()}
            fresh = {name: connected and age is not None and age < (
                self.SOURCE_FRESH_SECONDS if name == "source" else self.TELEMETRY_FRESH_SECONDS)
                for name, age in ages.items()}
            queued = next((kind for kind, _ in self._requests if kind != "renew"), None)
            return dict(connected=connected, closed=self._closed,
                busy=self._operation.kind if self._operation is not None else queued,
                owned=self._activity is not None, status=self._status, error=self._error,
                session_id=self._session_id, run_id=self._run_id, permitted=self._permitted,
                ages=ages, fresh=fresh, **deepcopy(self._telemetry))

    def start(self):
        return self._request("start")

    def allow_transmission(self):
        return self._request("allow")

    def block(self):
        return self._request("block")

    def stop(self):
        return self._request("stop")

    def close(self):
        with self._lock:
            if self._close_result is None:
                self._close_result = Completion()
                self._closing = True
                self._permitted = False
                self._requests.appendleft(("close", self._close_result))
                self._wake.set()
            return self._close_result

    def tick(self):
        """GUI liveness and permit refresh; this method never waits for DDS."""
        with self._lock:
            now = self._clock()
            gap = now - self._last_tick
            self._last_tick = now
            if self._closed or self._closing or not self._permitted:
                return
            state = self.snapshot()
            source = state["source"] or {}
            newer_status = (self._permit_ack_at is not None and self._received["source"] is not None
                            and self._received["source"] > self._permit_ack_at)
            lost = (gap < 0 or gap >= self.UI_GAP_TIMEOUT or not state["fresh"]["source"]
                    or source.get("session_id") != self._session_id
                    or (newer_status and source.get("run_id") != self._run_id))
            if lost:
                self._permitted = False
                self._error = "Transmission permission expired or source state was lost. Transmit must be requested again explicitly."
                self._status = "Transmission renewal stopped."
                self._wake.set()
                return
            if not self._renew_queued and self._renewal is None and now >= self._next_permit:
                self._renew_queued = True
                self._requests.append(("renew", None))
                self._wake.set()

    def _request(self, kind):
        result = Completion()
        with self._lock:
            if self._closed or self._closing:
                result.throw(state=TRANSOP_STATE_REJ, reason=b"Source controls are closing or closed.")
                return result
            if kind in ("stop", "block"):
                self._permitted = False
                self._requests.appendleft((kind, result))
            else:
                self._requests.append((kind, result))
            self._error = None
            self._status = {"start": "Source start requested; waiting for controller admission.",
                "allow": "Transmission requested; waiting for controller admission.",
                "block": "Block requested; waiting for controller confirmation.",
                "stop": "Stop requested; waiting for controller confirmation."}[kind]
            self._wake.set()
        return result

    def _post(self, kind, *values):
        with self._lock:
            if not self._closed:
                self._messages.append((kind, *values))
                self._wake.set()

    def _bind(self):
        if self._subsystem is not None:
            return
        handle = self._client.register_subsystem("__source_control_gui", uuid.uuid4(), temporary=True)
        providers = {}
        for name in ("source_on", "source_permit", "source_off"):
            providers[name] = handle.add_event_provider(name.encode())
        telemetry = (
            ("source", uuids.UUID_SOURCE_CONTROLLER, b"status", types.ByteTypeSpecifier()),
            ("laser", uuids.UUID_LASER_CONTROLLER, b"status", types.ByteTypeSpecifier()),
            ("target", uuids.UUID_TARGET_CONTROLLER, b"status", types.VectorTypeSpecifier(types.ByteTypeSpecifier(), 2)),
            ("acquisition", uuids.UUID_EUV_ACQUISITION_CONTROLLER, b"acquisition_status", types.ByteTypeSpecifier()),
            ("vacuum", uuids.UUID_VACUUM_CONTROLLER, b"state", types.ByteTypeSpecifier()),
        )
        for name, provider, endpoint, value_type in telemetry:
            remote = handle.add_remote_kv(provider,
                subsystem.KVDescriptor(value_type, endpoint, True, True, False))
            remote.on_new_data_received(lambda value, name=name: self._post("data", name, value, self._clock()))
        self._subsystem, self._providers = handle, providers

    def _observe(self, name, payload, received):
        try:
            if name == "laser":
                value = LaserSyncStatus.decode(payload)
            elif name == "target":
                value = TargetMotionControllerState.decode(payload[0])
            else:
                value = json.loads(payload)
                if not isinstance(value, dict):
                    raise ValueError("Telemetry must contain an object.")
        except Exception:
            return  # Malformed packets do not refresh receipt freshness.
        if name == "vacuum":
            heartbeat = value.get("heartbeat")
            heartbeat = heartbeat if isinstance(heartbeat, dict) else {}
            boot, sequence = heartbeat.get("boot_id"), heartbeat.get("sequence")
            if not isinstance(boot, str) or not boot or type(sequence) is not int or sequence < 0:
                self._telemetry[name] = value
                self._received[name] = None
                return
            previous = self._vacuum_heartbeat
            if boot in self._retired_vacuum_boots:
                return
            if previous is not None and previous[0] == boot and sequence <= previous[1]:
                if sequence == previous[1]:
                    # A publisher may detect stale readings or a fault between
                    # control ticks. Accept escalation without allowing an old
                    # clear state or measurement to replace the last tick.
                    current = (self._telemetry[name] or {}).get("control")
                    incoming = value.get("control")
                    if isinstance(current, dict) and isinstance(incoming, dict):
                        if incoming.get("alarm_active") is True:
                            current["alarm_active"] = True
                        for key in ("alarms", "faults"):
                            before, after = current.get(key, []), incoming.get(key, [])
                            if (isinstance(before, list) and isinstance(after, list)
                                    and all(isinstance(item, str) for item in before + after)):
                                current[key] = list(dict.fromkeys(before + after))
                        if incoming.get("readings_valid") is False:
                            current["readings_valid"] = False
                            for key in ("pressure_mtorr", "flow_sccm", "command_sccm"):
                                current[key] = None
                return  # Repetition is not evidence of worker progress.
            if previous is not None and previous[0] != boot:
                self._retired_vacuum_boots.add(previous[0])
            self._vacuum_heartbeat = boot, sequence
            if previous is None or previous[0] != boot:
                self._telemetry[name], self._received[name] = value, None
                return  # Establish a baseline; the next advancing tick proves liveness.
        self._telemetry[name], self._received[name] = value, received

    def _new_scope(self, mode):
        self._bind()
        return self._session_factory(self._subsystem, [(uuids.UUID_SOURCE_CONTROLLER, b"control")],
            mode=mode, purpose="Manual source session" if mode == b"activity" else "Source operator adjustments")

    def _operator_scope(self):
        if self._operator is None:
            self._operator = self._new_scope(b"operator")
        return self._operator

    def _event(self, scope, name, payload):
        return scope.call(self._providers[name], json.dumps(payload).encode(), target=[uuids.UUID_SOURCE_CONTROLLER])

    def _dispatch(self, operation, name, payload):
        operation.event = self._event(operation.scope, name, payload)
        operation.pending = _Pending(operation.event.after(), operation.event)

    def _cancel(self, event):
        return _Pending(event.cancel(b"Source GUI operation interrupted by Stop or Block."))

    def _result(self, result, error=None):
        if result is None:
            return
        if error:
            result.throw(state=TRANSOP_STATE_REJ, reason=_text(error).encode())
        else:
            result.call(self.snapshot())

    def _fail(self, result, reason):
        self._error = _text(reason)
        self._status = self._error
        self._result(result, self._error)

    def _handle_request(self, kind, result):
        if kind == "renew":
            self._renew_queued = False
            if (self._permitted and not self._closing and self._operation is None
                    and self._activity is not None and self._activity.is_active()
                    and self._clock() - self._last_tick < self.UI_GAP_TIMEOUT
                    and self.snapshot()["fresh"]["source"]):
                event = self._event(self._activity, "source_permit", self._permit_payload(True))
                self._renewal = (event, _Pending(event.after(), event), self._clock() + self.COMMAND_TIMEOUT, self._run_id)
            return
        if kind in ("stop", "close"):
            self._begin_stop(result, closing=kind == "close")
            return
        if not self._connected or not self._client.is_ready():
            self._fail(result, "Source controls are disconnected.")
            return
        if self._operation is not None:
            if kind == "block" and self._operation.kind == "start":
                self._status = "Source startup remains blocked."
                self._result(result)
            elif kind == "block" and self._operation.kind == "allow":
                previous = self._operation
                cancels = [self._cancel(previous.event)] if previous.event is not None else []
                for waiter, _reason in previous.waiters:
                    self._result(waiter, "Transmission request was interrupted by Block.")
                self._operation = None
                self._begin_block(result, cancels)
            else:
                self._fail(result, "Wait for the current source operation to finish, or press Stop.")
            return
        self._error = None
        if kind == "start":
            self._status = "Starting source with transmission blocked."
            op = self._operation = _Operation("start", self._clock() + self.START_TIMEOUT, [(result, None)])
            if self._activity is not None:
                if self._activity.get_state() not in ("invalid", "failed", "released"):
                    self._operation = None
                    self._fail(result, "This panel already owns a source session. Stop it before starting another.")
                    return
                op.stage = "reconcile"
                op.pending = _Pending(self._activity.reconcile())
            else:
                self._acquire_start(op)
        elif kind == "allow":
            state = self.snapshot()
            source = state["source"] or {}
            if (self._activity is None or not self._activity.is_active() or self._session_id is None
                    or not state["fresh"]["source"] or source.get("session_id") != self._session_id
                    or source.get("state") != "ready" or not source.get("phase_at_blocked")):
                self._fail(result, "Start a source session in this panel and wait for fresh ready/blocked status before transmitting.")
                return
            self._run_id = str(uuid.uuid4())
            self._permitted = False
            self._status = "Requesting transmission."
            op = self._operation = _Operation("allow", self._clock() + self.COMMAND_TIMEOUT,
                [(result, None)], stage="event", scope=self._activity)
            self._dispatch(op, "source_permit", self._permit_payload(True))
        elif kind == "block":
            self._begin_block(result)

    def _acquire_start(self, operation):
        self._activity = self._new_scope(b"activity")
        self._session_id = self._run_id = None
        operation.scope = self._activity
        operation.stage = "acquire"
        operation.pending = _Pending(self._activity.acquire())

    def _permit_payload(self, allowed):
        return dict(session_id=self._session_id, run_id=self._run_id, allowed=allowed)

    def _begin_block(self, result, cancels=None):
        self._permitted = False
        cancels = list(cancels or ())
        if self._renewal is not None:
            cancels.append(self._cancel(self._renewal[0]))
            self._renewal = None
        source = self._telemetry["source"] or {}
        owned = self._activity is not None and self._activity.is_active()
        session_id = self._session_id if owned else source.get("session_id")
        run_id = self._run_id if owned and self._run_id else source.get("run_id")
        if not session_id or not run_id:
            if source.get("phase_at_blocked") and self.snapshot()["fresh"]["source"]:
                self._status = "Source transmission is already blocked."
                self._result(result)
            else:
                self._fail(result, "No managed transmission is active to withdraw. Use Laser phase controls or Stop to close a manually opened source.")
            return
        if not self.snapshot()["fresh"]["source"]:
            self._fail(result, "Source status is stale; use Stop to request source OFF.")
            return
        self._status = "Blocking source transmission."
        self._operation = _Operation("block", self._clock() + self.COMMAND_TIMEOUT, [(result, None)],
            stage="cancel", cancels=cancels, scope=self._activity if owned else self._operator_scope(),
            payload=dict(session_id=session_id, run_id=run_id, allowed=False))

    def _begin_stop(self, result, *, closing=False, start_error=None):
        self._permitted = False
        self._renew_queued = False
        if self._operation is not None and self._operation.kind == "stop":
            if result is not None:
                self._operation.waiters.append((result, start_error))
            return
        cancels = []
        waiters = [] if result is None else [(result, start_error)]
        previous = self._operation
        if previous is not None:
            if previous.event is not None and (previous.pending is None or not previous.pending.done.is_set()):
                cancels.append(self._cancel(previous.event))
            for waiter, _reason in previous.waiters:
                if start_error:
                    waiters.append((waiter, start_error))
                else:
                    self._result(waiter, "Source operation was cancelled by Stop.")
        if self._renewal is not None:
            cancels.append(self._cancel(self._renewal[0]))
            self._renewal = None
        self._operation = None
        self._status = "Stopping owned source and releasing control." if self._activity is not None else "Requesting source OFF."
        if start_error:
            self._error = _text(start_error)
            self._status = "Source startup failed; cleaning up: " + self._error
        op = self._operation = _Operation("stop", self._clock() + self.STOP_TIMEOUT,
            waiters, cancels=cancels)
        if self._activity is not None:
            op.scope = self._activity
            if op.scope.is_active() and self._connected:
                op.stage = "off"
                self._dispatch(op, "source_off", {} if self._session_id is None else {"session_id": self._session_id})
            else:
                op.stage = "release"
                op.pending = _Pending(op.scope.release(b"Source GUI stopped or closed during ownership acquisition."))
        elif closing:
            self._release_operator(op)
        elif not self._connected or not self._client.is_ready():
            self._finish_stop(op, "Source controls are disconnected; OFF could not be confirmed.")
        else:
            op.scope = self._operator_scope()
            op.stage = "operator_off"
            source = self._telemetry["source"] or {}
            payload = {"session_id": source["session_id"]} if source.get("session_id") else {}
            self._dispatch(op, "source_off", payload)

    def _release_operator(self, operation):
        if self._operator is None:
            self._finish_stop(operation)
        else:
            operation.stage = "operator_release"
            operation.pending = _Pending(self._operator.release(b"Source controls closed."))

    def _advance_stop(self, operation):
        pending = operation.pending
        if operation.stage in ("off", "operator_off") and pending.done.is_set():
            if operation.stage == "operator_off":
                self._finish_stop(operation, None if pending.ok else pending.error)
                return
            operation.off_ok = pending.ok
            if not pending.ok:
                operation.off_error = pending.error
                self._error = pending.error
            operation.stage = "drain"
        if operation.stage == "drain" and all(wait.done.is_set() for wait in operation.cancels):
            operation.stage = "release"
            operation.pending = _Pending(operation.scope.release(b"Source OFF requested; draining owned activity."))
        if operation.stage == "release" and operation.pending.done.is_set():
            if not operation.pending.ok:
                self._finish_stop(operation, "Source ownership cleanup remains unconfirmed: " + operation.pending.error)
                return
            self._activity = None
            self._session_id = self._run_id = None
            if self._closing:
                self._release_operator(operation)
            else:
                self._finish_stop(operation)
        if operation.stage == "operator_release" and operation.pending.done.is_set():
            self._operator = None
            self._finish_stop(operation, None if operation.pending.ok else operation.pending.error)

    def _finish_stop(self, operation, error=None):
        if self._operation is not operation:
            return
        self._operation = None
        original_error = next((reason for _result, reason in operation.waiters if reason), None)
        # Releasing the scope is still necessary after an OFF rejection, but
        # successful release must not turn that rejected command into success.
        command_error = operation.off_error
        if error:
            self._error = (original_error + "; " if original_error else "") + error
            self._status = "Source cleanup needs attention."
        elif original_error:
            self._error = original_error
            self._status = "Source startup failed; control released: " + original_error
        elif command_error:
            self._error = command_error
            self._status = "Source control released after an OFF command failed: " + command_error
        else:
            self._error = None
            self._status = "Source OFF and owned control released." if operation.scope is not self._operator else "Source OFF confirmed."
        if self._closing:
            self._closed = True
            self._connected = False
            for cleanup in (self._remove_listener, self._client.close):
                try:
                    cleanup()
                except Exception as exc:
                    error = error or "Source connection cleanup failed: " + _text(exc)
                    self._error = error
            self._status = "Closed." if not error else "Closed; source cleanup remains unconfirmed."
        for result, original_error in operation.waiters:
            failure = error or command_error
            reason = ((original_error + "; " + failure) if original_error and failure else failure or original_error)
            self._result(result, reason)
        if self._closing and self._close_result is not None:
            self._result(self._close_result, error or command_error)

    def _operation_exception(self, exc, result=None):
        """Keep failure terminal for Close and retain ownership after uncertainty."""
        error = "Source control operation failed: " + _text(exc)
        self._permitted = False
        self._error = error
        self._status = "Source control needs attention."
        interrupted, self._operation = self._operation, None
        waiters = list(interrupted.waiters) if interrupted is not None else []
        if result is not None and all(waiter is not result for waiter, _ in waiters):
            waiters.append((result, None))
        if self._closing:
            if self._activity is not None:
                try:
                    self._activity.release(b"Source GUI cleanup failed; disconnecting with cleanup unconfirmed.")
                except Exception:
                    pass  # Disconnect still invalidates the client authority.
            op = self._operation = _Operation("stop", self._clock(), waiters)
            self._finish_stop(op, error)
        elif interrupted is not None and interrupted.kind == "start" and self._activity is not None:
            try:
                self._operation = interrupted
                self._begin_stop(None, start_error=error)
            except Exception as cleanup_error:
                self._operation = None
                error += "; cleanup could not be requested: " + _text(cleanup_error)
            if self._operation is None:
                for waiter, _ in waiters:
                    self._fail(waiter, error)
        else:
            for waiter, _ in waiters:
                self._fail(waiter, error)

    def _advance(self):
        if self._renewal is not None:
            event, pending, deadline, run_id = self._renewal
            if pending.done.is_set() or self._clock() >= deadline:
                self._renewal = None
                if not pending.done.is_set():
                    event.cancel(b"Source permit refresh timed out.")
                if not pending.ok and run_id == self._run_id:
                    self._permitted = False
                    self._error = pending.error or "Source transmission renewal timed out."
                    self._status = "Transmission renewal stopped; a new Transmit request is required."
                elif run_id == self._run_id:
                    self._next_permit = self._clock() + self.PERMIT_INTERVAL
        op = self._operation
        if op is None:
            return
        if self._clock() >= op.deadline:
            if op.kind == "start":
                source = self._telemetry["source"] or {}
                detail, stage = source.get("startup_detail"), source.get("startup_stage")
                if isinstance(detail, str) and detail.strip():
                    reason = "Source startup timed out: " + detail.strip()
                else:
                    reason = "Source startup timed out" + (f" while waiting in {stage}" if stage else "") + "."
                self._begin_stop(None, start_error=reason)
                return
            if op.event is not None:
                op.event.cancel(b"Source GUI operation timed out.")
            if op.kind == "stop":
                if self._activity is not None:
                    self._activity.release(b"Source cleanup timed out; retain failure until reconciled.")
                self._finish_stop(op, "Source cleanup timed out; its final state is unconfirmed.")
            else:
                waiters = list(op.waiters)
                self._operation = None
                self._permitted = False
                for result, _ in waiters:
                    self._fail(result, "Source command timed out.")
            return
        if op.kind == "stop":
            self._advance_stop(op)
            return
        if op.kind == "block":
            if op.stage == "cancel" and all(wait.done.is_set() for wait in op.cancels):
                op.stage = "event"
                self._dispatch(op, "source_permit", op.payload)
            if op.stage == "blocked":
                source = self._telemetry["source"] or {}
                if (self.snapshot()["fresh"]["source"] and source.get("session_id") == op.payload["session_id"]
                        and not source.get("beam_permitted") and source.get("phase_at_blocked")):
                    self._operation = None
                    self._run_id = None
                    self._status = "Source transmission blocked."
                    for result, _ in op.waiters:
                        self._result(result)
                return
        if op.pending is None or not op.pending.done.is_set():
            return
        if not op.pending.ok:
            error = op.pending.error
            if op.kind == "start":
                self._begin_stop(None, start_error=error)
            else:
                self._operation = None
                self._permitted = False
                for result, _ in op.waiters:
                    self._fail(result, error)
            return
        if op.kind == "start":
            if op.stage == "reconcile":
                self._activity = None
                self._acquire_start(op)
            elif op.stage == "acquire":
                op.stage = "event"
                self._dispatch(op, "source_on", {})
            else:
                try:
                    self._session_id = str(uuid.UUID(json.loads(op.pending.value)["session_id"]))
                except Exception as exc:
                    self._begin_stop(None, start_error=f"Invalid source startup reply: {exc}")
                    return
                self._operation = None
                self._status = "Source ready; transmission remains blocked."
                for result, _ in op.waiters:
                    self._result(result)
        elif op.kind == "allow":
            self._permitted = True
            self._permit_ack_at = self._clock()
            self._next_permit = self._clock() + self.PERMIT_INTERVAL
            self._operation = None
            self._status = "Transmission permitted while this panel remains responsive."
            for result, _ in op.waiters:
                self._result(result)
        elif op.kind == "block":
            op.stage = "blocked"

    def _handle_message(self, kind, values):
        if kind == "connection":
            ready, = values
            self._connected = ready
            if ready:
                self._bind()
                if self._operation is None and self._error is None:
                    self._status = "Connected to source control."
            else:
                self._permitted = False
                self._received = {name: None for name in self._NAMES}
                self._error = "DDS connection lost. Previous commands and source ownership must be reconciled."
                self._status = "Disconnected."
                if self._activity is not None and self._operation is not None and self._operation.kind != "stop":
                    self._begin_stop(None, start_error=self._error if self._operation.kind == "start" else None)
        elif kind == "data":
            self._observe(*values)

    def process_once(self):
        """Process one nonblocking worker cycle; useful with injected test clients."""
        with self._lock:
            if self._closed:
                return
            while self._messages:
                kind, *values = self._messages.popleft()
                try:
                    self._handle_message(kind, values)
                except Exception as exc:
                    self._operation_exception(exc)
            for _ in range(min(64, len(self._requests))):
                kind, result = self._requests.popleft()
                if self._closing and kind != "close":
                    self._result(result, "Source controls are closing.")
                    continue
                try:
                    self._handle_request(kind, result)
                except Exception as exc:
                    self._operation_exception(exc, result)
            try:
                self._advance()
            except Exception as exc:
                self._operation_exception(exc)
        try:
            self._changed.call()
        except Exception as exc:
            # A broken observer must not stop the worker that owns cancellation
            # and cleanup. Polling clients still receive a visible error.
            with self._lock:
                if self._error is None:
                    self._error = "Source update notification failed: " + _text(exc)

    def _work(self):
        while not self._closed:
            self._wake.wait(0.05)
            self._wake.clear()
            self.process_once()
