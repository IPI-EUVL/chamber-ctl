import json
import threading
import time
import uuid
from types import SimpleNamespace

import numpy as np
import pytest

from euv_acquisition.waveforms import SimulatedWaveformSource, WaveformCaptureError
from ipi_ecs.dds.magics import EVENT_OK
from ipi_ecs.db.db_library import Library
from ipi_ecs.subsystems.experiment_controller import ExperimentReader
from chamber_ctl.langmuir import LangmuirSettings, probe_current_a, probe_voltage_v
from chamber_ctl.langmuir_bias import SimulatedBiasProvider
from chamber_ctl.langmuir_runtime import LangmuirSweep
from chamber_ctl.data.langmuir import LangmuirRecorder, iter_langmuir_waveforms


def settings(**kwargs):
    value = LangmuirSettings()
    value.data.update(source_kind="simulated", bias_start_v=-1., bias_stop_v=1., bias_step_v=1.,
                      captures_per_bias=3, settle_seconds=0., sample_rate_hz=10000.,
                      window_seconds=.01, pretrigger_seconds=.001)
    value.data.update(kwargs)
    return value


def run(value):
    return SimpleNamespace(get_uuid=lambda: uuid.UUID(int=2), get_settings=lambda: value)


def wait(operation, *, error=None):
    deadline = time.monotonic() + 3
    while operation.is_in_progress() and time.monotonic() < deadline:
        time.sleep(.01)
    assert not operation.is_in_progress()
    if error:
        assert error in operation.get_reason().decode()
    else:
        assert operation.get_event_state() == EVENT_OK, operation.get_reason()


class Recorder:
    def __init__(self, *_args):
        self.batches = []
        self.closed = False
        self.fail = False

    def append(self, batch, **metadata):
        if self.fail:
            raise OSError("disk full")
        self.batches.append((batch, metadata))

    def finish(self, *args):
        self.result = args

    def close(self):
        self.closed = True


def fixture(value=None, capture_factory=None, bias=None):
    value = value or settings()
    recorder = Recorder()
    bias = bias or SimulatedBiasProvider()
    sweep = LangmuirSweep("unused", lambda: bias,
        capture_factory or (lambda config: SimulatedWaveformSource(config.capture_config())),
        simulated=True, recorder_factory=lambda *_a: recorder)
    state = run(value)
    return sweep, state, recorder, bias


def test_inclusive_default_and_descending_bias():
    value = LangmuirSettings()
    biases = value.bias_voltages()
    assert len(biases) == 211 and biases[0] == -150 and biases[-1] == 60
    assert settings(bias_start_v=.3, bias_stop_v=-.3, bias_step_v=-.1).bias_voltages() == (.3, .2, .1, 0., -.1, -.2, -.3)
    assert value.current_limit_a is None


def test_single_point_selection_preserves_sweep_configuration():
    value = settings(acquisition_mode="single_point", test_bias_v=-17.5, test_captures=7)
    assert value.validate(simulated=True) is value
    assert value.bias_voltages() == (-17.5,)
    assert value.captures_per_point == 7
    restored = LangmuirSettings.decode(value.encode())
    assert restored.data == value.data
    restored.set_attr("acquisition_mode", "sweep")
    assert restored.bias_voltages() == (-1., 0., 1.)
    assert restored.captures_per_point == 3


@pytest.mark.parametrize("changes", [dict(test_bias_v=float("nan")), dict(test_bias_v=float("inf")),
    dict(test_bias_v=-201), dict(test_bias_v=201), dict(test_captures=0), dict(test_captures=100001),
    dict(acquisition_mode="unknown")])
def test_single_point_validates_voltage_count_and_mode(changes):
    value = settings(acquisition_mode="single_point")
    value.data.update(changes)
    with pytest.raises(ValueError):
        value.validate(simulated=True)


def test_existing_settings_decode_as_sweep_without_single_point_fields():
    value = settings()
    original = {key: item for key, item in value.data.items()
                if key not in ("acquisition_mode", "test_bias_v", "test_captures", "waveform_mode")}
    restored = LangmuirSettings.decode(json.dumps(original))
    assert restored.data["acquisition_mode"] == "sweep"
    assert restored.data["waveform_mode"] == "individual"
    assert restored.bias_voltages() == value.bias_voltages()
    assert restored.captures_per_point == value.captures_per_point
    assert restored.waveforms_per_point == value.captures_per_point
    assert restored.capture_config().averaging_count == 1


