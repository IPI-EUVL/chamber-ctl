"""Langmuir experiment composition using the ordinary ECS run lifecycle."""
from __future__ import annotations

import json
import os
import threading
import socket
import time

from ipi_ecs.subsystems.experiment_controller import ExperimentController
from ipi_ecs.subsystems.lifecycle_sequence import LifecycleSequence
from ipi_ecs.dds import subsystem, types
from ipi_ecs.dds.magics import EVENT_OK
from ipi_ecs.dds.resources import ActivityResourcePolicy, CLAIM_CLEANUP_FAILED, RESOURCE_FAILED, RESOURCE_READY
from euv_acquisition.waveforms import SimulatedWaveformSource

from chamber_ctl.backends import Backend
from chamber_ctl.langmuir import LangmuirSettings
from chamber_ctl.langmuir_bias import Keithley2450BiasProvider, SimulatedBiasProvider
from chamber_ctl.langmuir_runtime import LangmuirSweep
from chamber_ctl.langmuir_telemetry import LangmuirTelemetry
from chamber_ctl.interfaces.waveform_capture import OwnedWaveformSource
from chamber_ctl.subsystems.source_session import SourceSession, _Task
from chamber_ctl.subsystems import uuids


class SimulatedLangmuirSettings(LangmuirSettings):
    def __init__(self):
        super().__init__()
        self.data["source_kind"] = "simulated"


