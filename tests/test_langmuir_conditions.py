import csv
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
import threading
import uuid

import numpy as np
import pytest

from chamber_ctl.data.calibration import CalibrationProfile
from chamber_ctl.data.langmuir_conditions import (
    INTENSITY_RESOURCE, PRESSURE_RESOURCE, SESSION_RESOURCE,
    export_langmuir_conditions_csv, load_langmuir_conditions,
)


RUN_ID = str(uuid.uuid4())
SESSION_ID = str(uuid.uuid4())
ORIGIN = 1_796_000_000_000_000_000


class Entry:
    def __init__(self, directory):
        self.directory, self.inventory = directory, {}

    def put(self, name, kind, value):
        self.inventory[name] = kind
        text = "".join(json.dumps(row) + "\n" for row in value) if isinstance(value, list) else json.dumps(value)
        (self.directory / name).write_text(text, encoding="utf-8")

    def resource(self, name, kind, mode):
        assert mode == "rb"
        return (self.directory / name).open(mode)

    def list_resources(self):
        return self.inventory.items()


@pytest.fixture
def entry(tmp_path):
    entry = Entry(tmp_path)
    calibration = CalibrationProfile(uuid.uuid4(), 1, "test calibration", 1., "dose-v1-native-integral",
        1, 50., .23, .005)
    entry.put(SESSION_RESOURCE, "euv_intensity_session", dict(schema_version=1, run_id=RUN_ID,
        session_id=SESSION_ID, source=dict(source_kind="red_pitaya", source_id="pitaya"),
        calibration=calibration.to_dict()))
    return entry


def pressure(seconds, value=500., *, fresh=True, **extra):
    return dict(schema_version=1, run_id=RUN_ID, recorded_at_unix_ns=ORIGIN+int(seconds*1e9), fresh=fresh,
        state=dict(control=dict(readings_valid=True, pressure_mtorr=value, settings=dict(gauge_id="chamber"))), **extra)


def intensity(seconds, value=.05, *, sequence=0, quality=0):
    return dict(schema_version=1, session_id=SESSION_ID, sequence=sequence,
        received_at_unix_ns=ORIGIN+int(seconds*1e9),
        captured_at_unix_ns=ORIGIN+int((seconds+1234)*1e9),
        dose_rate_mj_cm2_s=value, analysis=dict(quality=quality))


def load(entry, captures=()):
    return load_langmuir_conditions(entry, RUN_ID, captures, origin_unix_ns=ORIGIN)


def test_conditions_use_host_timestamps_and_saved_calibrated_rate(entry):
    entry.put(PRESSURE_RESOURCE, "langmuir_pressure", [pressure(1), pressure(2, 501)])
    entry.put(INTENSITY_RESOURCE, "euv_intensity_pulses", [intensity(1, None), intensity(2, sequence=1)])
    data = load(entry)
    np.testing.assert_array_equal(data.pressure.elapsed_seconds, [1., 2.])
    np.testing.assert_array_equal(data.pressure.values, [500., 501.])
    np.testing.assert_array_equal(data.intensity.elapsed_seconds, [1., 2.])
    assert np.isnan(data.intensity.values[0])
    assert data.intensity.values[1] == pytest.approx(3.)
    assert data.intensity.unit == "mJ/cm²/min"
    assert not data.warnings  # The first rate is normally unavailable during startup.
    assert not data.pressure.values.flags.writeable
    assert not data.intensity.recorded_at_unix_ns.flags.writeable
    source = next(value for value in data.sources if value["filename"] == INTENSITY_RESOURCE)
    assert source["sha256"] == hashlib.sha256((entry.directory/INTENSITY_RESOURCE).read_bytes()).hexdigest()


