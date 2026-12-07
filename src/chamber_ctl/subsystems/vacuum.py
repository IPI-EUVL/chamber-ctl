"""DDS ownership, pressure regulation and telemetry for vacuum instrumentation."""

import json
import math
import queue
import threading
import time
import traceback
import uuid
from dataclasses import asdict, replace
from typing import Callable

from ipi_ecs.core import daemon, tcp
from ipi_ecs.dds import client, types, subsystem
from ipi_ecs.dds.magics import OP_OK
from ipi_ecs.dds.resources import ActivityResourcePolicy, ResourceRequirement, RESOURCE_ACTIVITY, RESOURCE_OPERATOR
from ipi_ecs.dds.subsystem import StatusItem
from ipi_ecs.logging.client import LogClient

from chamber_ctl.subsystems import uuids
from chamber_ctl.subsystems.vacuum_provider import VacuumConfig, VacuumProvider, load_config, status_to_dict
from chamber_ctl.subsystems.vacuum_runtime import PressureRuntime
from chamber_ctl.subsystems.vacuum_settings import PressureSettingsStore
from chamber_ctl.subsystems.vacuum_gas import GasFlowGate, GatedVacuumProvider
from chamber_ctl.vacuum_alarm import AlarmMonitor, AlarmTone, alarm_audio_mode


def create_hardware_provider() -> VacuumProvider:
    from chamber_ctl.subsystems.vacuum_hardware import HardwareVacuumProvider
    return HardwareVacuumProvider(load_config())


def create_simulated_provider() -> VacuumProvider:
    from chamber_ctl.subsystems.vacuum_sim import SimulatedVacuumProvider
    return SimulatedVacuumProvider()


def decode_setpoint_request(payload) -> tuple[str, float, int | None]:
    if isinstance(payload, (list, tuple, bytearray)):
        payload = bytes(payload)
    if isinstance(payload, bytes):
        payload = payload.decode("utf-8")
    data = json.loads(payload)
    if not isinstance(data, dict) or set(data) not in (
            {"channel_id", "value"}, {"channel_id", "value", "gas_generation"}):
        raise ValueError("Setpoint request must contain channel_id, value and gas_generation for positive flow")
    channel_id, value = data["channel_id"], data["value"]
    if not isinstance(channel_id, str) or not channel_id.strip():
        raise ValueError("channel_id must be a nonempty string")
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError("Setpoint must be a finite number")
    generation = data.get("gas_generation")
    if generation is not None and (type(generation) is not int or generation < 0):
        raise ValueError("gas_generation must be a nonnegative integer")
    if value > 0 and generation is None:
        raise ValueError("Positive flow requires the current gas_generation")
    return channel_id, float(value), generation


