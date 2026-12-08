import csv
from dataclasses import replace
import json
import threading
import time
import uuid

import h5py
import numpy as np
import pytest

from euv_acquisition.waveforms import WaveformBatch
from ipi_ecs.db.db_library import Library
from ipi_ecs.subsystems.experiment_controller import ExperimentReader, RunState

from chamber_ctl.data.langmuir import LangmuirRecorder, WAVEFORM_RESOURCE
from chamber_ctl.data.langmuir_analysis import (
    ANALYSIS_RESOURCE_TYPE, LangmuirAnalysisConfig, LangmuirRunData,
    analyze_langmuir_run, export_langmuir_csv, load_langmuir_run,
    waveform_for_bias, write_langmuir_analysis_revision,
)
from chamber_ctl.langmuir import LangmuirSettings


@pytest.fixture
def library_run(tmp_path):
    run_id = uuid.uuid4()
    settings = LangmuirSettings()
    settings.data.update(name="850 mTorr", current_channel=1, voltage_channel=2,
        captures_per_bias=2, bias_start_v=-1., bias_stop_v=-1., bias_step_v=1., source_id="analysis-fixture",
        current_sign=-1, sense_resistance_ohm=1000., current_waveform_scale=1.,
        current_probe_ratio=50., sample_rate_hz=200e6, window_seconds=25e-9,
        pretrigger_seconds=0.)
    library = Library(str(tmp_path))
    entry = library.create_entry(settings.data["name"], "Analysis fixture")
    entry.set_tag("experiment", "langmuir")
    entry.set_tag("run", run_id.hex)
    with entry.resource("run.json", "run_state", "w") as output:
        output.write(RunState("langmuir", settings, run_id).encode())
    with entry.resource("metadata.json", "metadata", "w") as output:
        json.dump(dict(version=1, created_at=time.time(), event_uuid=str(uuid.uuid4())), output)
    with entry.resource("end_metadata.json", "metadata", "w") as output:
        json.dump(dict(status="COMPLETED", end_time=time.time(), end_reason="done"), output)
    folder = tmp_path / entry.get_foldername()
    library.close()
    return tmp_path, run_id, settings, folder


def append(library_run, *, values=None, bias_index=0, bias_v=-1., shot_start=0,
           settings=None, contributors=None, context=None):
    path, run_id, original, folder = library_run
    settings = original if settings is None else settings
    values = np.asarray([[0., 1., 2., 3., 0.], [0., 3., 4., 5., 0.]] if values is None else values, dtype=np.float64)
    mode = settings.data["waveform_mode"]
    metadata = dict(capture_id=str(uuid.uuid4()), waveform_mode=mode,
        averaging_count_requested=settings.capture_config().averaging_count,
        averaging_counts_confirmed=contributors or [1] * len(values))
    batch = WaveformBatch({1: values, 2: np.full_like(values, 10.)},
        np.asarray([2.09, 2.095, 2.1, 2.105, 2.11]) * 1e-6,
        np.arange(1, len(values) + 1, dtype=np.int64), metadata)
    recorder = LangmuirRecorder(path, run_id, settings)
    try:
        name = recorder.append(batch, bias_index=bias_index, bias_v=bias_v,
            shot_start=shot_start, requested_count=len(values), bias_readback={}, acquisition_context=context)
    finally:
        recorder.close()
    return folder / name


