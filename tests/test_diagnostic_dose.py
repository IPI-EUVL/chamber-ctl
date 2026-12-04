import json
import threading
import uuid
from types import SimpleNamespace

import pytest

from chamber_ctl.data.acquisition_runtime import LiveDoseAccumulator
from chamber_ctl.data.calibration import CalibrationProfile, SourceCalibrationBinding, SourceKey
from chamber_ctl.subsystems import euv_acquisition_controller as controller
from euv_acquisition.models import NativePulseAnalysis, PulseQuality, PulseReport


def _profile() -> CalibrationProfile:
    return CalibrationProfile(
        profile_id=uuid.uuid4(),
        revision=1,
        name="Diagnostic profile",
        created_at=1.0,
        algorithm_version="dose-v1",
        signal_polarity=1,
        load_resistance_ohms=50.0,
        photodiode_responsivity_a_per_w=0.14,
        illuminated_area_cm2=0.05,
    )


def _subsystem():
    # Skip construction so these tests never connect to DDS or hardware.
    subsystem = object.__new__(controller.EuvAcquisitionSubsystem)
    subsystem._run_lock = threading.RLock()
    subsystem._run = None
    subsystem._diagnostic = None
    subsystem._board_status = {}
    subsystem._capture_client = object()
    subsystem._last_publish = float("-inf")
    subsystem._deferred_finalization_detail = None
    subsystem._diagnostic_error = None
    subsystem._last_diagnostic_summary = None
    subsystem._source_key = SourceKey("red_pitaya", "red-pitaya")
    for name in ("dose", "time", "status", "health", "cadence"):
        setattr(subsystem, f"_{name}_publisher", SimpleNamespace(value=None))
    return subsystem


def _start_local_diagnostic(subsystem, accumulator=None):
    diagnostic = controller._DiagnosticCapture(
        session_id=uuid.uuid4(),
        mode="continuous",
        source_kind="red_pitaya",
        source_id="red-pitaya",
        started_monotonic=10.0,
        accumulator=accumulator,
    )
    diagnostic.cadence.reset(diagnostic.session_id)
    subsystem._diagnostic = diagnostic
    return diagnostic


def _report(session_id: uuid.UUID, sequence: int) -> PulseReport:
    timestamp_ns = 1_000_000_000 + sequence * 100_000_000
    return PulseReport(
        session_id=session_id,
        sequence=sequence,
        captured_at_unix_ns=timestamp_ns,
        captured_at_monotonic_ns=timestamp_ns,
        analysis=NativePulseAnalysis(0.0, 0.14, 0.0, 0.1, 0.1, PulseQuality.OK, "native-v1"),
    )


def test_uncalibrated_diagnostic_reports_do_not_publish_a_measured_zero() -> None:
    subsystem = _subsystem()
    diagnostic = _start_local_diagnostic(subsystem)

    for sequence in range(2):
        subsystem._ingest_diagnostic_report(_report(diagnostic.session_id, sequence))
    subsystem._publish_values()

    status = json.loads(subsystem._status_publisher.value)
    assert status["diagnostic_report_count"] == 2
    assert status["diagnostic_dose_calibrated"] is False
    assert status["accumulated_dose_mj_cm2"] is None
    assert status["dose_rate_mj_cm2_s"] is None
    # Keep compatibility with the old numeric scalar, while the structured
    # status distinguishes unavailable calibration from a real zero reading.
    assert subsystem._dose_publisher.value == 0.0


def test_stale_diagnostic_rate_expires_without_erasing_accumulated_dose(monkeypatch) -> None:
    now = [10.0]
    monkeypatch.setattr(
        controller,
        "time",
        SimpleNamespace(monotonic=lambda: now[0], monotonic_ns=lambda: int(now[0] * 1e9)),
    )
    subsystem = _subsystem()
    diagnostic = _start_local_diagnostic(subsystem, LiveDoseAccumulator(_profile()))

    for sequence in range(2):
        subsystem._ingest_diagnostic_report(_report(diagnostic.session_id, sequence))
    subsystem._publish_values()
    fresh = json.loads(subsystem._status_publisher.value)
    assert fresh["diagnostic_dose_calibrated"] is True
    assert fresh["accumulated_dose_mj_cm2"] > 0
    assert fresh["dose_rate_mj_cm2_s"] > 0

    now[0] += 0.6
    subsystem._publish_values()
    stale = json.loads(subsystem._status_publisher.value)
    assert stale["dose_rate_mj_cm2_s"] is None
    assert stale["accumulated_dose_mj_cm2"] == pytest.approx(fresh["accumulated_dose_mj_cm2"])
    assert subsystem._dose_publisher.value == pytest.approx(fresh["accumulated_dose_mj_cm2"])


@pytest.mark.parametrize(
    ("binding_source", "error"),
    [("other-pitaya", "not configured source"), ("red-pitaya", "was not found")],
)
def test_invalid_diagnostic_calibration_cannot_start_capture(tmp_path, binding_source, error) -> None:
    subsystem = _subsystem()
    subsystem._data_path = tmp_path
    subsystem._diagnostic_start_pending = True
    subsystem._ensure_capture_client = lambda **_kwargs: object()
    commands = []

    def capture_command(command, payload):
        commands.append((command, payload))
        assert command == "status", "Invalid calibration must be rejected before starting capture."
        return {
            "session": None,
            "capabilities": {
                "capture_purpose": True,
                "purge_snapshot": True,
                "discard_diagnostic_session": True,
            },
        }

    subsystem._capture_command = capture_command
    binding = SourceCalibrationBinding("red_pitaya", binding_source, uuid.uuid4(), 1)

    with pytest.raises(ValueError, match=error):
        subsystem._start_diagnostic("continuous", object(), calibration_binding=binding)

    assert commands == [("status", {})]
    assert subsystem._diagnostic is None
