from types import SimpleNamespace

import pytest

from euv_acquisition.waveforms import SimulatedWaveformSource
from chamber_ctl.interfaces.waveform_capture import OwnedWaveformSource
from test_langmuir import fixture, settings, wait


@pytest.mark.parametrize("mode,intensity_mode,enabled", [
    ("sweep", "sweep", True), ("single_point", "sweep", False),
    ("single_point", "always", True), ("sweep", "off", False),
])
def test_recording_modes_and_capture_context(mode, intensity_mode, enabled):
    ordering, observations = [], []

    class Capture(SimulatedWaveformSource):
        active = False
        def start_diagnostics(self, run_id):
            self.active = True
            ordering.append("intensity_start")
            return self.diagnostics_status()
        def diagnostics_status(self):
            assert self.active
            return dict(state="running", session_id="pd-session", report_count=7)
        def capture(self, count, cancel_event):
            assert self.active == enabled
            ordering.append("waveforms")
            return super().capture(count, cancel_event)
        def stop_diagnostics(self):
            assert not bias.readback()["output_on"]
            if self.active:
                ordering.append("intensity_stop")
                self.active = False
                return dict(state="completed", session_id="pd-session", report_count=9)

    class Telemetry:
        def __init__(self): self.queue = [dict(kind="pressure", value=1300)]
        def drain(self):
            result, self.queue = self.queue, []
            return result
        def snapshot(self): return dict(fresh=True, available=True, pressure_mtorr=1300)

    sweep, run, recorder, bias = fixture(settings(acquisition_mode=mode, intensity_mode=intensity_mode),
        capture_factory=lambda s: Capture(s.capture_config()))
    sweep.telemetry_factory = Telemetry
    recorder.append_telemetry = observations.extend
    wait(sweep.prepare(run))
    wait(sweep.start(run))
    sweep._worker.join(3)
    wait(sweep.cleanup(run))
    assert sweep.error is None
    assert observations == [dict(kind="pressure", value=1300)]
    if enabled:
        assert ordering[0] == "intensity_start" and ordering[-1] == "intensity_stop"
    else:
        assert set(ordering) == {"waveforms"}
    for batch, metadata in recorder.batches:
        context = metadata["acquisition_context"]
        assert context["timing_basis"] == "host_capture_request_window"
        assert context["before"]["observed_at_unix_ns"] <= context["after"]["observed_at_unix_ns"]
        assert context["after"]["pressure"]["pressure_mtorr"] == 1300
        assert bool(context["after"]["intensity"]) == enabled


def test_telemetry_retry_preserves_failed_and_newer_observations():
    sweep, _run, recorder, _bias = fixture()
    queue, saved = [{"sequence": 1}], []
    def drain():
        result = list(queue)
        queue.clear()
        return result
    sweep.telemetry = SimpleNamespace(drain=drain)
    sweep.recorder = recorder
    def append(records): raise OSError("disk full")
    recorder.append_telemetry = append
    with pytest.raises(OSError):
        sweep._flush_telemetry()
    queue.append({"sequence": 2})
    recorder.append_telemetry = saved.extend
    sweep._stop_telemetry()
    assert saved == [{"sequence": 1}, {"sequence": 2}]
    assert not sweep._telemetry_pending and sweep.telemetry is None


def test_owned_intensity_commands_use_same_claim_and_retained_run():
    source = object.__new__(OwnedWaveformSource)
    source.settings = settings()
    source.intensity_provider = object()
    calls = []
    def command(provider, action, **payload):
        assert provider is source.intensity_provider
        calls.append((action, payload))
        return dict(state="completed" if action == "stop" else "running", session_id="pd")
    source._call = command
    source.start_diagnostics("lp-run")
    source.diagnostics_status()
    source.stop_diagnostics()
    source.stop_diagnostics()
    assert [action for action, _ in calls] == ["start", "status", "stop"]
    assert all(payload["run_id"] == "lp-run" for _, payload in calls)
    assert calls[0][1]["calibration"] is None


@pytest.mark.parametrize("result,accepted", [
    ({"state": "idle"}, True),
    ({"state": "error", "cleanup_confirmed": True, "error": "capture failed"}, True),
    ({"state": "error", "cleanup_confirmed": False, "error": "not persisted"}, False),
])
def test_intensity_cleanup_releases_only_confirmed_outcomes(result, accepted):
    source = object.__new__(OwnedWaveformSource)
    source._intensity_started = True
    source._intensity_run_id = "lp-run"
    source.intensity_provider = object()
    source._call = lambda *args, **kwargs: result
    if accepted:
        assert source.stop_diagnostics() == result
        assert not source._intensity_started
    else:
        with pytest.raises(RuntimeError, match="not persisted"):
            source.stop_diagnostics()
        assert source._intensity_started
