"""Finite capture client; DDS carries commands and file references, not arrays."""
from __future__ import annotations

import json
import threading
import time
import uuid

from ipi_ecs.dds.magics import EVENT_OK
from ipi_ecs.dds.resource_session import ResourceSession
from euv_acquisition.waveform_store import WaveformManifest, read_waveforms
from euv_acquisition.waveforms import WaveformCaptureError

from chamber_ctl.subsystems import uuids
from chamber_ctl.subsystems.source_session import SourceSession, _Task


class OwnedWaveformSource:
    def __init__(self, handle, settings, *, session_factory=ResourceSession, before_capture=None):
        self.handle, self.settings = handle, settings
        self.scope = session_factory(handle, [(uuids.UUID_EUV_ACQUISITION_CONTROLLER, b"control")],
                                    mode=b"activity", purpose="Langmuir waveform acquisition")
        self.provider = handle.add_event_provider(b"waveform_command")
        self.intensity_provider = handle.add_event_provider(b"langmuir_intensity_command")
        self._intensity_run_id = None
        self._intensity_started = False
        self.capture_id = None
        self._stop = threading.Event()
        self._opened = False
        self._cleanup_confirmed = True
        self._acknowledgement_pending = False
        self.before_capture = before_capture
        self.recovery_status = None

    def _command(self, action, **payload):
        return self._call(self.provider, action, **payload)

    def _call(self, provider, action, **payload):
        event = self.scope.call(provider, json.dumps(dict(action=action, **payload)).encode(),
                                target=[uuids.UUID_EUV_ACQUISITION_CONTROLLER])
        timeout = max(300.0, self.settings.data["capture_timeout_seconds"]) if action in ("fetch", "stop") else 30.0
        deadline = time.monotonic() + timeout
        while event.is_in_progress():
            if time.monotonic() >= deadline:
                event.cancel(b"Waveform command timeout.")
                raise TimeoutError(f"Waveform {action} reply timed out; command outcome requires recovery.")
            time.sleep(.02)
        if event.get_state(uuids.UUID_EUV_ACQUISITION_CONTROLLER) != EVENT_OK:
            raise RuntimeError(str(event.get_result(uuids.UUID_EUV_ACQUISITION_CONTROLLER)))
        value = event.get_result(uuids.UUID_EUV_ACQUISITION_CONTROLLER)
        return json.loads(bytes(value) if isinstance(value, list) else value)

    def start_diagnostics(self, run_id):
        self._intensity_run_id = str(run_id)
        # Retain cleanup even if a start reply is lost after the board starts.
        self._intensity_started = True
        return self._call(self.intensity_provider, "start", run_id=self._intensity_run_id,
                          calibration=self.settings.intensity_calibration())

    def diagnostics_status(self):
        if not getattr(self, "_intensity_started", False):
            return None
        value = self._call(self.intensity_provider, "status", run_id=self._intensity_run_id)
        if value.get("state") != "running":
            raise RuntimeError("EUV intensity recording stopped: " + str(value.get("error") or value.get("state")))
        return value

    def stop_diagnostics(self):
        if getattr(self, "_intensity_started", False):
            value = self._call(self.intensity_provider, "stop", run_id=self._intensity_run_id)
            if value.get("state") not in ("idle", "completed") and value.get("cleanup_confirmed") is not True:
                raise RuntimeError("EUV intensity cleanup failed: " + str(value.get("error") or value.get("state")))
            self._intensity_started = False
            return value
        return None

    def open(self, recovery_capture_id=None):
        task = _Task("Acquire waveform ownership", None)
        SourceSession._await(self.scope.acquire(), task, time.monotonic() + 15.0, "Waveform ownership")
        value = self.settings.data
        self._command("open", deployment=value["acquisition_deployment"], host=value["acquisition_host"],
            control_port=value["acquisition_control_port"], artifact_port=value["acquisition_artifact_port"],
            source_kind=value["source_kind"], source_id=value["source_id"],
            visa_resource=value["acquisition_visa_resource"],
            recovery_capture_id=recovery_capture_id)
        self.capture_id = None if recovery_capture_id is None else str(uuid.UUID(str(recovery_capture_id)))
        self._opened = True

    def capture(self, count, cancel_event):
        self.capture_id = str(uuid.uuid4())
        before_capture = getattr(self, "before_capture", None)
        if before_capture is not None:
            try:
                before_capture(self.capture_id, count)
            except Exception:
                self.capture_id = None
                raise
        self._command("start", capture_id=self.capture_id, count=count, config=self.settings.capture_config().to_dict())
        deadline = time.monotonic() + self.settings.data["capture_timeout_seconds"] + 10
        stopping = False
        diagnostic_error = None
        next_diagnostic_check = 0.0
        while True:
            if not stopping and time.monotonic() >= next_diagnostic_check:
                try:
                    self.diagnostics_status()
                except Exception as exc:
                    diagnostic_error = str(exc)
                next_diagnostic_check = time.monotonic() + 1.0
            if (diagnostic_error or cancel_event.is_set() or self._stop.is_set() or time.monotonic() >= deadline) and not stopping:
                self._command("stop", capture_id=self.capture_id)
                stopping = True
                deadline = time.monotonic() + 20
            state = self._command("status", capture_id=self.capture_id)
            if state.get("state") != "capturing":
                break
            if stopping and time.monotonic() >= deadline:
                raise TimeoutError("Waveform cancellation did not finish; remote artifacts retained.")
            time.sleep(.05)
        batch = None
        self._cleanup_confirmed = state.get("cleanup_confirmed", False)
        if state.get("manifest"):
            fetched = self._command("fetch", capture_id=self.capture_id)
            batch = read_waveforms(fetched["path"], manifest=WaveformManifest.from_dict(fetched["manifest"]))
        if diagnostic_error:
            raise WaveformCaptureError(diagnostic_error, batch)
        if state.get("state") != "completed":
            if batch is None and self._cleanup_confirmed:
                # The reason is retained in this exception and in service logs;
                # no raw artifact exists to import before releasing the job.
                self._command("acknowledge", capture_id=self.capture_id)
                self.capture_id = None
            raise WaveformCaptureError(state.get("error") or "Waveform acquisition cancelled.", batch)
        if batch is None:
            raise RuntimeError("Capture completed without a waveform artifact.")
        return batch

    def fetch_recovery(self):
        """Read a named retained capture; never trigger or resume acquisition.

        The caller persists the returned batch before acknowledge(). A failed
        capture with no artifact returns None; recovery_status retains its reason.
        """
        if self.capture_id is None:
            raise RuntimeError("Open a named retained capture before importing recovery data.")
        self._command("stop", capture_id=self.capture_id)
        deadline = time.monotonic() + 30
        while True:
            state = self._command("status", capture_id=self.capture_id)
            if state.get("state") != "capturing":
                break
            if time.monotonic() >= deadline:
                raise TimeoutError("Retained waveform capture did not stop for recovery.")
            time.sleep(.05)
        self.recovery_status = state
        self._cleanup_confirmed = state.get("cleanup_confirmed", False)
        if state.get("manifest") is None:
            # An interrupted manifest write may leave a valid retained HDF5 file.
            state = self._command("recover", capture_id=self.capture_id)
            self.recovery_status = state
            self._cleanup_confirmed = state.get("cleanup_confirmed", False)
        if state.get("manifest") is None:
            return None
        fetched = self._command("fetch", capture_id=self.capture_id)
        return read_waveforms(fetched["path"], manifest=WaveformManifest.from_dict(fetched["manifest"]))

    def acknowledge(self):
        if self.capture_id:
            self._acknowledgement_pending = True
            self._command("acknowledge", capture_id=self.capture_id)
            self.capture_id = None
            self._acknowledgement_pending = False

    def recover(self):
        """Retry cleanup explicitly, preserving any unimported remote artifact."""
        if self.capture_id:
            if getattr(self, "_acknowledgement_pending", False):
                try:
                    self.acknowledge()
                    return {"state": "acknowledged", "cleanup_confirmed": True}
                except Exception:
                    pass
            state = self._command("recover", capture_id=self.capture_id)
            self._cleanup_confirmed = state.get("cleanup_confirmed", False)
            return state

    def stop(self):
        self._stop.set()

    def close(self):
        self.stop()
        self.stop_diagnostics()
        if self.scope.is_active():
            self._command("close")
        task = _Task("Release waveform ownership", None)
        SourceSession._await(self.scope.close(), task, time.monotonic() + 35, "Waveform cleanup")