@pytest.mark.parametrize("mode, count", [("sweep", 5), ("single_point", 7)])
def test_averaging_preserves_requested_pulses_but_saves_one_record(mode, count):
    value = settings(waveform_mode="average", acquisition_mode=mode,
                     captures_per_bias=5, test_captures=7)
    assert value.validate(simulated=True) is value
    assert value.captures_per_point == count
    assert value.waveforms_per_point == 1
    assert value.capture_config().waveform_mode == "average"
    assert value.capture_config().averaging_count == count
    assert LangmuirSettings.decode(value.encode()).data == value.data


@pytest.mark.parametrize("source_kind", ["siglent", "red_pitaya"])
def test_averaging_rejects_unsupported_acquisition_sources(source_kind):
    value = settings(source_kind=source_kind, waveform_mode="average",
                     acquisition_deployment="remote", smu_resource="USB0::KEITHLEY::INSTR")
    with pytest.raises(ValueError, match="averaging.*MXO"):
        value.validate(simulated=False)


def test_averaged_transfer_limit_counts_output_records_not_contributing_pulses():
    value = settings(waveform_mode="average", captures_per_bias=500,
                     sample_rate_hz=10000000., window_seconds=.02)
    assert value.validate(simulated=True) is value
    value.data["waveform_mode"] = "individual"
    with pytest.raises(ValueError, match="Capture window is too large"):
        value.validate(simulated=True)
    value.data.update(waveform_mode="average", window_seconds=6.)
    with pytest.raises(ValueError, match="Capture window is too large"):
        value.validate(simulated=True)


@pytest.mark.parametrize("frequency", ["unused", "0", "nan"])
def test_instrument_only_test_does_not_validate_unused_chopper_setting(frequency):
    value = settings(acquisition_mode="single_point", chopper_frequency_hz=frequency)
    value.validate(simulated=True)
    value.set_attr("acquisition_mode", "sweep")
    with pytest.raises(ValueError):
        value.validate(simulated=True)


@pytest.mark.parametrize("changes", [dict(bias_step_v=0), dict(bias_step_v=-1),
    dict(bias_start_v=-201), dict(current_channel=1, voltage_channel=1),
    dict(sense_resistance_ohm=0), dict(current_sign=0), dict(captures_per_bias=0),
    dict(settle_seconds=float('nan')), dict(current_limit_a="nan"), dict(bias_step_v=.3)])
def test_invalid_settings_rejected_before_hardware(changes):
    with pytest.raises(ValueError):
        settings(**changes).validate(simulated=True)


def test_hardware_and_simulation_are_explicit():
    with pytest.raises(ValueError, match="backend"):
        settings().validate(simulated=False)
    with pytest.raises(ValueError, match="VISA"):
        settings(source_kind="mxo").validate(simulated=False)


def test_new_settings_use_local_acquisition_but_old_records_keep_their_remote_endpoint():
    value = LangmuirSettings()
    assert value.data["acquisition_deployment"] == "local"
    encoded = json.dumps(value.data)
    assert LangmuirSettings.decode(encoded).data == value.data
    previous = dict(value.data, acquisition_host="scope-computer", acquisition_control_port=12345)
    del previous["acquisition_deployment"]
    restored = LangmuirSettings.decode(json.dumps(previous))
    assert restored.data["acquisition_deployment"] == "remote"
    assert restored.data["acquisition_host"] == "scope-computer"
    assert restored.data["acquisition_control_port"] == 12345


def test_local_acquisition_does_not_require_a_manually_configured_endpoint():
    value = settings(acquisition_host="", acquisition_control_port=0, acquisition_artifact_port=0)
    value.validate(simulated=True)
    value.data["acquisition_deployment"] = "remote"
    with pytest.raises(ValueError, match="TCP port"):
        value.validate(simulated=True)


def test_red_pitaya_requires_its_remote_service():
    value = settings(source_kind="red_pitaya", smu_resource="USB0::KEITHLEY::INSTR",
                     sample_rate_hz=10000., trigger_channel="external")
    with pytest.raises(ValueError, match="remote service"):
        value.validate(simulated=False)
    value.data["acquisition_deployment"] = "remote"
    assert value.validate(simulated=False) is value


