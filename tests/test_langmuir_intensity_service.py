from collections import deque
import json
import queue
import threading
import time
import uuid
from types import SimpleNamespace

import pytest

from chamber_ctl.data.calibration import CalibrationRepository, SourceCalibrationBinding, SourceKey
from chamber_ctl.data.dose_analysis import HDF5_SNAPSHOT_RESOURCE_TYPE
from chamber_ctl.langmuir import LangmuirSettings
from chamber_ctl.subsystems.euv_acquisition_controller import EuvAcquisitionSubsystem
from chamber_ctl.subsystems.waveform_bridge import WaveformBridge
from euv_acquisition.service import AcquisitionServer, ServiceConfig
from euv_acquisition.session import CaptureEngine, RotationConfig, SpoolRepository
from euv_acquisition.snapshot import SnapshotStore, read_snapshot
from euv_acquisition.waveform_service import build_server
from ipi_ecs.db.db_library import Library
from ipi_ecs.dds.resource_client import _CommandContext
from ipi_ecs.subsystems.experiment_controller import ExperimentReader, RunState
from test_euv_acquisition import _profile
from test_simulated_acquisition_pipeline import _QueuePulseSource


class Handle:
    def __init__(self):
        self.returned, self.failed = [], []
    def feedback(self, _value): pass
    def ret(self, value): self.returned.append(value)
    def fail(self, value): self.failed.append(value)


class ProtectedHandle(Handle):
    """Exercise ECS's real begin/check/finish contract at the public queue boundary."""
    def __init__(self):
        super().__init__()
        authority = SimpleNamespace(lock=threading.RLock(), is_ready=lambda: True,
            context_active=lambda _wire: True, command_finished=lambda _context: None)
        self.context = _CommandContext(authority, object())

    def get_context(self): return self.context

    def ret(self, value):
        super().ret(value)
        self.context.finish()

    def fail(self, value):
        super().fail(value)
        self.context.finish()


def intensity_command(owner, action, run_id, calibration=None):
    handle = ProtectedHandle()
    payload = dict(action=action, run_id=str(run_id))
    if calibration is not None:
        payload["calibration"] = calibration.to_dict()
    owner._on_intensity_command(uuid.uuid4(), json.dumps(payload).encode(), handle)
    assert not handle.failed
    owner._process_control_requests()
    assert not handle.failed
    return handle


@pytest.fixture
def acquisition(tmp_path, monkeypatch):
    library_path = tmp_path / "datasets"
    library_path.mkdir()
    library = Library(str(library_path))
    run_id = uuid.uuid4()
    entry = library.create_entry("LP diagnostics", "")
    entry.set_tag("experiment", "langmuir")
    entry.set_tag("run", run_id.hex)
    with entry.resource("run.json", "run_state", "w") as output:
        output.write(RunState("langmuir", LangmuirSettings(), run_id).encode())
    with entry.resource("metadata.json", "metadata", "w") as output:
        json.dump(dict(version=1, created_at=time.time(), event_uuid=str(uuid.uuid4())), output)
    library.close()
    pulse_source = _QueuePulseSource()
    pulse_source._timestamps = deque((1, 2, 3, 4))
    spool_path = tmp_path / "pulse-spool"
    spool = SpoolRepository(spool_path)
    engine = CaptureEngine(pulse_source, SnapshotStore(spool_path), spool,
        source_kind="simulated", source_id="photodiode", rotation=RotationConfig(pulse_limit=2, trigger_idle_seconds=100.))
    primary = AcquisitionServer(engine, ServiceConfig(control_port=0, artifact_port=0, capture_poll_seconds=.001))
    scope = build_server(backend="simulated", spool=tmp_path / "scope-spool", source_id="probe", control_port=0, artifact_port=0)
    primary.start()
    scope.start()
    owner = object.__new__(EuvAcquisitionSubsystem)
    owner._data_path = library_path
    owner._run_lock = threading.RLock()
    owner._run = owner._diagnostic = None
    owner._diagnostic_start_pending = False
    owner._capture_client = owner._artifact_importer = owner._temporary_directory = None
    owner._next_capture_connect_monotonic = owner._next_board_status_monotonic = 0.
    owner._source_key = SourceKey("simulated", "photodiode")
    owner._board_status = {}
    owner._diagnostic_error = owner._last_intensity_summary = None
    owner._log = lambda *_a, **_kw: None
    owner._waveforms = WaveformBridge(owner)
    owner._control_requests = queue.Queue()
    monkeypatch.setenv("EUV_ACQUISITION_HOST", primary.control_address[0])
    monkeypatch.setenv("EUV_ACQUISITION_CONTROL_PORT", str(primary.control_address[1]))
    monkeypatch.setenv("EUV_ACQUISITION_ARTIFACT_PORT", str(primary.artifact_address[1]))
    request = dict(action="open", host=scope.control_address[0], control_port=scope.control_address[1],
        artifact_port=scope.artifact_address[1], source_kind="simulated", source_id="probe")
    owner._waveforms.command(request)
    try:
        yield owner, run_id, primary, scope, spool, library_path
    finally:
        if owner._diagnostic is not None and owner._diagnostic.recording is not None:
            owner._diagnostic.recording.close()
        owner._waveforms.shutdown()
        owner._close_capture_client()
        scope.close()
        primary.close()