class LangmuirController(ExperimentController):
    def __init__(self, data_path, *, backend=Backend.HARDWARE):
        self.backend = Backend(backend)
        self._bound = False
        self._binding = False
        self._progress = None
        self._preview = None
        self._control = None
        self._recovering = False
        self._recovery_lock = threading.Lock()
        self._last_publish = float("-inf")
        self._telemetry_observer = None
        super().__init__("Langmuir Controller", uuids.UUID_LANGMUIR_CONTROLLER, "langmuir", data_path)
        simulated = self.backend == Backend.SIMULATION
        # Instrument checks do not need a source connection or source workers.
        self.source = None
        self._source_cleanup_required = False
        self.sweep = LangmuirSweep(data_path,
            SimulatedBiasProvider if simulated else Keithley2450BiasProvider,
            (lambda settings: SimulatedWaveformSource(settings.capture_config())) if simulated else
            (lambda settings: OwnedWaveformSource(self.get_subsystem(), settings)),
            simulated=simulated, publish=self._publish, preview=self._publish_preview, log=self._log,
            telemetry_factory=self._get_telemetry)
        self.register_experiment_settings_type(SimulatedLangmuirSettings if simulated else LangmuirSettings)
        self.add_procedure_resource(uuids.UUID_LANGMUIR_CONTROLLER, b"control")
        self.set_lifecycle_hooks(before_prepare=self._prepare, after_start=self._start,
            before_stop=self._stop, cleanup=self._cleanup, continue_run=self._continue,
            completed_run=self.sweep.completed_run, close=self._close)

    def _log(self, text, **data):
        self._ExperimentController__log(text, **data)

    def _get_telemetry(self):
        if self._telemetry_observer is None:
            self._telemetry_observer = LangmuirTelemetry(self.get_subsystem(),
                dds_client=self._ExperimentController__client)
        self._telemetry_observer.begin_run()
        return self._telemetry_observer

    def _publish(self, value):
        if self._progress is not None:
            self._progress.value = json.dumps(value, allow_nan=False).encode()
            self._last_publish = time.monotonic()
            handle = self.get_subsystem()
            severity = subsystem.StatusItem.STATE_ALARM if value["recovery_required"] or value["state"] == "failed" else subsystem.StatusItem.STATE_INFO
            # The status KV retains complete progress and reasons; the standard
            # summary also makes failures visible in the central status panel.
            handle.put_status_item(subsystem.StatusItem(severity, 0, value["reason"]))

    def _publish_preview(self, preview):
        if self._preview is not None and preview.metadata["run_id"] == self.sweep.snapshot()["run_id"]:
            self._preview.value = preview.encode()

    def bind(self):
        handle = self.get_subsystem()
        if self._bound:
            cleanup_error = self._ExperimentController__resource_cleanup_error
            if (cleanup_error and not self._recovering and self._ExperimentController__current_run is None
                    and not self.sweep.snapshot()["recovery_required"]):
                reason = cleanup_error.decode(errors="replace") if isinstance(cleanup_error, bytes) else str(cleanup_error)
                self.sweep._update(recovery_required=True, reason="Ownership cleanup failed: " + reason)
            if time.monotonic() - self._last_publish >= 1.0:
                self._publish(self.sweep.snapshot())
            return
        if handle is None or self._binding:
            return
        resource = self._control = handle.add_resource(b"control").set_policy(ActivityResourcePolicy())
        resource.on_claim(self._claim)
        resource.on_release(self._release)
        resource.on_recover(lambda _action, request: self._confirm_recovery(request))
        self._progress = handle.get_kv_property(b"langmuir_status", False, True, True)
        self._progress.set_type(types.ByteTypeSpecifier())
        self._preview = handle.get_kv_property(b"langmuir_preview", False, True, True)
        self._preview.set_type(types.ByteTypeSpecifier())
        handle.add_event_handler(b"recover_langmuir").on_called(lambda _sender, _payload, request: self._recover(request))
        handle.add_event_handler(b"discover_langmuir_instruments").on_called(self._discover_instruments)
        self._binding = True
        def registered(*_args, **_kwargs):
            self._binding = False
            self._bound = True
            self._publish(self.sweep.snapshot())
        def failed(*args, **kwargs):
            self._binding = False
            reason = kwargs.get("reason", args[-1] if args else b"DDS resource registration failed")
            reason = reason.decode(errors="replace") if isinstance(reason, bytes) else str(reason)
            self.sweep._update(reason="Langmuir ownership registration failed: " + reason)
        handle.register_resources().then(registered).catch(failed)

    def _claim(self, _requester, _claim, handle):
        if self.sweep.snapshot()["recovery_required"] or self._recovering:
            handle.fail(b"Langmuir cleanup requires recovery before another run.")
        else:
            handle.ret(b"Langmuir procedure admitted.")

    def _discover_instruments(self, _sender, payload, request):
        try:
            if json.loads(payload) != {}:
                raise ValueError("Keithley discovery does not accept instrument commands.")
            if self.backend == Backend.SIMULATION:
                raise ValueError("The simulated Langmuir controller does not use VISA instruments.")
            if not self.sweep._operations.acquire(blocking=False):
                raise RuntimeError("Langmuir instrument work is already in progress.")
        except Exception as exc:
            request.fail(str(exc).encode())
            return
        # PyVISA resource managers share a session. Serialize enumeration and
        # manager closure with bias preparation so discovery cannot close a
        # live SMU connection, even if Start arrives while enumeration runs.
        def discover():
            try:
                if (self._ExperimentController__current_run is not None or self._recovering
                        or self.sweep.bias is not None or self.sweep.capture is not None):
                    raise RuntimeError("Stop the Langmuir run and finish cleanup before VISA discovery.")
                from euv_acquisition.visa import discover_visa_resources
                request.ret(json.dumps(dict(resources=discover_visa_resources(),
                    selected_resource=None, selection_supported=True, host=socket.gethostname())).encode())
            except Exception as exc:
                request.fail(str(exc).encode())
            finally:
                self.sweep._operations.release()
        threading.Thread(target=discover, name="Langmuir VISA discovery", daemon=True).start()

    def _release(self, _claim, _reason, handle):
        if (self.sweep.bias is None and self.sweep.capture is None
                and not self.sweep.snapshot()["recovery_required"]):
            handle.ret(b"Langmuir instrument cleanup confirmed.")
        else:
            handle.fail(b"Langmuir instruments still require cleanup; use recovery.")

    def _prepare(self, run):
        if run.get_settings().data["acquisition_mode"] == "single_point":
            return self.sweep.prepare(run)
        if self.source is None:
            self.source = SourceSession(self.get_subsystem)
        # Retain this obligation if source acquisition or preparation fails;
        # recovery must not infer it from settings edited after the run.
        self._source_cleanup_required = True
        # Reserve source before acquisition, matching exposure's ownership
        # order; warm it only after the instruments have passed preparation.
        return LifecycleSequence([lambda: self.source.acquire(run),
                                  lambda: self.sweep.prepare(run), lambda: self.source.prepare(run)])

    def _start(self, run):
        if not self._source_cleanup_required:
            return self.sweep.start(run)
        return LifecycleSequence([lambda: self.source.start(run), lambda: self.sweep.start(run)])

    def _stop(self, run):
        self.sweep.request_stop()
        if not self._source_cleanup_required:
            return self.sweep.stop(run)
        return LifecycleSequence([lambda: self.source.before_stop(run), lambda: self.sweep.stop(run)])

    @staticmethod
    def _wait(operation, timeout=160):
        deadline = time.monotonic() + timeout
        while operation.is_in_progress():
            if time.monotonic() >= deadline:
                operation.cancel(b"Langmuir lifecycle timeout.")
                raise TimeoutError("Langmuir lifecycle cleanup did not finish.")
            time.sleep(.02)
        if operation.get_event_state() != EVENT_OK:
            raise RuntimeError(operation.get_reason().decode(errors="replace"))

    def _cleanup(self, run):
        self.sweep.request_stop()
        task = _Task("Langmuir procedure cleanup", None)
        def work():
            errors = []
            # Attempt every owned participant even if another has failed.
            factories = [(False, self.sweep.cleanup)]
            if self._source_cleanup_required:
                factories.append((True, self.source.cleanup))
            operations = []
            for source_cleanup, factory in factories:
                try:
                    operations.append((source_cleanup, factory(run)))
                except Exception as exc:
                    errors.append(str(exc))
            for source_cleanup, operation in operations:
                try:
                    self._wait(operation)
                    if source_cleanup:
                        self._source_cleanup_required = False
                except Exception as exc:
                    errors.append(str(exc))
            if errors:
                self.sweep._update(recovery_required=True, reason="; ".join(errors))
            task.finish(RuntimeError("; ".join(errors)) if errors else None)
        threading.Thread(target=work, name=task.name, daemon=True).start()
        return task

    def _continue(self, run):
        healthy, reason = self.sweep.continue_run(run)
        return self.source.continue_run(run) if healthy and self._source_cleanup_required else (healthy, reason)

    def _recover(self, request):
        with self._recovery_lock:
            if (self._recovering or self._ExperimentController__current_run is not None
                    or (self.sweep._worker is not None and self.sweep._worker.is_alive())):
                request.fail(b"Stop the active Langmuir run before recovery.")
                return
            self._recovering = True
        def recover():
            try:
                bias = self.sweep.bias
                if bias is not None and callable(getattr(bias, "recover", None)):
                    bias.recover()
                capture = self.sweep.capture
                if capture is not None and callable(getattr(capture, "recover", None)):
                    capture.recover()
                self._wait(self._cleanup(None))
                task = _Task("Recover Langmuir ownership", None)
                status = SourceSession._await(self._control.get_status(), task,
                    time.monotonic() + 10.0, "Langmuir resource status")
                if (status.get_state() == RESOURCE_FAILED
                        or any(claim.get_state() == CLAIM_CLEANUP_FAILED for claim in status.get_claims())):
                    # The provider callback only confirms physical cleanup.
                    # Reconciliation must wait until DDS acknowledges recovery.
                    SourceSession._await(self._control.recover(), task,
                        time.monotonic() + 20.0, "Langmuir resource recovery")
                    deadline = time.monotonic() + 20.0
                    while True:
                        status = SourceSession._await(self._control.get_status(), task,
                            deadline, "Langmuir recovered resource status")
                        if (status.get_state() == RESOURCE_READY
                                and not any(claim.get_state() == CLAIM_CLEANUP_FAILED for claim in status.get_claims())):
                            break
                        if time.monotonic() >= deadline:
                            raise TimeoutError("Langmuir resource recovery was not confirmed.")
                        time.sleep(.02)
                done = threading.Event()
                errors = []
                self.reconcile_resource_ownership().then(lambda *_a: done.set()).catch(
                    lambda *a, **kw: (errors.append(kw.get("reason", a)), done.set()))
                if not done.wait(20) or errors:
                    raise RuntimeError(f"Ownership reconciliation failed: {errors}")
                request.ret(b"Langmuir cleanup and ownership recovery confirmed.")
            except Exception as exc:
                self.sweep._update(recovery_required=True, reason=f"Langmuir recovery failed: {exc}")
                request.fail(str(exc).encode())
            finally:
                with self._recovery_lock:
                    self._recovering = False
        threading.Thread(target=recover, name="Langmuir recovery", daemon=True).start()

    def _confirm_recovery(self, request):
        if (self._ExperimentController__current_run is not None or self.sweep.bias is not None
                or self.sweep.capture is not None or self.sweep.snapshot()["recovery_required"]):
            request.fail(b"Langmuir instrument cleanup must finish before ownership recovery.")
        else:
            request.ret(b"Langmuir instrument cleanup confirmed.")

    def _close(self):
        task = _Task("Close Langmuir controller", None)
        def close():
            errors = []
            self.sweep.close_preview()
            factories = [lambda: self._cleanup(None)]
            if self.source is not None:
                # Close a helper used by an earlier sweep. A released helper
                # has no source activity and sends no device/source commands.
                factories.append(self.source.close)
            for factory in factories:
                try:
                    self._wait(factory(), timeout=40.0)
                except Exception as exc:
                    errors.append(str(exc))
            observer = getattr(self, "_telemetry_observer", None)
            if observer is not None:
                try:
                    observer.close()
                except Exception as exc:
                    errors.append(str(exc))
            task.finish(RuntimeError("; ".join(errors)) if errors else None)
        threading.Thread(target=close, name=task.name, daemon=True).start()
        return task


def main(stop_event, *, backend=Backend.HARDWARE):
    controller = LangmuirController(os.path.join(os.environ["EUVL_PATH"], "datasets"), backend=backend)
    try:
        while controller.ok() and not (stop_event is not None and stop_event.is_set()):
            controller.bind()
            time.sleep(.1)
    except KeyboardInterrupt:
        pass
    finally:
        controller.close()
