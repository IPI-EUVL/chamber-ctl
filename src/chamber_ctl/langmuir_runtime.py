"""Finite bias sweep worker, independent of the GUI and acquisition instrument."""
from __future__ import annotations

import threading
import time

from euv_acquisition.waveforms import WaveformCaptureError, validate_averaging_metadata

from chamber_ctl.data.langmuir import LangmuirRecorder
from chamber_ctl.data.langmuir_preview import build_langmuir_preview
from chamber_ctl.langmuir import LangmuirSettings
from chamber_ctl.langmuir_bias import BiasSettings
from chamber_ctl.subsystems.source_session import _Task


class LangmuirSweep:
    def __init__(self, data_path, bias_factory, capture_factory, *, simulated=False,
                 recorder_factory=LangmuirRecorder, publish=None, preview=None, log=None, telemetry_factory=None):
        self.data_path = data_path
        self.bias_factory, self.capture_factory = bias_factory, capture_factory
        self.recorder_factory, self.simulated = recorder_factory, simulated
        self.publish, self.log = publish or (lambda value: None), log or (lambda text, **kw: None)
        self.preview = preview
        self.telemetry_factory = telemetry_factory
        self.telemetry = None
        self._telemetry_worker = None
        self._telemetry_stop = threading.Event()
        self._telemetry_pending = []
        self._telemetry_error = None
        self._preview_lock = threading.Lock()
        self._preview_pending = self._preview_worker = None
        self._preview_closed = False
        self._lock, self._operations = threading.RLock(), threading.Lock()
        self._cancel = threading.Event()
        self._worker = None
        self.bias = self.capture = self.recorder = self.settings = None
        self._pending = None
        self.error = None
        self.finished = False
        self._status = dict(state="idle", reason="Ready for a Langmuir sweep.", run_id=None,
            bias_index=0, bias_total=0, bias_v=None, captured=0, requested=0,
            waveform_mode="individual", averaging_count_requested=1, averaging_count_confirmed=None,
            intensity=None, pressure=None,
            output_off_confirmed=True, recovery_required=False,
            backend="simulation" if simulated else "hardware")

    def snapshot(self):
        with self._lock:
            return dict(self._status)

    def _update(self, **values):
        with self._lock:
            self._status.update(values)
            status = dict(self._status)
        try:
            self.publish(status)
        except Exception as exc:
            self._log(f"Could not publish Langmuir progress: {exc}", level="ERROR")

    def _log(self, message, **values):
        try:
            self.log(message, run_id=self.snapshot()["run_id"], **values)
        except Exception:
            pass  # Reporting must not prevent waveform persistence or bias OFF.

    def _queue_preview(self, batch, metadata, total_count):
        if self.preview is None or not batch.count:
            return
        try:
            # Copy only the bounded display selection, so a slow DDS publisher
            # cannot retain a full raw acquisition while the next point runs.
            preview = build_langmuir_preview(batch, run_id=self.snapshot()["run_id"],
                settings=self.settings, total_count=total_count,
                **{key: metadata[key] for key in ("bias_index", "bias_v", "shot_start")})
            with self._preview_lock:
                if self._preview_closed:
                    return
                # Keep at most one waiting preview. A slow GUI or DDS connection
                # must not delay raw persistence, remote ACK, or bias shutdown.
                self._preview_pending = preview
                if self._preview_worker is None:
                    self._preview_worker = threading.Thread(target=self._send_previews, name="Langmuir display preview", daemon=True)
                    self._preview_worker.start()
        except Exception as exc:
            self._log(f"Could not queue Langmuir preview: {exc}", level="WARNING")

    def _send_previews(self):
        while True:
            with self._preview_lock:
                pending, self._preview_pending = self._preview_pending, None
                if pending is None or self._preview_closed:
                    self._preview_worker = None
                    return
            try:
                if self.snapshot()["run_id"] == pending.metadata["run_id"] and not self._preview_closed:
                    self.preview(pending)
            except Exception as exc:
                self._log(f"Could not publish Langmuir preview: {exc}", level="WARNING")

    def close_preview(self):
        with self._preview_lock:
            self._preview_closed = True
            self._preview_pending = None

    def _drain_preview(self):
        with self._preview_lock:
            worker = self._preview_worker
        if worker is not None:
            worker.join(.25)
            if worker.is_alive():
                self._log("Langmuir preview publication is delayed; saved waveforms are complete.", level="WARNING")

    def _submit(self, name, work):
        task = _Task(name, work)
        def perform():
            try:
                with self._operations:
                    task.check_active()
                    work(task)
                    task.check_active()
                task.finish()
            except Exception as exc:
                self.error = str(exc)
                self._update(reason=str(exc))
                self._log(str(exc), level="ERROR")
                task.finish(exc)
        threading.Thread(target=perform, name=name, daemon=True).start()
        return task

    def _collect_telemetry(self):
        while not self._telemetry_stop.wait(.2):
            try:
                self._flush_telemetry()
                self._update(pressure=self.telemetry.snapshot())
            except Exception as exc:
                self._telemetry_error = f"Pressure telemetry persistence failed: {exc}"
                self._log(self._telemetry_error, level="ERROR")
                self._cancel.set()
                return

    def _flush_telemetry(self):
        if self.telemetry is not None:
            if self._telemetry_pending:
                self.recorder.append_telemetry(self._telemetry_pending)
                self._telemetry_pending = []
            self._telemetry_pending = self.telemetry.drain()
            if self._telemetry_pending:
                self.recorder.append_telemetry(self._telemetry_pending)
                self._telemetry_pending = []

    def _stop_telemetry(self):
        self._telemetry_stop.set()
        if self._telemetry_worker is not None:
            self._telemetry_worker.join(3)
            if self._telemetry_worker.is_alive():
                raise RuntimeError("Pressure recording has not drained.")
        if self.telemetry is not None:
            self._flush_telemetry()
            self.telemetry = None

    def _capture_context(self):
        intensity = None
        if self.settings.record_intensity and hasattr(self.capture, "diagnostics_status"):
            intensity = self.capture.diagnostics_status()
        return dict(observed_at_unix_ns=time.time_ns(),
                    pressure=None if self.telemetry is None else self.telemetry.snapshot(), intensity=intensity)

    def prepare(self, run):
        def prepare(task):
            if self.bias is not None or self.capture is not None or self.recorder is not None or self.telemetry is not None:
                raise RuntimeError("Previous Langmuir cleanup has not completed; use recovery first.")
            self.settings = LangmuirSettings.decode(run.get_settings().encode()).validate(simulated=self.simulated)
            self._cancel.clear()
            with self._preview_lock:
                self._preview_pending = None
            self.finished, self.error = False, None
            self._telemetry_error = None
            values = self.settings.bias_voltages()
            self._update(state="preparing", run_id=str(run.get_uuid()), captured=0,
                requested=len(values) * self.settings.waveforms_per_point, bias_index=0,
                waveform_mode=self.settings.data["waveform_mode"],
                averaging_count_requested=self.settings.capture_config().averaging_count,
                averaging_count_confirmed=None,
                intensity=None, pressure=None,
                bias_total=len(values), reason="Opening acquisition and bias instruments.", recovery_required=False)
            self.recorder = self.recorder_factory(self.data_path, run.get_uuid(), self.settings)
            if self.telemetry_factory is not None:
                self.telemetry = self.telemetry_factory()
                self._telemetry_stop.clear()
                self._telemetry_worker = threading.Thread(target=self._collect_telemetry,
                    name="Langmuir pressure recording", daemon=True)
                self._telemetry_worker.start()
            self.capture = self.capture_factory(self.settings)
            self.capture.open()
            task.check_active()
            self.bias = self.bias_factory()
            self._update(output_off_confirmed=False)
            resource = "SIMULATED::2450" if self.simulated else self.settings.data["smu_resource"]
            self.bias.configure(BiasSettings(resource, self.settings.current_limit_a))
            task.check_active()
            # Reserve and verify the auxiliary digitizer before source startup.
            # Continuous recording can wait for pulses while the path is blocked.
            if self.settings.record_intensity:
                if hasattr(self.capture, "start_diagnostics"):
                    self._update(intensity=self.capture.start_diagnostics(run.get_uuid()))
                elif not self.simulated:
                    raise RuntimeError("This acquisition provider cannot record EUV intensity.")
                else:
                    self._update(intensity=dict(state="unavailable", error="Local waveform simulator has no photodiode service."))
            self._update(state="prepared", output_off_confirmed=True,
                reason="Instruments ready for single-point test." if self.settings.data["acquisition_mode"] == "single_point"
                else "Instruments ready; waiting for source transmission.")
        return self._submit("Prepare Langmuir sweep", prepare)

    def start(self, run):
        def start(task):
            if self.snapshot()["run_id"] != str(run.get_uuid()) or self.bias is None:
                raise RuntimeError("Langmuir sweep is not prepared for this run.")
            if self.settings.record_intensity and hasattr(self.capture, "diagnostics_status"):
                self.capture.diagnostics_status()
            self._worker = threading.Thread(target=self._acquire, name="Langmuir bias sweep", daemon=True)
            self._worker.start()
        return self._submit("Start Langmuir sweep", start)

    def _save_pending(self):
        if self._pending is not None:
            batch, metadata = self._pending
            counts = validate_averaging_metadata(batch, self.settings.capture_config())
            self.recorder.append(batch, **metadata)
            # Persistence precedes destructive acknowledgement of remote spool.
            acknowledge = getattr(self.capture, "acknowledge", None)
            if acknowledge is not None:
                acknowledge()
            self._update(captured=self.snapshot()["captured"] + batch.count,
                         averaging_count_confirmed=counts[-1] if counts else None)
            self._pending = None

    def _acquire(self):
        try:
            count = self.settings.waveforms_per_point
            for index, voltage in enumerate(self.settings.bias_voltages()):
                if self._cancel.is_set():
                    break
                self._update(state="settling", bias_index=index + 1, bias_v=voltage,
                             reason=f"Bias {voltage:g} V; waiting for settling.", output_off_confirmed=False)
                self.bias.set_voltage(voltage)
                if self._cancel.wait(self.settings.data["settle_seconds"]):
                    break
                readback = self.bias.readback()
                self._log(f"Langmuir bias {voltage:g} V settled.", bias_index=index, bias_readback=readback)
                for start in range(0, count, 500):
                    if self._cancel.is_set():
                        break
                    requested = min(500, count - start)
                    reason = (f"Bias {voltage:g} V; averaging {self.settings.captures_per_point} acquisitions."
                              if self.settings.data["waveform_mode"] == "average" else
                              f"Bias {voltage:g} V; capturing shots {start + 1}–{start + requested}.")
                    self._update(state="capturing", reason=reason, averaging_count_confirmed=None)
                    failure = None
                    metadata = dict(bias_index=index, bias_v=voltage, shot_start=start,
                                    requested_count=requested, bias_readback=readback,
                                    acquisition_context=dict(timing_basis="host_capture_request_window",
                                                             before=self._capture_context()))
                    if hasattr(self.capture, "before_capture"):
                        self.capture.before_capture = lambda capture_id, _count: self.recorder.record_intent(
                            capture_id, **metadata)
                    try:
                        batch = self.capture.capture(requested, self._cancel)
                    except WaveformCaptureError as exc:
                        batch, failure = exc.partial, exc
                    # Preserve returned waveforms even when auxiliary status has
                    # failed. The context records that failure explicitly.
                    try:
                        context_after = self._capture_context()
                    except Exception as exc:
                        context_after = dict(observed_at_unix_ns=time.time_ns(), error=str(exc))
                        failure = failure or exc
                    metadata["acquisition_context"]["after"] = context_after
                    if context_after.get("intensity") is not None:
                        self._update(intensity=context_after["intensity"])
                    if batch is not None:
                        if set(batch.channels) != set(self.settings.capture_config().channels) or batch.count > requested:
                            raise ValueError("Returned waveform channels or shot count do not match the capture request.")
                        self._pending = (batch, metadata)
                        self._save_pending()
                        if not self._cancel.is_set() and failure is None:
                            validate_averaging_metadata(batch, self.settings.capture_config(), require_complete=True)
                        if batch.count != requested and not self._cancel.is_set() and failure is None:
                            raise RuntimeError(f"Incomplete waveform batch: expected {requested}, saved {batch.count}.")
                    if failure is not None and not self._cancel.is_set():
                        raise failure
                    if (batch is not None and start + batch.count == count and failure is None
                            and not self._cancel.is_set()):
                        # Publish only complete points, after every raw batch
                        # was persisted and its remote spool acknowledged.
                        self._queue_preview(batch, metadata, count)
                    batch = None
                    if self._cancel.is_set():
                        break
            self.finished = not self._cancel.is_set()
            if self._telemetry_error:
                raise RuntimeError(self._telemetry_error)
            self._update(state="captured" if self.finished else "cancelled",
                         reason="All requested waveforms saved." if self.finished else "Sweep cancelled; acquired waveforms saved.")
        except Exception as exc:
            self.error = str(exc)
            self._update(state="failed", reason=str(exc))
            self._log(f"Langmuir sweep failed: {exc}", level="ERROR")
        finally:
            if self.bias is not None:
                try:
                    self.bias.output_off()
                    self._update(output_off_confirmed=True)
                except Exception as exc:
                    self.error = (self.error + "; " if self.error else "") + f"Bias OFF unconfirmed: {exc}"
                    self._update(state="failed", reason=self.error, recovery_required=True)
            if self.capture is not None and hasattr(self.capture, "stop_diagnostics"):
                try:
                    result = self.capture.stop_diagnostics()
                    if result is not None:
                        self._update(intensity=result)
                        if result.get("state") == "error":
                            self.error = (self.error + "; " if self.error else "") + str(result.get("error") or "EUV recording failed.")
                            self._update(state="failed", reason=self.error)
                except Exception as exc:
                    self.error = (self.error + "; " if self.error else "") + f"EUV recording cleanup: {exc}"
                    self._update(state="failed", reason=self.error, recovery_required=True)
            # Allow the last completed point to reach the GUI before cleanup,
            # without allowing display transport to delay bias OFF or recovery.
            self._drain_preview()

    def request_stop(self):
        self._cancel.set()
        if self.capture is not None:
            self.capture.stop()

    def stop(self, run=None):
        self.request_stop()
        def stop(task):
            self.request_stop()
            if self._worker is not None and self._worker.is_alive():
                self._worker.join(20)
                if self._worker.is_alive():
                    self._update(recovery_required=True)
                    raise TimeoutError("Langmuir acquisition has not drained; retaining ownership for recovery.")
            failures = []
            if self.bias is not None:
                try:
                    self.bias.output_off()
                    self._update(output_off_confirmed=True)
                except Exception as exc:
                    failures.append(f"Bias OFF unconfirmed: {exc}")
            try:
                self._save_pending()
            except Exception as exc:
                failures.append(f"Waveform persistence unconfirmed: {exc}")
            if failures:
                self._update(recovery_required=True)
                raise RuntimeError("; ".join(failures))
        return self._submit("Stop Langmuir sweep", stop)

    def cleanup(self, run=None):
        self.request_stop()
        def cleanup(task):
            self.request_stop()
            if self._worker is not None and self._worker.is_alive():
                self._worker.join(20)
                if self._worker.is_alive():
                    raise TimeoutError("Langmuir worker is still acquiring; recovery is required.")
            errors = []
            if self.bias is not None:
                try:
                    self.bias.output_off()
                    self._update(output_off_confirmed=True)
                    self.bias.close()
                    self.bias = None
                except Exception as exc:
                    errors.append(f"Bias cleanup: {exc}")
            try:
                self._save_pending()
                if self.capture is not None:
                    self.capture.close()
                    self.capture = None
            except Exception as exc:
                errors.append(f"Acquisition cleanup: {exc}")
            try:
                self._stop_telemetry()
            except Exception as exc:
                errors.append(str(exc))
            if errors:
                self._update(recovery_required=True)
                raise RuntimeError("; ".join(errors))
            if self.recorder is not None:
                if self._telemetry_error and not self.error:
                    self.error = self._telemetry_error
                status = "failed" if self.error else "completed" if self.finished else "cancelled"
                self.recorder.finish(status, self.error or self.snapshot()["reason"], self.snapshot()["captured"])
                self.recorder.close()
                self.recorder = None
            self._update(state="failed" if self.error else "completed" if self.finished else "cancelled",
                         recovery_required=False)
        return self._submit("Clean up Langmuir sweep", cleanup)

    def continue_run(self, run):
        return not bool(self.error), self.error

    def completed_run(self, run):
        return self.finished and not self.error, "Langmuir sweep complete; every requested waveform was saved."