def test_unknown_acquisition_deployment_is_rejected():
    with pytest.raises(ValueError, match="local acquisition"):
        settings(acquisition_deployment="automatic").validate(simulated=True)


@pytest.mark.parametrize("deployment", ["local", "remote"])
def test_owned_capture_open_carries_the_selected_deployment(monkeypatch, deployment):
    from chamber_ctl.interfaces.waveform_capture import OwnedWaveformSource, SourceSession
    source = object.__new__(OwnedWaveformSource)
    source.settings = settings(acquisition_deployment=deployment, source_id="probe-scope")
    source.scope = SimpleNamespace(acquire=lambda: None)
    monkeypatch.setattr(SourceSession, "_await", lambda *_args: None)
    calls = []
    source._command = lambda action, **payload: calls.append((action, payload))
    source.open()
    assert calls[0][0] == "open"
    assert calls[0][1]["deployment"] == deployment
    assert calls[0][1]["source_id"] == "probe-scope"
    assert source._opened


def test_complete_sweep_preserves_every_channel_and_shot():
    sweep, state, recorder, bias = fixture()
    wait(sweep.prepare(state))
    wait(sweep.start(state))
    sweep._worker.join(3)
    assert sweep.completed_run(state)[0]
    assert sweep.snapshot()["captured"] == 9
    assert [(meta["bias_v"], batch.count) for batch, meta in recorder.batches] == [(-1,3),(0,3),(1,3)]
    assert all(set(batch.channels) == {1,2} for batch, _ in recorder.batches)
    assert sweep.snapshot()["output_off_confirmed"]
    wait(sweep.cleanup(state))
    assert recorder.closed and recorder.result[0] == "completed"


def test_single_point_captures_exact_count_and_keeps_existing_transfer_batches():
    sweep, state, recorder, _bias = fixture(settings(
        acquisition_mode="single_point", test_bias_v=-17.5, test_captures=503))
    wait(sweep.prepare(state))
    wait(sweep.start(state))
    sweep._worker.join(3)
    assert sweep.completed_run(state)[0]
    assert sweep.snapshot()["captured"] == sweep.snapshot()["requested"] == 503
    assert [(meta["bias_v"], meta["shot_start"], batch.count) for batch, meta in recorder.batches] == [
        (-17.5, 0, 500), (-17.5, 500, 3)]
    assert sweep.snapshot()["output_off_confirmed"]
    wait(sweep.cleanup(state))
    assert recorder.closed and recorder.result[0] == "completed"


def test_cancel_while_settling_turns_bias_off_without_capture():
    sweep, state, recorder, _bias = fixture(settings(settle_seconds=30))
    wait(sweep.prepare(state))
    wait(sweep.start(state))
    sweep.request_stop()
    wait(sweep.stop(state))
    wait(sweep.cleanup(state))
    assert not recorder.batches
    assert recorder.result[0] == "cancelled"
    assert sweep.snapshot()["output_off_confirmed"]


def test_partial_capture_is_saved_before_failure_and_acknowledgement():
    ordering = []
    class Partial(SimulatedWaveformSource):
        def capture(self, count, cancel_event):
            batch = super().capture(2, cancel_event)
            raise WaveformCaptureError("trigger timeout", batch)
        def acknowledge(self):
            ordering.append("ack")
    sweep, state, recorder, _bias = fixture(capture_factory=lambda s: Partial(s.capture_config()))
    original = recorder.append
    def append(*a, **kw):
        ordering.append("save")
        original(*a, **kw)
    recorder.append = append
    wait(sweep.prepare(state))
    wait(sweep.start(state))
    sweep._worker.join(3)
    assert "trigger timeout" in sweep.error
    assert sweep.snapshot()["captured"] == 2
    assert ordering == ["save", "ack"]
    wait(sweep.cleanup(state))
    assert recorder.result[0] == "failed"


def test_failed_persistence_retains_batch_until_recovery():
    acknowledged = []
    class Capture(SimulatedWaveformSource):
        def acknowledge(self): acknowledged.append(True)
    sweep, state, recorder, _bias = fixture(capture_factory=lambda s: Capture(s.capture_config()))
    recorder.fail = True
    wait(sweep.prepare(state))
    wait(sweep.start(state))
    sweep._worker.join(3)
    assert "disk full" in sweep.error and not acknowledged
    wait(sweep.cleanup(state), error="disk full")
    assert sweep.snapshot()["recovery_required"] and sweep._pending is not None
    recorder.fail = False
    wait(sweep.cleanup(state))
    assert acknowledged == [True] and len(recorder.batches) == 1


