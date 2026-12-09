"""Persistent photodiode acquisition attached to a Langmuir run."""
from __future__ import annotations

import json
import os
import time
import uuid

from ipi_ecs.subsystems.experiment_controller import ExperimentReader


class LangmuirIntensityRecorder:
    def __init__(self, data_path, run_id, session_id, source_key, calibration=None, *, recover=False):
        self.run_id, self.session_id = uuid.UUID(str(run_id)), uuid.UUID(str(session_id))
        self.reader = ExperimentReader(str(data_path), "langmuir")
        try:
            self.entry = self.reader.get_run(self.run_id).get_record()
            self.calibration = calibration
            self.source_key = source_key
            if recover:
                with self.entry.resource("euv_intensity_session.json", "euv_intensity_session", "r") as source:
                    original = json.load(source)
                if (original["session_id"] != str(self.session_id)
                        or original["source"] != source_key.to_dict()):
                    raise ValueError("Retained EUV capture does not match this Langmuir run.")
                if original.get("calibration") is not None:
                    from chamber_ctl.data.calibration import CalibrationProfile
                    self.calibration = CalibrationProfile.from_dict(original["calibration"])
            else:
                if "euv_intensity_session.json" in dict(self.entry.list_resources()):
                    raise ValueError("This Langmuir run already has an EUV intensity capture; recover it first.")
                self._write("euv_intensity_session.json", "euv_intensity_session", dict(
                    schema_version=1, run_id=str(self.run_id), session_id=str(self.session_id),
                    source=source_key.to_dict(), started_at_unix_ns=time.time_ns(),
                    calibration=None if calibration is None else calibration.to_dict(),
                    timestamp_basis="instrument_unix_and_host_receipt; clocks are not hardware synchronized"))
                self.entry.set_tag("euv_intensity_capture_session_id", str(self.session_id))
            self._stream = self.entry.resource("euv_intensity_pulses.jsonl", "euv_intensity_pulses", "a")
            self._output = self._stream.__enter__()
        except Exception:
            self.reader.close()
            raise

    def _write(self, filename, kind, value):
        with self.entry.resource(filename, kind, "w") as output:
            json.dump(value, output, allow_nan=False)
            output.flush()
            os.fsync(output.fileno())

    def append(self, report, update):
        value = dict(report.to_dict(), received_at_unix_ns=time.time_ns(),
            pulse_dose_mj_cm2=None if update is None else update.pulse_dose_mj_cm2,
            dose_rate_mj_cm2_s=None if update is None else update.dose_rate_mj_cm2_s)
        self._output.write(json.dumps(value, allow_nan=False) + "\n")

    def flush(self, _entry=None):
        self._output.flush()
        os.fsync(self._output.fileno())

    def finish(self, status):
        self.flush()
        self._write("euv_intensity_result.json", "euv_intensity_result", dict(status,
            completed_at_unix_ns=time.time_ns()))

    def close(self):
        try:
            self._stream.__exit__(None, None, None)
        finally:
            self.reader.close()