def test_loader_and_reducer_use_full_samples_and_saved_conversion_once(library_run):
    append(library_run)
    progress = []
    data = load_langmuir_run(*library_run[:2], progress=lambda *value: progress.append(value))
    assert data.name == "850 mTorr" and not data.warnings
    assert len(progress) == 1 and progress[0][:2] == (1, 1)
    capture = data.captures[0]
    np.testing.assert_array_equal(capture.channels[1], [0, 2, 3, 4, 0])
    assert not capture.channels[1].flags.writeable and not capture.time_seconds.flags.writeable
    result = analyze_langmuir_run(data, LangmuirAnalysisConfig())
    point = result.points[0]
    assert point.current_a == pytest.approx(-.003)
    assert point.sample_count == 3 and point.record_count == point.contributor_count == 2
    assert point.complete and not point.warnings
    assert point.sample_spacing_seconds == pytest.approx(5e-9)
    trace, = waveform_for_bias(data, point.bias_index, result.config)
    np.testing.assert_allclose(trace.current_a, [0, -.002, -.003, -.004, 0])
    assert result.sources[0]["probe_configuration"]["current_probe_ratio"] == 50
    assert len(result.sources[0]["sha256"]) == 64


def test_overrides_reinterpret_channels_without_mutating_raw_data(library_run):
    path = append(library_run)
    original = path.read_bytes()
    data = load_langmuir_run(*library_run[:2])
    config = LangmuirAnalysisConfig(current_channel=2, current_sign=1,
        sense_resistance_ohm=2000., current_waveform_scale=2.)
    result = analyze_langmuir_run(data, config)
    assert result.points[0].current_a == pytest.approx(.01)
    assert result.config.to_dict()["current_channel"] == 2
    assert data.captures[0].probe_configuration["current_channel"] == 1
    assert path.read_bytes() == original


@pytest.mark.parametrize("config,warning", [
    (LangmuirAnalysisConfig(center_seconds=2.102e-6, width_seconds=1e-9), "No saved samples"),
    (LangmuirAnalysisConfig(center_seconds=2.09e-6, width_seconds=10e-9), "outside"),
    (LangmuirAnalysisConfig(current_channel=3), "absent"),
])
def test_unresolvable_window_or_channel_is_missing_not_zero(library_run, config, warning):
    append(library_run)
    point = analyze_langmuir_run(load_langmuir_run(*library_run[:2]), config).points[0]
    assert point.current_a is None
    assert any(warning in item for item in point.warnings)


def test_single_sample_window_is_explicit(library_run):
    append(library_run)
    result = analyze_langmuir_run(load_langmuir_run(*library_run[:2]), LangmuirAnalysisConfig(width_seconds=1e-9))
    assert result.points[0].current_a == pytest.approx(-.003)
    assert result.points[0].sample_count == 1
    assert any("one sample" in value for value in result.points[0].warnings)


def test_averaged_records_use_confirmed_contributor_weight(library_run):
    settings = LangmuirSettings.decode(library_run[2].encode())
    settings.data.update(waveform_mode="average", captures_per_bias=4)
    append(library_run, values=[[1.] * 5, [3.] * 5], settings=settings, contributors=[1, 3])
    data = load_langmuir_run(*library_run[:2])
    # This reconstructed example combines two retained partial averages.
    data = replace(data, settings=dict(data.settings, captures_per_bias=4))
    result = analyze_langmuir_run(data, LangmuirAnalysisConfig())
    point = result.points[0]
    assert point.current_a == pytest.approx(-.0025)
    assert point.record_count == 2 and point.contributor_count == 4
    assert point.complete and any("fewer confirmed" in item for item in point.warnings)
    assert "Not inferred" in result.to_dict()["uncertainty"]


def test_partial_point_retains_available_current_and_coverage(library_run):
    append(library_run, values=[[1.] * 5])
    point = analyze_langmuir_run(load_langmuir_run(*library_run[:2]), LangmuirAnalysisConfig()).points[0]
    assert point.current_a == pytest.approx(-.001) and not point.complete
    assert point.expected_contributor_count == 2
    assert any("Saved contributors: 1" in value for value in point.warnings)


def test_conflicting_conversion_requires_explicit_consistent_override(library_run):
    append(library_run, values=[[1.] * 5])
    settings = LangmuirSettings.decode(library_run[2].encode())
    settings.data["current_sign"] = 1
    append(library_run, values=[[3.] * 5], shot_start=1, settings=settings)
    data = load_langmuir_run(*library_run[:2])
    result = analyze_langmuir_run(data, LangmuirAnalysisConfig())
    assert result.points[0].current_a is None
    assert any("settings differ" in value for value in result.points[0].warnings)
    assert analyze_langmuir_run(data, LangmuirAnalysisConfig(current_sign=1)).points[0].current_a == pytest.approx(.002)