def advance(owner, predicate, timeout=3):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and not predicate():
        owner._maintain_capture_connection()
        owner._consume_capture_events()
        owner._advance_diagnostic()
        time.sleep(.005)
    assert predicate()


@pytest.mark.parametrize("calibrated", [False, True])
def test_lp_and_photodiode_run_together_and_persist_before_release(acquisition, calibrated):
    owner, run_id, _primary, _scope, spool, library_path = acquisition
    binding = None
    if calibrated:
        profile = _profile()
        repository = CalibrationRepository(library_path)
        repository.create(profile)
        repository.close()
        binding = SourceCalibrationBinding("simulated", "photodiode", profile.profile_id, profile.revision)
    status = json.loads(intensity_command(owner, "start", run_id, binding).returned[-1])
    assert status["state"] == "running" and status["calibrated"] is calibrated
    assert spool.load().purpose.value == "experiment"
    identity = str(uuid.uuid4())
    owner._waveforms.command(dict(action="start", capture_id=identity, count=3, config=LangmuirSettings().capture_config().to_dict()))
    advance(owner, lambda: owner._diagnostic.report_count == 4)
    advance(owner, lambda: owner._waveforms.command(dict(action="status", capture_id=identity))["state"] == "completed")
    live = json.loads(intensity_command(owner, "status", run_id).returned[-1])
    assert live["state"] == "running" and live["report_count"] == 4
    handle = intensity_command(owner, "stop", run_id)
    assert not handle.returned
    advance(owner, lambda: owner._diagnostic is None)
    assert not handle.failed and json.loads(handle.returned[-1])["state"] == "completed"
    assert spool.load() is None
    reader = ExperimentReader(str(library_path), "langmuir", read_only=True)
    try:
        entry = reader.get_run(run_id).get_record()
        artifacts = [name for name, kind in entry.list_resources() if kind == HDF5_SNAPSHOT_RESOURCE_TYPE]
        assert len(artifacts) == 2
        for name in artifacts:
            with entry.resource(name, HDF5_SNAPSHOT_RESOURCE_TYPE, "rb") as source:
                assert len(read_snapshot(source.name).sequence) == 2
        with entry.resource("euv_intensity_pulses.jsonl", "euv_intensity_pulses", "r") as source:
            pulses = [json.loads(line) for line in source]
        assert len(pulses) == 4
        assert all((pulse["pulse_dose_mj_cm2"] is not None) == calibrated for pulse in pulses)
        with entry.resource("euv_intensity_session.json", "euv_intensity_session", "r") as source:
            provenance = json.load(source)
        assert provenance["session_id"] == status["session_id"]
        assert (provenance["calibration"] is not None) == calibrated
    finally:
        reader.close()
    assert json.loads(intensity_command(owner, "stop", run_id).returned[-1])["state"] == "completed"


def test_same_instrument_and_other_run_are_rejected(acquisition):
    owner, run_id, _primary, _scope, spool, _library = acquisition
    owner._ensure_capture_client(force=True)
    original = owner._waveforms.client
    owner._waveforms.client = owner._capture_client
    try:
        with pytest.raises(ValueError, match="separate acquisition instruments"):
            owner._intensity_command(dict(action="start", run_id=run_id, calibration=None), Handle())
        assert spool.load() is None
    finally:
        owner._waveforms.client = original
    intensity_command(owner, "start", run_id)
    with pytest.raises(ValueError, match="another Langmuir run"):
        owner._intensity_command(dict(action="stop", run_id=uuid.uuid4()), Handle())