def test_pressure_staleness_missing_time_and_long_gap_do_not_join(entry):
    rows = [pressure(1), pressure(2, fresh=False), pressure(3), pressure(7)]
    entry.put(PRESSURE_RESOURCE, "langmuir_pressure", rows)
    data = load(entry)
    np.testing.assert_array_equal(data.pressure.elapsed_seconds, [1., 2., 3., 7., 7.])
    assert np.isnan(data.pressure.values[[1, 3]]).all()
    assert any("3 s" in warning for warning in data.warnings)
    rows[1].pop("recorded_at_unix_ns")
    entry.put(PRESSURE_RESOURCE, "langmuir_pressure", rows)
    data = load(entry)
    assert data.pressure.statuses[1] == "record has no valid host timestamp"
    assert np.isnan(data.pressure.values[1])


def test_invalid_run_and_session_rows_are_gaps(entry):
    wrong_pressure = pressure(2)
    wrong_pressure["run_id"] = str(uuid.uuid4())
    wrong_intensity = intensity(2, sequence=1)
    wrong_intensity["session_id"] = str(uuid.uuid4())
    entry.put(PRESSURE_RESOURCE, "langmuir_pressure", [pressure(1), wrong_pressure, pressure(3)])
    entry.put(INTENSITY_RESOURCE, "euv_intensity_pulses", [intensity(1), wrong_intensity, intensity(3, sequence=2)])
    data = load(entry)
    assert np.isnan(data.pressure.values[1])
    assert np.isnan(data.intensity.values[1])
    assert any("session identity mismatch" in status for status in data.intensity.statuses)
    assert any("missing or repeated" in status for status in data.intensity.statuses)


def test_pressure_gauge_and_measurement_basis_changes_break_line(entry):
    second = pressure(2)
    second["state"]["control"]["settings"]["gauge_id"] = "spare"
    third = pressure(3)
    third["state"] = dict(control=dict(readings_valid=False, settings=dict(gauge_id="chamber")),
        gauges=[dict(channel_id="chamber", pressure_mbar=1., fresh=True),
                dict(channel_id="spare", pressure_mbar=2., fresh=True)])
    entry.put(PRESSURE_RESOURCE, "langmuir_pressure", [pressure(1), second, third])
    data = load(entry)
    assert len(data.pressure.values) == 5
    assert np.isnan(data.pressure.values[[1, 3]]).all()
    assert data.pressure.values[-1] == pytest.approx(750.061683)
    assert "gauge pressure (chamber)" in data.pressure.statuses[-1]


def test_saved_quality_flagged_rate_is_preserved_without_reprocessing(entry):
    entry.put(INTENSITY_RESOURCE, "euv_intensity_pulses", [intensity(1, quality=1)])
    data = load(entry)
    assert data.intensity.values[0] == pytest.approx(3.)
    assert "quality=1" in data.intensity.statuses[0]
    assert any("quality" in warning for warning in data.warnings)


def test_sequence_gap_duplicate_and_host_clock_reversal_are_explicit(entry):
    entry.put(INTENSITY_RESOURCE, "euv_intensity_pulses", [intensity(1), intensity(2, sequence=2),
        intensity(3, sequence=2), intensity(.5, sequence=3)])
    data = load(entry)
    assert sum(np.isnan(data.intensity.values)) == 4
    assert any("host clock moved backwards" in warning for warning in data.warnings)
    assert "out-of-order" in data.intensity.statuses[4]


def test_missing_session_or_calibration_does_not_invent_rates(entry):
    entry.put(INTENSITY_RESOURCE, "euv_intensity_pulses", [intensity(1)])
    entry.inventory.pop(SESSION_RESOURCE)
    data = load(entry)
    assert np.isnan(data.intensity.values).all()
    assert any("metadata is absent" in warning for warning in data.warnings)