def test_overlapping_captures_are_not_silently_counted_twice(library_run):
    append(library_run)
    append(library_run)
    with pytest.raises(ValueError, match="overlapping"):
        load_langmuir_run(*library_run[:2])


def test_inconsistent_averaging_provenance_is_rejected(library_run):
    path = append(library_run)
    with h5py.File(path, "r+") as output:
        value = json.loads(output.attrs["metadata_json"])
        value["averaging_counts_confirmed"] = [200, 200]
        output.attrs["metadata_json"] = json.dumps(value)
    with pytest.raises(ValueError, match="inconsistent averaging"):
        load_langmuir_run(*library_run[:2])


def test_pressure_summary_only_uses_fresh_capture_context(library_run):
    def snapshot(pressure, fresh):
        return dict(pressure=dict(fresh=fresh, state=dict(control=dict(
            readings_valid=True, pressure_mtorr=pressure))))
    append(library_run, context=dict(before=snapshot(500., True), after=snapshot(850., False)))
    data = load_langmuir_run(*library_run[:2])
    assert data.pressure_summary_mtorr == 500.


def test_missing_or_unrecognized_optional_pressure_does_not_hide_waveforms(library_run):
    append(library_run, context=dict(before="unavailable", after=dict(pressure=dict(fresh=True, state=None))))
    data = load_langmuir_run(*library_run[:2])
    assert data.pressure_summary_mtorr is None
    assert analyze_langmuir_run(data, LangmuirAnalysisConfig()).points[0].current_a == pytest.approx(-.003)


def test_empty_and_cancelled_loads_are_explicit(library_run):
    data = load_langmuir_run(*library_run[:2])
    assert not data.captures and "no registered" in data.warnings[0]
    assert not analyze_langmuir_run(data, LangmuirAnalysisConfig()).points
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(InterruptedError, match="cancelled"):
        load_langmuir_run(*library_run[:2], cancel=cancel)


@pytest.mark.parametrize("kwargs", [dict(width_seconds=0), dict(width_seconds=-1),
    dict(center_seconds=float("nan")), dict(current_channel=0), dict(current_channel=True),
    dict(current_sign=0), dict(current_sign=True), dict(sense_resistance_ohm=0),
    dict(current_waveform_scale=float("inf"))])
def test_invalid_analysis_settings_are_rejected(kwargs):
    with pytest.raises(ValueError):
        LangmuirAnalysisConfig(**kwargs)


def test_revisions_and_comparison_csv_preserve_inputs_and_reproducible_settings(library_run, tmp_path):
    path = append(library_run)
    before = path.read_bytes()
    data = load_langmuir_run(*library_run[:2])
    result = analyze_langmuir_run(data, LangmuirAnalysisConfig())
    first = write_langmuir_analysis_revision(library_run[0], result)
    second = write_langmuir_analysis_revision(library_run[0], result)
    assert first != second and path.read_bytes() == before
    reader = ExperimentReader(str(library_run[0]), "langmuir", read_only=True)
    try:
        entry = reader.get_run(library_run[1]).get_record()
        with entry.resource(first, ANALYSIS_RESOURCE_TYPE, "r") as source:
            saved = json.load(source)
        assert saved["config"] == result.config.to_dict()
        assert saved["sources"][0]["sha256"] == result.sources[0]["sha256"]
        assert saved["points"][0]["current_a"] == pytest.approx(-.003)
    finally:
        reader.close()
    csv_path = tmp_path / "curves.csv"
    export_langmuir_csv(csv_path, (result, replace(result, run_id=str(uuid.uuid4()), name="100 mTorr")))
    with csv_path.open(newline="", encoding="utf-8") as source:
        rows = list(csv.DictReader(source))
    assert len(rows) == 2 and rows[1]["name"] == "100 mTorr"
    assert float(rows[0]["current_a"]) == pytest.approx(-.003)
    assert json.loads(rows[0]["config_json"]) == result.config.to_dict()
    assert json.loads(rows[0]["sources_json"])[0]["sha256"] == result.sources[0]["sha256"]


