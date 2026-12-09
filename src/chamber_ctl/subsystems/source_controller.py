"""Persistent source service using the ordinary laser and target DDS controls.

This service honors vacuum shutdown requests but does not gate startup on
pressure or gas regulation. Beam permission is an expiring run token, never a
saved setting. Device reports are not optical confirmation.
"""
from __future__ import annotations

import json
import queue
import threading
import time
import uuid

from ipi_ecs.dds import client, subsystem, types
from ipi_ecs.dds.command_watchdog import CommandHeartbeat
from ipi_ecs.dds.magics import EVENT_OK
from ipi_ecs.dds.resource_session import ResourceSession
from ipi_ecs.dds.resources import ActivityResourcePolicy, ResourceRequirement, RESOURCE_ACTIVITY, RESOURCE_OPERATOR

from chamber_ctl.backends import Backend
from chamber_ctl.subsystems import uuids
from chamber_ctl.subsystems.source_state import SourceStateMachine
from chamber_ctl.subsystems.source_monitor import SourceMonitorBinding, SourcePulseMonitor
from chamber_ctl.subsystems.source_vacuum import SourceVacuum


def _bytes(value):
    return value if isinstance(value, bytes) else str(value).encode("utf-8", errors="replace")


class SourceController:
    TICK_SECONDS = 0.1
    COMMANDS = {
        "laser_off": (uuids.UUID_LASER_CONTROLLER, b"laser_test_laser_off"),
        "laser_on": (uuids.UUID_LASER_CONTROLLER, b"laser_test_laser_on"),
        "block": (uuids.UUID_LASER_CONTROLLER, b"laser_shut"),
        "open": (uuids.UUID_LASER_CONTROLLER, b"laser_do_continuous_exposure"),
        "chopper_on": (uuids.UUID_LASER_CONTROLLER, b"laser_test_chopper_on"),
        "chopper_off": (uuids.UUID_LASER_CONTROLLER, b"laser_test_chopper_off"),
        "target_start": (uuids.UUID_TARGET_CONTROLLER, b"start_target_motion"),
        "target_stop": (uuids.UUID_TARGET_CONTROLLER, b"stop_target_motion"),
    }

    def __init__(self, *, backend=Backend.HARDWARE, dds_client=None,
                 clock=time.monotonic, session_factory=ResourceSession, start_worker=True):
        self.__backend = Backend(backend)
        self.__clock = clock
        self.__core = SourceStateMachine(clock=clock)
        self.__session_factory = session_factory
        self.__queue = queue.Queue()
        self.__subsystem = None
        self.__resource = None
        self.__publisher = None
        self.__vacuum_publisher = None
        self.__vacuum = SourceVacuum(clock=clock)
        self.__vacuum_boot = str(uuid.uuid4())
        self.__vacuum_sequence = 0
        self.__vacuum_report = None
        self.__vacuum_manual = None
        self.__vacuum_manual_error = None
        self.__vacuum_manual_recovery = []
        self.__vacuum_retry_at = 0.0
        self.__vacuum_off_after = float("-inf")
        self.__providers = {}
        self.__claims = {}
        self.__session = None
        self.__events = {}
        self.__heartbeat_kvs = {}
        self.__frequency_kv = None
        self.__heartbeat_pending = {}
        self.__heartbeat_acks = {}
        self.__heartbeat_sequence = 0
        self.__waiting_commands = {}
        self.__monitor = None
        self.__monitor_kv = None
        self.__monitor_kvs = {}
        self.__start_handle = None
        self.__start_cancelled = False
        self.__stop_handles = []
        self.__cleanup_handles = []
        self.__last_feedback = self.__last_publish = float("-inf")
        self.__reconciling = False
        self.__error = None
        self.__last_status_item = None
        self.__closed = False
        self.__stop_worker = threading.Event()
        self.__worker = None
        self.__client = dds_client if dds_client is not None else client.DDSClient(uuid.uuid4())
        self.__connected = getattr(self.__client, "is_ready", lambda: True)()
        listener = getattr(self.__client, "add_connection_epoch_listener", None)
        self.__remove_connection_listener = (listener(
            lambda event: self.__queue.put(("connection", bool(event.ready))), replay_current=True)
            if listener is not None else lambda: None)
        self.__client.when_ready().then(self.__on_ready)
        if start_worker:
            self.__worker = threading.Thread(target=self.__run, name="SourceController", daemon=True)
            self.__worker.start()

    def __on_ready(self, *_args):
        handle = self.__client.register_subsystem("Source Controller", uuids.UUID_SOURCE_CONTROLLER)
        resource = handle.add_resource(b"control", ActivityResourcePolicy())
        resource.on_claim(lambda requester, claim, incoming: self.__queue.put(("claim", claim, incoming)))
        resource.on_release(lambda claim, reason, incoming: self.__queue.put(("release_owner", claim, reason, incoming)))
        resource.on_recover(lambda action, incoming: self.__queue.put(("recover", incoming)))
        ordinary = [ResourceRequirement(b"control", (RESOURCE_ACTIVITY, RESOURCE_OPERATOR))]
        activity = [ResourceRequirement(b"control", (RESOURCE_ACTIVITY,))]
        for name, requirements in ((b"source_on", activity), (b"source_off", ordinary),
                                   (b"source_permit", ordinary), (b"source_monitor", activity)):
            handle.add_event_handler(name).set_resources(requirements).on_called(
                lambda requester, value, incoming, name=name: self.__queue.put(("command", name, value, incoming)))
        providers = {kind: handle.add_event_provider(endpoint) for kind, (_target, endpoint) in self.COMMANDS.items()}
        publisher = handle.get_kv_property(b"status", False, True, True)
        publisher.set_type(types.ByteTypeSpecifier())
        vacuum_publisher = handle.get_kv_property(b"vacuum_interlock", False, True, True)
        vacuum_publisher.set_type(types.ByteTypeSpecifier())
        heartbeats = {provider: handle.add_remote_kv(provider, subsystem.KVDescriptor(
            types.ByteTypeSpecifier(), b"control_heartbeat", False, False, True))
            for provider in (uuids.UUID_LASER_CONTROLLER, uuids.UUID_TARGET_CONTROLLER)}
        frequency = handle.add_remote_kv(uuids.UUID_LASER_CONTROLLER, subsystem.KVDescriptor(
            types.FloatTypeSpecifier(), b"chopper_frequency_hz", False, True, True))
        self.__queue.put(("bound", handle, resource, providers, publisher, heartbeats, frequency, vacuum_publisher))
        laser = handle.add_remote_kv(uuids.UUID_LASER_CONTROLLER,
                                    subsystem.KVDescriptor(types.ByteTypeSpecifier(), b"status", True, True, False))
        target = handle.add_remote_kv(uuids.UUID_TARGET_CONTROLLER,
                                     subsystem.KVDescriptor(types.VectorTypeSpecifier(types.ByteTypeSpecifier(), 2),
                                                            b"status", True, True, False))
        laser.on_new_data_received(lambda value: self.__queue.put(("laser", value, self.__clock())))
        target.on_new_data_received(lambda value: self.__queue.put(("target", value, self.__clock())))
        vacuum = handle.add_remote_kv(uuids.UUID_VACUUM_CONTROLLER,
            subsystem.KVDescriptor(types.ByteTypeSpecifier(), b"state", True, True, False))
        vacuum.on_new_data_received(lambda value: self.__queue.put(("vacuum", value, self.__clock())))
        handle.register_resources().catch(
            lambda state=None, reason=b"Source resource registration failed": self.__queue.put(("registration_failed", reason)))

    def get_status(self):
        status = self.__core.status()
        status["backend"] = self.__backend.value
        status["pulse_monitor"] = None if self.__monitor is None else self.__monitor.status()
        status["pressure_monitoring"] = "shutdown_requests_only"
        status["vacuum"] = self.__vacuum.status()
        status["vacuum"]["shutdown_error"] = self.__vacuum_manual_error
        status["vacuum_interlock"] = None if self.__vacuum_report is None else dict(self.__vacuum_report)
        return status

    def __payload(self, value):
        result = {} if not value else json.loads(value.decode("utf-8"))
        if not isinstance(result, dict):
            raise ValueError("Source command payload must be a JSON object.")
        return result

    def __command(self, name, payload, handle):
        context = handle.get_context()
        if context is None:
            handle.fail(b"Source commands require resource ownership.")
            return
        try:
            context.begin()
            payload = self.__payload(payload)
            claims = context.get_wire().get_claims()
            activity = next((claim.get_uuid() for claim in claims if claim.get_mode() == RESOURCE_ACTIVITY
                             and claim.get_uuid() in self.__claims), None)
            if name == b"source_on":
                if activity is None:
                    raise ValueError("Source startup requires the current activity claim.")
                if set(payload) - {"chopper_frequency_hz"}:
                    raise ValueError("Source start accepts only an optional chopper_frequency_hz.")
                if self.__vacuum.shutdown_requested:
                    raise ValueError("Vacuum shutdown is still requested or unconfirmed; clear it before starting the source.")
                if self.__vacuum_manual is not None:
                    raise ValueError("Vacuum-requested laser OFF is still draining or needs ownership recovery.")
                self.__core.start(activity, frequency_hz=payload.get("chopper_frequency_hz"))
                self.__heartbeat_acks.clear()
                self.__heartbeat_pending.clear()
                self.__monitor = None
                self.__start_handle = handle
                self.__start_cancelled = False
                context.check_active()
            elif name == b"source_off":
                if payload.get("session_id") and uuid.UUID(payload["session_id"]) != self.__core.session_id:
                    raise ValueError("Source off request belongs to an earlier session.")
                self.__core.stop()
                self.__stop_handles.append(handle)
            elif name == b"source_monitor":
                if activity != self.__core.owner_claim or activity is None:
                    raise ValueError("Only the source activity owner may bind a pulse monitor.")
                binding = SourceMonitorBinding.from_dict(payload)
                if binding.session_id != self.__core.session_id:
                    raise ValueError("Pulse monitor belongs to an earlier source session.")
                if (self.__core.state != "ready" or self.__core.permit_until is not None
                        or not self.__core.status()["phase_at_blocked"]):
                    raise ValueError("Bind the pulse monitor while the source is ready and blocked.")
                if binding.run_id in self.__core._retired_runs:
                    raise ValueError("Pulse monitor run has already ended.")
                monitor = self.__monitor = SourcePulseMonitor(binding, clock=self.__clock)
                key = binding.provider_id, binding.endpoint
                if key not in self.__monitor_kvs:
                    self.__monitor_kvs[key] = self.__subsystem.add_remote_kv(binding.provider_id,
                        subsystem.KVDescriptor(types.ByteTypeSpecifier(), binding.endpoint.encode(), True, True, False))
                self.__monitor_kv = self.__monitor_kvs[key]
                self.__monitor_kv.on_new_data_received(lambda value: self.__queue.put(
                    ("monitor", monitor, value, self.__clock())))
                handle.ret(b"Source pulse monitor bound for this run.")
            else:
                if set(payload) != {"session_id", "run_id", "allowed"}:
                    raise ValueError("Beam permit requires session_id, run_id, and allowed.")
                self.__core.permit(uuid.UUID(payload["session_id"]), uuid.UUID(payload["run_id"]),
                                   payload["allowed"], activity)
                handle.ret(b"Beam permission updated.")
        except Exception as exc:
            if self.__start_handle is handle:
                self.__start_cancelled = True
                self.__core.stop("Source startup was cancelled.")
            else:
                handle.fail(_bytes(exc))

    def __message(self, message):
        kind, *args = message
        if kind == "bound":
            (self.__subsystem, self.__resource, self.__providers, self.__publisher,
             self.__heartbeat_kvs, self.__frequency_kv, self.__vacuum_publisher) = args
            self.__subsystem.put_status_item(subsystem.StatusItem(
                subsystem.StatusItem.STATE_INFO, 1,
                "Vacuum shutdown requests are monitored; startup pressure gating is not enabled."))
        elif kind == "connection":
            self.__connected, = args
            if not self.__connected:
                self.__vacuum.disconnect()
                self.__core.laser_at = self.__core.target_at = float("-inf")
        elif kind == "vacuum":
            self.__vacuum.observe(*args)
        elif kind == "vacuum_release":
            scope, success, reason = args
            manual = self.__vacuum_manual
            if manual is not None and manual["scope"] is scope:
                if success:
                    self.__vacuum_manual = None
                    self.__vacuum_retry_at = self.__clock() + 1.0
                else:
                    manual["stage"] = "failed"
                    self.__vacuum_manual_error = "Vacuum-requested laser control cleanup is unconfirmed: " + reason
                for handle in self.__vacuum_manual_recovery:
                    handle.ret() if success else handle.fail(_bytes(self.__vacuum_manual_error))
                self.__vacuum_manual_recovery.clear()
        elif kind == "claim":
            claim, handle = args
            self.__claims[claim.get_uuid()] = claim
            handle.ret()
        elif kind == "release_owner":
            claim, reason, handle = args
            self.__claims.pop(claim.get_uuid(), None)
            if claim.get_uuid() == self.__core.owner_claim:
                self.__core.stop("Source activity ownership ended: " + _bytes(reason).decode(errors="replace"))
                self.__cleanup_handles.append(handle)
            else:
                handle.ret()
        elif kind == "recover":
            handle, = args
            self.__claims.clear()
            if self.__vacuum_manual is not None:
                self.__vacuum_manual_recovery.append(handle)
                manual = self.__vacuum_manual
                if manual["stage"] == "failed":
                    manual["stage"] = "reconcile"
                    scope = manual["scope"]
                    try:
                        scope.reconcile().then(lambda _scope: self.__queue.put(("vacuum_release", scope, True, ""))).catch(
                            lambda state=None, reason=b"Laser control cleanup remains unconfirmed":
                                self.__queue.put(("vacuum_release", scope, False, _bytes(reason).decode(errors="replace"))))
                    except Exception as exc:
                        self.__queue.put(("vacuum_release", scope, False, str(exc)))
            elif self.__session is None:
                if self.__core.pending is not None or self.__core.claims_held:
                    handle.fail(b"Device cleanup is still unconfirmed.")
                else:
                    if self.__core.cleanup_failed:
                        # A late release acknowledgment may have proved the
                        # scope drained after its timeout. Clear that cleanup
                        # barrier only on explicit recovery, keeping the fault
                        # latched until a fresh source-on request.
                        self.__core.recover()
                    handle.ret()
            elif self.__core.pending is not None:
                self.__core.stop("Source recovery requested.", fault=True)
                self.__cleanup_handles.append(handle)
            elif self.__session.is_active():
                self.__core.recover()
                self.__cleanup_handles.append(handle)
            else:
                self.__cleanup_handles.append(handle)
                self.__recover_invalid_session()
        elif kind == "command":
            self.__command(*args)
        elif kind == "cancel_start":
            handle, = args
            if self.__start_handle is handle:
                self.__start_cancelled = True
                self.__core.stop("Source startup cancelled.")
        elif kind == "laser":
            from chamber_ctl.subsystems.laser import LaserSyncStatus
            payload, received = args
            try:
                value = LaserSyncStatus.decode(payload)
                self.__core.update_laser(vars(value), received)
            except Exception:
                self.__core.stop("Invalid laser status received.", fault=True)
        elif kind == "target":
            from chamber_ctl.subsystems.target_controller import TargetMotionControllerState
            payload, received = args
            try:
                value = TargetMotionControllerState.decode(payload[0])
                state = vars(value)
                # The second existing status-vector entry identifies a finite
                # profile that finishes between two running-state reports.
                try:
                    from chamber_ctl.subsystems.target_motion import MotionState
                    motion = MotionState.decode(payload[1])
                    state = dict(state, profile_completed=(
                        motion.get_current_repetition() > motion.get_max_repetitions()))
                except Exception:
                    pass  # Older providers can still report running/stopped.
                self.__core.update_target(state, received)
            except Exception:
                self.__core.stop("Invalid target status received.", fault=True)
        elif kind == "complete":
            action_id, success, reason, cleanup_safe = args
            pending = self.__core.pending
            if pending is not None and pending.id == action_id and pending.kind == "laser_off":
                # Even a failed OFF must not reuse an earlier OFF observation
                # from before a cancelled ON finished executing.
                self.__vacuum_off_after = self.__clock()
            self.__core.complete(action_id, success, reason, cleanup_safe=cleanup_safe)
        elif kind == "heartbeat":
            session_id, provider, sequence, allowed, success, reason = args
            if session_id == self.__core.session_id and self.__heartbeat_pending.get(provider) == sequence:
                self.__heartbeat_pending.pop(provider, None)
                if success:
                    self.__heartbeat_acks[provider] = (allowed, self.__clock())
                elif self.__core.claims_held and not self.__core._stopping:
                    self.__core.stop("Device command watchdog could not be renewed: " + reason, fault=True)
        elif kind == "monitor":
            monitor, value, received = args
            if monitor is self.__monitor:
                try:
                    monitor.observe(value, received)
                except (ValueError, TypeError) as exc:
                    if self.__core.pulses_expected() and self.__core.run_id == monitor.binding.run_id:
                        self.__core.stop("Invalid pulse monitor observation: " + str(exc), fault=True)
        elif kind == "reconciled":
            success, reason = args
            self.__reconciling = False
            if success:
                self.__core.reconciled()
            else:
                for handle in self.__cleanup_handles:
                    handle.fail(_bytes(reason))
                self.__cleanup_handles.clear()
        elif kind == "recovery_release_done":
            self.__reconciling = False
            self.__reconcile()
        elif kind == "registration_failed":
            self.__core.stop(_bytes(args[0]).decode(errors="replace"), fault=True)
        elif kind == "close":
            self.__core.stop("Source service closing.")

    def __reconcile(self):
        if self.__reconciling:
            return
        self.__reconciling = True
        try:
            self.__session.reconcile().then(lambda _session: self.__queue.put(("reconciled", True, ""))).catch(
                lambda state=None, reason=b"Lower resource cleanup remains unconfirmed":
                    self.__queue.put(("reconciled", False, _bytes(reason).decode(errors="replace"))))
        except Exception as exc:
            self.__queue.put(("reconciled", False, str(exc)))

    def __recover_invalid_session(self):
        # Release surviving claims independently; never force peer recovery.
        if self.__reconciling:
            return
        self.__reconciling = True
        try:
            self.__session.release(b"Explicit source recovery; releasing surviving device claims.").then(
                lambda _session: self.__queue.put(("recovery_release_done",))).catch(
                lambda *args, **kwargs: self.__queue.put(("recovery_release_done",)))
        except Exception as exc:
            self.__queue.put(("reconciled", False, str(exc)))

    def __action(self, action):
        if action.kind == "cancel":
            if self.__waiting_commands.pop(action.id, None) is not None:
                self.__queue.put(("complete", action.id, False, "Source command cancelled before dispatch.", True))
                return
            event = self.__events.get(action.id)
            if event is not None:
                try:
                    event.cancel(b"Source operation cancelled.")
                except Exception:
                    pass  # Completion is still polled; failure never means drained.
            elif self.__core.pending is not None and self.__core.pending.kind == "acquire" and self.__session is not None:
                self.__session.release(b"Source startup cancelled before acquisition completed.")
            return

        def complete(success, reason="", cleanup_safe=True):
            self.__queue.put(("complete", action.id, success, _bytes(reason).decode(errors="replace"), cleanup_safe))

        pending = self.__core.pending
        if pending is None or pending.id != action.id:
            return
        if ((self.__core._stopping or self.__core.fault_latched)
                and action.kind not in ("laser_off", "target_stop", "chopper_off", "release")):
            complete(False, "Source command cancelled before dispatch.")
            return

        try:
            if action.kind == "acquire":
                self.__session = self.__session_factory(self.__subsystem,
                    [(uuids.UUID_LASER_CONTROLLER, b"control"), (uuids.UUID_TARGET_CONTROLLER, b"control")],
                    mode=RESOURCE_ACTIVITY, purpose="Source operation " + str(self.__core.session_id))
                self.__session.acquire().then(lambda _session: complete(True)).catch(
                    lambda state=None, reason=b"Device claims unavailable":
                        complete(False, reason, self.__session.get_state() == "released"))
            elif action.kind == "release":
                self.__session.release(b"Source is OFF; releasing device ownership.").then(lambda _session: complete(True)).catch(
                    lambda state=None, reason=b"Device cleanup failed": complete(False, reason, False))
            elif action.kind == "configure":
                self.__session.set(self.__frequency_kv, self.__core.frequency_hz).then(
                    lambda _value: complete(True)).catch(
                    lambda state=None, reason=b"Chopper frequency configuration failed": complete(False, reason))
            else:
                target, _endpoint = self.COMMANDS[action.kind]
                if action.kind in ("laser_on", "target_start") and not self.__heartbeat_ready(target):
                    self.__waiting_commands[action.id] = action
                    return
                self.__events[action.id] = self.__session.call(self.__providers[action.kind], b"", [target])
        except Exception as exc:
            complete(False, str(exc), self.__session is None or self.__session.get_state() == "released")

    def __heartbeat_ready(self, provider):
        allowed, received = self.__heartbeat_acks.get(provider, (False, float("-inf")))
        return allowed and self.__clock() - received < 0.5

    def __publish_commands(self):
        # Run on the decision worker. A separate timer must not conceal a stuck
        # controller by continuing to authorize its last output indefinitely.
        session = self.__session
        if session is None or not session.is_active() or self.__core.session_id is None:
            return
        for provider, remote in self.__heartbeat_kvs.items():
            if provider in self.__heartbeat_pending:
                continue
            allowed = (self.__core.can_fire() if provider == uuids.UUID_LASER_CONTROLLER
                       else not self.__core.fault_latched and not self.__core.cleanup_failed)
            self.__heartbeat_sequence += 1
            sequence, source_session = self.__heartbeat_sequence, self.__core.session_id
            self.__heartbeat_pending[provider] = sequence

            def done(success, reason=b"", *, provider=provider, sequence=sequence,
                     source_session=source_session, allowed=allowed):
                self.__queue.put(("heartbeat", source_session, provider, sequence, allowed,
                                  success, _bytes(reason).decode(errors="replace")))
            try:
                session.set(remote, CommandHeartbeat(source_session, sequence, allowed).encode()).then(
                    lambda _value, done=done: done(True)).catch(
                    lambda state=None, reason=b"Heartbeat rejected", done=done: done(False, reason))
            except Exception as exc:
                done(False, str(exc))

    def __laser_off_observed(self):
        core = self.__core
        threshold = self.__vacuum.request_at if self.__vacuum.request_at is not None else float("-inf")
        return (self.__connected and core._fresh(core.laser_at) and core.laser_at >= threshold
                and core.laser_at > self.__vacuum_off_after
                and core.laser is not None and core.laser.get("waveform_connected") is True
                and core.laser.get("laser_on") is False)

    def __release_vacuum_operator(self, manual):
        manual["stage"] = "release"
        manual["deadline"] = self.__clock() + self.__core.command_seconds
        scope = manual["scope"]
        try:
            scope.release(b"Vacuum-requested laser OFF completed; release operator control.").then(
                lambda _scope: self.__queue.put(("vacuum_release", scope, True, ""))).catch(
                lambda state=None, reason=b"Operator cleanup failed": self.__queue.put(
                    ("vacuum_release", scope, False, _bytes(reason).decode(errors="replace"))))
        except Exception as exc:
            self.__queue.put(("vacuum_release", scope, False, str(exc)))

    def __process_vacuum(self):
        core, manual = self.__core, self.__vacuum_manual
        requested = self.__vacuum.shutdown_requested
        if requested and (core.claims_held or core.pending is not None or core.state not in ("off", "faulted")):
            core.stop(self.__vacuum.reason, fault=True)
        if manual is not None:
            event = manual.get("event")
            if manual["stage"] == "event":
                if not event.is_in_progress():
                    self.__vacuum_off_after = self.__clock()
                    if event.get_event_state() != EVENT_OK:
                        self.__vacuum_manual_error = "Vacuum-requested laser OFF failed: " + _bytes(
                            event.get_reason() or b"Unknown error").decode(errors="replace")
                    self.__release_vacuum_operator(manual)
                elif self.__clock() >= manual["deadline"]:
                    self.__vacuum_off_after = self.__clock()
                    self.__vacuum_manual_error = "Vacuum-requested laser OFF timed out; cleanup is unconfirmed."
                    try:
                        event.cancel(b"Vacuum-requested laser OFF timed out.")
                    except Exception as exc:
                        self.__vacuum_manual_error += " Cancellation failed: " + str(exc)
                    finally:
                        # Release waits for provider operations to drain; a
                        # timeout never turns an in-flight command into OFF proof.
                        self.__release_vacuum_operator(manual)
            elif manual["stage"] == "release" and self.__clock() >= manual["deadline"]:
                self.__vacuum_manual_error = "Vacuum-requested laser control is still draining; cleanup remains unconfirmed."
            return
        managed = core.claims_held or core.pending is not None or bool(self.__events) or bool(self.__waiting_commands)
        if (not requested or managed or self.__subsystem is None or not self.__connected
                or self.__clock() < self.__vacuum_retry_at):
            return
        if self.__laser_off_observed():
            self.__vacuum_manual_error = None
            return
        # A raw manual laser activity can exist while the managed source is
        # idle. Use its ordinary operator-compatible OFF endpoint, without
        # taking over that activity or commanding its target/chopper.
        scope = self.__session_factory(self.__subsystem,
            [(uuids.UUID_LASER_CONTROLLER, b"control")], mode=RESOURCE_OPERATOR,
            purpose="Vacuum-requested laser OFF")
        manual = self.__vacuum_manual = dict(scope=scope, stage="event", event=None,
            deadline=self.__clock() + core.command_seconds)
        try:
            manual["event"] = scope.call(self.__providers["laser_off"], b"", [uuids.UUID_LASER_CONTROLLER])
        except Exception as exc:
            self.__vacuum_off_after = self.__clock()
            self.__vacuum_manual_error = "Vacuum-requested laser OFF could not be sent: " + str(exc)
            self.__release_vacuum_operator(manual)

    def __update_vacuum_report(self):
        # Only a completed decision cycle advances this heartbeat. DDS may
        # republish the same bytes, which the vacuum consumer treats as stale.
        core = self.__core
        managed = (core.claims_held or core.pending is not None
                   or core.state not in ("off", "faulted"))
        enabling = (core.pending is not None and core.pending.kind == "laser_on") or any(
            action.kind == "laser_on" for action in self.__waiting_commands.values())
        cleanup_only = (core._stopping and core._stage in ("stop_target", "stop_chopper", "release"))
        known_off = self.__laser_off_observed()
        # Gas shutdown waits for laser OFF, not target/chopper stop or resource
        # release. Their independent cleanup may continue or fail afterward.
        # An OFF-only operator request likewise cannot subsequently enable it.
        safe = known_off and not enabling and (not managed or cleanup_only)
        running = bool(not safe and (managed or (core.laser and core.laser.get("laser_on") is True)))
        self.__vacuum_sequence += 1
        self.__vacuum_report = dict(boot_id=self.__vacuum_boot, sequence=self.__vacuum_sequence,
            running=running, safe_to_stop_flow=bool(safe),
            shutdown_request_id=self.__vacuum.acknowledgement(safe))
        if self.__vacuum_publisher is not None:
            self.__vacuum_publisher.value = json.dumps(self.__vacuum_report, allow_nan=False).encode()

    def __settle_handles(self):
        core = self.__core
        terminal = core.pending is None and not core.claims_held
        failure = core.reason or "Source startup stopped."
        if core.cleanup_reason and core.cleanup_reason != failure:
            failure += " Cleanup: " + core.cleanup_reason
        if self.__start_handle is not None:
            if core.state == "ready" and not self.__start_cancelled:
                try:
                    self.__start_handle.get_context().check_active()
                except RuntimeError:
                    self.__message(("cancel_start", self.__start_handle))
                else:
                    handle, self.__start_handle = self.__start_handle, None
                    handle.ret(json.dumps({"session_id": str(core.session_id)}).encode())
            elif core.cleanup_failed or terminal:
                handle, self.__start_handle = self.__start_handle, None
                handle.fail(_bytes(failure))
        if not self.__reconciling and (core.cleanup_failed or terminal):
            for handle in self.__stop_handles + self.__cleanup_handles:
                if core.cleanup_failed:
                    handle.fail(_bytes(failure))
                else:
                    handle.ret(json.dumps({"state": core.state, "session_id": str(core.session_id) if core.session_id else None}).encode())
            self.__stop_handles.clear()
            self.__cleanup_handles.clear()
            if terminal:
                self.__session = None
        if self.__clock() - self.__last_feedback >= 2.0:
            self.__last_feedback = self.__clock()
            for handle in ([self.__start_handle] if self.__start_handle else []) + self.__stop_handles + self.__cleanup_handles:
                detail = core.reason or core.startup_detail() or core._stage.replace("_", " ")
                handle.feedback(_bytes("Source " + core.state + (": " + detail if detail else "")))

    def process_once(self):
        """Service one deterministic worker tick; injected clients enable tests."""
        for _ in range(1000):
            try:
                message = self.__queue.get_nowait()
            except queue.Empty:
                break
            self.__message(message)
        if self.__start_handle is not None and not self.__start_cancelled:
            try:
                self.__start_handle.get_context().check_active()
            except RuntimeError:
                self.__message(("cancel_start", self.__start_handle))
        for identity, event in list(self.__events.items()):
            if not event.is_in_progress():
                self.__events.pop(identity)
                self.__message(("complete", identity, event.get_event_state() == EVENT_OK,
                                _bytes(event.get_reason() or b"").decode(errors="replace"), True))
        if (self.__session is not None and self.__core.claims_held and not self.__core._stopping
                and not self.__core.cleanup_failed and not self.__session.is_active()):
            self.__core.stop("Device resource ownership was lost.", fault=True)
        self.__process_vacuum()
        self.__core.tick()
        monitor = self.__monitor
        if monitor is not None:
            expected = (self.__core.run_id == monitor.binding.run_id and self.__core.pulses_expected())
            reason = monitor.check(expected=expected)
            if reason is not None:
                self.__core.stop(reason, fault=True)
        self.__publish_commands()
        for identity, action in list(self.__waiting_commands.items()):
            if self.__core.pending is None or self.__core.pending.id != identity:
                self.__waiting_commands.pop(identity)
            elif not self.__core._stopping and not self.__core.fault_latched and self.__heartbeat_ready(self.COMMANDS[action.kind][0]):
                self.__waiting_commands.pop(identity)
                self.__action(action)
        for action in self.__core.take_actions():
            self.__action(action)
        self.__settle_handles()
        self.__update_vacuum_report()
        if self.__publisher is not None and self.__clock() - self.__last_publish >= self.TICK_SECONDS:
            self.__last_publish = self.__clock()
            self.__publisher.value = json.dumps(self.get_status(), allow_nan=False).encode()
            summary = self.__core.state, self.__core.reason
            if summary != self.__last_status_item:
                self.__last_status_item = summary
                self.__subsystem.put_status_item(subsystem.StatusItem(
                    subsystem.StatusItem.STATE_ALARM if self.__core.fault_latched else subsystem.StatusItem.STATE_INFO,
                    0, "Source " + self.__core.state + (": " + self.__core.reason if self.__core.reason else "")))

    def __run(self):
        while not self.__stop_worker.is_set():
            try:
                self.process_once()
            except Exception as exc:
                self.__error = exc
                self.__core.stop("Source worker failed: " + str(exc), fault=True)
            self.__stop_worker.wait(self.TICK_SECONDS)

    def ok(self):
        return not self.__closed and self.__error is None and self.__client.ok()

    def close(self, timeout=10.0):
        if self.__closed:
            return
        self.__queue.put(("close",))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.__worker is None:
                self.process_once()
            if (self.__queue.empty() and not self.__core.claims_held and self.__core.pending is None
                    and self.__vacuum_manual is None):
                break
            time.sleep(self.TICK_SECONDS)
        self.__closed = True
        self.__stop_worker.set()
        if self.__worker is not None:
            self.__worker.join(timeout=2.0)
        self.__remove_connection_listener()
        self.__client.close()


def main(stop_event, *, backend=Backend.HARDWARE):
    source = SourceController(backend=backend)
    print("Source controller started.")
    try:
        while source.ok() and not (stop_event is not None and stop_event.is_set()):
            time.sleep(0.1)
    except KeyboardInterrupt:
        pass
    finally:
        source.close()
        print("Source controller stopped.")


if __name__ == "__main__":
    main(None)
