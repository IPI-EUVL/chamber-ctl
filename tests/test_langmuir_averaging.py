from dataclasses import replace

import pytest

from euv_acquisition.waveforms import SimulatedWaveformSource, WaveformCaptureError
from test_langmuir import fixture, settings, wait


@pytest.mark.parametrize("mode,points,contributions", [("sweep", 3, 500), ("single_point", 1, 7)])
def test_averaged_points_save_one_record_and_publish_after_ack(mode, points, contributions):
    ordering, previews, requests = [], [], []

    class Capture(SimulatedWaveformSource):
        def capture(self, count, cancel_event):
            requests.append(count)
            return super().capture(count, cancel_event)

        def acknowledge(self):
            ordering.append("ack")

    value = settings(waveform_mode="average", acquisition_mode=mode, captures_per_bias=500, test_captures=7)
    sweep, state, recorder, _bias = fixture(value, capture_factory=lambda s: Capture(s.capture_config()))
    append = recorder.append

    def save(*args, **kwargs):
        ordering.append("save")
        append(*args, **kwargs)

    def preview(value):
        assert ordering.count("ack") >= value.metadata["bias_index"] + 1
        previews.append(value)

    recorder.append, sweep.preview = save, preview
    wait(sweep.prepare(state))
    wait(sweep.start(state))
    sweep._worker.join(5)
    assert not sweep._worker.is_alive() and sweep.error is None
    wait(sweep.cleanup(state))
    assert requests == [1] * points
    assert ordering == ["save", "ack"] * points
    assert sweep.snapshot()["captured"] == sweep.snapshot()["requested"] == points
    assert sweep.snapshot()["averaging_count_confirmed"] == contributions
    assert all(batch.metadata["averaging_counts_confirmed"] == [contributions] for batch, _ in recorder.batches)
    assert previews[-1].metadata["averaging_count_confirmed"] == contributions
    assert previews[-1].metadata["total_count"] == 1
    assert recorder.result[0] == "completed"


@pytest.mark.parametrize("failure", [None, "timeout", "cancel"])
def test_partial_average_is_saved_without_completing_point(failure):
    ordering, previews = [], []

    class Capture(SimulatedWaveformSource):
        def capture(self, count, cancel_event):
            batch = super().capture(count, cancel_event)
            batch = replace(batch, metadata=dict(batch.metadata, averaging_counts_confirmed=[2]))
            if failure == "cancel":
                cancel_event.set()
            if failure == "timeout":
                raise WaveformCaptureError("trigger timeout", batch)
            return batch

        def acknowledge(self):
            assert len(recorder.batches) == 1
            ordering.append("ack")

    sweep, state, recorder, _bias = fixture(settings(waveform_mode="average"),
        capture_factory=lambda s: Capture(s.capture_config()))
    sweep.preview = previews.append
    wait(sweep.prepare(state))
    wait(sweep.start(state))
    sweep._worker.join(3)
    wait(sweep.cleanup(state))
    assert not sweep.finished and not previews
    assert recorder.batches[0][0].metadata["averaging_counts_confirmed"] == [2]
    assert ordering == ["ack"]
    assert recorder.result[0] == ("cancelled" if failure == "cancel" else "failed")


def test_unconfirmed_average_is_not_acknowledged_or_reported_complete():
    acknowledged, previews = [], []

    class Capture(SimulatedWaveformSource):
        def capture(self, count, cancel_event):
            batch = super().capture(count, cancel_event)
            return replace(batch, metadata={"waveform_mode": "average"})

        def acknowledge(self):
            acknowledged.append(True)

    sweep, state, recorder, _bias = fixture(settings(waveform_mode="average"),
        capture_factory=lambda s: Capture(s.capture_config()))
    sweep.preview = previews.append
    wait(sweep.prepare(state))
    wait(sweep.start(state))
    sweep._worker.join(3)
    assert "confirmed averaging counts" in sweep.error
    wait(sweep.cleanup(state), error="confirmed averaging counts")
    assert not acknowledged and not recorder.batches and not previews
    assert sweep.snapshot()["recovery_required"]
