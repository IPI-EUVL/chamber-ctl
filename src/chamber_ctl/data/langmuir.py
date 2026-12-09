"""Lossless Langmuir waveform resources attached to ordinary experiment records."""
from __future__ import annotations

import json
from pathlib import Path
import uuid
import queue
import threading

from ipi_ecs.subsystems.experiment_controller import ExperimentReader
from euv_acquisition.waveform_store import write_waveforms, read_waveforms
from euv_acquisition.waveforms import validate_averaging_metadata

from chamber_ctl.langmuir import LangmuirSettings


WAVEFORM_RESOURCE = "langmuir_waveforms"
INDEX_RESOURCE = "langmuir_capture_index"


class LangmuirRecorder:
    def __init__(self, data_path, run_id, settings):
        self._requests = queue.Queue()
        self._closed = False
        self._worker = threading.Thread(target=self._work, name="Langmuir data library", daemon=True)
        self._worker.start()
        try:
            self._call(self._initialize, data_path, run_id, settings)
        except Exception:
            self._requests.put(None)
            self._worker.join(2)
            raise

    def _work(self):
        while True:
            item = self._requests.get()
            if item is None:
                return
            function, args, kwargs, result = item
            try:
                result.put((True, function(*args, **kwargs)))
            except Exception as exc:
                result.put((False, exc))

    def _call(self, function, *args, **kwargs):
        if self._closed:
            raise RuntimeError("Langmuir data recorder is closed.")
        result = queue.Queue(maxsize=1)
        self._requests.put((function, args, kwargs, result))
        ok, value = result.get()
        if not ok:
            raise value
        return value

    def _initialize(self, data_path, run_id, settings):
        self.reader = ExperimentReader(str(data_path), "langmuir")
        try:
            self.entry = self.reader.get_run(uuid.UUID(str(run_id))).get_record()
        except Exception:
            self.reader.close()
            raise
        self.run_id, self.settings = str(run_id), settings
        self.directory = Path(data_path) / self.entry.get_foldername()
        self.sequence = 0
        self.indexed = set()
        index_path = self.directory / "langmuir_captures.jsonl"
        if index_path.exists():
            for line in index_path.read_text().splitlines():
                try:
                    self.indexed.add(json.loads(line)["capture_id"])
                except (ValueError, KeyError):
                    continue  # Complete waveform resources remain authoritative after an interrupted append.

    def append(self, batch, **metadata):
        return self._call(self._append, batch, **metadata)

    def _append(self, batch, *, bias_index, bias_v, shot_start, requested_count, bias_readback, acquisition_context=None):
        config = self.settings.capture_config()
        counts = validate_averaging_metadata(batch, config)
        capture_id = uuid.UUID(batch.metadata.get("capture_id", str(uuid.uuid5(
            uuid.UUID(self.run_id), f"bias:{bias_index}:shot:{shot_start}"))))
        metadata = dict(batch.metadata, run_id=self.run_id, bias_index=bias_index,
            bias_v=bias_v, shot_start=shot_start, requested_count=requested_count,
            captured_count=batch.count, bias_readback=bias_readback,
            acquisition_context=acquisition_context,
            waveform_mode=config.waveform_mode, averaging_count_requested=config.averaging_count,
            averaging_counts_confirmed=counts,
            probe_configuration={key: self.settings.data[key] for key in (
                "current_channel", "voltage_channel", "sense_resistance_ohm", "current_sign",
                "current_probe_ratio", "voltage_probe_ratio", "current_waveform_scale", "voltage_waveform_scale")})
        from euv_acquisition.waveforms import WaveformBatch
        complete = WaveformBatch(batch.channels, batch.time_seconds, batch.captured_at_unix_ns, metadata)
        filename = f"langmuir_{bias_index:06d}_{shot_start:06d}_{capture_id}.h5"
        # A temporary full file avoids publishing a half-written HDF5 resource.
        # The instrument's retained artifact is acknowledged only by the caller
        # after this method has persisted both the waveform and its index.
        path = self.directory / filename
        write_waveforms(path, complete, capture_id=capture_id,
            source_kind=batch.metadata.get("source_kind", self.settings.data["source_kind"]),
            source_id=batch.metadata.get("source_id", self.settings.data["source_id"]),
            config=config)
        self.entry.register_existing_resource(filename, WAVEFORM_RESOURCE)
        index = dict(filename=filename, capture_id=str(capture_id), bias_index=bias_index,
                     bias_v=bias_v, shot_start=shot_start, count=batch.count,
                     requested_count=requested_count, waveform_mode=config.waveform_mode,
                     acquisition_context=acquisition_context,
                     averaging_count_requested=config.averaging_count, averaging_counts_confirmed=counts)
        if str(capture_id) not in self.indexed:
            with self.entry.resource("langmuir_captures.jsonl", INDEX_RESOURCE, "a") as output:
                output.write(json.dumps(index, allow_nan=False) + "\n")
                output.flush()
                import os
                os.fsync(output.fileno())
            self.indexed.add(str(capture_id))
        self.sequence += 1
        return filename

    def append_telemetry(self, observations):
        return self._call(self._append_telemetry, observations)

    def _append_telemetry(self, observations):
        import os
        with self.entry.resource("langmuir_pressure.jsonl", "langmuir_pressure", "a") as output:
            for observation in observations:
                output.write(json.dumps(dict(observation, run_id=self.run_id), allow_nan=False) + "\n")
            output.flush()
            os.fsync(output.fileno())

    def finish(self, status, reason, captured):
        return self._call(self._finish, status, reason, captured)

    def _finish(self, status, reason, captured):
        with self.entry.resource("langmuir_result.json", "langmuir_result", "w") as output:
            json.dump(dict(schema_version=1, run_id=self.run_id, status=status,
                           reason=reason, captured=captured, count_unit="waveform_records",
                           waveform_mode=self.settings.data["waveform_mode"],
                           averaging_count_requested=self.settings.capture_config().averaging_count), output, allow_nan=False)

    def close(self):
        if not self._closed:
            self._call(self.reader.close)
            self._closed = True
            self._requests.put(None)
            self._worker.join(2)

    def record_intent(self, capture_id, **metadata):
        """Durably associate an upcoming capture with its run and bias first."""
        return self._call(self._record_intent, capture_id, **metadata)

    def _record_intent(self, capture_id, **metadata):
        import os
        with self.entry.resource("langmuir_capture_intents.jsonl", "langmuir_capture_intents", "a") as output:
            output.write(json.dumps(dict(capture_id=str(capture_id), run_id=self.run_id,
                waveform_mode=self.settings.data["waveform_mode"],
                averaging_count_requested=self.settings.capture_config().averaging_count,
                **metadata), allow_nan=False) + "\n")
            output.flush()
            os.fsync(output.fileno())


def iter_langmuir_waveforms(entry):
    """Yield complete raw batches in bias/shot order, including partial runs."""
    resources = sorted(name for name, kind in entry.list_resources() if kind == WAVEFORM_RESOURCE)
    for name in resources:
        with entry.resource(name, WAVEFORM_RESOURCE, "rb") as source:
            yield read_waveforms(source.name)
