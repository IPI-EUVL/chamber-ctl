"""Import a retained Langmuir capture after a controller/process interruption."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import time
import uuid

from ipi_ecs.dds import client
from ipi_ecs.dds.magics import EVENT_OK
from ipi_ecs.dds.resources import RESOURCE_READY
from ipi_ecs.subsystems.experiment_controller import ExperimentReader
from euv_acquisition.waveforms import validate_averaging_metadata

from chamber_ctl import ECS_IP, ECS_PORT
from chamber_ctl.data.langmuir import LangmuirRecorder
from chamber_ctl.interfaces.waveform_capture import OwnedWaveformSource
from chamber_ctl.langmuir import LangmuirSettings
from chamber_ctl.subsystems import uuids
from chamber_ctl.subsystems.source_session import SourceSession, _Task


def recovery_context(data_path, run_id, capture_id):
    reader = ExperimentReader(str(data_path), "langmuir", read_only=True)
    try:
        record = reader.get_run(uuid.UUID(str(run_id)))
        settings = LangmuirSettings.decode(record.get_state().get_settings().encode())
        entry = record.get_record()
        intents = []
        with entry.resource("langmuir_capture_intents.jsonl", "langmuir_capture_intents", "r") as source:
            for line in source:
                try:
                    value = json.loads(line)
                except ValueError:
                    continue
                if value.get("capture_id") == str(capture_id) and value.get("run_id") == str(run_id):
                    intents.append(value)
        if not intents or any(item != intents[0] for item in intents):
            raise ValueError("No unique durable run/bias intent matches this capture ID; refusing to guess its bias.")
        intent = intents[0]
        config = settings.capture_config()
        if (intent.get("waveform_mode", "individual") != config.waveform_mode
                or intent.get("averaging_count_requested", 1) != config.averaging_count):
            raise ValueError("Retained capture intent does not match the run's averaging settings.")
        metadata = {key: intent[key] for key in
            ("bias_index", "bias_v", "shot_start", "requested_count", "bias_readback")}
        if "acquisition_context" in intent:
            metadata["acquisition_context"] = intent["acquisition_context"]
        return settings, metadata
    finally:
        reader.close()


def recover_capture(data_path, run_id, capture_id, source_factory, *, recorder_factory=LangmuirRecorder):
    settings, metadata = recovery_context(data_path, run_id, capture_id)
    source = source_factory(settings)
    recorder = recorder_factory(data_path, run_id, settings)
    try:
        source.open(recovery_capture_id=capture_id)
        batch = source.fetch_recovery()
        if batch is not None:
            validate_averaging_metadata(batch, settings.capture_config())
            if batch.count > metadata["requested_count"] or set(batch.channels) != set(settings.capture_config().channels):
                raise ValueError("Retained waveform shape does not match the recorded capture intent.")
            recorder.append(batch, **metadata)
        source.recover()
        # Saving the recovery note precedes acknowledging even an empty failed job.
        def note():
            with recorder.entry.resource("langmuir_recovery.jsonl", "langmuir_recovery", "a") as output:
                output.write(json.dumps(dict(capture_id=str(capture_id), recovered_at_unix=time.time(),
                    count=0 if batch is None else batch.count, state=source.recovery_status), allow_nan=False) + "\n")
                output.flush()
                os.fsync(output.fileno())
        recorder._call(note)
        source.acknowledge()
        return 0 if batch is None else batch.count
    finally:
        try:
            source.close()
        finally:
            recorder.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-path", type=Path, default=None)
    parser.add_argument("--run-id", type=uuid.UUID, required=True)
    parser.add_argument("--capture-id", type=uuid.UUID, required=True)
    args = parser.parse_args(argv)
    data_path = args.data_path or Path(os.environ["EUVL_PATH"]) / "datasets"
    # Validate the association before requesting recovery of any authority.
    recovery_context(data_path, args.run_id, args.capture_id)
    connection = client.DDSClient(uuid.uuid4(), ip=ECS_IP, port=ECS_PORT)
    task = _Task("Recover retained Langmuir capture", None)
    try:
        SourceSession._await(connection.when_ready(), task, time.monotonic() + 15, "DDS connection")
        handle = connection.register_subsystem("__langmuir_artifact_recovery", uuid.uuid4(), temporary=True)
        event = handle.add_event_provider(b"recover_waveform_control").call(
            b"confirm", target=[uuids.UUID_EUV_ACQUISITION_CONTROLLER])
        deadline = time.monotonic() + 30
        while event.is_in_progress() and time.monotonic() < deadline:
            time.sleep(.05)
        if event.is_in_progress() or event.get_state(uuids.UUID_EUV_ACQUISITION_CONTROLLER) != EVENT_OK:
            raise RuntimeError(f"Acquisition recovery rejected: {event.get_result(uuids.UUID_EUV_ACQUISITION_CONTROLLER)}")
        resource = SourceSession._await(handle.get_resource(uuids.UUID_EUV_ACQUISITION_CONTROLLER, b"control"),
            task, deadline, "Acquisition control")
        while True:
            status = SourceSession._await(resource.get_status(), task, deadline, "Acquisition recovery status")
            if status.get_state() == RESOURCE_READY:
                break
            if time.monotonic() >= deadline:
                raise TimeoutError("Acquisition control has not recovered.")
            time.sleep(.1)
        count = recover_capture(data_path, args.run_id, args.capture_id,
                                lambda settings: OwnedWaveformSource(handle, settings))
        print(f"Saved {count} retained waveform records to Langmuir run {args.run_id}; no sweep was restarted.")
    finally:
        connection.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