def test_bias_off_failure_latches_recovery():
    class Bias(SimulatedBiasProvider):
        fail_off = False
        def output_off(self):
            if self.fail_off: raise RuntimeError("OFF timeout")
            super().output_off()
    bias = Bias()
    sweep, state, recorder, _bias = fixture(bias=bias)
    wait(sweep.prepare(state))
    bias.fail_off = True
    wait(sweep.start(state))
    sweep._worker.join(3)
    assert sweep.snapshot()["recovery_required"]
    wait(sweep.cleanup(state), error="OFF timeout")
    bias.fail_off = False
    wait(sweep.cleanup(state))
    assert sweep.snapshot()["output_off_confirmed"]


def test_reporting_failure_cannot_prevent_saving_or_bias_off():
    sweep, state, recorder, _bias = fixture()
    def failed(*_a, **_kw):
        raise ConnectionError("reporting unavailable")
    sweep.publish = sweep.log = failed
    wait(sweep.prepare(state))
    wait(sweep.start(state))
    sweep._worker.join(3)
    wait(sweep.cleanup(state))
    assert sweep.snapshot()["output_off_confirmed"]
    assert len(recorder.batches) == 3


def test_configurable_polarity_and_scaling_leave_raw_unchanged():
    config = settings()
    source = SimulatedWaveformSource(config.capture_config())
    source.open()
    batch = source.capture(2, threading.Event())
    original = batch.channels[2].copy()
    np.testing.assert_allclose(probe_current_a(batch, config), -original / 1000)
    config.data.update(current_sign=1, current_waveform_scale=50., voltage_waveform_scale=10.)
    np.testing.assert_allclose(probe_current_a(batch, config), original * 50 / 1000)
    np.testing.assert_allclose(probe_voltage_v(batch, config), batch.channels[1] * 10)
    np.testing.assert_array_equal(batch.channels[2], original)