def test_pressure_fallback_uses_only_capture_boundaries_and_exact_intervals(entry):
    capture = SimpleNamespace(bias_index=2, bias_v=-148., capture_id=str(uuid.uuid4()), filename="raw.h5", sha256="a"*64,
        acquisition_context=dict(timing_basis="host_capture_request_window",
            before=dict(observed_at_unix_ns=ORIGIN+1_000_000_000, pressure=pressure(1)),
            after=dict(observed_at_unix_ns=ORIGIN+2_500_000_000, pressure=pressure(2.5, fresh=False))))
    data = load(entry, [capture])
    interval, = data.capture_intervals
    assert (interval.bias_index, interval.start_seconds, interval.end_seconds) == (2, 1., 2.5)
    assert data.pressure.source_resource == "waveform acquisition_context"
    assert np.isnan(data.pressure.values[1])
    assert any("sparse" in warning for warning in data.warnings)
    assert "not pulse-to-pulse" in data.timing_note
    output = entry.directory/"fallback.csv"
    export_langmuir_conditions_csv(output, SimpleNamespace(run_id=RUN_ID, name="fallback", conditions=data))
    with output.open(newline="", encoding="utf-8") as source:
        rows = list(csv.DictReader(source))
    assert rows[0]["source_resource"] == "raw.h5"
    assert rows[0]["source_sha256"] == "a"*64


def test_malformed_optional_rows_preserve_other_data_and_insert_gap(entry):
    entry.put(PRESSURE_RESOURCE, "langmuir_pressure", [pressure(1)])
    with (entry.directory/PRESSURE_RESOURCE).open("a") as out:
        out.write("truncated JSON\n" + json.dumps(pressure(2)) + "\n")
    data = load(entry)
    np.testing.assert_allclose(data.pressure.values, [500, np.nan, 500], equal_nan=True)
    assert any("malformed" in warning for warning in data.warnings)


def test_unavailable_optional_file_is_warning_and_cancel_is_propagated(entry):
    entry.inventory[PRESSURE_RESOURCE] = "langmuir_pressure"
    data = load(entry)
    assert not data.pressure.values.size
    assert any("unavailable" in warning for warning in data.warnings)
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(InterruptedError):
        load_langmuir_conditions(entry, RUN_ID, [], cancel=cancel)


def test_cancellation_during_jsonl_read_is_not_swallowed_as_optional_io_failure(entry):
    entry.put(PRESSURE_RESOURCE, "langmuir_pressure", [pressure(1), pressure(2)])

    class CancelDuringRead:
        calls = 0

        def is_set(self):
            self.calls += 1
            return self.calls >= 3

    cancel = CancelDuringRead()
    with pytest.raises(InterruptedError):
        load_langmuir_conditions(entry, RUN_ID, [], cancel=cancel)
    assert cancel.calls == 3


def test_backend_switch_breaks_pressure_curve_and_bad_numeric_values_are_missing(entry):
    first, second = pressure(1), pressure(2)
    first["state"]["backend"] = "hardware"
    second["state"]["backend"] = "simulation"
    entry.put(PRESSURE_RESOURCE, "langmuir_pressure", [first, second])
    entry.put(INTENSITY_RESOURCE, "euv_intensity_pulses", [intensity(1, 10**400)])
    data = load(entry)
    assert np.isnan(data.pressure.values[1])
    assert np.isnan(data.intensity.values[0])
    assert any("basis changed" in warning for warning in data.warnings)


def test_origin_fallback_and_csv_preserve_units_status_and_compact_provenance(entry, tmp_path):
    entry.put(PRESSURE_RESOURCE, "langmuir_pressure", [pressure(1, fresh=False)])
    entry.put(INTENSITY_RESOURCE, "euv_intensity_pulses", [intensity(2)])
    data = load_langmuir_conditions(entry, RUN_ID, [])
    assert data.origin_unix_ns == ORIGIN+1_000_000_000
    output = tmp_path/"conditions.csv"
    export_langmuir_conditions_csv(output, [SimpleNamespace(run_id=RUN_ID, name="test", conditions=data)])
    with output.open(newline="", encoding="utf-8") as source:
        rows = list(csv.DictReader(source))
    assert rows[0]["value"] == ""
    assert rows[1]["value"] == "3.0"
    assert rows[1]["unit"] == "mJ/cm²/min"
    assert rows[1]["session_id"] == SESSION_ID
    assert rows[1]["source_resource"] == INTENSITY_RESOURCE
    assert len(rows[1]["source_sha256"]) == 64
    assert len(rows[1]["calibration_content_hash"]) == 64
    assert rows[1]["warnings"]
    assert "sources_json" not in rows[1]
