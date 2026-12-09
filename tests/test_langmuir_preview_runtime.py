import threading

import pytest

from euv_acquisition.waveforms import SimulatedWaveformSource, WaveformCaptureError
from test_langmuir import fixture, settings, wait


def test_completed_point_preview_follows_all_persistence_and_acknowledgement():
    ordering, previews = [], []
    class Capture(SimulatedWaveformSource):
        def acknowledge(self):
            ordering.append("ack")
    sweep, run, recorder, _bias = fixture(settings(bias_start_v=-1., bias_stop_v=-1.,
        captures_per_bias=503), capture_factory=lambda s: Capture(s.capture_config()))
    original = recorder.append
    def append(batch, **metadata):
        ordering.append(batch.count)
        original(batch, **metadata)
    recorder.append = append
    def display(value):
        ordering.append("preview")
        previews.append(value)
    sweep.preview = display
    wait(sweep.prepare(run))
    wait(sweep.start(run))
    sweep._worker.join(3)
    assert ordering == [500, "ack", 3, "ack", "preview"]
    assert len(previews) == 1 and previews[0].metadata["total_count"] == 503
    assert previews[0].metadata["shot_start"] == 500
    assert previews[0].metadata["included_count"] == 3
    assert sweep.finished and sweep.snapshot()["captured"] == 503
    wait(sweep.cleanup(run))


@pytest.mark.parametrize("failure_location", ["build", "publish"])
def test_preview_errors_cannot_fail_capture_or_acknowledgement(monkeypatch, failure_location):
    acknowledged, messages = [], []
    class Capture(SimulatedWaveformSource):
        def acknowledge(self):
            acknowledged.append(True)
    sweep, run, recorder, _bias = fixture(capture_factory=lambda s: Capture(s.capture_config()))
    def fail(*_args, **_kwargs):
        raise ConnectionError("display unavailable")
    sweep.log = lambda message, **_kwargs: messages.append(message)
    sweep.preview = fail if failure_location == "publish" else lambda _preview: None
    if failure_location == "build":
        monkeypatch.setattr("chamber_ctl.langmuir_runtime.build_langmuir_preview", fail)
    wait(sweep.prepare(run))
    wait(sweep.start(run))
    sweep._worker.join(3)
    wait(sweep.cleanup(run))
    assert len(recorder.batches) == 3 and len(acknowledged) == 3
    assert sweep.finished and sweep.error is None
    assert sweep.snapshot()["output_off_confirmed"]
    assert any("display unavailable" in message for message in messages)


def test_cancellation_preserves_partial_raw_data_and_last_complete_point_preview():
    previews = []
    class Partial(SimulatedWaveformSource):
        calls = 0
        def capture(self, count, cancel_event):
            self.calls += 1
            if self.calls == 4:
                partial = super().capture(1, cancel_event)
                cancel_event.set()
                raise WaveformCaptureError("cancelled", partial)
            return super().capture(count, cancel_event)
    sweep, run, recorder, _bias = fixture(settings(captures_per_bias=503),
        capture_factory=lambda s: Partial(s.capture_config()))
    sweep.preview = previews.append
    wait(sweep.prepare(run))
    wait(sweep.start(run))
    sweep._worker.join(3)
    wait(sweep.cleanup(run))
    assert [(meta["bias_index"], batch.count) for batch, meta in recorder.batches] == [(0,500),(0,3),(1,500),(1,1)]
    assert len(previews) == 1
    assert previews[0].metadata["bias_index"] == 0
    assert previews[0].metadata["total_count"] == 503
    assert recorder.result[0] == "cancelled" and sweep.error is None


def test_failed_first_point_never_publishes_an_incomplete_preview():
    previews = []
    class Partial(SimulatedWaveformSource):
        def capture(self, count, cancel_event):
            raise WaveformCaptureError("trigger timeout", super().capture(2, cancel_event))
    sweep, run, recorder, _bias = fixture(capture_factory=lambda s: Partial(s.capture_config()))
    sweep.preview = previews.append
    wait(sweep.prepare(run))
    wait(sweep.start(run))
    sweep._worker.join(3)
    wait(sweep.cleanup(run))
    assert not previews and recorder.batches[0][0].count == 2
    assert recorder.result[0] == "failed"


def test_slow_display_coalesces_without_delaying_bias_off_or_cleanup():
    entered, release = threading.Event(), threading.Event()
    previews = []
    class Capture(SimulatedWaveformSource):
        calls = 0
        def capture(self, count, cancel_event):
            self.calls += 1
            if self.calls == 2:
                assert entered.wait(2)
            return super().capture(count, cancel_event)
    sweep, run, recorder, _bias = fixture(capture_factory=lambda s: Capture(s.capture_config()))
    def display(value):
        previews.append(value)
        entered.set()
        assert release.wait(2)
    sweep.preview = display
    try:
        wait(sweep.prepare(run))
        wait(sweep.start(run))
        sweep._worker.join(1)
        assert not sweep._worker.is_alive()
        assert sweep.snapshot()["output_off_confirmed"] and sweep.finished
        wait(sweep.cleanup(run))
        assert recorder.result[0] == "completed"
        assert sum(batch.count for batch, _meta in recorder.batches) == 9
        release.set()
        sweep._drain_preview()
        assert [value.metadata["bias_index"] for value in previews] == [0, 2]
    finally:
        release.set()
        sweep.close_preview()