def test_failed_persistence_retains_photodiode_spool_for_recovery(acquisition):
    owner, run_id, _primary, _scope, spool, _library = acquisition
    intensity_command(owner, "start", run_id)
    original = owner._artifact_importer.import_snapshot
    owner._artifact_importer.import_snapshot = lambda *_a, **_kw: (_ for _ in ()).throw(OSError("disk full"))
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        try:
            owner._consume_capture_events()
        except OSError as exc:
            assert str(exc) == "disk full"
            owner._fail_diagnostic(str(exc))
            break
        time.sleep(.01)
    assert spool.load() is not None
    assert not any(item.acknowledged for item in spool.load().snapshots)
    owner._artifact_importer.import_snapshot = original
    handle = intensity_command(owner, "recover", run_id)
    assert not handle.returned
    advance(owner, lambda: owner._diagnostic is None)
    assert spool.load() is None
    status = json.loads(handle.returned[-1])
    assert status["state"] == "error" and status["cleanup_confirmed"]
    assert json.loads(intensity_command(owner, "stop", run_id).returned[-1]) == status


@pytest.mark.parametrize("direct_recovery", [False, True])
def test_restart_recovery_finds_original_lp_record_without_discarding_raw_data(acquisition, direct_recovery):
    owner, run_id, _primary, _scope, spool, library_path = acquisition
    profile = _profile()
    repository = CalibrationRepository(library_path)
    repository.create(profile)
    repository.close()
    binding = SourceCalibrationBinding("simulated", "photodiode", profile.profile_id, profile.revision)
    intensity_command(owner, "start", run_id, binding)
    advance(owner, lambda: owner._diagnostic.report_count == 4)
    owner._capture_command("stop_capture", {"reason": "simulated process interruption"})
    owner._diagnostic.recording.close()
    owner._diagnostic = None
    owner._close_capture_client()
    deadline = time.monotonic() + 2
    while _primary._control_connection is not None and time.monotonic() < deadline:
        time.sleep(.01)
    assert _primary._control_connection is None
    owner._reader = ExperimentReader(str(library_path), "exposure")
    try:
        if direct_recovery:
            result = json.loads(intensity_command(owner, "recover", run_id).returned[-1])
            assert result["state"] == "recovered"
        else:
            message = owner._recover_orphaned_capture_session()
            assert "Langmuir run" in message and str(run_id) in message
        assert spool.load() is None
        assert owner._last_intensity_summary["cleanup_confirmed"]
        assert owner._last_intensity_summary["state"] == "recovered"
        assert owner._last_intensity_summary["report_count"] is None
        assert "live report stream may be incomplete" in owner._last_intensity_summary["error"]
        assert owner._last_intensity_summary["calibrated"]
        reader = ExperimentReader(str(library_path), "langmuir", read_only=True)
        try:
            resources = reader.get_run(run_id).get_record().list_resources()
            assert sum(kind == HDF5_SNAPSHOT_RESOURCE_TYPE for _, kind in resources) == 2
        finally:
            reader.close()
    finally:
        owner._reader.close()


def test_ownership_cleanup_drains_primary_before_waiting_on_scope_transfer(acquisition):
    owner, run_id, _primary, _scope, _spool, _library = acquisition
    intensity_command(owner, "start", run_id)
    owner._ownership_cleanup_pending = (b"Controller disconnected", Handle())
    original = owner._waveforms.cleanup
    owner._waveforms.cleanup = lambda **_kwargs: pytest.fail("Scope cleanup must wait for primary drain")
    try:
        owner._process_ownership_cleanup()
        assert owner._diagnostic.stop_sent
        owner._process_ownership_cleanup()
        advance(owner, lambda: owner._diagnostic is None)
    finally:
        owner._waveforms.cleanup = original


def test_primary_ingestion_continues_during_blocked_waveform_worker(acquisition):
    owner, run_id, _primary, _scope, _spool, _library = acquisition
    intensity_command(owner, "start", run_id)
    entered, release, stopped = threading.Event(), threading.Event(), threading.Event()
    original = owner._waveforms.process
    def blocked():
        with owner._waveforms._operations:
            entered.set()
            release.wait(3)
    class Stop:
        def run(self): return not stopped.is_set()
    owner._waveforms.process = blocked
    worker = threading.Thread(target=owner._waveform_worker, args=(Stop(),), daemon=True)
    worker.start()
    try:
        assert entered.wait(1)
        advance(owner, lambda: owner._diagnostic.report_count == 4)
        assert not release.is_set()
    finally:
        stopped.set()
        release.set()
        worker.join(2)
        owner._waveforms.process = original
