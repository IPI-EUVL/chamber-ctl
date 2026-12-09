"""Exposure-specific sample permission and photodiode monitoring."""
import segment_bytes
import time

from chamber_ctl.subsystems import uuids
from chamber_ctl.subsystems.source_session import SourceSession, _Task


class ExposureSource(SourceSession):
    def _check_sample(self, task, *, timeout=2.0):
        raw = self._await(self._get_subsystem().get_kv(uuids.UUID_SAMPLE_MOTION_CONTROLLER, b"exp_state"),
                          task, time.monotonic() + timeout, "Sample readiness")
        ready, reason = segment_bytes.decode(bytes(raw) if isinstance(raw, list) else raw)
        if not bool.from_bytes(ready, "big"):
            raise RuntimeError("Sample is not ready for beam permission: " + reason.decode(errors="replace"))

    def _configure_monitor(self, task, run_id):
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