def test_changed_raw_input_prevents_saving_a_stale_revision(library_run):
    path = append(library_run)
    result = analyze_langmuir_run(load_langmuir_run(*library_run[:2]), LangmuirAnalysisConfig())
    with h5py.File(path, "r+") as output:
        output["channels/1"][0, 0] = 99.
    with pytest.raises(ValueError, match="changed"):
        write_langmuir_analysis_revision(library_run[0], result)


def test_successful_stopped_lifecycle_uses_lp_completion_status(library_run):
    append(library_run)
    reader = ExperimentReader(str(library_run[0]), "langmuir")
    try:
        entry = reader.get_run(library_run[1]).get_record()
        with entry.resource("end_metadata.json", "metadata", "w") as output:
            json.dump(dict(status="STOPPED", end_reason="Every waveform saved"), output)
        with entry.resource("langmuir_result.json", "langmuir_result", "w") as output:
            json.dump(dict(status="completed"), output)
    finally:
        reader.close()
    data = load_langmuir_run(*library_run[:2])
    assert data.status == "completed" and data.lifecycle_status == "STOPPED"
    assert data.capture_status == "completed" and data.end_reason == "Every waveform saved"
    assert not data.warnings
    result = analyze_langmuir_run(data, LangmuirAnalysisConfig()).to_dict()
    assert result["lifecycle_status"] == "STOPPED" and result["capture_status"] == "completed"


def test_aborted_sweep_retains_points_and_reports_missing_bias_coverage(library_run):
    append(library_run)
    reader = ExperimentReader(str(library_run[0]), "langmuir")
    try:
        entry = reader.get_run(library_run[1]).get_record()
        settings = library_run[2]
        settings.data["bias_stop_v"] = 1.
        with entry.resource("run.json", "run_state", "w") as output:
            output.write(RunState("langmuir", settings, library_run[1]).encode())
        with entry.resource("end_metadata.json", "metadata", "w") as output:
            json.dump(dict(status="ABORTED", end_reason="Vacuum shutdown"), output)
    finally:
        reader.close()
    data = load_langmuir_run(*library_run[:2])
    assert data.status == "ABORTED" and data.end_reason == "Vacuum shutdown"
    assert any("1 of 3" in warning for warning in data.warnings)
    point = analyze_langmuir_run(data, LangmuirAnalysisConfig()).points[0]
    assert point.complete and point.current_a == pytest.approx(-.003)


def test_different_sampling_grids_preserve_sample_counts_and_exact_window(library_run):
    append(library_run, values=[[1.] * 5])
    path = append(library_run, values=[[3.] * 5], shot_start=1)
    with h5py.File(path, "r+") as output:
        output["time_seconds"][:] = np.asarray([2.09, 2.094, 2.1, 2.106, 2.11]) * 1e-6
    data = load_langmuir_run(*library_run[:2])
    result = analyze_langmuir_run(data, LangmuirAnalysisConfig())
    point = result.points[0]
    assert point.current_a == pytest.approx(-.002)
    assert point.min_sample_count == 1 and point.max_sample_count == 3
    assert any("different numbers" in warning for warning in point.warnings)
    assert len(waveform_for_bias(data, 0, result.config)) == 2


def test_loading_cancelled_between_files_does_not_return_partial_dataset(library_run):
    append(library_run)
    append(library_run, bias_index=1, bias_v=0.)
    cancel = threading.Event()
    with pytest.raises(InterruptedError):
        load_langmuir_run(*library_run[:2], cancel=cancel, progress=lambda *_args: cancel.set())