@pytest.mark.parametrize("waveform_mode, confirmed", [
    pytest.param("individual", 1, id="individual"),
    pytest.param("average", 5, id="complete-average"),
    pytest.param("average", 3, id="partial-average"),
])
def test_library_waveforms_round_trip_without_compression(tmp_path, waveform_mode, confirmed):
    from dataclasses import replace
    import h5py
    config = settings(waveform_mode=waveform_mode, captures_per_bias=5 if waveform_mode == "average" else 3)
    count = config.waveforms_per_point
    requested_average = config.capture_config().averaging_count
    confirmed_counts = [confirmed] * count
    library = Library(str(tmp_path))
    entry = library.create_entry("Probe test", "")
    entry.set_tag("experiment", "langmuir")
    entry.set_tag("run", uuid.UUID(int=2).hex)
    from ipi_ecs.subsystems.experiment_controller import RunState
    with entry.resource("run.json", "run_state", "w") as output:
        output.write(RunState("langmuir", config, uuid.UUID(int=2)).encode())
    with entry.resource("metadata.json", "metadata", "w") as output:
        json.dump(dict(version=1, created_at=time.time(), event_uuid=str(uuid.uuid4())), output)
    library.close()
    capture_config = config.capture_config()
    if waveform_mode == "average":
        capture_config = replace(capture_config, averaging_count=confirmed)
    source = SimulatedWaveformSource(capture_config)
    source.open()
    batch = source.capture(count, threading.Event())
    batch = replace(batch, metadata=dict(batch.metadata,
        averaging_count_requested=requested_average))
    if waveform_mode == "individual":
        # Retained captures made before averaging support have none of these fields.
        batch = replace(batch, metadata={key: value for key, value in batch.metadata.items()
            if key not in ("waveform_mode", "averaging_count_requested", "averaging_counts_confirmed")})
    recorder = LangmuirRecorder(tmp_path, uuid.UUID(int=2), config)
    context = dict(timing_basis="host_capture_request_window",
        before=dict(observed_at_unix_ns=100, pressure=dict(fresh=False, error="unavailable"),
                    intensity=dict(session_id="pd-session")),
        after=dict(observed_at_unix_ns=200, pressure=dict(fresh=True, pressure_mtorr=1300)))
    filename = recorder.append(batch, bias_index=0, bias_v=-1., shot_start=0,
                               requested_count=count, bias_readback={"current_limit_a":.001}, acquisition_context=context)
    assert recorder.append(batch, bias_index=0, bias_v=-1., shot_start=0,
                           requested_count=count, bias_readback={"current_limit_a":.001}, acquisition_context=context) == filename
    index_path = recorder.directory / "langmuir_captures.jsonl"
    index = [json.loads(line) for line in index_path.read_text().splitlines()]
    assert len(index) == 1
    assert index[0]["count"] == index[0]["requested_count"] == count
    assert index[0]["waveform_mode"] == waveform_mode
    assert index[0]["averaging_count_requested"] == requested_average
    assert index[0]["averaging_counts_confirmed"] == confirmed_counts
    assert index[0]["acquisition_context"] == context
    saved = list(iter_langmuir_waveforms(recorder.entry))
    assert len(saved) == 1 and saved[0].count == count
    for channel in batch.channels:
        np.testing.assert_array_equal(saved[0].channels[channel], batch.channels[channel])
    assert saved[0].metadata["probe_configuration"]["sense_resistance_ohm"] == 1000
    assert saved[0].metadata["averaging_counts_confirmed"] == confirmed_counts
    assert saved[0].metadata["acquisition_context"] == context
    assert saved[0].metadata["configuration"]["averaging_count"] == requested_average
    with h5py.File(recorder.directory / filename, "r") as data:
        assert data["channels/2"].compression is None
        stored_config = json.loads(data.attrs["configuration_json"])
        stored_metadata = json.loads(data.attrs["metadata_json"])
        assert stored_config["waveform_mode"] == waveform_mode
        assert stored_config["averaging_count"] == requested_average
        assert stored_metadata["averaging_count_requested"] == requested_average
        assert stored_metadata["averaging_counts_confirmed"] == confirmed_counts
    capture_id = uuid.uuid4()
    metadata = dict(bias_index=1, bias_v=0., shot_start=0, requested_count=count,
                    bias_readback={"current_limit_a": .001}, acquisition_context=dict(before=context["before"]))
    recorder.record_intent(capture_id, **metadata)
    intent_path = recorder.directory / "langmuir_capture_intents.jsonl"
    recorder.close()
    if waveform_mode == "individual":
        intent = json.loads(intent_path.read_text())
        del intent["waveform_mode"], intent["averaging_count_requested"]
        intent_path.write_text(json.dumps(intent) + "\n")

    from chamber_ctl.cli.langmuir_recovery import recovery_context, recover_capture
    recovered_settings, intent = recovery_context(tmp_path, uuid.UUID(int=2), capture_id)
    assert recovered_settings.data == config.data and intent == metadata
    with pytest.raises(ValueError, match="intent"):
        recovery_context(tmp_path, uuid.UUID(int=2), uuid.uuid4())
    retained = replace(batch, metadata=dict(batch.metadata, capture_id=str(capture_id)))
    calls = []
    class Recovery:
        recovery_status = {"state": "failed", "error": "controller disconnected"}
        def open(self, **kwargs):
            assert kwargs["recovery_capture_id"] == capture_id
            calls.append("adopt")
        def fetch_recovery(self): return retained
        def recover(self): calls.append("recover")
        def acknowledge(self):
            reader = ExperimentReader(str(tmp_path), "langmuir")
            try:
                saved = list(iter_langmuir_waveforms(reader.get_run(uuid.UUID(int=2)).get_record()))
                assert len(saved) == 2
                assert saved[-1].count == count
                assert saved[-1].metadata["configuration"]["waveform_mode"] == waveform_mode
                assert saved[-1].metadata["configuration"]["averaging_count"] == requested_average
                assert saved[-1].metadata["averaging_counts_confirmed"] == confirmed_counts
                assert saved[-1].metadata["acquisition_context"] == metadata["acquisition_context"]
                recovered_index = json.loads(index_path.read_text().splitlines()[-1])
                assert recovered_index["capture_id"] == str(capture_id)
                assert recovered_index["averaging_counts_confirmed"] == confirmed_counts
            finally:
                reader.close()
            calls.append("ack")
        def close(self): calls.append("close")
    def recovery_source(original_settings):
        assert original_settings.data == config.data
        return Recovery()
    assert recover_capture(tmp_path, uuid.UUID(int=2), capture_id, recovery_source) == count
    assert calls == ["adopt", "recover", "ack", "close"]
