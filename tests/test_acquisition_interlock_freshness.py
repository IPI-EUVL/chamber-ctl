import json
import queue
import threading
import uuid
from types import SimpleNamespace

import pytest

from chamber_ctl.data.acquisition_runtime import LiveDoseAccumulator
from chamber_ctl.data.calibration import CalibrationProfile
from chamber_ctl.subsystems import euv_acquisition_controller as controller
from euv_acquisition.health import AcquisitionHealth
from euv_acquisition.service import ReportActivity
from euv_acquisition.timing import LaserTimingState


def fixture(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(controller.time, "monotonic", lambda: clock[0])
    profile = CalibrationProfile(uuid.uuid4(), 1, "Fixture", 1.0, "dose-v1", 1, 50.0, 0.14, 0.05)
    accumulator = LiveDoseAccumulator(profile)
    accumulator.set_running(True)
    accumulator.dose_rate_mj_cm2_s = 1.0
    run = controller._AcquisitionRun(uuid.uuid4(), profile, None, None, 190.0, accumulator)
    run.session_id = uuid.uuid4()
    run.last_sequence = 12
    run.last_pulse_monotonic = 99.2
    capture = SimpleNamespace(activity=ReportActivity(run.session_id, 88, 99.99))
    capture.get_report_activity = lambda _session: capture.activity
    owner = object.__new__(controller.EuvAcquisitionSubsystem)
    owner._run_lock = threading.RLock()
    owner._run = run
    owner._diagnostic = None
    owner._last_publish = float("-inf")
    owner._last_health_payload = AcquisitionHealth(False, None, None, None, False, False, False).encode()
    owner._last_health_context = None
    owner._timing_status_lock = threading.Lock()
    owner._timing_status = LaserTimingState(True, False, True, False, 10.0, 0.0, 10.0, 190.0)
    owner._timing_status_received_at = 100.0
    owner._timing_observations = queue.Queue(maxsize=1024)
    owner._timing_observation_error = None
    owner._board_status = {}
    owner._capture_client = capture
    owner._deferred_finalization_detail = None
    owner._diagnostic_error = None
    owner._last_diagnostic_summary = None
    owner._dose_publisher = SimpleNamespace(value=None)
    owner._time_publisher = SimpleNamespace(value=None)
    owner._status_publisher = SimpleNamespace(value=None)
    owner._health_publisher = SimpleNamespace(value=None)
    owner._cadence_publisher = None
    return owner, run, capture, clock


def publish(owner):
    owner._last_publish = float("-inf")
    owner._publish_values()
    health = AcquisitionHealth.decode(owner._health_publisher.value)
    assert not health.pulse_loss and not health.recovery_ready and not health.resume_authorized
    assert health.reason is None
    return health


def hold_run_lock(owner):
    acquired, release = threading.Event(), threading.Event()

    def hold():
        with owner._run_lock:
            acquired.set()
            release.wait(3)

    thread = threading.Thread(target=hold)
    thread.start()
    assert acquired.wait(1)
    return release, thread


def test_health_reports_receipt_progress_separately_from_imported_dose(monkeypatch):
    owner, run, _capture, _clock = fixture(monkeypatch)
    health = publish(owner)
    status = json.loads(owner._status_publisher.value)
    assert health.last_sequence == 88
    assert health.last_pulse_age_seconds == pytest.approx(0.01)
    assert status["last_sequence"] == run.last_sequence == 12
    assert status["last_received_sequence"] == 88
    assert status["last_report_received_age_seconds"] == pytest.approx(0.01)
    assert status["last_pulse_age_seconds"] == pytest.approx(0.8)
    assert status["dose_rate_mj_cm2_s"] is None
    assert not hasattr(run, "pulse_loss_active")
    assert not hasattr(run, "resume_authorized")


@pytest.mark.parametrize("receipt", ["silence", "foreign", "none"])
def test_missing_reports_are_observations_without_acquisition_interlock_policy(monkeypatch, receipt):
    owner, run, capture, clock = fixture(monkeypatch)
    capture.activity = {
        "silence": ReportActivity(run.session_id, 88, 90.0),
        "foreign": ReportActivity(uuid.uuid4(), 1000, 100.0),
        "none": None,
    }[receipt]
    clock[0] = 110.0
    health = publish(owner)
    assert health.last_pulse_age_seconds == (20.0 if receipt == "silence" else None)
    assert health.last_sequence == (88 if receipt == "silence" else 12)
    assert health.capture_active
    assert not json.loads(owner._status_publisher.value)["pulse_loss_latched"]


def test_health_keeps_aging_and_observing_new_receipts_while_import_lock_is_busy(monkeypatch):
    owner, run, capture, clock = fixture(monkeypatch)
    publish(owner)
    release, thread = hold_run_lock(owner)
    try:
        clock[0] = 100.3
        stale = publish(owner)
        assert stale.last_pulse_age_seconds == pytest.approx(0.31)
        assert stale.last_sequence == 88
        capture.activity = ReportActivity(run.session_id, 89, clock[0])
        fresh = publish(owner)
        assert fresh.last_pulse_age_seconds == 0.0
        assert fresh.last_sequence == 89
        assert run.last_sequence == 12
    finally:
        release.set()
        thread.join(1)
    assert publish(owner).last_sequence == 89


def test_reports_do_not_reset_age_without_actual_sequence_or_receipt_progress(monkeypatch):
    owner, _run, _capture, clock = fixture(monkeypatch)
    publish(owner)
    release, thread = hold_run_lock(owner)
    try:
        clock[0] += 10
        first = publish(owner)
        clock[0] += 10
        second = publish(owner)
        assert first.last_sequence == second.last_sequence == 88
        assert second.last_pulse_age_seconds == pytest.approx(first.last_pulse_age_seconds + 10)
    finally:
        release.set()
        thread.join(1)


def test_timing_changes_do_not_create_acquisition_permission_or_fault_policy(monkeypatch):
    owner, _run, _capture, clock = fixture(monkeypatch)
    publish(owner)
    release, thread = hold_run_lock(owner)
    try:
        clock[0] += 30
        owner._on_timing_status(LaserTimingState(False, False, True, False, 0.0, 0.0, 10.0, 190.0).encode())
        assert publish(owner).last_pulse_age_seconds == pytest.approx(30.01)
    finally:
        release.set()
        thread.join(1)


def test_cached_health_never_renews_a_replaced_capture_session(monkeypatch):
    owner, run, capture, clock = fixture(monkeypatch)
    publish(owner)
    release, thread = hold_run_lock(owner)
    try:
        run.session_id = uuid.uuid4()
        capture.activity = ReportActivity(run.session_id, 1, clock[0])
        health = publish(owner)
        assert health.session_id is None and not health.capture_active
    finally:
        release.set()
        thread.join(1)
    health = publish(owner)
    assert health.session_id == run.session_id and health.last_sequence == 1


def test_diagnostic_capture_publishes_receipt_age_even_while_import_is_busy(monkeypatch):
    owner, run, capture, clock = fixture(monkeypatch)
    diagnostic = controller._DiagnosticCapture(run.session_id, "continuous", "simulated", "fixture", 90.0)
    diagnostic.last_sequence = 4
    owner._run, owner._diagnostic = None, diagnostic
    health = publish(owner)
    assert health.capture_active and health.session_id == diagnostic.session_id
    assert health.last_sequence == 88 and health.last_pulse_age_seconds == pytest.approx(0.01)
    release, thread = hold_run_lock(owner)
    try:
        clock[0] += 0.6
        capture.activity = ReportActivity(diagnostic.session_id, 89, clock[0] - 0.02)
        health = publish(owner)
        assert health.last_sequence == 89 and health.last_pulse_age_seconds == pytest.approx(0.02)
        owner._diagnostic = None
        assert publish(owner).session_id is None
    finally:
        release.set()
        thread.join(1)


def test_timing_callback_does_not_wait_for_import_and_preserves_transitions(monkeypatch):
    owner, run, _capture, _clock = fixture(monkeypatch)
    run.timing_stream, run.timing_stream_closed = object(), False
    observed = []
    owner._record_timing_state = lambda active, state: observed.append((active, state))
    states = [LaserTimingState(True, False, True, False, phase, 0.0, 10.0, 190.0, index, index)
              for index, phase in enumerate((10.0, 0.0, 10.0), start=1)]
    release, holder = hold_run_lock(owner)
    finished = threading.Event()

    def callbacks():
        for state in states:
            owner._on_timing_status(state.encode())
        finished.set()

    callback = threading.Thread(target=callbacks)
    callback.start()
    try:
        assert finished.wait(0.5), "DDS callback waited for snapshot-import lock"
        assert observed == []
        assert owner._timing_status == states[-1]
    finally:
        release.set()
        holder.join(1)
        callback.join(1)
    owner._consume_timing_observations()
    assert observed == [(run, state) for state in states]


def test_timing_queue_rejects_old_session_and_reports_overflow(monkeypatch):
    owner, run, _capture, _clock = fixture(monkeypatch)
    run.timing_stream, run.timing_stream_closed = object(), False
    observed = []
    owner._record_timing_state = lambda active, state: observed.append(state)
    owner._on_timing_status(owner._timing_status.encode())
    run.session_id = uuid.uuid4()
    owner._consume_timing_observations()
    assert observed == []
    owner._timing_observations = queue.Queue(maxsize=1)
    owner._on_timing_status(owner._timing_status.encode())
    owner._on_timing_status(LaserTimingState(False, False, True, False, 10.0, 0.0, 10.0, 190.0).encode())
    with pytest.raises(RuntimeError, match="timing observation queue overflowed"):
        owner._consume_timing_observations()