class VacuumControllerSubsystem:
    def __init__(self, provider_factory: Callable[[], VacuumProvider] | None = None,
                 *, alarm_tone_factory=AlarmTone, settings_store=None):
        self._run = True
        self._closed = False
        self._did_config = False
        self._subsystem = None
        self._publisher = None
        self._status_item = None
        self._startup_status_item = None
        self._queue = queue.Queue()
        self._gas_off_queue = queue.Queue()
        self._queue_lock = threading.Lock()
        self._worker_finished = False
        self._worker_done = threading.Event()
        raw_provider = (create_hardware_provider if provider_factory is None else provider_factory)()
        self._gas = GasFlowGate()
        self._gas.inhibit()
        self._provider = GatedVacuumProvider(raw_provider, self._gas)
        self._config = getattr(self._provider, "config", VacuumConfig())
        self._snapshot = self._provider.get_hardware_status()
        self._boot_id = str(uuid.uuid4())
        self._sequence = 0
        self._poll_timing = {}
        self._control_error = None
        self._control_fault_recovered = False
        self._source_kv = None
        self._source_epoch = 0
        store = settings_store or PressureSettingsStore()
        self._settings_store = store
        self._settings_queue = queue.Queue()
        self._settings_pending = False
        self._settings_error = None
        self._settings_done = threading.Event()
        try:
            pressure_settings = store.load()
        except Exception as exc:
            pressure_settings = None
            self._control_error = f"Cannot load pressure settings: {exc}"
        if pressure_settings is None and self._snapshot.backend == "simulation":
            from chamber_ctl.subsystems.vacuum_sim import simulation_pressure_settings
            pressure_settings = simulation_pressure_settings()
        self._pressure = PressureRuntime(self._provider, settings=pressure_settings)
        self._pressure.set_controller_fault(self._control_error is not None)
        self._control_state = {**self._pressure.state, **self._gas.state()}
        self._alarm = alarm_tone_factory()
        self._alarm_monitor = AlarmMonitor(timeout_s=max(5.0, self._config.stale_after_s))
        self._alarm_monitor.start()
        self._log_lock = threading.Lock()
        self._logged_states = {}

        c_uuid = uuid.uuid4()
        self._logger_sock = tcp.TCPClientSocket()
        self._logger_sock.connect(("127.0.0.1", 11751))
        self._logger_sock.start()
        self._logger = LogClient(self._logger_sock, origin_uuid=c_uuid)
        self._log_configuration()
        self._client = client.DDSClient(c_uuid, logger=self._logger)
        self._remove_connection_listener = self._client.add_connection_epoch_listener(
            self._on_source_connection, replay_current=True)
        self._client.when_ready().then(self._on_ready)
        self._daemon = daemon.Daemon(exception_handler=self.handle_exception)
        self._daemon.add(self._worker)
        self._daemon.add(self._publish_worker)
        self._daemon.add(self._settings_worker)
        self._daemon.start()

    def _log(self, message, level="INFO", **data):
        try:
            with self._log_lock:
                self._logger.log(message, level=level, l_type="SW", subsystem="Vacuum Controller", **data)
            return True
        except Exception:
            # A stopped logger or failed serialization must never interrupt a
            # gas command, its confirmation, or the control watchdog.
            return False

    def _log_command_result(self, action, ok, message, **data):
        self._log(f"Vacuum {action} {'completed' if ok else 'failed'}: {message}",
                  "INFO" if ok else "WARNING", event="vacuum_command_result",
                  action=action, ok=bool(ok), **data)

    def _log_configuration(self):
        self._log("Vacuum controller starting; gas permission is OFF", event="vacuum_started",
                  backend=self._snapshot.backend, configuration=asdict(self._config))
        if self._snapshot.backend == "hardware":
            for channel in self._config.mfcs:
                missing = [name for name in ("measurement_units", "frame_setpoint_units")
                           if getattr(channel, name) is None]
                if missing:
                    self._log(f"Vacuum {channel.channel_id}: ordinary-frame units are unset "
                              f"({', '.join(missing)}); legacy manual readback assumes {channel.units}. "
                              "Set these fields to the instrument's actual serial-frame units; PID is unavailable.",
                              "WARNING", event="vacuum_configuration_warning", channel_id=channel.channel_id,
                              command_units=channel.units, missing_settings=missing)

    def _log_transition(self, key, signature, message, level="INFO", *, throttle=False, **data):
        previous = self._logged_states.get(key)
        now = time.monotonic()
        if previous is not None:
            old_signature, old_level, timestamp = previous
            if old_signature == signature:
                return
            # Changing numeric error detail must not become one log per poll.
            # Recovery (a severity change) is always immediate.
            if throttle and old_level == level and now - timestamp < 5:
                return
        if self._log(message, level, **data):
            self._logged_states[key] = (signature, level, now)

    def _log_state(self, state):
        # Called only by the publisher: no measured values/heartbeat sequences
        # participate in the change keys, and PID updates are not command logs.
        if not hasattr(self, "_logged_states"):
            self._logged_states = {}
        for kind in ("gauges", "mfcs"):
            for channel in state[kind]:
                error = channel.get("error")
                healthy = bool(channel["connected"] and not error)
                signature = (channel["connected"], error, channel.get("writes_enabled"), channel.get("pid_ready"))
                self._log_transition((kind, channel["channel_id"]), signature,
                    f"Vacuum {channel['channel_id']} {'available' if healthy else 'unavailable'}"
                    + (f": {error}" if error else ""),
                    "INFO" if healthy else "WARNING", throttle=not healthy,
                    event="vacuum_channel_state", channel_kind=kind, **channel)
                if kind == "gauges" and (channel.get("health_sample_time") is not None or channel.get("health_error")):
                    health_error = channel.get("health_error")
                    severity = channel.get("health_severity")
                    health_message = health_error or channel.get("health_message") or "Gauge health available"
                    level = "WARNING" if health_error or severity in ("warning", "error") else "INFO"
                    self._log_transition(("gauge_health", channel["channel_id"]),
                        (channel.get("health_code"), severity, health_error),
                        f"Vacuum {channel['channel_id']} health: {health_message}", level,
                        event="vacuum_gauge_health", channel_id=channel["channel_id"],
                        health_code=channel.get("health_code"), health_severity=severity,
                        health_message=channel.get("health_message"), health_error=health_error)
        control = state["control"]
        timing = state.get("polling", {})
        if timing:
            overrun = timing["overrun"]
            self._log_transition("polling", overrun,
                "Vacuum polling exceeds the configured interval" if overrun else "Vacuum polling meets the configured interval",
                "WARNING" if overrun else "INFO", event="vacuum_poll_timing", **timing)
        faults = tuple(dict.fromkeys(control.get("faults", ())))
        alarms = tuple(dict.fromkeys(control.get("alarms", ())))
        level = "ERROR" if faults else "WARNING" if alarms else "INFO"
        self._log_transition("faults", (faults, alarms),
            "Vacuum faults: " + "; ".join(faults or alarms) if faults or alarms else "Vacuum faults cleared",
            level, throttle=bool(faults or alarms), event="vacuum_fault_state",
            faults=list(faults), alarms=list(alarms),
            controller_fault=control.get("controller_fault"),
            pressure_mtorr=control.get("pressure_mtorr"), flow_sccm=control.get("flow_sccm"))
        fields = ("configured", "mode", "enabled", "gas_flow_enabled", "gas_stop_pending", "gas_stop_confirmed",
                  "shutdown_requested", "shutdown_request_id", "source_state", "controller_fault_latched")
        summary = {key: control.get(key) for key in fields}
        signature = tuple(summary.values())
        self._log_transition("control", signature,
            f"Vacuum state: {summary['mode']}; gas {'enabled' if summary['gas_flow_enabled'] else 'OFF'}; "
            f"zero confirmed={summary['gas_stop_confirmed']}; source shutdown requested={summary['shutdown_requested']}",
            event="vacuum_control_state", **summary)

    def handle_exception(self, exc):
        self._log("".join(traceback.format_exception(type(exc), exc, exc.__traceback__)), level="ERROR")

    def _on_ready(self, _=None):
        if self._did_config:
            return
        self._did_config = True
        handle = self._client.register_subsystem("Vacuum Controller", uuids.UUID_VACUUM_CONTROLLER)
        self._subsystem = handle
        control = handle.add_resource(b"control", ActivityResourcePolicy())
        control.on_claim(self._on_claim).on_release(self._on_release).on_recover(self._on_recover)
        ordinary = [ResourceRequirement(b"control", (RESOURCE_ACTIVITY, RESOURCE_OPERATOR))]
        self._publisher = handle.get_kv_property(b"state", False, True, True)
        self._publisher.set_type(types.ByteTypeSpecifier())
        handle.add_event_handler(b"set_mfc_setpoint").set_resources(ordinary).on_called(
            self._on_setpoint).set_types(types.ByteTypeSpecifier(), types.ByteTypeSpecifier())
        handle.add_event_handler(b"pressure_control").set_resources(ordinary).on_called(
            self._on_pressure_command).set_types(types.ByteTypeSpecifier(), types.ByteTypeSpecifier())
        # Silence or a cached safe-stop state never authorizes gas shutdown.
        self._source_kv = handle.add_remote_kv(uuids.UUID_SOURCE_CONTROLLER,
            subsystem.KVDescriptor(types.ByteTypeSpecifier(), b"vacuum_interlock", True, True, False))
        self._source_kv.on_new_data_received(self._on_source_state)
        handle.register_resources().catch(
            lambda *args, **kwargs: self._log(f"Vacuum control registration failed: {args} {kwargs}", "ERROR"))
        # The publisher thread exclusively owns the local watchdog and audio.

    def _on_claim(self, _requester, _claim, handle):
        handle.ret()

    def _on_release(self, _claim, _reason, handle):
        # Manual flow setpoints persist in the instrument. Releasing a GUI claim
        # does not issue an implicit zero or change another operator's setting.
        # The queue barrier waits for already running serial operations to finish.
        self._cleanup_barrier(handle)

    def _on_recover(self, _action, handle):
        self._cleanup_barrier(handle)

    def _cleanup_barrier(self, handle):
        with self._queue_lock:
            finished = self._worker_finished
            if not finished:
                self._queue.put(("barrier", None, handle))
        if finished:
            # DDS disconnect can request cleanup after the serial worker exits.
            # Its finished marker is set only after ports have been closed.
            handle.ret()

    @staticmethod
    def _respond(handle, ok, message):
        handle.ret(OP_OK + json.dumps({"ok": bool(ok), "message": str(message)}, allow_nan=False).encode("utf-8"))

    def _on_setpoint(self, _requester, payload, handle):
        try:
            command = decode_setpoint_request(payload)
            with self._queue_lock:
                if not self._run or self._worker_finished:
                    raise ValueError("Vacuum controller is shutting down")
                if self._queue.qsize() >= 32:
                    raise ValueError("Vacuum controller command queue is busy")
                self._queue.put(("setpoint", command, handle))
        except (TypeError, ValueError, UnicodeError) as exc:
            self._log_command_result("setpoint", False, str(exc), phase="admission")
            self._respond(handle, False, str(exc))

    def _execute_setpoint(self, command, handle):
        channel_id, value, gas_generation = command
        configured = next((item for item in self._config.mfcs if item.channel_id == channel_id), None)
        log_data = dict(channel_id=channel_id, requested_value=value,
                        units=configured.units if configured else None, gas_generation=gas_generation)
        try:
            if value > 0 and not self._gas.allows_positive(gas_generation):
                raise ValueError("Enable gas flow and submit a fresh setpoint; gas permission is disabled or changed")
            pressure = getattr(self, "_pressure", None)
            if pressure is not None and pressure.blocks_manual(channel_id):
                raise ValueError("Pressure control owns this MFC; use pressure settings or Stop / protect")
            state = status_to_dict(self._provider.get_hardware_status(), stale_after_s=self._config.stale_after_s)
            channel = next((item for item in state["mfcs"] if item["channel_id"] == channel_id), None)
            if channel is None:
                raise ValueError(f"Unknown MFC channel {channel_id}")
            if not math.isfinite(value) or not 0 <= value <= channel["full_scale"]:
                raise ValueError(f"Setpoint must be between 0 and {channel['full_scale']:g} {channel['units']}")
            if not channel["connected"]:
                raise ValueError(channel["error"] or "MFC is unavailable")
            if not channel["writes_enabled"]:
                raise ValueError("MFC writes are disabled; verify gas, units and full scale in vacuum-settings.json")
            context = handle.get_context()
            if context is None:
                raise ValueError("A vacuum control claim is required")
            # Admission was checked by DDS; authority can expire while queued.
            context.begin()
            ok, message = self._provider.set_mfc_setpoint(channel_id, value, expected_generation=gas_generation)
            self._snapshot = self._provider.get_hardware_status()
            self._log_command_result("setpoint", ok, message, **log_data)
            self._respond(handle, ok, message)
        except Exception as exc:
            self._log_command_result("setpoint", False, str(exc), **log_data)
            self._respond(handle, False, str(exc))

    def _on_pressure_command(self, _requester, payload, handle):
        action = "pressure_control"
        try:
            data = json.loads(bytes(payload).decode() if not isinstance(payload, str) else payload)
            if not isinstance(data, dict) or data.get("action") not in {
                    "configure", "enable", "disable", "gas_enable", "gas_disable", "clear_fault"}:
                raise ValueError("Unknown pressure control action")
            action = data["action"]
            expected = {"action", "settings"} if data["action"] == "configure" else \
                {"action", "gas_generation"} if data["action"] in {"enable", "gas_enable"} else {"action"}
            if set(data) != expected:
                raise ValueError("Unexpected pressure command fields")
            if "gas_generation" in data and (type(data["gas_generation"]) is not int or data["gas_generation"] < 0):
                raise ValueError("gas_generation must be a nonnegative integer")
            with self._queue_lock:
                if not self._run or self._worker_finished:
                    raise ValueError("Vacuum controller unavailable or busy")
                if data["action"] == "gas_disable":
                    context = handle.get_context()
                    if context is None:
                        raise ValueError("A vacuum control claim is required")
                    context.begin()
                    # Permission changes immediately, without waiting behind
                    # ordinary queued requests. Only the serial worker does I/O.
                    self._gas.inhibit()
                    if self._gas_off_queue.qsize() >= 32:
                        raise ValueError("Gas is inhibited; zero confirmation is already pending")
                    self._gas_off_queue.put(handle)
                    return
                if self._queue.qsize() >= 32:
                    raise ValueError("Vacuum controller unavailable or busy")
                self._queue.put(("pressure", data, handle))
        except Exception as exc:
            self._log_command_result(action, False, str(exc), phase="admission")
            self._respond(handle, False, str(exc))

    def _on_source_state(self, payload):
        try:
            report = json.loads(bytes(payload).decode())
        except (ValueError, TypeError, UnicodeError):
            report = None
        with self._queue_lock:
            if self._run and not self._worker_finished and self._queue.qsize() < 32:
                self._queue.put(("source", (report, time.monotonic(), self._source_epoch), None))

    def _on_source_connection(self, event):
        with self._queue_lock:
            self._source_epoch += 1
            self._pressure.source.invalidate(connected=event.ready)

    def _execute_pressure(self, command, handle):
        action = command["action"]
        try:
            context = handle.get_context()
            if context is None:
                raise ValueError("A vacuum control claim is required")
            context.begin()
            if action == "configure":
                if self._settings_pending:
                    raise ValueError("Pressure settings are still being saved")
                self._pressure.configure(command["settings"], persist=False)
                self._settings_pending = True
                self._settings_queue.put((self._pressure.settings, handle))
                self._control_tick()
                return
            elif action == "enable":
                if not self._gas.allows_positive(command["gas_generation"]):
                    raise ValueError("Enable gas flow before starting regulation; gas permission may have changed")
                self._refresh()
                if not self._gas.allows_positive(command["gas_generation"]):
                    raise ValueError("Gas permission changed while starting regulation")
                self._pressure.enable(self._snapshot)
                message = "Pressure regulation started"
            elif action == "gas_enable":
                self._gas.enable(expected_generation=command["gas_generation"])
                message = "Gas flow permission enabled; apply a setpoint or start regulation to flow gas"
            elif action == "clear_fault":
                self._clear_control_fault()
                message = "Latched controller fault cleared; gas and regulation permissions are unchanged"
            else:
                self._pressure.disable()
                message = "Stop requested; maintaining the pressure setpoint until the source confirms safe shutdown"
            self._control_tick()
            if action == "enable" and not self._pressure.regulator.enabled:
                raise ValueError("Start regulation was superseded by Gas OFF")
            if action == "gas_enable" and not self._gas.enabled:
                raise ValueError("Enable gas flow was superseded by Gas OFF")
            self._log_command_result(action, True, message)
            self._respond(handle, True, message)
        except Exception as exc:
            self._log_command_result(action, False, str(exc))
            self._respond(handle, False, str(exc))

    def _clear_control_fault(self):
        # Run the same bounded worker observation/control step before admitting
        # an explicit clear. Clearing never grants gas permission or PID intent.
        self._refresh()
        self._control_tick()
        faults = list(self._control_state.get("faults", ()))
        if ((self._control_error and (not self._control_fault_recovered
                                     or not self._control_state.get("configured")))
                or faults or self._settings_pending or self._settings_error):
            detail = "; ".join(faults) or self._settings_error or "controller recovery is not confirmed"
            raise ValueError("Cannot clear the latched controller fault while faults remain: " + detail)
        self._control_error = None
        self._control_fault_recovered = False
        self._pressure.set_controller_fault(False)

    def _settings_worker(self, stop_flag):
        # Persistence uses the experiment library, as laser tuning does, but a
        # busy database or disk must not block the serial/control worker.
        try:
            while self._run and stop_flag.run():
                try:
                    settings, handle = self._settings_queue.get(timeout=.1)
                except queue.Empty:
                    continue
                try:
                    self._settings_store.save(settings)
                    self._settings_error = None
                    self._log_command_result("configure", True, "Pressure settings applied and saved",
                                             settings=settings.to_dict())
                    self._respond(handle, True, "Pressure settings applied and saved")
                except Exception as exc:
                    self._settings_error = f"Pressure settings applied but NOT saved: {exc}"
                    self._log_command_result("configure", False, self._settings_error,
                                             settings=settings.to_dict())
                    self._respond(handle, False, self._settings_error)
                finally:
                    self._settings_pending = False
        finally:
            while not self._settings_queue.empty():
                _settings, handle = self._settings_queue.get_nowait()
                self._respond(handle, False, "Pressure settings applied but controller stopped before saving")
            self._settings_done.set()

    def _control_tick(self):
        if not hasattr(self, "_pressure"):
            return
        try:
            gas = getattr(self, "_gas", None)
            started_enabled = gas.enabled if gas is not None else True
            if gas is not None and not gas.enabled:
                self._pressure.stop_for_gas_off()
                gas.reconcile_zero(self._provider, self._snapshot)
                self._snapshot = self._provider.get_hardware_status()
            self._control_state = self._pressure.tick(self._snapshot)
            self._snapshot = self._provider.get_hardware_status()
            if gas is not None:
                # OFF may arrive during bounded I/O. Follow any in-flight
                # operation with zero before completing this control iteration.
                if started_enabled and not gas.enabled:
                    self._pressure.stop_for_gas_off()
                    gas.reconcile_zero(self._provider, self._snapshot)
                    self._snapshot = self._provider.get_hardware_status()
                    self._control_state = self._pressure.tick(self._snapshot)
                gas_state = gas.state()
                self._control_state = {**self._control_state, **gas_state}
                self._control_state["faults"] = list(dict.fromkeys(
                    self._control_state["faults"] + gas_state["gas_faults"]))
                self._control_state["alarm_active"] = bool(
                    self._control_state["faults"] or self._control_state["alarms"])
        except Exception as exc:
            self._control_error = self._control_error or f"Pressure control failed: {exc}"
            self._control_fault_recovered = False
            self._pressure.set_controller_fault(True)
            self._control_state = {**self._control_state, "alarm_active": True,
                "faults": [self._control_error], "shutdown_requested": True,
                "shutdown_request_id": self._pressure.request_shutdown()}
            # Do not advance progress on an unsuccessful control iteration.
            self.handle_exception(exc)
            return
        self._control_fault_recovered = self._control_error is not None
        self._sequence += 1

    def _drain_gas_off(self):
        handles = []
        while True:
            try:
                handles.append(self._gas_off_queue.get_nowait())
            except queue.Empty:
                break
        if not handles:
            return
        self._control_tick()
        confirmed = self._gas.state()["gas_stop_confirmed"]
        message = "Gas OFF: all MFC zero setpoints confirmed; regulation disabled" if confirmed else \
            "Gas commands inhibited and regulation disabled; zero setpoint NOT confirmed for every MFC"
        for handle in handles:
            self._log_command_result("gas_disable", confirmed, message,
                                     gas_faults=self._gas.state()["gas_faults"])
            self._respond(handle, confirmed, message)

    def _refresh(self):
        try:
            self._snapshot = self._provider.refresh_hardware_status()
        except Exception as exc:
            # Preserve channel identity, but never present last success as live.
            reason = f"Vacuum polling failed: {exc}"
            self._snapshot = replace(self._snapshot, error=reason,
                gauges=tuple(replace(item, connected=False, pressure_mbar=None, error=reason)
                             for item in self._snapshot.gauges),
                mfcs=tuple(replace(item, connected=False, measured_flow=None, setpoint=None,
                                   writes_enabled=False, error=reason) for item in self._snapshot.mfcs))

    def _worker(self, stop_flag):
        try:
            self._provider.start()
            if hasattr(self, "_gas"):
                self._control_tick()
            next_poll = 0.0
            previous_poll = None
            while self._run and stop_flag.run():
                if hasattr(self, "_gas_off_queue"):
                    self._drain_gas_off()
                now = time.monotonic()
                if now >= next_poll:
                    poll_started = now
                    self._refresh()
                    self._control_tick()
                    # The configured interval is start-to-start, not an extra
                    # delay after serial I/O. Skip missed slots without bursts.
                    finished = time.monotonic()
                    interval = self._config.poll_interval_s
                    elapsed_slots = max(1, math.ceil(max(0.0, finished - poll_started) / interval))
                    next_poll = poll_started + elapsed_slots * interval
                    actual_interval = None if previous_poll is None else poll_started - previous_poll
                    self._poll_timing = dict(configured_interval_s=interval,
                        cycle_duration_s=max(0.0, finished - poll_started),
                        actual_interval_s=actual_interval,
                        actual_rate_hz=1 / actual_interval if actual_interval and actual_interval > 0 else None,
                        overrun=finished - poll_started > interval)
                    previous_poll = poll_started
                try:
                    kind, command, handle = self._queue.get(timeout=min(0.1, max(0.0, next_poll - time.monotonic())))
                except queue.Empty:
                    continue
                if kind == "barrier":
                    handle.ret()
                elif kind == "source":
                    try:
                        report, received_at, epoch = command
                        with self._queue_lock:
                            if epoch == self._source_epoch:
                                self._pressure.source.observe(report, received_at)
                    except (TypeError, ValueError):
                        self._pressure.source.invalidate()
                elif self._run and stop_flag.run():
                    if kind == "pressure":
                        self._execute_pressure(command, handle)
                    else:
                        self._execute_setpoint(command, handle)
                else:
                    self._respond(handle, False, "Vacuum controller stopped before command execution")
        finally:
            # Freeze admission before the last reconciliation. An accepted OFF
            # must reach the instruments even if shutdown ends the worker loop
            # before its next iteration; no new request may arrive afterward.
            with self._queue_lock:
                self._run = False
            try:
                if hasattr(self, "_gas_off_queue") and not self._gas_off_queue.empty():
                    self._drain_gas_off()
                elif hasattr(self, "_gas") and not self._gas.enabled:
                    self._control_tick()
            finally:
                try:
                    self._provider.stop()
                    self._snapshot = self._provider.get_hardware_status()
                finally:
                    self._finish_worker()

    def _finish_worker(self):
        pending = []
        with self._queue_lock:
            self._worker_finished = True
            while True:
                try:
                    pending.append(self._queue.get_nowait())
                except queue.Empty:
                    break
        try:
            if hasattr(self, "_gas_off_queue"):
                while not self._gas_off_queue.empty():
                    handle = self._gas_off_queue.get_nowait()
                    self._respond(handle, False, "Gas commands inhibited; controller stopped before zero could be confirmed")
            for kind, _command, handle in pending:
                if kind == "source":
                    continue
                if kind == "barrier":
                    handle.ret()
                else:
                    self._respond(handle, False, "Vacuum controller stopped before command execution")
        finally:
            self._worker_done.set()

    def _publish(self):
        state = status_to_dict(self._snapshot, stale_after_s=self._config.stale_after_s)
        state["polling"] = dict(getattr(self, "_poll_timing", {}))
        state["heartbeat"] = {"boot_id": self._boot_id, "sequence": self._sequence}
        control = {**self._control_state}
        if hasattr(self, "_gas"):
            control.update(self._gas.state())
            if not self._gas.enabled:
                # Inhibition takes effect before bounded serial I/O completes.
                # Keep zero confirmation separate from command permission.
                control.update(enabled=False, owns_output=False, low_pressure_bypass=False)
        control["faults"] = list(control.get("faults", []))
        control["readings_valid"] = True
        settings = control.get("settings")
        if settings:
            gauge = next((item for item in state["gauges"] if item["channel_id"] == settings["gauge_id"]), None)
            age = time.time() - gauge["last_sample_time"] if gauge and gauge["last_sample_time"] is not None else math.inf
            if not gauge or not gauge["connected"] or age > settings["sample_timeout_s"]:
                control["readings_valid"] = False
                control["pressure_mtorr"] = control["flow_sccm"] = control["command_sccm"] = None
                if control.get("owns_output") and control.get("mode") != "pressure_trip":
                    control["faults"].append("Pressure reading unavailable; zero flow cannot be assured until the control worker responds")
                    control["alarm_active"] = True
                    control["shutdown_requested"] = True
        if self._control_error:
            control["faults"].append(self._control_error)
            control["alarm_active"] = True
            control["shutdown_requested"] = True
        control["controller_fault_latched"] = self._control_error is not None
        control["controller_fault"] = self._control_error
        if self._settings_error:
            control["faults"].append(self._settings_error)
            control["alarm_active"] = True
        control["settings_saving"] = self._settings_pending
        self._alarm_monitor.observe({**state, "control": control})
        alarm = self._alarm_monitor.snapshot()
        if alarm.alarm_active and not alarm.healthy:
            control["faults"].append(alarm.reason)
            control["alarm_active"] = True
            control["pressure_mtorr"] = control["flow_sccm"] = control["command_sccm"] = None
            control["readings_valid"] = False
            control["shutdown_requested"] = bool(control.get("shutdown_requested") or control.get("owns_output"))
        if self._alarm.error:
            control["faults"].append(self._alarm.error)
            control["alarm_active"] = True
        if control.get("shutdown_requested"):
            # Publisher watchdogs may escalate a stopped worker's last state.
            # Reserve an ACK identity without forging worker heartbeat progress.
            control["shutdown_request_id"] = self._pressure.request_shutdown()
        audio_mode = alarm_audio_mode(alarm, control=control)
        self._alarm.set_mode(audio_mode)
        state["control"] = control
        self._log_state(state)
        if self._publisher is not None:
            self._publisher.value = json.dumps(state, allow_nan=False).encode("utf-8")
        channels = state["gauges"] + state["mfcs"]
        unavailable = sum(not channel["connected"] for channel in channels)
        errors = [f"{channel['name']}: {channel['error']}" for channel in channels if channel["error"]]
        health_warnings = [f"{channel['name']}: {channel.get('health_error') or channel.get('health_message')}"
            for channel in state["gauges"] if channel.get("health_error")
            or channel.get("health_severity") in ("warning", "error")]
        if control["faults"]:
            item = (StatusItem.STATE_ALARM, "; ".join(control["faults"]))
        elif control["alarms"]:
            item = (StatusItem.STATE_WARN, "; ".join(control["alarms"]))
        elif state["error"]:
            item = (StatusItem.STATE_WARN, state["error"])
        elif not channels:
            item = (StatusItem.STATE_WARN, "Unconfigured: set EUVL_PATH/vacuum-settings.json")
        elif unavailable:
            item = (StatusItem.STATE_WARN, f"{unavailable} vacuum channel(s) unavailable")
        elif errors:
            item = (StatusItem.STATE_WARN, errors[0])
        elif health_warnings:
            item = (StatusItem.STATE_WARN, health_warnings[0])
        elif control.get("communication_errors"):
            item = (StatusItem.STATE_WARN, "Communication delayed; holding flow for fresh readback")
        elif state["polling"].get("overrun"):
            item = (StatusItem.STATE_WARN, "Vacuum polling is slower than the configured interval")
        elif control.get("low_pressure_bypass") is True:
            item = (StatusItem.STATE_INFO, "Building pressure")
        else:
            item = (StatusItem.STATE_INFO, f"{'Simulation: ' if state['backend'] == 'simulation' else ''}"
                    f"Pressure {control['mode']}" if control.get("configured") else "Manual flow control")
        if self._subsystem is not None and item != self._status_item:
            self._subsystem.put_status_item(StatusItem(item[0], 0, item[1]))
            self._status_item = item
        # Keep startup bypass visible even when another fault owns the main
        # status item. It is informational and does not activate alarm audio.
        startup_item = (StatusItem.STATE_INFO, "Building pressure — low-pressure warning temporarily bypassed") \
            if control.get("low_pressure_bypass") is True else None
        if self._subsystem is not None and startup_item != getattr(self, "_startup_status_item", None):
            if startup_item is None:
                self._subsystem.clear_status_item(1)
            else:
                self._subsystem.put_status_item(StatusItem(startup_item[0], 1, startup_item[1]))
            self._startup_status_item = startup_item

    def _publish_worker(self, stop_flag):
        while self._run and stop_flag.run():
            self._publish()
            time.sleep(0.2)

    def ok(self):
        return self._run and self._client.ok() and self._daemon.is_ok()

    def close(self):
        if self._closed:
            return
        self._closed = True
        with self._queue_lock:
            self._run = False
        self._daemon.stop()
        # Serial timeouts bound I/O. The worker owns both opening and closing the
        # ports, so shutdown cannot close a handle during an in-flight exchange.
        poll_budget = (len(self._config.gauges) * self._config.gauge_bus.timeout_s +
                       3 * len(self._config.mfcs) * self._config.mfc_bus.timeout_s)
        # An in-flight positive write may finish its normal exchanges and then
        # need a compensating zero if OFF arrived during those exchanges.
        command_budget = 11 * self._config.mfc_bus.timeout_s
        # A trip or final OFF reconciliation can follow that operation and
        # issue/verify zero on every inlet before the serial ports are closed.
        zero_budget = 4 * len(self._config.mfcs) * self._config.mfc_bus.timeout_s
        if not self._worker_done.wait(poll_budget + command_budget + zero_budget + 5.0):
            self._closed = False
            raise RuntimeError("Vacuum serial worker did not finish within its configured timeout budget")
        if hasattr(self, "_settings_done") and not self._settings_done.wait(5.0):
            self._closed = False
            raise RuntimeError("Pressure settings writer has not finished")
        self._remove_connection_listener()
        self._client.close()
        self._logger_sock.close()
        if hasattr(self, "_alarm"):
            self._alarm.close()


def main(stop_event=None, *, provider_factory=None):
    subsystem = VacuumControllerSubsystem(provider_factory=provider_factory)
    try:
        while subsystem.ok() and not (stop_event is not None and stop_event.is_set()):
            time.sleep(0.2)
    except KeyboardInterrupt:
        pass
    finally:
        subsystem.close()


if __name__ == "__main__":
    main()
