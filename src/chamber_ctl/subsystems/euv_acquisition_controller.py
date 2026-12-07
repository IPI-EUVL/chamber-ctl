from __future__ import annotations

import os
import json
import queue
import shutil
import tempfile
import threading
import time
import traceback
import uuid
from dataclasses import dataclass, field
from pathlib import Path

import ipi_ecs.core.tcp as tcp
import ipi_ecs.dds.client as client
import ipi_ecs.dds.subsystem as dds_subsystem
import ipi_ecs.dds.types as types
from ipi_ecs.dds.resources import ActivityResourcePolicy, ResourceRequirement
from ipi_ecs.core.daemon import Daemon, StopFlag
from ipi_ecs.logging.client import LogClient
import ipi_ecs.subsystems.experiment_client as exp_client
from ipi_ecs.subsystems.experiment_controller import ExperimentReader, RunState
from ipi_ecs.subsystems.run_events import (
    STREAM_END_KIND,
    STREAM_START_KIND,
    RunEventEmitter,
    RunEventStream,
    run_event_stream_id,
)
import segment_bytes

from chamber_ctl.data.acquisition_artifacts import AcquisitionArtifactImporter
from chamber_ctl.data.acquisition_preview import build_acquisition_preview
from chamber_ctl.data.acquisition_runtime import LiveDoseAccumulator, PulseSequenceGap
from chamber_ctl.data.capture_cadence import CaptureCadenceTracker, observation_from_report
from chamber_ctl.data.capture_cadence_graph import ensure_capture_cadence_graph
from chamber_ctl.data.calibration import (
    PRIMARY_SOURCE_TAG,
    SOURCE_CALIBRATIONS_TAG,
    CalibrationProfile,
    CalibrationRepository,
    SourceCalibrationBinding,
    SourceKey,
    source_calibration_for_source,
    source_configuration_from_run_tags,
)
from chamber_ctl.data.dose_analysis import (
    CaptureTimelinePoint,
    DoseAnalysisResult,
    DoseAnalysisRevision,
    analyze_experiment_entry,
    append_capture_timeline_point,
    write_capture_analysis_revision,
)
from chamber_ctl.data.exposure_graph import ensure_exposure_graph
from chamber_ctl.subsystems import uuids
from chamber_ctl.subsystems.exposure_controller import ExposureSettings
from euv_acquisition.timing import LaserTimingState

from euv_acquisition.models import PulseQuality, PulseReport
from euv_acquisition.health import AcquisitionHealth
from euv_acquisition.service import AcquisitionClient
from euv_acquisition.session import CapturePurpose, CaptureSessionManifest, CaptureSessionState, StoredSnapshot
from euv_acquisition.source_identity import RED_PITAYA_SOURCE_ID, RED_PITAYA_SOURCE_KIND


CALIBRATION_PROVENANCE_RESOURCE = "euv_calibration_profile.json"
CAPTURE_SESSION_RESOURCE = "euv_capture_session.json"
SIMULATOR_CONTROL_NAMES = frozenset({"laser_enabled", "chopper_enabled", "pll_locked"})
DEFAULT_CAPTURE_SOURCE = SourceKey(RED_PITAYA_SOURCE_KIND, RED_PITAYA_SOURCE_ID)


def write_capture_provenance(
    entry,
    session_id: uuid.UUID,
    calibration: CalibrationProfile,
    chopper_frequency_hz: float,
    *,
    source_kind: str | None = None,
    source_id: str | None = None,
    primary_source: SourceKey | None = None,
) -> None:
    if chopper_frequency_hz <= 0:
        raise ValueError("chopper_frequency_hz must be positive.")
    if (source_kind is None) != (source_id is None):
        raise ValueError("Capture source kind and source ID must be provided together.")
    if source_kind is not None and (not source_kind.strip() or not source_id.strip()):
        raise ValueError("Capture source kind and source ID cannot be empty.")
    entry.set_tag("euv_capture_session_id", str(session_id))
    with entry.resource(CALIBRATION_PROVENANCE_RESOURCE, "euv_calibration_profile", "w") as resource:
        json.dump(calibration.to_dict(), resource, allow_nan=False, separators=(",", ":"))
    with entry.resource(CAPTURE_SESSION_RESOURCE, "euv_capture_session", "w") as resource:
        provenance = {
            "session_id": str(session_id),
            "calibration_profile_id": str(calibration.profile_id),
            "calibration_revision": calibration.revision,
            "calibration_hash": calibration.content_hash,
            "chopper_frequency_hz": chopper_frequency_hz,
        }
        if source_kind is not None:
            provenance.update(
                {
                    "role": "authoritative",
                    "source_kind": source_kind,
                    "source_id": source_id,
                }
            )
        if primary_source is not None:
            provenance["primary_source"] = primary_source.to_dict()
        json.dump(
            provenance,
            resource,
            allow_nan=False,
            separators=(",", ":"),
        )


def resolve_exposure_calibration(settings: ExposureSettings, data_path: str | Path) -> CalibrationProfile:
    profile_id_text = settings.get_calibration_profile_id()
    revision = settings.get_calibration_revision()
    if not isinstance(profile_id_text, str) or not profile_id_text.strip():
        raise ValueError("Exposure requires a calibration profile ID.")
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 1:
        raise ValueError("Exposure requires a positive calibration revision.")
    try:
        profile_id = uuid.UUID(profile_id_text)
    except ValueError as exc:
        raise ValueError("Exposure calibration profile ID is not a UUID.") from exc
    repository = CalibrationRepository(data_path)
    try:
        profile = repository.get(profile_id, revision)
    finally:
        repository.close()
    if profile is None:
        raise ValueError(f"Calibration profile {profile_id} revision {revision} was not found.")
    return profile


def resolve_acquisition_source_configuration(
    settings: ExposureSettings,
    tags: dict[str, object],
    source_key: SourceKey,
    data_path: str | Path,
) -> tuple[SourceKey, CalibrationProfile]:
    if SOURCE_CALIBRATIONS_TAG in tags and PRIMARY_SOURCE_TAG not in tags:
        binding = source_calibration_for_source(tags[SOURCE_CALIBRATIONS_TAG], source_key)
        if binding is None:
            return source_key, resolve_exposure_calibration(settings, data_path)
        repository = CalibrationRepository(data_path)
        try:
            profile = repository.get(binding.profile_id, binding.revision)
        finally:
            repository.close()
        if profile is None:
            raise ValueError(
                f"Calibration profile {binding.profile_id} revision {binding.revision} was not found."
            )
        return source_key, profile
    configuration = source_configuration_from_run_tags(tags)
    if configuration is None:
        return source_key, resolve_exposure_calibration(settings, data_path)
    binding = configuration.calibration_for(source_key)
    if binding is None:
        raise ValueError(
            "Exposure has no calibration binding for configured acquisition source "
            f"{source_key.source_kind}/{source_key.source_id}."
        )
    repository = CalibrationRepository(data_path)
    try:
        profile = repository.get(binding.profile_id, binding.revision)
    finally:
        repository.close()
    if profile is None:
        raise ValueError(
            f"Calibration profile {binding.profile_id} revision {binding.revision} was not found."
        )
    return configuration.primary_source, profile


@dataclass
class _AcquisitionRun:
    run_id: uuid.UUID
    calibration: CalibrationProfile
    target_dose: float | None
    target_time: float | None
    chopper_frequency_hz: float
    accumulator: LiveDoseAccumulator
    primary_source: SourceKey | None = None
    cadence: CaptureCadenceTracker = field(default_factory=CaptureCadenceTracker)
    session_id: uuid.UUID | None = None
    imported_snapshot_ids: set[uuid.UUID] = field(default_factory=set)
    finalizing: bool = False
    stop_requested_monotonic: float = 0.0
    stop_capture_sent: bool = False
    stop_deadline_monotonic: float = 0.0
    finalization_phase: str | None = None
    finalization_detail: str | None = None
    release_pending: bool = False
    last_pulse_monotonic: float | None = None
    last_sequence: int | None = None
    report_totals: dict[int, tuple[float, float]] = field(default_factory=dict)
    pending_snapshots: dict[uuid.UUID, object] = field(default_factory=dict)
    source_kind: str | None = None
    source_id: str | None = None
    clipped_pulse_count: int = 0
    last_pulse_clipped: bool = False
    timing_stream: RunEventStream | None = None
    timing_initial_emitted: bool = False
    timing_stream_closed: bool = False
    last_timing_status: LaserTimingState | None = None
    timing_observation_fault: tuple[uuid.UUID | None, str] | None = None
    timing_observations_frozen: bool = False
    diagnostic_stream: RunEventStream | None = None
    diagnostic_stream_closed: bool = False


@dataclass(frozen=True)
class _AcquisitionControlRequest:
    action: str
    payload: dict
    handle: object


@dataclass
class _DiagnosticCapture:
    session_id: uuid.UUID
    mode: str
    source_kind: str
    source_id: str
    started_monotonic: float
    accumulator: LiveDoseAccumulator | None = None
    cadence: CaptureCadenceTracker = field(default_factory=CaptureCadenceTracker)
    state: str = "running"
    report_count: int = 0
    last_sequence: int | None = None
    pending_snapshots: dict[uuid.UUID, object] = field(default_factory=dict)
    processed_snapshot_ids: set[uuid.UUID] = field(default_factory=set)
    stop_sent: bool = False
    stop_reason: str | None = None
    terminal_error: str | None = None
    completion_handles: list[object] = field(default_factory=list)
    timing_observation_fault: tuple[uuid.UUID | None, str] | None = None
    next_cleanup_attempt_monotonic: float = 0.0
    last_pulse_monotonic: float | None = None
    recording: object | None = None


@dataclass(frozen=True)
class _ReportHealthContext:
    capture: _AcquisitionRun | _DiagnosticCapture
    session_id: uuid.UUID | None
    health: AcquisitionHealth


class EuvAcquisitionSubsystem(exp_client.ExperimentClient):
    STATUS_UPDATE_SECONDS = 0.1
    BOARD_STATUS_UPDATE_SECONDS = 1.0
    STOP_QUIET_SECONDS = 0.5
    STOP_DRAIN_CAP_SECONDS = 5.0
    STOP_ACK_DELAY_SECONDS = 0.05
    STOP_FEEDBACK_INTERVAL_SECONDS = 5.0
    CAPTURE_RECONNECT_DELAY_SECONDS = 2.0
    ONE_SHOT_TIMEOUT_SECONDS = 15.0

    def __init__(
        self,
        data_path: str | None = None,
        *,
        source_key: SourceKey = DEFAULT_CAPTURE_SOURCE,
    ) -> None:
        self._data_path = data_path or os.path.join(os.environ["EUVL_PATH"], "datasets")
        if not isinstance(source_key, SourceKey):
            raise ValueError("Configured acquisition source must be a source key.")
        self._run_lock = threading.RLock()
        self._source_key = source_key
        self._run: _AcquisitionRun | None = None
        self._diagnostic: _DiagnosticCapture | None = None
        self._diagnostic_start_pending = False
        self._diagnostic_error: str | None = None
        self._last_diagnostic_summary: dict | None = None
        self._last_intensity_summary: dict | None = None
        self._last_cadence_payload: bytes | None = None
        self._last_cadence_publish_error: str | None = None
        self._last_run_id: uuid.UUID | None = None
        self._control_requests: queue.Queue[_AcquisitionControlRequest] = queue.Queue()
        self._ownership_cleanup_requests: queue.Queue = queue.Queue()
        self._ownership_cleanup_pending = None
        from chamber_ctl.subsystems.waveform_bridge import WaveformBridge
        self._waveforms = WaveformBridge(self)
        self._recovery_active = False
        self._capture_client: AcquisitionClient | None = None
        self._artifact_importer: AcquisitionArtifactImporter | None = None
        self._temporary_directory: Path | None = None
        self._next_capture_connect_monotonic = 0.0
        self._next_board_status_monotonic = 0.0
        self._board_status: dict = {}
        self._reader: ExperimentReader | None = None
        self._preinit_pending = False
        self._pending_preinit = None
        self._start_pending = False
        self._recovery_requests: queue.Queue = queue.Queue()
        self._deferred_finalization_detail: str | None = None
        self._last_publish = 0.0
        self._last_health_payload = AcquisitionHealth(False, None, None, None, False, False, False).encode()
        self._last_health_context: _ReportHealthContext | None = None
        self._last_stop_feedback_monotonic = 0.0
        self._stop_requested = False
        self._timing_status = None
        self._timing_status_received_at = 0.0
        self._timing_status_lock = threading.Lock()
        self._timing_observations: queue.Queue = queue.Queue(maxsize=1024)
        self._timing_observation_error: str | None = None
        self._subsystem = None
        self._dose_publisher = None
        self._time_publisher = None
        self._segment_publisher = None
        self._preview_publisher = None
        self._cadence_publisher = None
        self._status_publisher = None
        self._health_publisher = None
        self._timing_status_kv = None
        self._run_event_provider = None
        self._run_event_emitter = RunEventEmitter(uuids.UUID_EXPOSURE_CONTROLLER)
        self._stop_exposure_event = None
        self._did_configure = False

        client_uuid = uuid.uuid4()
        self._logger_socket = tcp.TCPClientSocket()
        self._logger_socket.connect(("127.0.0.1", 11751))
        self._logger_socket.start()
        self._logger = LogClient(self._logger_socket, origin_uuid=client_uuid)
        self._dds_client = client.DDSClient(client_uuid, logger=self._logger)
        self._dds_client.when_ready().then(self._on_dds_ready)

        super().__init__("exposure", "EUV Acquisition", self._logger)
        self.register_experiment_settings_type(ExposureSettings)
        self._daemon = Daemon(exception_handler=self._handle_exception)
        self._daemon.add(self._worker)
        self._daemon.add(self._waveform_worker)
        self._daemon.add(self._publisher_worker)
        self._daemon.start()

    def _handle_exception(self, exc: Exception) -> None:
        print(f"[EUV Acquisition] Worker exception: {type(exc).__name__}: {exc}", flush=True)
        self._log(f"Unhandled acquisition worker error: {exc}", level="ERROR")
        for line in traceback.format_exception(None, exc, exc.__traceback__):
            for part in line.splitlines():
                if part:
                    self._log(part, level="ERROR")

    def _log(self, message: str, level: str = "INFO", **data) -> None:
        print(f"[EUV Acquisition] {message}", flush=True)
        try:
            self._logger.log(message, level=level, l_type="ACQ", subsystem="EUV Acquisition", **data)
        except Exception as exc:
            print(f"[EUV Acquisition] Shared log delivery failed: {type(exc).__name__}: {exc}", flush=True)

    def _on_dds_ready(self) -> None:
        if self._did_configure:
            return
        self._did_configure = True
        handle = self._dds_client.register_subsystem("EUV Acquisition Controller", uuids.UUID_EUV_ACQUISITION_CONTROLLER)
        self._subsystem = handle
        handle.put_status_item(
            dds_subsystem.StatusItem(
                dds_subsystem.StatusItem.STATE_INFO,
                10,
                f"Configured source: {self._source_key.source_kind}/{self._source_key.source_id}",
            )
        )
        self._dose_publisher = handle.get_kv_property(b"cur_dose", False, True, True)
        self._time_publisher = handle.get_kv_property(b"cur_time", False, True, True)
        self._segment_publisher = handle.get_kv_property(b"new_segment", False, True, True)
        self._preview_publisher = handle.get_kv_property(b"acquisition_preview", False, True, True)
        self._cadence_publisher = handle.get_kv_property(b"acquisition_cadence", False, True, True)
        self._status_publisher = handle.get_kv_property(b"acquisition_status", False, True, True)
        self._health_publisher = handle.get_kv_property(b"acquisition_health", False, True, True)
        self._dose_publisher.set_type(types.FloatTypeSpecifier())
        self._time_publisher.set_type(types.FloatTypeSpecifier())
        self._preview_publisher.set_type(types.ByteTypeSpecifier())
        self._cadence_publisher.set_type(types.ByteTypeSpecifier())
        self._status_publisher.set_type(types.ByteTypeSpecifier())
        self._health_publisher.set_type(types.ByteTypeSpecifier())
        self._timing_status_kv = handle.add_remote_kv(
            uuids.UUID_LASER_CONTROLLER,
            dds_subsystem.KVDescriptor(types.ByteTypeSpecifier(), b"timing_status", True, True, False),
        )
        self._timing_status_kv.on_new_data_received(self._on_timing_status)
        self._run_event_provider = handle.add_event_provider(b"append_exposure_run_event")
        self._run_event_emitter.set_provider(self._run_event_provider)
        self._stop_exposure_event = handle.add_event_provider(b"stop_exposure")
        control = handle.add_resource(b"control").set_policy(ActivityResourcePolicy())
        self._control_resource = control
        control.on_claim(self._on_control_claim)
        control.on_release(self._on_control_release)
        control.on_recover(self._on_control_recover)
        self._waveforms.bind(handle)
        intensity = handle.add_event_handler(b"langmuir_intensity_command")
        intensity.set_resources([ResourceRequirement(b"control", (b"activity",))])
        intensity.on_called(self._on_intensity_command)
        handle.add_event_handler(b"recover_waveform_control").on_called(self._on_recover_waveform_control)
        for name, callback, modes in (
            (b"recover_orphaned_capture_session", self._on_recover_orphaned_capture_session, (b"activity", b"operator")),
            (b"acquisition_test_start", self._on_diagnostic_start, (b"activity",)),
            (b"acquisition_test_one_shot", self._on_diagnostic_one_shot, (b"activity",)),
            (b"acquisition_test_flush", self._on_diagnostic_flush, (b"activity", b"operator")),
            (b"acquisition_test_stop", self._on_diagnostic_stop, (b"activity", b"operator")),
            (b"set_acquisition_simulator_control", self._on_set_simulator_control, (b"activity", b"operator")),
            (b"restore_acquisition_simulator_controls", self._on_restore_simulator_controls, (b"activity", b"operator")),
        ):
            endpoint = handle.add_event_handler(name)
            endpoint.set_resources([ResourceRequirement(b"control", modes)])
            endpoint.on_called(callback)
        self._setup_subsystem(handle, resource_name=b"control")
        handle.register_resources()
        # Connection and reconciliation run on the acquisition worker, never on
        # the DDS receive thread which delivers ownership cancellation.

    @staticmethod
    def _begin_control_request(handle) -> None:
        context = getattr(handle, "get_context", lambda: None)()
        if context is not None:
            context.begin()

    @staticmethod
    def _check_control_request(handle) -> None:
        context = getattr(handle, "get_context", lambda: None)()
        if context is not None:
            context.check_active()

    def _on_control_claim(self, _requester, claim, handle) -> None:
        if claim.get_mode() == b"activity":
            with self._run_lock:
                if self._deferred_finalization_detail or self._diagnostic is not None:
                    handle.fail(b"Acquisition cleanup or retained artifacts require operator recovery first.")
                    return
                session = self._board_status.get("session")
                if isinstance(session, dict) and session.get("purpose") == CapturePurpose.EXPERIMENT.value:
                    handle.fail(b"A retained experiment session requires operator recovery before a new activity.")
                    return
        handle.ret(b"Acquisition control admitted.")

    def _on_control_release(self, claim, reason, handle) -> None:
        if claim.get_mode() == b"operator":
            handle.ret(b"Operator control released; managed acquisition continues.")
            return
        self._ownership_cleanup_requests.put((reason, handle))

    def _on_control_recover(self, _action, handle) -> None:
        self._ownership_cleanup_requests.put((b"Acquisition ownership recovery.", handle))

    def _on_recover_waveform_control(self, _sender, payload, handle):
        if payload != b"confirm":
            handle.fail(b"Waveform ownership recovery requires explicit confirmation.")
            return
        if self._run is not None or self._diagnostic is not None:
            handle.fail(b"Stop the current acquisition before recovering waveform ownership.")
            return
        from ipi_ecs.dds.resources import RESOURCE_FAILED
        def inspected(status):
            if status.get_state() == RESOURCE_FAILED:
                self._control_resource.recover().then(
                    lambda *_a: handle.ret(b"Acquisition recovery requested; retained waveforms remain available.")
                ).catch(lambda *a, **kw: handle.fail(str(kw.get("reason", a)).encode()))
            else:
                handle.ret(b"Acquisition authority does not require failed-claim recovery.")
        self._control_resource.get_status().then(inspected).catch(
            lambda *a, **kw: handle.fail(str(kw.get("reason", a)).encode()))

    def _process_ownership_cleanup(self) -> None:
        if self._ownership_cleanup_pending is None:
            try:
                reason, handle = self._ownership_cleanup_requests.get_nowait()
            except queue.Empty:
                return
            self._ownership_cleanup_pending = (reason, handle)
        reason, handle = self._ownership_cleanup_pending
        detail = bytes(reason).decode("utf-8", errors="replace") or "Acquisition activity ownership ended."
        try:
            diagnostic = self._diagnostic
            if (diagnostic is not None and diagnostic.recording is not None
                    and diagnostic.state != "error"):
                # Begin primary cleanup before waiting on the finite bridge's
                # transfer lock. Continue importing its final snapshots normally.
                if not diagnostic.stop_sent:
                    self._stop_diagnostic(detail)
                return
            bridge = getattr(self, "_waveforms", None)
            if bridge is not None:
                bridge.cleanup(allow_retained=reason == b"Acquisition ownership recovery.")
            with self._run_lock:
                run = self._run
                diagnostic = self._diagnostic
            if (bridge is not None and getattr(bridge, "activity_used", False)
                    and run is None and diagnostic is None):
                bridge.activity_used = False
                handle.ret(b"Selected waveform source cleanup confirmed; retained artifacts remain recoverable.")
                self._ownership_cleanup_pending = None
                return
            board_status = getattr(self, "_board_status", {})
            if (reason == b"Acquisition ownership recovery." and bridge is not None
                    and run is None and diagnostic is None
                    and getattr(self, "_capture_client", None) is None
                    and not getattr(self, "_deferred_finalization_detail", None)
                    and not board_status.get("capture_active") and board_status.get("session") is None):
                # Registration also invokes recovery. With no local session to
                # reconcile, an offline primary must not prevent selecting a
                # different waveform endpoint. Each selected service still
                # checks active/retained jobs before admitting a new capture.
                handle.ret(b"Local acquisition ownership is idle; selected service readiness is checked before capture.")
                self._ownership_cleanup_pending = None
                return
            if run is not None:
                # Loss of the controller must not promote a partially observed
                # run or purge its unconfirmed artifacts.
                if run.session_id is None:
                    self._complete_stop_without_capture(run)
                elif run.release_pending:
                    self._release_after_stopped()
                else:
                    self._defer_finalization(run, detail)
            if diagnostic is not None and diagnostic.state != "error":
                if not diagnostic.stop_sent:
                    self._stop_diagnostic(detail)
                return  # The normal worker imports and reconciles before ACK.
            self._ensure_capture_client(force=True)
            status = self._capture_command("status", {})
            if status.get("capture_active"):
                self._capture_command("stop_capture", {"reason": detail})
                status = self._capture_command("status", {})
            if status.get("capture_active"):
                raise RuntimeError("Digitizer still reports active capture after ownership cleanup.")
            if "session" in status and status["session"] is None:
                self._deferred_finalization_detail = None
            # A stopped retained experiment remains recoverable by an operator.
            # Admission rejects new activities until that recovery is complete.
            handle.ret(b"Acquisition stopped; retained artifacts remain available for recovery.")
        except Exception as exc:
            handle.fail(f"Acquisition ownership cleanup could not confirm an idle source: {exc}".encode("utf-8"))
        self._ownership_cleanup_pending = None

    def _on_recover_orphaned_capture_session(self, _sender_uuid, payload, handle) -> None:
        self._log("Received orphaned capture recovery request.", event="orphan_recovery_requested")
        if payload != b"confirm":
            self._log("Rejected orphaned capture recovery without explicit confirmation.", level="WARNING", event="orphan_recovery_rejected")
            handle.fail(b"Orphaned capture recovery requires the explicit confirm payload.")
            return
        with self._run_lock:
            if self._run is not None:
                self._log("Rejected orphaned capture recovery while an acquisition run is active.", level="WARNING", event="orphan_recovery_rejected", run_id=str(self._run.run_id))
                handle.fail(b"Cannot recover an orphaned session while an acquisition run is active.")
                return
            if self._diagnostic is not None or self._diagnostic_start_pending:
                self._log("Rejected orphaned capture recovery while diagnostics are active.", level="WARNING", event="orphan_recovery_rejected")
                handle.fail(b"Cannot recover an orphaned session while acquisition diagnostics are active.")
                return
        self._log("Queued orphaned capture recovery for worker processing.", event="orphan_recovery_queued")
        self._recovery_requests.put(handle)
        handle.feedback(b"Orphaned capture recovery queued.")

    def _on_diagnostic_start(self, _sender_uuid, payload, handle) -> None:
        self._queue_diagnostic_start("continuous", payload, handle)

    def _on_intensity_command(self, _sender, payload, handle):
        try:
            value = json.loads(payload)
            action = value["action"]
            run_id = uuid.UUID(value["run_id"])
            if action not in ("start", "status", "stop", "recover") or set(value) - {"action", "run_id", "calibration"}:
                raise ValueError("Unknown Langmuir intensity command.")
            calibration = None if value.get("calibration") is None else SourceCalibrationBinding.from_dict(value["calibration"])
            # The worker begins queued commands, rechecking authority there.
            self._control_requests.put(_AcquisitionControlRequest("intensity", dict(
                action=action, run_id=run_id, calibration=calibration), handle))
            handle.feedback(b"Langmuir EUV intensity command queued.")
        except Exception as exc:
            handle.fail(str(exc).encode())

    def _intensity_status(self, run_id):
        diagnostic = self._diagnostic
        if diagnostic is not None and diagnostic.recording is not None:
            recording = diagnostic.recording
            if recording.run_id != run_id:
                raise ValueError("EUV intensity capture belongs to another Langmuir run.")
            return dict(run_id=str(run_id), session_id=str(diagnostic.session_id), state=diagnostic.state,
                source_kind=diagnostic.source_kind, source_id=diagnostic.source_id,
                report_count=diagnostic.report_count, snapshot_count=len(diagnostic.processed_snapshot_ids),
                error=diagnostic.terminal_error, calibrated=diagnostic.recording.calibration is not None,
                cleanup_confirmed=False)
        previous = getattr(self, "_last_intensity_summary", None)
        if previous is not None and previous["run_id"] == str(run_id):
            return dict(previous)
        return dict(run_id=str(run_id), session_id=None, state="idle", report_count=0,
            snapshot_count=0, error=None, cleanup_confirmed=True,
            source_kind=self._source_key.source_kind, source_id=self._source_key.source_id)

    def _intensity_command(self, payload, handle):
        action, run_id = payload["action"], payload["run_id"]
        if action == "start":
            if self._run is not None or self._diagnostic is not None or self._diagnostic_start_pending:
                raise RuntimeError("Primary acquisition is already active.")
            bridge = self._waveforms
            if bridge.client is None:
                raise RuntimeError("Open the Langmuir waveform source before recording EUV intensity.")
            primary = self._ensure_capture_client(force=True)
            if bridge.uses_primary(primary):
                raise ValueError("LP waveforms and EUV intensity require separate acquisition instruments.")
            self._diagnostic_start_pending = True
            try:
                self._start_diagnostic("continuous", handle,
                    calibration_binding=payload["calibration"], recording_run_id=run_id)
            finally:
                self._diagnostic_start_pending = False
        elif action == "recover":
            self._recover_intensity(run_id, handle)
            if self._diagnostic is not None:
                self._diagnostic.completion_handles.append(handle)
                return None
        elif action == "stop":
            status = self._intensity_status(run_id)
            if not status["cleanup_confirmed"]:
                result = self._resume_diagnostic_stop("Langmuir intensity acquisition stopped.")
                if result is None:
                    self._require_diagnostic().completion_handles.append(handle)
                    return None
        return json.dumps(self._intensity_status(run_id), allow_nan=False).encode()

    def _recover_intensity(self, run_id, handle):
        if self._run is not None:
            raise RuntimeError("Stop exposure acquisition before recovering intensity data.")
        if self._diagnostic is not None:
            self._intensity_status(run_id)
            if self._diagnostic.recording is None:
                raise RuntimeError("Another diagnostic capture is active.")
            self._resume_diagnostic_stop("Recovering Langmuir intensity artifacts.")
            return
        self._ensure_capture_client(force=True)
        status = self._capture_command("status", {})
        if status.get("session") is None:
            return
        session = CaptureSessionManifest.from_dict(status["session"])
        if session.purpose is not CapturePurpose.EXPERIMENT:
            raise ValueError("Retained intensity capture must be an experiment session.")
        from chamber_ctl.data.langmuir_intensity import LangmuirIntensityRecorder
        recording = LangmuirIntensityRecorder(self._data_path, run_id, session.session_id,
            self._source_key, recover=True)
        recording.close()
        if status.get("capture_active") or session.state is CaptureSessionState.ACTIVE:
            self._check_control_request(handle)
            status = self._capture_command("stop_capture", {"reason": "Recovering Langmuir intensity artifacts."})
            session = CaptureSessionManifest.from_dict(status["session"])
        if session.state not in (CaptureSessionState.STOPPED, CaptureSessionState.ORPHANED):
            raise RuntimeError("Retained intensity capture must stop before recovery.")
        if self._recover_orphaned_intensity(session, handle=handle) is None:
            raise RuntimeError("Retained intensity capture has no matching Langmuir record.")

    def _on_diagnostic_one_shot(self, _sender_uuid, payload, handle) -> None:
        self._queue_diagnostic_start("one_shot", payload, handle)

    def _queue_diagnostic_start(self, mode: str, payload, handle) -> None:
        try:
            raw_payload = bytes(payload)
            calibration_binding = (
                None
                if not raw_payload
                else SourceCalibrationBinding.from_dict(json.loads(raw_payload.decode("utf-8")))
            )
        except (TypeError, ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            handle.fail(f"Invalid diagnostic calibration: {exc}".encode("utf-8", errors="replace"))
            return
        with self._run_lock:
            if self._run is not None:
                handle.fail(b"Acquisition diagnostics are idle-only and cannot run during an exposure.")
                return
            if self._diagnostic is not None or self._diagnostic_start_pending:
                handle.fail(b"An acquisition diagnostic is already active or starting.")
                return
            if self._deferred_finalization_detail is not None or self._recovery_active or not self._recovery_requests.empty():
                handle.fail(b"Acquisition diagnostics cannot start while artifact recovery is required or active.")
                return
            self._diagnostic_start_pending = True
        self._control_requests.put(
            _AcquisitionControlRequest(
                "diagnostic_start",
                {"mode": mode, "calibration_binding": calibration_binding},
                handle,
            )
        )
        handle.feedback(f"Acquisition {mode.replace('_', '-')} diagnostic queued.".encode("utf-8"))

    def _on_diagnostic_flush(self, _sender_uuid, payload, handle) -> None:
        if payload != b"":
            handle.fail(b"Acquisition diagnostic flush does not accept a payload.")
            return
        with self._run_lock:
            diagnostic = self._diagnostic
            if diagnostic is None or diagnostic.mode != "continuous" or diagnostic.state != "running":
                handle.fail(b"A continuous acquisition diagnostic must be running before it can be flushed.")
                return
        self._control_requests.put(_AcquisitionControlRequest("diagnostic_flush", {}, handle))
        handle.feedback(b"Acquisition diagnostic flush queued.")

    def _on_diagnostic_stop(self, _sender_uuid, payload, handle) -> None:
        if payload != b"":
            handle.fail(b"Acquisition diagnostic stop does not accept a payload.")
            return
        with self._run_lock:
            if self._diagnostic is None:
                handle.fail(b"No acquisition diagnostic is active.")
                return
        self._control_requests.put(_AcquisitionControlRequest("diagnostic_stop", {}, handle))
        handle.feedback(b"Acquisition diagnostic stop queued.")

    def _on_set_simulator_control(self, _sender_uuid, payload, handle) -> None:
        try:
            value = json.loads(bytes(payload).decode("utf-8"))
            if not isinstance(value, dict) or set(value) != {"name", "enabled"}:
                raise ValueError("Simulator control payload requires only name and enabled.")
            if value["name"] not in SIMULATOR_CONTROL_NAMES:
                raise ValueError(f"Unknown simulator control {value['name']!r}.")
            if not isinstance(value["enabled"], bool):
                raise ValueError("Simulator control enabled value must be boolean.")
        except (TypeError, ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            handle.fail(str(exc).encode("utf-8", errors="replace"))
            return
        self._control_requests.put(_AcquisitionControlRequest("simulator_set", value, handle))
        handle.feedback(b"Simulator control update queued.")

    def _on_restore_simulator_controls(self, _sender_uuid, payload, handle) -> None:
        if payload != b"":
            handle.fail(b"Simulator control restore does not accept a payload.")
            return
        self._control_requests.put(_AcquisitionControlRequest("simulator_restore", {}, handle))
        handle.feedback(b"Simulator control restore queued.")

    def _on_timing_status(self, payload: bytes) -> None:
        try:
            status = LaserTimingState.decode(payload)
        except ValueError:
            return
        # Never acquire _run_lock here: DDS also carries outgoing health and
        # stop requests while the worker is importing or finalizing artifacts.
        with self._timing_status_lock:
            self._timing_status = status
            self._timing_status_received_at = time.monotonic()
            run = getattr(self, "_run", None)
            diagnostic = getattr(self, "_diagnostic", None)
            if run is not None and (
                getattr(run, "timing_observations_frozen", False)
                or getattr(run, "timing_stream_closed", False)
                or getattr(run, "release_pending", False)
            ):
                run = None
            if run is None and diagnostic is None:
                self._last_timing_observation_key = None
                return
            session_id = getattr(run, "session_id", None)
            key = (
                id(run), session_id, id(diagnostic), getattr(diagnostic, "session_id", None),
                status.triggers_enabled, status.euv_transmitting(),
                status.trigger_rate_hz if diagnostic is not None else None,
                status.sampled_at_unix_ns is not None and status.sampled_at_monotonic_ns is not None,
            )
            if key == getattr(self, "_last_timing_observation_key", None):
                return
            observations = getattr(self, "_timing_observations", None)
            if observations is None:
                observations = self._timing_observations = queue.Queue(maxsize=1024)
            try:
                observations.put_nowait((run, session_id, diagnostic, status))
            except queue.Full:
                error = "Laser timing observation queue overflowed; timing history is incomplete."
                self._timing_observation_error = error
                if run is not None:
                    run.timing_observation_fault = (session_id, error)
                if diagnostic is not None:
                    diagnostic.timing_observation_fault = (diagnostic.session_id, error)
            self._last_timing_observation_key = key

    @staticmethod
    def _raise_timing_observation_fault(owner) -> None:
        fault = getattr(owner, "timing_observation_fault", None)
        if fault is not None and fault[0] == owner.session_id:
            raise RuntimeError(fault[1])

    def _consume_timing_observations(self, *, raise_on_error: bool = True) -> None:
        if not hasattr(self, "_timing_status_lock"):
            self._timing_status_lock = threading.Lock()
        with self._timing_status_lock:
            error = getattr(self, "_timing_observation_error", None)
            observations = getattr(self, "_timing_observations", None)
            if error is not None:
                # Detach before reporting failure. The callback must never keep
                # filling the failed queue while deferred-stop RPCs are running.
                self._timing_observations = queue.Queue(
                    maxsize=1024 if observations is None else observations.maxsize,
                )
                self._timing_observation_error = None
                self._last_timing_observation_key = None
                observations = None
        if error is not None:
            self._log(error, level="ERROR", event="timing_observation_overflow")
        if raise_on_error:
            run = getattr(self, "_run", None)
            diagnostic = getattr(self, "_diagnostic", None)
            if run is not None:
                self._raise_timing_observation_fault(run)
            if diagnostic is not None and diagnostic.state != "error":
                self._raise_timing_observation_fault(diagnostic)
        if observations is None:
            return
        # Bound each drain even if another producer is continuously publishing.
        for _ in range(1024):
            try:
                observed_run, observed_session, observed_diagnostic, status = observations.get_nowait()
            except queue.Empty:
                break
            with self._run_lock:
                run = self._run
                diagnostic = getattr(self, "_diagnostic", None)
                if run is not None and run is observed_run and run.session_id == observed_session:
                    run.cadence.set_expected_rate(
                        run.chopper_frequency_hz / 2.0
                        if status.triggers_enabled and not run.finalizing and not run.release_pending
                        else None
                    )
                    if getattr(run, "timing_stream", None) is not None and not run.timing_stream_closed:
                        self._record_timing_state(run, status)
                if diagnostic is not None and diagnostic is observed_diagnostic:
                    diagnostic.cadence.set_expected_rate(
                        status.trigger_rate_hz if diagnostic.state == "running" else None
                    )

    def _emit_timing_event(
        self,
        run: _AcquisitionRun,
        *,
        kind: str,
        value: bool,
        status: LaserTimingState,
    ) -> bool:
        if run.timing_stream is None:
            return False
        if status.sampled_at_unix_ns is None or status.sampled_at_monotonic_ns is None:
            return False
        event = run.timing_stream.event(
            kind,
            {
                "value": value,
                "timing_state": status.to_dict(),
                "timestamp_quality": "producer",
            },
            producer_unix_ns=status.sampled_at_unix_ns,
            producer_monotonic_ns=status.sampled_at_monotonic_ns,
            capture_session_id=run.session_id,
            next_sequence=None if run.last_sequence is None else run.last_sequence + 1,
            runtime_seconds=run.accumulator.transmitting_runtime_seconds,
        )
        self._run_event_emitter.emit(event)
        return True

    def _record_timing_state(self, run: _AcquisitionRun, status: LaserTimingState) -> None:
        previous = run.last_timing_status
        if not run.timing_initial_emitted:
            emitted_trigger = self._emit_timing_event(
                run,
                kind="timing.triggers_enabled",
                value=status.triggers_enabled,
                status=status,
            )
            emitted_transmitting = self._emit_timing_event(
                run,
                kind="timing.euv_transmitting",
                value=status.euv_transmitting(),
                status=status,
            )
            run.timing_initial_emitted = emitted_trigger and emitted_transmitting
        elif previous is not None:
            if previous.triggers_enabled != status.triggers_enabled:
                self._emit_timing_event(
                    run,
                    kind="timing.triggers_enabled",
                    value=status.triggers_enabled,
                    status=status,
                )
            if previous.euv_transmitting() != status.euv_transmitting():
                self._emit_timing_event(
                    run,
                    kind="timing.euv_transmitting",
                    value=status.euv_transmitting(),
                    status=status,
                )
        run.last_timing_status = status

    def _open_timing_event_stream(self, run: _AcquisitionRun) -> None:
        if run.timing_stream is not None:
            return
        stream_name = "acquisition.timing"
        stream = RunEventStream(
            run.run_id,
            run_event_stream_id(run.run_id, uuids.UUID_EUV_ACQUISITION_CONTROLLER, stream_name),
            stream_name,
            uuids.UUID_EUV_ACQUISITION_CONTROLLER,
        )
        timestamp_ns = time.time_ns()
        self._run_event_emitter.emit(
            stream.event(
                STREAM_START_KIND,
                {"source": "EUV Acquisition", "session_id": str(run.session_id)},
                producer_unix_ns=timestamp_ns,
                producer_monotonic_ns=time.monotonic_ns(),
                capture_session_id=run.session_id,
                runtime_seconds=run.accumulator.transmitting_runtime_seconds,
            )
        )
        run.timing_stream = stream
        with self._timing_status_lock:
            status = self._timing_status
        if status is not None:
            self._record_timing_state(run, status)

    def _close_timing_event_stream(self, run: _AcquisitionRun, *, outcome: str) -> bool:
        if not hasattr(self, "_timing_status_lock"):
            self._timing_status_lock = threading.Lock()
        with self._timing_status_lock:
            # Freeze input while still recording all queued state transitions.
            run.timing_observations_frozen = True
        self._consume_timing_observations(raise_on_error=outcome != "ABORTED")
        if outcome != "ABORTED":
            self._raise_timing_observation_fault(run)
        if run.timing_stream is None or run.timing_stream_closed:
            run.timing_stream_closed = True
            return True
        timestamp_ns = time.time_ns()
        self._run_event_emitter.emit(
            run.timing_stream.event(
                STREAM_END_KIND,
                {"outcome": outcome},
                producer_unix_ns=timestamp_ns,
                producer_monotonic_ns=time.monotonic_ns(),
                capture_session_id=run.session_id,
                next_sequence=None if run.last_sequence is None else run.last_sequence + 1,
                runtime_seconds=run.accumulator.transmitting_runtime_seconds,
            )
        )
        run.timing_stream_closed = True
        if self._run_event_emitter.flush(5.0):
            return True
        self._log(
            "Timing event stream did not flush within five seconds; delivery will continue in the background.",
            level="ERROR",
            event="timing_event_flush_deferred",
            run_id=str(run.run_id),
        )
        return False

    def _emit_diagnostic_event(self, run: _AcquisitionRun, kind: str, payload: dict) -> bool:
        if run.diagnostic_stream is None or run.diagnostic_stream_closed:
            return False
        try:
            timestamp_ns = time.time_ns()
            self._run_event_emitter.emit(
                run.diagnostic_stream.event(
                    kind,
                    payload,
                    producer_unix_ns=timestamp_ns,
                    producer_monotonic_ns=time.monotonic_ns(),
                    capture_session_id=run.session_id,
                    runtime_seconds=run.accumulator.transmitting_runtime_seconds,
                )
            )
            return True
        except Exception as exc:
            self._log(
                f"Acquisition diagnostic telemetry failed: {type(exc).__name__}: {exc}",
                level="ERROR",
                event="acquisition_diagnostic_telemetry_failed",
                run_id=str(run.run_id),
            )
            return False

    def _open_diagnostic_event_stream(self, run: _AcquisitionRun) -> None:
        if run.diagnostic_stream is not None:
            return
        stream_name = "acquisition.diagnostics"
        run.diagnostic_stream = RunEventStream(
            run.run_id,
            run_event_stream_id(run.run_id, uuids.UUID_EUV_ACQUISITION_CONTROLLER, stream_name),
            stream_name,
            uuids.UUID_EUV_ACQUISITION_CONTROLLER,
        )
        self._emit_diagnostic_event(
            run,
            STREAM_START_KIND,
            {
                "source": "EUV Acquisition",
                "session_id": None if run.session_id is None else str(run.session_id),
                "source_kind": run.source_kind,
                "source_id": run.source_id,
            },
        )

    def _close_diagnostic_event_stream(self, run: _AcquisitionRun, *, outcome: str) -> bool:
        if run.diagnostic_stream is None or run.diagnostic_stream_closed:
            return True
        self._emit_diagnostic_event(run, STREAM_END_KIND, {"outcome": outcome})
        run.diagnostic_stream_closed = True
        if self._run_event_emitter.flush(5.0):
            return True
        self._log(
            "Acquisition diagnostic stream did not flush within five seconds; delivery will continue in the background.",
            level="ERROR",
            event="acquisition_diagnostic_flush_deferred",
            run_id=str(run.run_id),
        )
        return False

    def _ensure_persisted_exposure_graph(self, run_id: uuid.UUID, entry, *, context: str) -> None:
        run = getattr(self, "_run", None)
        if run is not None and run.run_id != run_id:
            run = None
        try:
            result = ensure_exposure_graph(run_id, entry, self._data_path, allow_incomplete=True)
        except Exception as exc:
            self._log(
                f"Could not generate persisted exposure graph after {context}: {type(exc).__name__}: {exc}",
                level="ERROR",
                event="exposure_graph_generation_failed",
                run_id=str(run_id),
            )
            if run is not None:
                self._emit_diagnostic_event(
                    run,
                    "acquisition.product",
                    {
                        "product": "exposure_graph",
                        "status": "failed",
                        "context": context,
                        "error": f"{type(exc).__name__}: {exc}",
                    },
                )
        else:
            self._log(
                f"Persisted exposure graph {result.status} after {context}.",
                event="exposure_graph_generation_completed",
                run_id=str(run_id),
                status=result.status,
            )
            if run is not None:
                self._emit_diagnostic_event(
                    run,
                    "acquisition.product",
                    {
                        "product": "exposure_graph",
                        "status": result.status,
                        "context": context,
                    },
                )
        try:
            cadence_result = ensure_capture_cadence_graph(
                run_id,
                entry,
                self._data_path,
                allow_incomplete=True,
            )
        except Exception as exc:
            self._log(
                f"Could not generate persisted capture cadence after {context}: {type(exc).__name__}: {exc}",
                level="ERROR",
                event="capture_cadence_generation_failed",
                run_id=str(run_id),
            )
            if run is not None:
                self._emit_diagnostic_event(
                    run,
                    "acquisition.product",
                    {
                        "product": "capture_cadence",
                        "status": "failed",
                        "context": context,
                        "error": f"{type(exc).__name__}: {exc}",
                    },
                )
        else:
            self._log(
                f"Persisted capture cadence {cadence_result.status} after {context}.",
                event="capture_cadence_generation_completed",
                run_id=str(run_id),
                status=cadence_result.status,
            )
            if run is not None:
                self._emit_diagnostic_event(
                    run,
                    "acquisition.product",
                    {
                        "product": "capture_cadence",
                        "status": cadence_result.status,
                        "context": context,
                    },
                )

    def _can_start(self, settings: ExposureSettings, state: RunState) -> tuple[bool, bytes]:
        self._log("Checking whether EUV acquisition can start.", level="DEBUG", event="acquisition_start_check", run_id=str(state.get_uuid()))
        try:
            primary_source, calibration = resolve_acquisition_source_configuration(
                settings,
                self._read_run_tags(state.get_uuid()),
                self._source_key,
                self._data_path,
            )
            frequency = settings.get_chopper_frequency_hz()
            if frequency is None or float(frequency) <= 0:
                raise ValueError("Exposure requires a positive configured chopper frequency.")
            frequency = float(frequency)
            target_dose = float(settings.get_target_dose()) if float(settings.get_target_dose()) > 0.1 else None
            target_time = float(settings.get_target_time()) if float(settings.get_target_time()) > 0.1 else None
            if target_dose is not None and target_time is not None:
                raise ValueError("Cannot set both target dose and target time.")
        except (TypeError, ValueError) as exc:
            self._log(f"Rejected acquisition start: {exc}", level="WARNING", event="acquisition_start_rejected", run_id=str(state.get_uuid()))
            return False, str(exc).encode("utf-8")
        with self._run_lock:
            if getattr(self, "_diagnostic", None) is not None or getattr(self, "_diagnostic_start_pending", False):
                self._log("Rejected acquisition start because diagnostics are active.", level="WARNING", event="acquisition_start_rejected", run_id=str(state.get_uuid()))
                return False, b"Acquisition diagnostics must be stopped before an exposure can start."
            if self._run is not None and self._run.run_id != state.get_uuid():
                self._log("Rejected acquisition start because a prior in-memory session remains.", level="WARNING", event="acquisition_start_rejected", run_id=str(state.get_uuid()), prior_run_id=str(self._run.run_id))
                return False, b"Previous acquisition session has not been released."
            if self._run is None:
                try:
                    self._check_capture_service_ready()
                except Exception as exc:
                    message = f"Digitizer capture is not ready: {exc}"
                    self._log(
                        message,
                        level="WARNING",
                        event="acquisition_start_rejected",
                        run_id=str(state.get_uuid()),
                    )
                    return False, message.encode("utf-8")
                self._run = _AcquisitionRun(
                    run_id=state.get_uuid(),
                    calibration=calibration,
                    target_dose=target_dose,
                    target_time=target_time,
                    chopper_frequency_hz=frequency,
                    accumulator=LiveDoseAccumulator(calibration),
                    primary_source=primary_source,
                )
                self._log("Reserved acquisition state for exposure start.", event="acquisition_start_reserved", run_id=str(state.get_uuid()), calibration_profile_id=str(calibration.profile_id), calibration_revision=calibration.revision, chopper_frequency_hz=frequency)
        return super()._can_start(settings, state)

    def _read_run_tags(self, run_id: uuid.UUID) -> dict[str, object]:
        reader = ExperimentReader(self._data_path, "exposure")
        try:
            return dict(reader.get_run(run_id).get_record().get_tags())
        finally:
            reader.close()

    def _check_capture_service_ready(self) -> None:
        capture_client = self._ensure_capture_client(force=True)
        status = capture_client.command("status")
        self._cache_board_status(status)
        raw_session = status.get("session")
        if raw_session is None:
            return
        session = CaptureSessionManifest.from_dict(raw_session)
        if session.purpose is CapturePurpose.DIAGNOSTIC:
            self._require_board_capabilities(status, "discard_diagnostic_session")
            self._discard_retained_diagnostic(session, capture_active=bool(status.get("capture_active")))
            return
        raise RuntimeError(
            f"The digitizer spool retains {session.state.value} session {session.session_id}; "
            "recover or release it before starting another exposure."
        )

    def _on_preinit(self, handle):
        # This callback runs on the DDS transport thread. Arming the digitizer
        # takes several seconds; keep DDS free to deliver health and stop events.
        with self._run_lock:
            run = self._require_run()
            if getattr(self, "_pending_preinit", None) is not None or run.session_id is not None or run.finalizing:
                return False, b"Digitizer preinitialization is already pending."
            self._pending_preinit = (run, handle)
            self._stop_requested = False
        return super()._on_preinit(handle)

    def _process_pending_preinit(self) -> None:
        pending = getattr(self, "_pending_preinit", None)
        if pending is None:
            return
        run, handle = pending
        # ExperimentClient installs its lifecycle handle after our callback
        # returns. Do not race that installation or complete another run's event.
        if getattr(self, "_ExperimentClient__preinit_handle", None) is not handle:
            return
        try:
            self._check_control_request(handle)
            with self._run_lock:
                self._pending_preinit = None
                if self._run is not run or run.finalizing:
                    raise RuntimeError("Exposure was stopped before digitizer arming.")
                session_id = uuid.uuid4()
                run.session_id = session_id
            self._log("Beginning digitizer capture preinitialization.", event="capture_preinit_started", run_id=str(run.run_id))
            self._ensure_capture_client(force=True)
            self._check_control_request(handle)
            started = self._capture_command("start_capture", {"session_id": str(session_id)})
            self._check_control_request(handle)
            session_value = started.get("session")
            if isinstance(session_value, dict):
                capture_session = CaptureSessionManifest.from_dict(session_value)
                if capture_session.session_id != session_id:
                    raise ValueError("Digitizer start response returned the wrong capture session.")
                if SourceKey(capture_session.source_kind, capture_session.source_id) != self._source_key:
                    raise ValueError("Digitizer start response returned a session from another source.")
                run.source_kind = capture_session.source_kind
                run.source_id = capture_session.source_id
            with self._run_lock:
                if self._run is not run or run.finalizing:
                    raise RuntimeError("Exposure was stopped while the digitizer was arming.")
                self._write_preinit_provenance(session_id, run)
                self._log("Persisted acquisition calibration and session provenance.", event="capture_provenance_written", run_id=str(run.run_id), session_id=str(session_id))
                run.cadence.reset(session_id)
                self._refresh_cadence_rate(run=run)
                self._open_diagnostic_event_stream(run)
                self._open_timing_event_stream(run)
                self._log("Digitizer capture preinitialization completed.", event="capture_preinit_completed", run_id=str(run.run_id), session_id=str(session_id), source_kind=run.source_kind, source_id=run.source_id)
                self._preinit_pending = (run, handle)
        except Exception as exc:
            self._pending_preinit = None
            self._log(f"Digitizer capture preinitialization failed: {type(exc).__name__}: {exc}", level="ERROR", event="capture_preinit_failed", run_id=str(run.run_id))
            if run.session_id is not None and self._capture_client is not None:
                try:
                    self._capture_command("stop_capture", {"reason": "Exposure preinitialization failed or was cancelled."})
                except Exception as stop_exc:
                    self._log(f"Best-effort digitizer cleanup after preinit failure also failed: {type(stop_exc).__name__}: {stop_exc}", level="ERROR", event="capture_preinit_cleanup_failed", run_id=str(run.run_id))
            if getattr(self, "_ExperimentClient__preinit_handle", None) is handle:
                handle.fail(f"Unable to start digitizer capture: {exc}".encode("utf-8"))
                self._ExperimentClient__preinit_handle = None

    def _on_start(self, handle):
        with self._run_lock:
            run = self._require_run()
            run.accumulator.set_running(True)
            self._start_pending = True
        return super()._on_start(handle)

    def _on_stop(self, handle):
        with self._run_lock:
            run = self._run
            if run is None:
                print("[EUV Acquisition] Stop received with no active acquisition state.", flush=True)
                message = b"EUV acquisition had no active capture to stop."
                # Returning a message only acknowledges that stopping began.
                # Complete the lifecycle event too, so its protected command
                # does not hold claim cleanup open after a rejected start.
                self._on_did_stop(message)
                return message
            run.finalizing = True
            run.stop_requested_monotonic = time.monotonic()
            self._last_stop_feedback_monotonic = 0.0
            if run.session_id is None or self._capture_client is None:
                run.finalization_phase = "clearing rejected start"
                run.finalization_detail = "No capture session was opened."
                print(
                    f"[EUV Acquisition] Clearing rejected/preinit-only run {run.run_id}; no capture session exists.",
                    flush=True,
                )
            else:
                run.accumulator.set_running(False)
                run.stop_deadline_monotonic = time.monotonic() + self.STOP_DRAIN_CAP_SECONDS
                self._set_finalization_status(
                    run,
                    "draining capture",
                    "Waiting for the final pulse and snapshot reports.",
                )
                print(
                    f"[EUV Acquisition] Finalizing run {run.run_id}; draining capture for up to "
                    f"{self.STOP_DRAIN_CAP_SECONDS:.1f}s.",
                    flush=True,
                )
        return b"EUV acquisition is stopping."

    def _on_continue_state(self):
        with self._run_lock:
            if self._run is not None:
                return True, self.EXP_IN_PROGRESS
        return False, b"EUV acquisition is idle."

    def _worker(self, stop_flag: StopFlag) -> None:
        self._reader = ExperimentReader(self._data_path, "exposure")
        try:
            while stop_flag.run():
                try:
                    self._maintain_capture_connection()
                    self._process_ownership_cleanup()
                    self._process_pending_preinit()
                    self._complete_pending_lifecycle_events()
                    self._process_recovery_requests()
                    self._process_control_requests()
                    self._consume_timing_observations()
                    self._consume_capture_events()
                    self._advance_diagnostic()
                    self._advance_finalization()
                    self._release_after_stopped()
                    self._process_ownership_cleanup()
                except Exception as exc:
                    self._handle_worker_failure(exc)
                time.sleep(0.01)
        finally:
            diagnostic = getattr(self, "_diagnostic", None)
            if diagnostic is not None and diagnostic.recording is not None:
                diagnostic.recording.close()
            if self._reader is not None:
                self._reader.close()
                self._reader = None

    def _waveform_worker(self, stop_flag):
        # Scope downloads can take seconds. Keep the primary digitizer's pulse
        # receiver and heartbeat independent of finite waveform transfers.
        while stop_flag.run():
            try:
                self._waveforms.process()
            except Exception as exc:
                self._handle_exception(exc)
            time.sleep(.01)

    def _publisher_worker(self, stop_flag: StopFlag) -> None:
        while stop_flag.run():
            try:
                self._publish_values()
            except Exception as exc:
                self._handle_worker_failure(exc)
            time.sleep(0.01)

    def _handle_worker_failure(self, exc: Exception) -> None:
        self._handle_exception(exc)
        with self._run_lock:
            run = self._run
            finalizing = run is not None and run.finalizing
            diagnostic = getattr(self, "_diagnostic", None)
        if finalizing:
            self._defer_finalization(run, f"{type(exc).__name__}: {exc}")
        elif run is not None:
            self._request_exposure_stop(f"Acquisition worker error: {type(exc).__name__}: {exc}")
        elif diagnostic is not None:
            self._fail_diagnostic(f"{type(exc).__name__}: {exc}")

    def _complete_pending_lifecycle_events(self) -> None:
        if self._preinit_pending:
            with self._run_lock:
                run, handle = self._preinit_pending
                self._preinit_pending = False
                if getattr(self, "_ExperimentClient__preinit_handle", None) is handle:
                    if self._run is run and not run.finalizing:
                        self._on_did_preinit(b"Digitizer capture is armed.")
                    else:
                        handle.fail(b"Exposure stopped before digitizer preinitialization completed.")
                        self._ExperimentClient__preinit_handle = None
        if self._start_pending:
            self._start_pending = False
            self._on_did_start(b"EUV acquisition is receiving pulse reports.")

    def _process_recovery_requests(self) -> None:
        try:
            handle = self._recovery_requests.get_nowait()
        except queue.Empty:
            return
        self._recovery_active = True
        try:
            self._begin_control_request(handle)
            self._log("Attempting orphaned capture recovery.", event="orphan_recovery_started")
            result = self._recover_orphaned_capture_session(handle=handle)
            self._capture_command("status", {})
        except Exception as exc:
            self._log(f"Orphaned capture recovery failed: {exc}", level="ERROR")
            handle.fail(f"Orphaned capture recovery failed: {exc}".encode("utf-8"))
        else:
            self._log(result, level="INFO")
            handle.ret(result.encode("utf-8"))
        finally:
            self._recovery_active = False

    def _process_control_requests(self) -> None:
        try:
            request = self._control_requests.get_nowait()
        except queue.Empty:
            return
        deferred = False
        try:
            self._begin_control_request(request.handle)
            if request.action == "intensity":
                result = self._intensity_command(request.payload, request.handle)
                deferred = result is None
            elif request.action == "diagnostic_start":
                result = self._start_diagnostic(
                    request.payload["mode"],
                    request.handle,
                    calibration_binding=request.payload["calibration_binding"],
                )
                deferred = result is None
            elif request.action == "diagnostic_flush":
                result = self._flush_diagnostic()
            elif request.action == "diagnostic_stop":
                result = self._resume_diagnostic_stop("Operator stopped the acquisition diagnostic.")
                if result is None:
                    with self._run_lock:
                        self._require_diagnostic().completion_handles.append(request.handle)
                    deferred = True
            elif request.action == "simulator_set":
                result = self._set_simulator_control(request.payload, handle=request.handle)
            elif request.action == "simulator_restore":
                result = self._restore_simulator_controls(handle=request.handle)
            else:
                raise RuntimeError(f"Unknown acquisition control request {request.action!r}.")
        except Exception as exc:
            if request.action == "diagnostic_start":
                with self._run_lock:
                    self._diagnostic_start_pending = False
            self._log(
                f"Acquisition control request {request.action} failed: {type(exc).__name__}: {exc}",
                level="ERROR",
                event="acquisition_control_failed",
                action=request.action,
            )
            request.handle.fail(str(exc).encode("utf-8", errors="replace"))
        else:
            if not deferred:
                request.handle.ret(result)

    def _start_diagnostic(
        self,
        mode: str,
        handle,
        *,
        calibration_binding: SourceCalibrationBinding | None = None,
        recording_run_id: uuid.UUID | None = None,
    ) -> bytes | None:
        if mode not in {"continuous", "one_shot"}:
            raise ValueError(f"Unknown acquisition diagnostic mode {mode!r}.")
        with self._run_lock:
            if self._run is not None or self._diagnostic is not None:
                raise RuntimeError("Acquisition is no longer idle.")
            if not self._diagnostic_start_pending:
                raise RuntimeError("Acquisition diagnostic start was not reserved.")
        self._ensure_capture_client(force=True)
        status = self._capture_command("status", {})
        self._require_board_capabilities(
            status,
            "capture_purpose",
            "purge_snapshot",
            "discard_diagnostic_session",
        )
        calibration = None
        if calibration_binding is not None:
            configured_source = getattr(self, "_source_key", DEFAULT_CAPTURE_SOURCE)
            if calibration_binding.source_key != configured_source:
                raise ValueError(
                    "Diagnostic calibration belongs to "
                    f"{calibration_binding.source_kind}/{calibration_binding.source_id}, not configured source "
                    f"{configured_source.source_kind}/{configured_source.source_id}."
                )
            repository = CalibrationRepository(self._data_path)
            try:
                calibration = repository.get(
                    calibration_binding.profile_id,
                    calibration_binding.revision,
                )
            finally:
                repository.close()
            if calibration is None:
                raise ValueError(
                    f"Diagnostic calibration {calibration_binding.profile_id} "
                    f"revision {calibration_binding.revision} was not found."
                )
        accumulator = (
            None
            if calibration is None
            else LiveDoseAccumulator(calibration, allow_sequence_gaps=True)
        )
        raw_session = status.get("session")
        if raw_session is not None:
            retained = CaptureSessionManifest.from_dict(raw_session)
            if retained.purpose is not CapturePurpose.DIAGNOSTIC:
                raise RuntimeError(
                    f"The digitizer retains {retained.purpose.value} session {retained.session_id}; "
                    "diagnostics cannot clean or replace it."
                )
            self._check_control_request(handle)
            self._discard_retained_diagnostic(retained, capture_active=bool(status.get("capture_active")))

        session_id = uuid.uuid4()
        recording = None
        if recording_run_id is not None:
            from chamber_ctl.data.langmuir_intensity import LangmuirIntensityRecorder
            recording = LangmuirIntensityRecorder(self._data_path, recording_run_id, session_id,
                self._source_key, calibration)
        started_monotonic = time.monotonic()
        try:
            self._check_control_request(handle)
            result = self._capture_command(
                "start_capture",
                {"session_id": str(session_id), "purpose":
                 (CapturePurpose.EXPERIMENT if recording is not None else CapturePurpose.DIAGNOSTIC).value},
            )
        except Exception as exc:
            self._retain_uncertain_diagnostic_start(
                session_id,
                mode,
                status,
                started_monotonic,
                f"Diagnostic start outcome is unknown after {type(exc).__name__}: {exc}",
                accumulator=accumulator,
                recording=recording,
            )
            raise
        try:
            self._check_control_request(handle)
            session = self._diagnostic_session_from_status(result, expected_session_id=session_id,
                purpose=CapturePurpose.EXPERIMENT if recording is not None else CapturePurpose.DIAGNOSTIC)
            if calibration_binding is not None and calibration_binding.source_key != SourceKey(
                session.source_kind,
                session.source_id,
            ):
                raise ValueError("Diagnostic capture source does not match its calibration binding.")
        except Exception as exc:
            self._retain_uncertain_diagnostic_start(
                session_id,
                mode,
                status,
                started_monotonic,
                f"Diagnostic start response could not be verified: {type(exc).__name__}: {exc}",
                accumulator=accumulator,
                recording=recording,
            )
            raise
        diagnostic = _DiagnosticCapture(
            session_id=session_id,
            mode=mode,
            source_kind=session.source_kind,
            source_id=session.source_id,
            # Source startup must not consume the first-pulse waiting period.
            started_monotonic=time.monotonic(),
            accumulator=accumulator,
            recording=recording,
        )
        diagnostic.cadence.reset(session_id)
        self._refresh_cadence_rate(diagnostic=diagnostic)
        if mode == "one_shot":
            diagnostic.completion_handles.append(handle)
        with self._run_lock:
            self._diagnostic = diagnostic
            self._diagnostic_start_pending = False
        self._log(
            f"Started {mode.replace('_', '-')} acquisition diagnostic {session_id}.",
            event="acquisition_diagnostic_started",
            session_id=str(session_id),
            mode=mode,
            source_kind=session.source_kind,
            source_id=session.source_id,
        )
        if mode == "one_shot":
            handle.feedback(b"Waiting for the first diagnostic pulse.")
            return None
        return f"Started continuous acquisition diagnostic {session_id}.".encode("utf-8")

    def _retain_uncertain_diagnostic_start(
        self,
        session_id: uuid.UUID,
        mode: str,
        status: dict,
        started_monotonic: float,
        detail: str,
        *,
        accumulator: LiveDoseAccumulator | None = None,
        recording=None,
    ) -> None:
        diagnostic = _DiagnosticCapture(
            session_id=session_id,
            mode=mode,
            source_kind=str(status.get("source_kind") or "unknown"),
            source_id=str(status.get("source_id") or "unknown"),
            started_monotonic=started_monotonic,
            accumulator=accumulator,
            recording=recording,
            state="error",
            terminal_error=detail,
        )
        diagnostic.cadence.reset(session_id)
        self._refresh_cadence_rate(diagnostic=diagnostic)
        with self._run_lock:
            self._diagnostic = diagnostic
            self._diagnostic_start_pending = False
            self._diagnostic_error = detail
        self._log(
            detail,
            level="ERROR",
            event="acquisition_diagnostic_start_uncertain",
            session_id=str(session_id),
            mode=mode,
        )

    def _flush_diagnostic(self) -> bytes:
        with self._run_lock:
            diagnostic = self._require_diagnostic()
            if diagnostic.mode != "continuous" or diagnostic.state != "running":
                raise RuntimeError("A continuous acquisition diagnostic is not running.")
        result = self._capture_command("flush_snapshot", {})
        self._queue_diagnostic_snapshots_from_status(result)
        self._import_pending_diagnostic_snapshots()
        with self._run_lock:
            snapshot_count = len(self._require_diagnostic().processed_snapshot_ids)
        return f"Flushed diagnostic; {snapshot_count} snapshot(s) transferred.".encode("utf-8")

    def _stop_diagnostic(self, reason: str) -> None:
        with self._run_lock:
            diagnostic = self._require_diagnostic()
            if diagnostic.stop_sent:
                return
        try:
            result = self._capture_command("stop_capture", {"reason": reason})
        except Exception as exc:
            self._fail_diagnostic(
                f"Diagnostic stop outcome is unknown after {type(exc).__name__}: {exc}"
            )
            raise
        with self._run_lock:
            diagnostic = self._require_diagnostic()
            diagnostic.stop_sent = True
            diagnostic.stop_reason = reason
            diagnostic.state = "finalizing"
        self._queue_diagnostic_snapshots_from_status(result)

    def _resume_diagnostic_stop(self, reason: str) -> bytes | None:
        with self._run_lock:
            diagnostic = self._require_diagnostic()
            failed = diagnostic.state == "error"
            session_id = diagnostic.session_id
        if not failed:
            self._stop_diagnostic(reason)
            return None
        self._ensure_capture_client(force=True)
        status = self._capture_command("status", {})
        if status.get("session") is None:
            with self._run_lock:
                diagnostic = self._require_diagnostic()
                if diagnostic.session_id != session_id:
                    raise RuntimeError("Active diagnostic changed while its stop was being reconciled.")
                if diagnostic.recording is None:
                    self._diagnostic = None
            if diagnostic.recording is not None:
                self._complete_diagnostic()
            return b"Cleared failed diagnostic state; the digitizer has no retained session."
        session = self._diagnostic_session_from_status(status, expected_session_id=session_id)
        if status.get("capture_active") or session.state is CaptureSessionState.ACTIVE:
            status = self._capture_command("stop_capture", {"reason": reason})
            session = self._diagnostic_session_from_status(status, expected_session_id=session_id)
        with self._run_lock:
            diagnostic = self._require_diagnostic()
            diagnostic.stop_sent = True
            diagnostic.stop_reason = reason
            diagnostic.state = "finalizing"
            self._merge_diagnostic_snapshots(diagnostic, session.snapshots)
            return None

    def _advance_diagnostic(self) -> None:
        with self._run_lock:
            diagnostic = self._diagnostic
            if diagnostic is None:
                return
            if diagnostic.state == "error":
                should_reconcile_stop = (
                    not diagnostic.stop_sent
                    and self._capture_client is not None
                    and time.monotonic() >= diagnostic.next_cleanup_attempt_monotonic
                )
                if should_reconcile_stop:
                    diagnostic.next_cleanup_attempt_monotonic = (
                        time.monotonic() + self.CAPTURE_RECONNECT_DELAY_SECONDS
                    )
            else:
                should_reconcile_stop = False
            should_stop = diagnostic.mode == "one_shot" and diagnostic.report_count >= 1 and not diagnostic.stop_sent
            timed_out = (
                diagnostic.mode == "one_shot"
                and diagnostic.report_count == 0
                and time.monotonic() - diagnostic.started_monotonic >= self.ONE_SHOT_TIMEOUT_SECONDS
                and not diagnostic.stop_sent
            )
            if timed_out:
                diagnostic.terminal_error = "Timed out waiting for the first diagnostic pulse."
        if diagnostic.state == "error":
            if should_reconcile_stop:
                self._reconcile_failed_diagnostic_stop()
            return
        if should_stop:
            self._stop_diagnostic("One-shot diagnostic captured its first pulse.")
        elif timed_out:
            self._stop_diagnostic("One-shot diagnostic timed out before receiving a pulse.")

        with self._run_lock:
            diagnostic = self._diagnostic
            if diagnostic is None or diagnostic.state != "finalizing":
                return
        listing = self._capture_command("list_snapshots", {})
        snapshots = tuple(StoredSnapshot.from_dict(value) for value in listing.get("snapshots", []))
        with self._run_lock:
            diagnostic = self._require_diagnostic()
            self._merge_diagnostic_snapshots(diagnostic, snapshots)
        self._import_pending_diagnostic_snapshots()
        with self._run_lock:
            diagnostic = self._require_diagnostic()
            if diagnostic.pending_snapshots:
                return
            if any(snapshot.manifest.snapshot_id not in diagnostic.processed_snapshot_ids for snapshot in snapshots):
                return
            session_id = diagnostic.session_id
        if diagnostic.recording is not None:
            diagnostic.recording.finish(dict(self._intensity_status(diagnostic.recording.run_id),
                state="error" if diagnostic.terminal_error else "completed", artifacts_persisted=True))
            self._capture_command("release_snapshots", {})
        else:
            self._capture_command("discard_diagnostic_session", {"session_id": str(session_id)})
        self._complete_diagnostic()

    def _reconcile_failed_diagnostic_stop(self) -> None:
        with self._run_lock:
            diagnostic = self._require_diagnostic()
            session_id = diagnostic.session_id
        try:
            status = self._capture_command("status", {})
            if status.get("session") is None:
                with self._run_lock:
                    diagnostic = self._require_diagnostic()
                    if diagnostic.session_id == session_id and diagnostic.state == "error":
                        if diagnostic.recording is None:
                            self._diagnostic = None
                        else:
                            self._complete_diagnostic()
                self._log(
                    "Cleared failed diagnostic ownership because the digitizer has no retained session.",
                    level="WARNING",
                    event="acquisition_failed_diagnostic_absent",
                    session_id=str(session_id),
                )
                return
            session = self._diagnostic_session_from_status(status, expected_session_id=session_id)
            if status.get("capture_active") or session.state is CaptureSessionState.ACTIVE:
                stopped = self._capture_command(
                    "stop_capture",
                    {"reason": "Stopping capture after an acquisition diagnostic failure."},
                )
                session = self._diagnostic_session_from_status(stopped, expected_session_id=session_id)
        except Exception as exc:
            self._log(
                f"Could not stop failed diagnostic capture {session_id}: {type(exc).__name__}: {exc}",
                level="ERROR",
                event="acquisition_failed_diagnostic_stop_deferred",
                session_id=str(session_id),
            )
            return
        with self._run_lock:
            diagnostic = self._require_diagnostic()
            if diagnostic.session_id != session_id or diagnostic.state != "error":
                return
            diagnostic.stop_sent = True
            diagnostic.stop_reason = "Digitizer capture stopped after diagnostic failure."
            self._merge_diagnostic_snapshots(diagnostic, session.snapshots)
        self._log(
            "Stopped the digitizer capture after a diagnostic failure; artifacts await explicit cleanup.",
            level="WARNING",
            event="acquisition_failed_diagnostic_stopped",
            session_id=str(session_id),
        )

    def _queue_diagnostic_snapshots_from_status(self, status: dict) -> None:
        session = self._diagnostic_session_from_status(status)
        with self._run_lock:
            diagnostic = self._require_diagnostic()
            if session.session_id != diagnostic.session_id:
                raise RuntimeError("Digitizer status returned another diagnostic session.")
            self._merge_diagnostic_snapshots(diagnostic, session.snapshots)

    @staticmethod
    def _merge_diagnostic_snapshots(
        diagnostic: _DiagnosticCapture,
        snapshots: tuple[StoredSnapshot, ...],
    ) -> None:
        for stored_snapshot in snapshots:
            manifest = stored_snapshot.manifest
            if manifest.session_id != diagnostic.session_id:
                raise RuntimeError("Digitizer listed a snapshot from another diagnostic session.")
            if stored_snapshot.acknowledged:
                diagnostic.processed_snapshot_ids.add(manifest.snapshot_id)
                diagnostic.pending_snapshots.pop(manifest.snapshot_id, None)
            elif manifest.snapshot_id not in diagnostic.processed_snapshot_ids:
                diagnostic.pending_snapshots[manifest.snapshot_id] = manifest
                diagnostic.cadence.mark_snapshot_boundary(manifest.final_sequence)

    def _import_pending_diagnostic_snapshots(self) -> None:
        with self._run_lock:
            diagnostic = self._require_diagnostic()
            manifests = tuple(diagnostic.pending_snapshots.values())
        for manifest in manifests:
            self._import_diagnostic_snapshot(manifest)

    def _import_diagnostic_snapshot(self, manifest) -> None:
        with self._run_lock:
            diagnostic = self._require_diagnostic()
            if manifest.session_id != diagnostic.session_id:
                raise RuntimeError("Diagnostic snapshot belongs to another session.")
            if manifest.snapshot_id in diagnostic.processed_snapshot_ids:
                diagnostic.pending_snapshots.pop(manifest.snapshot_id, None)
                return
        importer = self._artifact_importer
        if diagnostic.recording is not None:
            if importer is None:
                raise RuntimeError("Intensity artifact transfer is unavailable.")
            path = importer.import_snapshot(diagnostic.recording.entry, manifest,
                before_ack=diagnostic.recording.flush)
            path.unlink(missing_ok=True)
            diagnostic.processed_snapshot_ids.add(manifest.snapshot_id)
            diagnostic.pending_snapshots.pop(manifest.snapshot_id, None)
            return
        publisher = self._preview_publisher
        if importer is None or publisher is None:
            raise RuntimeError("Diagnostic artifact transfer or preview publication is unavailable.")
        local_path = None
        expected_path = None if self._temporary_directory is None else self._temporary_directory / manifest.filename
        try:
            local_path = importer.fetch_verified_snapshot(manifest)
            preview = build_acquisition_preview(local_path, manifest, context="diagnostic")
            publisher.value = preview.encode()
            importer.acknowledge_snapshot(manifest)
            self._capture_command("purge_snapshot", {"snapshot_id": str(manifest.snapshot_id)})
        finally:
            if local_path is not None:
                local_path.unlink(missing_ok=True)
            if expected_path is not None:
                expected_path.unlink(missing_ok=True)
        with self._run_lock:
            diagnostic = self._require_diagnostic()
            diagnostic.processed_snapshot_ids.add(manifest.snapshot_id)
            diagnostic.pending_snapshots.pop(manifest.snapshot_id, None)
        self._log(
            "Published and purged diagnostic acquisition snapshot.",
            event="acquisition_diagnostic_snapshot_completed",
            session_id=str(manifest.session_id),
            snapshot_id=str(manifest.snapshot_id),
        )

    def _discard_retained_diagnostic(
        self,
        session: CaptureSessionManifest,
        *,
        capture_active: bool,
    ) -> None:
        if session.purpose is not CapturePurpose.DIAGNOSTIC:
            raise RuntimeError("Refusing to automatically discard a non-diagnostic capture session.")
        if capture_active or session.state is CaptureSessionState.ACTIVE:
            stopped = self._capture_command(
                "stop_capture",
                {"reason": "Cleaning a retained diagnostic session before a new operation."},
            )
            session = self._diagnostic_session_from_status(stopped, expected_session_id=session.session_id)
        self._capture_command("discard_diagnostic_session", {"session_id": str(session.session_id)})
        capture_client = self._capture_client
        if capture_client is not None:
            self._drain_capture_events(capture_client)
        self._log(
            "Discarded a retained diagnostic capture session.",
            event="acquisition_stale_diagnostic_discarded",
            session_id=str(session.session_id),
        )

    @staticmethod
    def _require_board_capabilities(status: dict, *required: str) -> None:
        capabilities = status.get("capabilities") if isinstance(status, dict) else None
        missing = [name for name in required if not isinstance(capabilities, dict) or capabilities.get(name) is not True]
        if missing:
            raise RuntimeError(
                "Digitizer service does not advertise required capabilities: " + ", ".join(missing) + "."
            )

    def _diagnostic_session_from_status(
        self,
        status: dict,
        *,
        expected_session_id: uuid.UUID | None = None,
        purpose: CapturePurpose | None = None,
    ) -> CaptureSessionManifest:
        raw_session = status.get("session") if isinstance(status, dict) else None
        if raw_session is None:
            raise RuntimeError("Digitizer status does not contain the diagnostic capture session.")
        session = CaptureSessionManifest.from_dict(raw_session)
        if purpose is None:
            active = getattr(self, "_diagnostic", None)
            purpose = CapturePurpose.EXPERIMENT if active is not None and active.recording is not None else CapturePurpose.DIAGNOSTIC
        if session.purpose is not purpose:
            raise RuntimeError("Digitizer status contains a non-diagnostic capture session.")
        if expected_session_id is not None and session.session_id != expected_session_id:
            raise RuntimeError("Digitizer status returned the wrong diagnostic session.")
        return session

    def _complete_diagnostic(self) -> None:
        with self._run_lock:
            diagnostic = self._require_diagnostic()
            snapshot_count = len(diagnostic.processed_snapshot_ids)
            diagnostic.cadence.set_expected_rate(None)
            self._last_cadence_payload = diagnostic.cadence.snapshot().encode(context="diagnostic")
            self._last_diagnostic_summary = {
                "mode": diagnostic.mode,
                "report_count": diagnostic.report_count,
                "snapshot_count": snapshot_count,
            }
            if diagnostic.recording is None:
                self._diagnostic = None
            self._diagnostic_error = diagnostic.terminal_error
        if diagnostic.recording is not None:
            summary = dict(run_id=str(diagnostic.recording.run_id), session_id=str(diagnostic.session_id),
                state="error" if diagnostic.terminal_error else "completed", error=diagnostic.terminal_error,
                source_kind=diagnostic.source_kind, source_id=diagnostic.source_id,
                report_count=diagnostic.report_count, snapshot_count=snapshot_count,
                calibrated=diagnostic.recording.calibration is not None, cleanup_confirmed=True)
            self._last_intensity_summary = summary
            diagnostic.recording.finish(summary)
            diagnostic.recording.close()
            self._diagnostic = None
            for handle in diagnostic.completion_handles:
                handle.ret(json.dumps(summary, allow_nan=False).encode())
            self._log("Langmuir EUV intensity capture persisted.", event="langmuir_intensity_completed", **summary)
            return
        if diagnostic.terminal_error is None:
            message = (
                f"Completed {diagnostic.mode.replace('_', '-')} acquisition diagnostic "
                f"{diagnostic.session_id} with {diagnostic.report_count} pulse report(s) and "
                f"{snapshot_count} transferred snapshot(s)."
            )
            for handle in diagnostic.completion_handles:
                handle.ret(message.encode("utf-8"))
            level = "INFO"
        else:
            message = diagnostic.terminal_error
            for handle in diagnostic.completion_handles:
                handle.fail(message.encode("utf-8", errors="replace"))
            level = "ERROR"
        self._log(
            message,
            level=level,
            event="acquisition_diagnostic_completed",
            session_id=str(diagnostic.session_id),
            mode=diagnostic.mode,
            report_count=diagnostic.report_count,
        )

    def _fail_diagnostic(self, detail: str) -> None:
        with self._run_lock:
            diagnostic = self._diagnostic
            if diagnostic is None:
                return
            diagnostic.state = "error"
            diagnostic.terminal_error = detail
            diagnostic.cadence.set_expected_rate(None)
            diagnostic.next_cleanup_attempt_monotonic = 0.0
            handles = tuple(diagnostic.completion_handles)
            diagnostic.completion_handles.clear()
            self._diagnostic_error = detail
        for handle in handles:
            handle.fail(detail.encode("utf-8", errors="replace"))
        self._log(
            f"Acquisition diagnostic failed: {detail}",
            level="ERROR",
            event="acquisition_diagnostic_failed",
            session_id=str(diagnostic.session_id),
        )

    def _set_simulator_control(self, payload: dict, *, handle=None) -> bytes:
        status = self._capture_command("status", {})
        self._require_board_capabilities(status, "simulator_controls")
        self._check_control_request(handle)
        result = self._capture_command("set_simulator_control", payload)
        return json.dumps(result["simulator"], allow_nan=False, separators=(",", ":")).encode("utf-8")

    def _restore_simulator_controls(self, *, handle=None) -> bytes:
        status = self._capture_command("status", {})
        self._require_board_capabilities(status, "simulator_controls")
        self._check_control_request(handle)
        result = self._capture_command("restore_simulator_controls", {})
        return json.dumps(result["simulator"], allow_nan=False, separators=(",", ":")).encode("utf-8")

    def _require_diagnostic(self) -> _DiagnosticCapture:
        if self._diagnostic is None:
            raise RuntimeError("No acquisition diagnostic is active.")
        return self._diagnostic

    def _consume_capture_events(self) -> None:
        capture_client = self._capture_client
        if capture_client is None:
            return
        with self._run_lock:
            run = self._run
            diagnostic = self._diagnostic
            if run is None and diagnostic is None:
                self._drain_capture_events(capture_client)
                return
        if run is None:
            if diagnostic.state == "error":
                return
            self._consume_diagnostic_events(capture_client)
            return
        while True:
            try:
                report_data = capture_client.get_report(timeout=0)
            except queue.Empty:
                break
            try:
                self._ingest_report(PulseReport.from_dict(report_data))
            except (ValueError, PulseSequenceGap) as exc:
                self._request_exposure_stop(f"Digitizer pulse-report error: {exc}")
        while True:
            try:
                manifest = capture_client.get_snapshot(timeout=0)
            except queue.Empty:
                break
            try:
                with self._run_lock:
                    run = self._require_run()
                    if manifest.snapshot_id not in run.imported_snapshot_ids:
                        run.pending_snapshots[manifest.snapshot_id] = manifest
                        run.cadence.mark_snapshot_boundary(manifest.final_sequence)
            except Exception as exc:
                self._request_exposure_stop(str(exc))
        self._import_pending_snapshots()

    def _consume_diagnostic_events(self, capture_client: AcquisitionClient) -> None:
        while True:
            try:
                report = PulseReport.from_dict(capture_client.get_report(timeout=0))
            except queue.Empty:
                break
            self._ingest_diagnostic_report(report)
        while True:
            try:
                manifest = capture_client.get_snapshot(timeout=0)
            except queue.Empty:
                break
            with self._run_lock:
                diagnostic = self._require_diagnostic()
                if manifest.session_id != diagnostic.session_id:
                    raise RuntimeError("Diagnostic snapshot belongs to another capture session.")
                if manifest.snapshot_id not in diagnostic.processed_snapshot_ids:
                    diagnostic.pending_snapshots[manifest.snapshot_id] = manifest
                    diagnostic.cadence.mark_snapshot_boundary(manifest.final_sequence)
        while True:
            try:
                reason = capture_client.get_stop_reason(timeout=0)
            except queue.Empty:
                break
            with self._run_lock:
                diagnostic = self._require_diagnostic()
                if not diagnostic.stop_sent:
                    diagnostic.stop_sent = True
                    diagnostic.state = "finalizing"
                    diagnostic.stop_reason = reason
                    diagnostic.terminal_error = f"Digitizer stopped the diagnostic capture: {reason}"
        self._import_pending_diagnostic_snapshots()

    def _ingest_diagnostic_report(self, report: PulseReport) -> None:
        with self._run_lock:
            diagnostic = self._require_diagnostic()
            if report.session_id != diagnostic.session_id:
                raise RuntimeError("Diagnostic pulse report belongs to another capture session.")
            if diagnostic.last_sequence is not None and report.sequence <= diagnostic.last_sequence:
                raise RuntimeError("Diagnostic pulse reports are out of order.")
            update = None if diagnostic.accumulator is None else diagnostic.accumulator.ingest(report)
            if diagnostic.recording is not None:
                diagnostic.recording.append(report, update)
            diagnostic.cadence.ingest(
                observation_from_report(report),
                received_at_monotonic_ns=time.monotonic_ns(),
            )
            diagnostic.last_sequence = report.sequence
            diagnostic.report_count += 1
            diagnostic.last_pulse_monotonic = time.monotonic()

    @staticmethod
    def _drain_capture_events(capture_client: AcquisitionClient) -> None:
        for getter in (capture_client.get_report, capture_client.get_snapshot, capture_client.get_stop_reason):
            while True:
                try:
                    getter(timeout=0)
                except queue.Empty:
                    break

    def _ingest_report(self, report: PulseReport) -> None:
        with self._run_lock:
            run = self._require_run()
            if report.session_id != run.session_id:
                raise PulseSequenceGap("Pulse report session does not match the active exposure.")
            run.accumulator.set_transmitting(self._is_laser_transmitting())
            update = run.accumulator.ingest(report)
            if not update.accepted:
                return
            run.cadence.ingest(
                observation_from_report(report),
                received_at_monotonic_ns=time.monotonic_ns(),
            )
            run.last_sequence = report.sequence
            run.report_totals[report.sequence] = (
                update.accumulated_dose_mj_cm2,
                update.transmitting_runtime_seconds,
            )
            run.last_pulse_clipped = bool(report.analysis.quality & PulseQuality.CLIPPED)
            if run.last_pulse_clipped:
                run.clipped_pulse_count += 1
            run.last_pulse_monotonic = time.monotonic()
            if run.accumulator.running and run.target_dose is not None and update.accumulated_dose_mj_cm2 >= run.target_dose:
                self._request_exposure_stop(f"Target dose of {run.target_dose} mJ/cm2 reached.")
            if run.accumulator.running and run.target_time is not None and update.transmitting_runtime_seconds >= run.target_time:
                self._request_exposure_stop(f"Target time of {run.target_time} s reached.")

    def _import_pending_snapshots(self) -> None:
        with self._run_lock:
            run = self._run
            if run is None:
                return
            manifests = tuple(run.pending_snapshots.values())
        for manifest in manifests:
            with self._run_lock:
                run = self._require_run()
                if manifest.snapshot_id not in run.pending_snapshots:
                    continue
                if manifest.final_sequence not in run.report_totals:
                    continue
            try:
                self._import_snapshot(manifest)
                # Consume newly arrived pulse reports between snapshot imports.
                # A backlog of artifacts must not monopolize the dose worker.
                return
            except Exception as exc:
                with self._run_lock:
                    finalizing = self._run is not None and self._run.finalizing
                if finalizing:
                    raise RuntimeError(
                        f"Could not reconcile snapshot {manifest.snapshot_id} during exposure finalization: {exc}"
                    ) from exc
                self._request_exposure_stop(str(exc))

    def _import_snapshot(self, manifest) -> None:
        with self._run_lock:
            run = self._require_run()
            if manifest.snapshot_id in run.imported_snapshot_ids:
                run.pending_snapshots.pop(manifest.snapshot_id, None)
                return
            totals = run.report_totals.get(manifest.final_sequence)
            if totals is None:
                raise RuntimeError(f"Snapshot {manifest.snapshot_id} arrived before its final pulse report.")
            record = self._get_record(run.run_id)
            assert self._artifact_importer is not None
            timeline_point = CaptureTimelinePoint(
                snapshot_id=manifest.snapshot_id,
                final_sequence=manifest.final_sequence,
                cumulative_dose_mj_cm2=totals[0],
                cumulative_runtime_seconds=totals[1],
            )
            self._log("Importing verified digitizer snapshot.", event="snapshot_import_started", run_id=str(run.run_id), session_id=str(run.session_id), snapshot_id=str(manifest.snapshot_id), final_sequence=manifest.final_sequence)
            self._emit_diagnostic_event(
                run,
                "acquisition.artifact_import",
                {
                    "status": "started",
                    "snapshot_id": str(manifest.snapshot_id),
                    "final_sequence": manifest.final_sequence,
                },
            )
            temporary_paths: set[Path] = set()
            temporary_directory = getattr(self, "_temporary_directory", None)
            if temporary_directory is not None:
                temporary_paths.add(Path(temporary_directory) / manifest.filename)
            try:
                try:
                    path = self._artifact_importer.import_snapshot(
                        record,
                        manifest,
                        before_ack=lambda entry: append_capture_timeline_point(entry, timeline_point),
                        after_persist=lambda _entry, local_path: self._publish_experiment_preview(
                            temporary_paths,
                            local_path,
                            manifest,
                            run.run_id,
                        ),
                    )
                    temporary_paths.add(path)
                finally:
                    for temporary_path in temporary_paths:
                        temporary_path.unlink(missing_ok=True)
            except Exception as exc:
                self._emit_diagnostic_event(
                    run,
                    "acquisition.artifact_import",
                    {
                        "status": "failed",
                        "snapshot_id": str(manifest.snapshot_id),
                        "final_sequence": manifest.final_sequence,
                        "error": f"{type(exc).__name__}: {exc}",
                    },
                )
                raise
            run.imported_snapshot_ids.add(manifest.snapshot_id)
            self._log("Imported and acknowledged digitizer snapshot.", event="snapshot_import_completed", run_id=str(run.run_id), snapshot_id=str(manifest.snapshot_id))
            self._emit_diagnostic_event(
                run,
                "acquisition.artifact_import",
                {
                    "status": "completed",
                    "snapshot_id": str(manifest.snapshot_id),
                    "final_sequence": manifest.final_sequence,
                },
            )
            run.pending_snapshots.pop(manifest.snapshot_id, None)
            # Every pulse total in this persisted snapshot is now recoverable
            # from the artifact and its cumulative timeline point.
            for sequence in range(manifest.first_sequence, manifest.final_sequence + 1):
                run.report_totals.pop(sequence, None)
            if self._segment_publisher is not None:
                self._segment_publisher.value = segment_bytes.encode([run.run_id.bytes, manifest.snapshot_id.bytes])

    def _publish_experiment_preview(
        self,
        temporary_paths: set[Path],
        local_path: Path,
        manifest,
        run_id: uuid.UUID,
    ) -> None:
        temporary_paths.add(local_path)
        publisher = getattr(self, "_preview_publisher", None)
        if publisher is None:
            return
        try:
            preview = build_acquisition_preview(local_path, manifest, context="experiment", run_id=run_id)
            publisher.value = preview.encode()
        except Exception as exc:
            self._log(
                f"Could not publish acquisition preview for snapshot {manifest.snapshot_id}: "
                f"{type(exc).__name__}: {exc}",
                level="WARNING",
                event="acquisition_preview_failed",
                run_id=str(run_id),
                snapshot_id=str(manifest.snapshot_id),
            )

    def _advance_finalization(self) -> None:
        with self._run_lock:
            run = self._run
            capture_client = self._capture_client
            if run is None or not run.finalizing:
                return
            self._keep_stop_event_alive(run)
            if time.monotonic() - run.stop_requested_monotonic < self.STOP_ACK_DELAY_SECONDS:
                return
            if run.session_id is None:
                self._complete_stop_without_capture(run)
                return
            if capture_client is None:
                self._defer_finalization(run, "The digitizer connection is unavailable; its spool was retained for recovery.")
                return
            quiet = run.last_pulse_monotonic is None or time.monotonic() - run.last_pulse_monotonic >= self.STOP_QUIET_SECONDS
            should_stop_capture = (not self._is_laser_transmitting() and quiet) or time.monotonic() >= run.stop_deadline_monotonic
            try:
                if not run.stop_capture_sent and should_stop_capture:
                    self._set_finalization_status(run, "stopping capture", "Requesting the digitizer stop and final snapshot flush.")
                    self._capture_command("stop_capture", {"reason": "Exposure stop drain complete."})
                    run.stop_capture_sent = True
                if not run.stop_capture_sent:
                    return
                listing = self._capture_command("list_snapshots", {})
                stored = tuple(StoredSnapshot.from_dict(value) for value in listing["snapshots"])
                for snapshot in stored:
                    if snapshot.manifest.snapshot_id not in run.imported_snapshot_ids:
                        run.pending_snapshots[snapshot.manifest.snapshot_id] = snapshot.manifest
                        run.cadence.mark_snapshot_boundary(snapshot.manifest.final_sequence)
                if run.pending_snapshots:
                    self._set_finalization_status(
                        run,
                        "waiting for pulse reports",
                        f"Waiting to reconcile {len(run.pending_snapshots)} snapshot(s).",
                    )
                    self._import_pending_snapshots()
                    return
                if len(run.imported_snapshot_ids) != len(stored):
                    self._set_finalization_status(run, "reconciling snapshots", "Waiting for transferred artifacts to become available.")
                    return
                self._set_finalization_status(run, "preparing dose analysis", "Recalculating the final dose analysis before exposure finalization.")
                self._raise_timing_observation_fault(run)
                timing_stream_delivered = self._close_timing_event_stream(run, outcome="STOPPED")
                record = self._get_record(run.run_id)
                self._emit_diagnostic_event(
                    run,
                    "acquisition.analysis",
                    {"status": "started", "stage": "calculation"},
                )
                try:
                    result = analyze_experiment_entry(
                        run.run_id,
                        record.get_record(),
                        runtime_seconds=run.accumulator.transmitting_runtime_seconds,
                    )
                except Exception as exc:
                    self._emit_diagnostic_event(
                        run,
                        "acquisition.analysis",
                        {
                            "status": "failed",
                            "stage": "calculation",
                            "error": f"{type(exc).__name__}: {exc}",
                        },
                    )
                    raise
                self._emit_diagnostic_event(
                    run,
                    "acquisition.analysis",
                    {
                        "status": "completed",
                        "stage": "calculation",
                        "dose_mj_cm2": result.total_dose_mj_cm2,
                        "runtime_seconds": result.runtime_seconds,
                    },
                )
                self._set_finalization_status(run, "promoting dose analysis", "Writing final dose and runtime tags.")
                self._raise_timing_observation_fault(run)
                self._promote_final_analysis(run, result)
            except Exception as exc:
                self._defer_finalization(run, f"{type(exc).__name__}: {exc}")
                return
            run.finalizing = False
            run.release_pending = True
            self._emit_diagnostic_event(
                run,
                "acquisition.stream_close",
                {
                    "stream_name": "acquisition.timing",
                    "status": "delivered" if timing_stream_delivered else "delivery_deferred",
                },
            )
            if timing_stream_delivered:
                self._ensure_persisted_exposure_graph(run.run_id, record.get_record(), context="final dose promotion")
            self._on_did_stop(b"EUV pulse reports and snapshots reconciled; final dose tags were promoted.")

    def _complete_stop_without_capture(self, run: _AcquisitionRun) -> None:
        message = f"Discarding preinit-only acquisition state for rejected run {run.run_id}."
        print(f"[EUV Acquisition] {message}", flush=True)
        self._log(
            message,
            level="INFO",
            event="acquisition_rejected_before_capture",
        )
        self._run = None
        self._on_did_stop(b"EUV acquisition cleared a rejected start before capture opened.")

    def _defer_finalization(self, run: _AcquisitionRun, detail: str) -> None:
        self._deferred_finalization_detail = detail
        print(
            f"[EUV Acquisition] Finalization deferred for run {run.run_id}: {detail}. "
            "Digitizer artifacts were retained for explicit recovery.",
            flush=True,
        )
        self._log(
            f"Deferring acquisition finalization for run {run.run_id}: {detail}",
            level="ERROR",
            event="acquisition_finalization_deferred",
        )
        if run.session_id is not None and self._capture_client is not None:
            try:
                status = self._capture_command("status", {})
                if status.get("capture_active"):
                    self._capture_command(
                        "stop_capture",
                        {"reason": "Exposure finalization deferred; retaining artifacts for recovery."},
                    )
            except Exception as stop_exc:
                self._log(
                    f"Could not stop digitizer capture before deferred recovery: {type(stop_exc).__name__}: {stop_exc}",
                    level="ERROR",
                    event="acquisition_deferred_stop_failed",
                    run_id=str(run.run_id),
                )
        self._run = None
        try:
            self._close_timing_event_stream(run, outcome="ABORTED")
        except Exception as close_exc:
            self._log(
                f"Timing stream cleanup failed after {detail}: {type(close_exc).__name__}: {close_exc}",
                level="ERROR", event="acquisition_deferred_timing_close_failed", run_id=str(run.run_id),
            )
        self._emit_diagnostic_event(
            run,
            "acquisition.finalization",
            {"phase": "deferred", "detail": detail},
        )
        try:
            self._close_diagnostic_event_stream(run, outcome="ABORTED")
        except Exception as close_exc:
            self._log(
                f"Diagnostic stream cleanup failed after {detail}: {type(close_exc).__name__}: {close_exc}",
                level="ERROR", event="acquisition_deferred_diagnostic_close_failed", run_id=str(run.run_id),
            )
        self._on_did_stop(
            b"Acquisition finalization deferred; digitizer artifacts remain retained for explicit recovery."
        )

    def _set_finalization_status(self, run: _AcquisitionRun, phase: str, detail: str) -> None:
        if run.finalization_phase == phase and run.finalization_detail == detail:
            return
        run.finalization_phase = phase
        run.finalization_detail = detail
        print(f"[EUV Acquisition] Finalizing run {run.run_id}: {phase}: {detail}", flush=True)
        self._log(
            f"Finalizing acquisition run {run.run_id}: {phase}: {detail}",
            level="INFO",
            event="acquisition_finalization_progress",
        )
        self._emit_diagnostic_event(
            run,
            "acquisition.finalization",
            {"phase": phase, "detail": detail},
        )

    def _keep_stop_event_alive(self, run: _AcquisitionRun) -> None:
        now = time.monotonic()
        if now - self._last_stop_feedback_monotonic < self.STOP_FEEDBACK_INTERVAL_SECONDS:
            return
        phase = run.finalization_phase or "finalizing"
        detail = run.finalization_detail or "Reconciling digitizer capture artifacts."
        message = f"EUV acquisition {phase}: {detail}".encode("utf-8", errors="replace")
        self._on_stop_feedback(message)
        self._last_stop_feedback_monotonic = now
        self._log(
            "Renewed exposure stop event while acquisition finalization is active.",
            level="DEBUG",
            event="acquisition_stop_feedback",
            run_id=str(run.run_id),
            phase=phase,
        )

    def _release_after_stopped(self) -> None:
        with self._run_lock:
            run = self._run
            if run is None or not run.release_pending:
                return
            try:
                self._set_finalization_status(run, "releasing spool", "Releasing acknowledged digitizer artifacts after exposure stop.")
                self._capture_command("release_snapshots", {})
            except Exception as exc:
                detail = f"{type(exc).__name__}: {exc}"
                self._deferred_finalization_detail = detail
                self._log(
                    f"Final dose promotion or spool release failed for run {run.run_id}: {detail}; explicit recovery is required.",
                    level="ERROR",
                    event="capture_release_failed",
                    run_id=str(run.run_id),
                )
                self._emit_diagnostic_event(
                    run,
                    "acquisition.spool_release",
                    {"status": "failed", "error": detail},
                )
                self._close_diagnostic_event_stream(run, outcome="ABORTED")
                self._run = None
                return
            self._log("Released digitizer spool after stopped exposure.", event="capture_release_completed", run_id=str(run.run_id))
            self._emit_diagnostic_event(
                run,
                "acquisition.spool_release",
                {"status": "completed"},
            )
            self._close_diagnostic_event_stream(run, outcome="STOPPED")
            self._last_cadence_payload = run.cadence.snapshot().encode(context="exposure", run_id=run.run_id)
            self._last_run_id = run.run_id
            self._run = None

    def _promote_final_analysis(self, run: _AcquisitionRun, result: DoseAnalysisResult) -> None:
        record = self._get_record(run.run_id)
        revision = DoseAnalysisRevision(uuid.uuid4(), time.time(), result)
        entry = record.get_record()
        source_key = getattr(self, "_source_key", DEFAULT_CAPTURE_SOURCE)
        self._emit_diagnostic_event(
            run,
            "acquisition.analysis",
            {
                "status": "started",
                "stage": "persistence",
                "analysis_id": str(revision.analysis_id),
            },
        )
        try:
            _filename, promote = write_capture_analysis_revision(
                entry,
                revision,
                source_key,
                primary_source=run.primary_source,
            )
        except Exception as exc:
            self._emit_diagnostic_event(
                run,
                "acquisition.analysis",
                {
                    "status": "failed",
                    "stage": "persistence",
                    "analysis_id": str(revision.analysis_id),
                    "error": f"{type(exc).__name__}: {exc}",
                },
            )
            raise
        self._log(
            (
                "Promoted final acquisition dose analysis to exposure tags."
                if promote
                else "Persisted non-primary acquisition analysis and authoritative runtime."
            ),
            event="dose_analysis_promoted" if promote else "dose_analysis_persisted",
            run_id=str(run.run_id),
            dose_mj_cm2=result.total_dose_mj_cm2,
            runtime_seconds=result.runtime_seconds,
        )
        self._emit_diagnostic_event(
            run,
            "acquisition.analysis",
            {
                "status": "completed",
                "stage": "persistence",
                "analysis_id": str(revision.analysis_id),
                "promoted": promote,
                "dose_mj_cm2": result.total_dose_mj_cm2,
                "runtime_seconds": result.runtime_seconds,
            },
        )

    def _report_receipt(self, session_id: uuid.UUID | None, now: float):
        capture_client = self._capture_client
        getter = getattr(capture_client, "get_report_activity", None)
        activity = None if session_id is None or getter is None else getter(session_id)
        if activity is None or activity.session_id != session_id:
            return None, None
        return activity, max(0.0, now - activity.received_at_monotonic)

    def _publish_cached_health(self) -> None:
        context = getattr(self, "_last_health_context", None)
        if context is None:
            self._publish_health_payload(self._last_health_payload)
            return
        if ((self._run is not context.capture and self._diagnostic is not context.capture)
                or context.capture.session_id != context.session_id):
            # A replaced capture cannot renew the old observation while the
            # importer owns the state lock.
            self._publish_health_payload(AcquisitionHealth(False, None, None, None, False, False, False).encode())
            return
        now = time.monotonic()
        activity, receipt_age = self._report_receipt(context.session_id, now)
        health = context.health
        self._publish_health_payload(AcquisitionHealth(
            capture_active=health.capture_active,
            session_id=health.session_id,
            last_sequence=health.last_sequence if activity is None else activity.sequence,
            last_pulse_age_seconds=receipt_age,
            pulse_loss=False,
            recovery_ready=False,
            resume_authorized=False,
        ).encode())

    def _publish_values(self) -> None:
        if time.monotonic() - self._last_publish < self.STATUS_UPDATE_SECONDS:
            return
        self._last_publish = time.monotonic()
        if not self._run_lock.acquire(blocking=False):
            self._publish_cached_health()
            return
        try:
            run = self._run
            health_context = None
            diagnostic = self._diagnostic
            board_status = dict(self._board_status)
            capabilities = board_status.get("capabilities")
            simulator = board_status.get("simulator")
            pipeline_metrics = board_status.get("pipeline_metrics")
            if run is None and diagnostic is None:
                dose = 0.0
                runtime = 0.0
                dose_rate = None
                dose_rate_window_seconds = 0.5
                status = {
                    "state": "recovery_required" if self._deferred_finalization_detail is not None else "idle",
                    "run_id": None,
                    "last_run_id": None if getattr(self, "_last_run_id", None) is None else str(self._last_run_id),
                    "capture_connected": self._capture_client is not None,
                    "source_kind": board_status.get("source_kind"),
                    "source_id": board_status.get("source_id"),
                    "capabilities": capabilities,
                    "simulator": simulator,
                    "pipeline_metrics": pipeline_metrics,
                    "last_sequence": None,
                    "clipped_pulse_count": 0,
                    "last_pulse_clipped": False,
                    "last_pulse_age_seconds": None,
                    "pulse_loss": False,
                    "recovery_ready": False,
                    "resume_authorized": False,
                    "release_pending": False,
                    "finalization_phase": None,
                    "finalization_detail": self._deferred_finalization_detail,
                    "diagnostic_error": self._diagnostic_error,
                    "last_diagnostic": self._last_diagnostic_summary,
                }
            elif run is not None:
                self._refresh_cadence_rate(run=run)
                dose = run.accumulator.accumulated_dose_mj_cm2
                runtime = run.accumulator.transmitting_runtime_seconds
                pulse_age = None if run.last_pulse_monotonic is None else time.monotonic() - run.last_pulse_monotonic
                dose_rate = (
                    run.accumulator.dose_rate_mj_cm2_s
                    if pulse_age is not None
                    and pulse_age <= run.accumulator.dose_rate_window_ns / 1e9
                    else None
                )
                dose_rate_window_seconds = run.accumulator.dose_rate_window_ns / 1e9
                activity, receipt_age = self._report_receipt(run.session_id, time.monotonic())
                status = {
                    "state": "finalizing" if run.finalizing or run.release_pending else "running",
                    "run_id": str(run.run_id),
                    "last_run_id": None if getattr(self, "_last_run_id", None) is None else str(self._last_run_id),
                    "session_id": str(run.session_id) if run.session_id else None,
                    "capture_connected": self._capture_client is not None,
                    "source_kind": run.source_kind,
                    "source_id": run.source_id,
                    "capabilities": capabilities,
                    "simulator": simulator,
                    "pipeline_metrics": pipeline_metrics,
                    "last_sequence": run.last_sequence,
                    "clipped_pulse_count": run.clipped_pulse_count,
                    "last_pulse_clipped": run.last_pulse_clipped,
                    "last_pulse_age_seconds": pulse_age,
                    "last_report_received_age_seconds": receipt_age,
                    "last_received_sequence": None if activity is None else activity.sequence,
                    "pulse_loss_latched": False,
                    "pulse_loss": False,
                    "recovery_ready": False,
                    "resume_authorized": False,
                    "release_pending": run.release_pending,
                    "finalization_phase": run.finalization_phase,
                    "finalization_detail": run.finalization_detail,
                    "pending_snapshot_count": len(run.pending_snapshots),
                    "imported_snapshot_count": len(run.imported_snapshot_ids),
                }
                health = AcquisitionHealth(
                    capture_active=self._capture_client is not None,
                    session_id=run.session_id,
                    last_sequence=run.last_sequence if activity is None else activity.sequence,
                    last_pulse_age_seconds=receipt_age,
                    pulse_loss=False,
                    recovery_ready=False,
                    resume_authorized=False,
                )
                health_context = _ReportHealthContext(run, run.session_id, health)
            else:
                self._refresh_cadence_rate(diagnostic=diagnostic)
                activity, receipt_age = self._report_receipt(diagnostic.session_id, time.monotonic())
                accumulator = diagnostic.accumulator
                dose = None if accumulator is None else accumulator.accumulated_dose_mj_cm2
                runtime = 0.0
                pulse_age = (
                    None
                    if diagnostic.last_pulse_monotonic is None
                    else time.monotonic() - diagnostic.last_pulse_monotonic
                )
                dose_rate = (
                    accumulator.dose_rate_mj_cm2_s
                    if accumulator is not None
                    and pulse_age is not None
                    and pulse_age <= accumulator.dose_rate_window_ns / 1e9
                    else None
                )
                dose_rate_window_seconds = (
                    accumulator.dose_rate_window_ns / 1e9 if accumulator is not None else 0.5
                )
                status = {
                    "state": f"diagnostic_{diagnostic.state}",
                    "run_id": None if diagnostic.recording is None else str(diagnostic.recording.run_id),
                    "last_run_id": None if getattr(self, "_last_run_id", None) is None else str(self._last_run_id),
                    "session_id": str(diagnostic.session_id),
                    "capture_connected": self._capture_client is not None,
                    "source_kind": diagnostic.source_kind,
                    "source_id": diagnostic.source_id,
                    "capabilities": capabilities,
                    "simulator": simulator,
                    "pipeline_metrics": pipeline_metrics,
                    "last_sequence": diagnostic.last_sequence,
                    "clipped_pulse_count": 0,
                    "last_pulse_clipped": False,
                    "last_pulse_age_seconds": pulse_age,
                    "last_report_received_age_seconds": receipt_age,
                    "last_received_sequence": None if activity is None else activity.sequence,
                    "pulse_loss": False,
                    "recovery_ready": False,
                    "resume_authorized": False,
                    "release_pending": False,
                    "finalization_phase": diagnostic.state if diagnostic.state != "running" else None,
                    "finalization_detail": diagnostic.terminal_error or diagnostic.stop_reason,
                    "diagnostic_mode": diagnostic.mode,
                    "diagnostic_dose_calibrated": accumulator is not None,
                    "diagnostic_report_count": diagnostic.report_count,
                    "pending_snapshot_count": len(diagnostic.pending_snapshots),
                    "processed_snapshot_count": len(diagnostic.processed_snapshot_ids),
                    "diagnostic_elapsed_seconds": time.monotonic() - diagnostic.started_monotonic,
                    "diagnostic_error": diagnostic.terminal_error,
                }
                health = AcquisitionHealth(
                    diagnostic.state == "running",
                    diagnostic.session_id,
                    diagnostic.last_sequence if activity is None else activity.sequence,
                    receipt_age,
                    False,
                    False,
                    False,
                )
                health_context = _ReportHealthContext(diagnostic, diagnostic.session_id, health)
            if run is None and diagnostic is None:
                health = AcquisitionHealth(False, None, None, None, False, False, False)
            source_key = getattr(self, "_source_key", DEFAULT_CAPTURE_SOURCE)
            status["configured_source_kind"] = source_key.source_kind
            status["configured_source_id"] = source_key.source_id
            bridge = getattr(self, "_waveforms", None)
            status["local_waveform_worker"] = getattr(bridge, "worker_status", None)
            status["accumulated_dose_mj_cm2"] = dose
            status["transmitting_runtime_seconds"] = runtime
            status["dose_rate_mj_cm2_s"] = dose_rate
            status["dose_rate_window_seconds"] = dose_rate_window_seconds
            if run is not None:
                cadence_payload = run.cadence.snapshot().encode(context="exposure", run_id=run.run_id)
            elif diagnostic is not None:
                cadence_payload = diagnostic.cadence.snapshot().encode(context="diagnostic")
            else:
                cadence_payload = getattr(self, "_last_cadence_payload", None)
            health_payload = health.encode()
            self._last_health_payload = health_payload
            self._last_health_context = health_context
        finally:
            self._run_lock.release()
        self._publish_health_payload(health_payload)
        if self._dose_publisher is not None:
            self._dose_publisher.value = 0.0 if dose is None else dose
            self._time_publisher.value = runtime
            self._status_publisher.value = __import__("json").dumps(status, allow_nan=False, separators=(",", ":")).encode("utf-8")
        cadence_publisher = getattr(self, "_cadence_publisher", None)
        if cadence_publisher is not None and cadence_payload is not None:
            self._publish_cadence_payload(cadence_payload)

    def _publish_health_payload(self, payload: bytes) -> None:
        health_publisher = self._health_publisher
        if health_publisher is not None:
            health_publisher.value = payload

    def _publish_cadence_payload(self, payload: bytes) -> None:
        cadence_publisher = getattr(self, "_cadence_publisher", None)
        if cadence_publisher is None:
            return
        try:
            cadence_publisher.value = payload
        except Exception as exc:
            detail = f"{type(exc).__name__}: {exc}"
            if detail != getattr(self, "_last_cadence_publish_error", None):
                self._log(
                    f"Could not publish live capture cadence telemetry: {detail}",
                    level="ERROR",
                    event="capture_cadence_publish_failed",
                    payload_bytes=len(payload),
                )
            self._last_cadence_publish_error = detail
        else:
            self._last_cadence_publish_error = None

    def _refresh_cadence_rate(
        self,
        *,
        run: _AcquisitionRun | None = None,
        diagnostic: _DiagnosticCapture | None = None,
    ) -> None:
        timing_lock = getattr(self, "_timing_status_lock", None)
        if timing_lock is None:
            timing = None
            received_at = 0.0
        else:
            with timing_lock:
                timing = getattr(self, "_timing_status", None)
                received_at = getattr(self, "_timing_status_received_at", 0.0)
        fresh = timing is not None and time.monotonic() - received_at <= 0.5
        if run is not None:
            run.cadence.set_expected_rate(
                run.chopper_frequency_hz / 2.0
                if (
                    fresh
                    and timing is not None
                    and timing.triggers_enabled
                    and not run.finalizing
                    and not run.release_pending
                )
                else None
            )
        if diagnostic is not None:
            diagnostic.cadence.set_expected_rate(
                timing.trigger_rate_hz
                if fresh and timing is not None and diagnostic.state == "running"
                else None
            )

    def _request_exposure_stop(self, reason: str) -> None:
        if self._stop_requested or self._stop_exposure_event is None:
            return
        self._stop_requested = True
        self._log(reason, level="WARNING", event="exposure_stop_requested")
        self._stop_exposure_event.call(reason.encode("utf-8"), [])

    def _is_laser_transmitting(self) -> bool:
        with self._timing_status_lock:
            status = self._timing_status
            received_at = self._timing_status_received_at
        if status is None or time.monotonic() - received_at > 0.5:
            return False
        return status.euv_transmitting()

    def _ensure_capture_client(self, *, force: bool = False) -> AcquisitionClient:
        capture_client = getattr(self, "_capture_client", None)
        if capture_client is not None:
            return capture_client
        now = time.monotonic()
        if not force and now < getattr(self, "_next_capture_connect_monotonic", 0.0):
            raise RuntimeError("Digitizer reconnection is waiting for its retry interval.")
        host = os.environ.get("EUV_ACQUISITION_HOST", "127.0.0.1")
        control_port = int(os.environ.get("EUV_ACQUISITION_CONTROL_PORT", "11760"))
        artifact_port = int(os.environ.get("EUV_ACQUISITION_ARTIFACT_PORT", "11761"))
        self._log("Connecting to digitizer service.", event="digitizer_connect_started", host=host, control_port=control_port, artifact_port=artifact_port)
        capture_client = AcquisitionClient((host, control_port), (host, artifact_port))
        try:
            capture_client.connect()
            initial_status = capture_client.command("status")
            self._validate_capture_source(initial_status)
        except Exception as exc:
            capture_client.close()
            self._next_capture_connect_monotonic = now + self.CAPTURE_RECONNECT_DELAY_SECONDS
            self._log(f"Digitizer connection failed: {type(exc).__name__}: {exc}", level="ERROR", event="digitizer_connect_failed", host=host, control_port=control_port, artifact_port=artifact_port)
            raise
        self._capture_client = capture_client
        self._temporary_directory = Path(tempfile.mkdtemp(prefix="euv-acquisition-import-"))
        self._artifact_importer = AcquisitionArtifactImporter(capture_client, self._temporary_directory)
        self._cache_board_status(initial_status)
        self._next_capture_connect_monotonic = 0.0
        self._next_board_status_monotonic = time.monotonic() + self.BOARD_STATUS_UPDATE_SECONDS
        try:
            self._cleanup_stale_diagnostic_after_connect(initial_status)
        except Exception as exc:
            self._discard_capture_client(
                f"Could not clean a retained diagnostic session after connecting: {type(exc).__name__}: {exc}"
            )
            raise
        self._log("Connected to digitizer service.", event="digitizer_connect_completed", host=host, control_port=control_port, artifact_port=artifact_port)
        return capture_client

    def _cleanup_stale_diagnostic_after_connect(self, status: dict) -> None:
        raw_session = status.get("session") if isinstance(status, dict) else None
        if raw_session is None:
            return
        session = CaptureSessionManifest.from_dict(raw_session)
        if session.purpose is not CapturePurpose.DIAGNOSTIC:
            return
        with self._run_lock:
            unowned = (
                self._run is None
                and self._diagnostic is None
                and not self._diagnostic_start_pending
            )
        if not unowned:
            return
        self._require_board_capabilities(status, "discard_diagnostic_session")
        self._log(
            "Cleaning retained diagnostic session discovered on digitizer connection.",
            level="WARNING",
            event="acquisition_stale_diagnostic_cleanup_started",
            session_id=str(session.session_id),
            session_state=session.state.value,
        )
        self._discard_retained_diagnostic(session, capture_active=bool(status.get("capture_active")))
        self._cache_board_status(self._capture_command("status", {}))

    def _maintain_capture_connection(self) -> None:
        capture_client = self._capture_client
        bridge = getattr(self, "_waveforms", None)
        if (bridge is not None and bridge.has_activity
                and getattr(self, "_run", None) is None and getattr(self, "_diagnostic", None) is None):
            # Finite acquisition services its own selected connection. Retrying
            # an unrelated offline primary here can otherwise delay every
            # waveform command and its ownership/command heartbeats.
            if capture_client is not None and capture_client is not bridge.client:
                try:
                    capture_client.heartbeat_if_due()
                except Exception as exc:
                    self._discard_capture_client(f"Idle primary digitizer connection failed: {exc}")
            return
        if capture_client is None:
            try:
                capture_client = self._ensure_capture_client()
            except Exception:
                return
        try:
            capture_client.heartbeat_if_due()
            now = time.monotonic()
            if now >= getattr(self, "_next_board_status_monotonic", 0.0):
                capabilities = getattr(self, "_board_status", {}).get("capabilities", {})
                if capabilities.get("compact_status") is True:
                    status = capture_client.command("status", {"include_snapshots": False})
                else:
                    status = capture_client.command("status")
                self._cache_board_status(status)
                self._next_board_status_monotonic = now + self.BOARD_STATUS_UPDATE_SECONDS
        except Exception as exc:
            active_run = self._run is not None and not self._run.finalizing
            active_diagnostic = self._diagnostic is not None
            detail = f"Persistent digitizer connection failed: {type(exc).__name__}: {exc}"
            self._discard_capture_client(
                detail
            )
            if active_run:
                self._request_exposure_stop("Persistent digitizer connection failed during an exposure.")
            elif active_diagnostic:
                self._fail_diagnostic(detail)

    def _capture_command(self, command: str, payload: dict) -> dict:
        if self._capture_client is None:
            raise RuntimeError("Digitizer client is not connected.")
        started_at = time.monotonic()
        self._log(f"Sending digitizer command {command}.", level="DEBUG", event="digitizer_command_sent", command=command, payload=payload)
        try:
            result = self._capture_client.command(command, payload)
        except Exception as exc:
            self._log(f"Digitizer command {command} failed after {time.monotonic() - started_at:.3f}s: {type(exc).__name__}: {exc}", level="ERROR", event="digitizer_command_failed", command=command, payload=payload)
            if isinstance(exc, (ConnectionError, OSError, TimeoutError)):
                self._discard_capture_client(
                    f"Digitizer transport failed while running {command}: {type(exc).__name__}: {exc}"
                )
            raise
        self._log(f"Digitizer command {command} completed in {time.monotonic() - started_at:.3f}s.", level="DEBUG", event="digitizer_command_completed", command=command, result=result)
        self._cache_board_status(result)
        return result

    def _cache_board_status(self, result: dict) -> None:
        if not isinstance(result, dict):
            return
        if "source_kind" in result and "capabilities" in result:
            self._validate_capture_source(result)
            board_status = dict(result)
        elif "simulator" in result:
            board_status = dict(getattr(self, "_board_status", {}))
            board_status["simulator"] = result["simulator"]
        else:
            return
        self._board_status = board_status

    def _validate_capture_source(self, status: object) -> None:
        if not isinstance(status, dict):
            raise ValueError("Digitizer status must be an object.")
        try:
            actual = SourceKey(status["source_kind"], status["source_id"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("Digitizer status omitted its source identity.") from exc
        expected = getattr(self, "_source_key", DEFAULT_CAPTURE_SOURCE)
        if actual != expected:
            raise ValueError(
                "Digitizer source identity does not match the configured source: "
                f"expected {expected.source_kind}/{expected.source_id}, "
                f"received {actual.source_kind}/{actual.source_id}."
            )

    def _close_capture_client(self) -> None:
        if self._capture_client is not None:
            self._log("Closing digitizer service connection.", event="digitizer_connection_closing")
            self._capture_client.close()
        self._capture_client = None
        self._artifact_importer = None
        temporary_directory = getattr(self, "_temporary_directory", None)
        self._temporary_directory = None
        self._next_board_status_monotonic = 0.0
        if temporary_directory is not None:
            shutil.rmtree(temporary_directory, ignore_errors=True)

    def _discard_capture_client(self, reason: str) -> None:
        if self._capture_client is not None:
            self._log(reason, level="WARNING", event="digitizer_connection_lost")
            close = getattr(self._capture_client, "close", None)
            if close is not None:
                close()
        self._capture_client = None
        self._artifact_importer = None
        temporary_directory = getattr(self, "_temporary_directory", None)
        self._temporary_directory = None
        if temporary_directory is not None:
            shutil.rmtree(temporary_directory, ignore_errors=True)
        self._next_capture_connect_monotonic = time.monotonic() + self.CAPTURE_RECONNECT_DELAY_SECONDS

    def _recover_orphaned_capture_session(self, *, handle=None) -> str:
        if self._reader is None:
            raise RuntimeError("Experiment reader is not available.")
        capture_client = self._ensure_capture_client(force=True)
        self._log("Reading digitizer spool status for orphan recovery.", event="orphan_recovery_status_read")
        status = self._capture_command("status", {})
        raw_session = status.get("session")
        if raw_session is None:
            self._log("Orphan recovery found no unreleased digitizer session.", level="WARNING", event="orphan_recovery_no_session")
            raise RuntimeError("The digitizer spool has no unreleased capture session.")
        session = CaptureSessionManifest.from_dict(raw_session)
        self._log("Located recoverable digitizer session.", event="orphan_recovery_session_found", session_id=str(session.session_id), session_state=session.state.value, snapshot_count=len(session.snapshots))
        if session.state is not CaptureSessionState.ORPHANED:
            if session.state is not CaptureSessionState.STOPPED:
                raise RuntimeError(f"The digitizer session is {session.state.value}, not recoverable.")
        recovered = self._recover_orphaned_intensity(session, handle=handle)
        if recovered is not None:
            return recovered
        record = self._find_record_for_capture_session(session.session_id)
        run_id = record.get_state().get_uuid()
        self._log("Located exposure record for orphaned capture recovery.", event="orphan_recovery_record_found", session_id=str(session.session_id), run_id=str(run_id))
        entry = record.get_record()
        recovery_directory = Path(tempfile.mkdtemp(prefix="euv-acquisition-recovery-"))
        importer = AcquisitionArtifactImporter(capture_client, recovery_directory)
        imported = 0
        try:
            for stored_snapshot in session.snapshots:
                self._check_control_request(handle)
                if not stored_snapshot.acknowledged:
                    manifest = stored_snapshot.manifest
                    self._log("Recovering unacknowledged digitizer snapshot.", event="orphan_recovery_snapshot_import", session_id=str(session.session_id), snapshot_id=str(manifest.snapshot_id))
                    temporary_paths = {recovery_directory / manifest.filename}
                    try:
                        path = importer.import_snapshot(
                            record,
                            manifest,
                            after_persist=lambda _entry, local_path: self._publish_experiment_preview(
                                temporary_paths,
                                local_path,
                                manifest,
                                run_id,
                            ),
                        )
                        temporary_paths.add(path)
                    finally:
                        for temporary_path in temporary_paths:
                            temporary_path.unlink(missing_ok=True)
                    imported += 1
                    self._log("Recalculating dose analysis for recovered capture session.", event="orphan_recovery_analysis_started", session_id=str(session.session_id), imported_snapshot_count=imported)
            result = analyze_experiment_entry(run_id, entry)
            source_key = getattr(self, "_source_key", DEFAULT_CAPTURE_SOURCE)
            write_capture_analysis_revision(
                entry,
                DoseAnalysisRevision(uuid.uuid4(), time.time(), result),
                source_key,
            )
            self._ensure_persisted_exposure_graph(run_id, entry, context="orphaned capture recovery")
            self._log("Reconciled recovered capture analysis; releasing digitizer spool.", event="orphan_recovery_release_started", session_id=str(session.session_id))
            self._check_control_request(handle)
            self._capture_command("release_snapshots", {})
            self._deferred_finalization_detail = None
            self._log("Completed orphaned capture recovery and released the digitizer spool.", event="orphan_recovery_completed", session_id=str(session.session_id), imported_snapshot_count=imported)
            return (
                f"Recovered orphaned capture session {session.session_id}: imported {imported} snapshot(s), "
                "reconciled dose analysis, and released the digitizer spool."
            )
        finally:
            shutil.rmtree(recovery_directory, ignore_errors=True)

    def _recover_orphaned_intensity(self, session, *, handle=None):
        reader = ExperimentReader(self._data_path, "langmuir")
        try:
            matches = []
            for record in reader.list_runs():
                entry = record.get_record()
                if "euv_intensity_session.json" not in dict(entry.list_resources()):
                    continue
                with entry.resource("euv_intensity_session.json", "euv_intensity_session", "r") as source:
                    provenance = json.load(source)
                if provenance.get("session_id") == str(session.session_id):
                    matches.append(record.get_state().get_uuid())
        finally:
            reader.close()
        if not matches:
            return None
        if len(matches) != 1:
            raise ValueError("Retained EUV intensity capture has an ambiguous Langmuir run association.")
        if session.purpose is not CapturePurpose.EXPERIMENT:
            raise ValueError("Retained EUV intensity capture has an unexpected purpose.")
        from chamber_ctl.data.langmuir_intensity import LangmuirIntensityRecorder
        recording = LangmuirIntensityRecorder(self._data_path, matches[0], session.session_id,
            self._source_key, recover=True)
        try:
            for item in session.snapshots:
                self._check_control_request(handle)
                path = self._artifact_importer.import_snapshot(recording.entry, item.manifest,
                    before_ack=recording.flush)
                path.unlink(missing_ok=True)
            summary = dict(run_id=str(matches[0]), session_id=str(session.session_id), state="recovered",
                source_kind=session.source_kind, source_id=session.source_id,
                snapshot_count=len(session.snapshots), report_count=None, cleanup_confirmed=False,
                calibrated=recording.calibration is not None,
                error="Original acquisition was interrupted; raw snapshots recovered, live report stream may be incomplete.")
            recording.finish(summary)
            self._check_control_request(handle)
            self._capture_command("release_snapshots", {})
            summary["cleanup_confirmed"] = True
            recording.finish(summary)
            self._last_intensity_summary = summary
            self._deferred_finalization_detail = None
            return f"Recovered EUV intensity capture {session.session_id} into Langmuir run {matches[0]}; released its saved snapshots."
        finally:
            recording.close()

    def _find_record_for_capture_session(self, session_id: uuid.UUID):
        if self._reader is None:
            raise RuntimeError("Experiment reader is not available.")
        matches = self._reader.list_runs(q_tags={"euv_capture_session_id": str(session_id)})
        if not matches:
            for record in self._reader.list_runs():
                entry = record.get_record()
                resources = dict(entry.list_resources())
                if CAPTURE_SESSION_RESOURCE not in resources:
                    continue
                with entry.resource(CAPTURE_SESSION_RESOURCE, "euv_capture_session", "r") as resource:
                    provenance = json.load(resource)
                if provenance.get("session_id") == str(session_id):
                    matches.append(record)
        if len(matches) != 1:
            raise RuntimeError(
                f"Expected one exposure record for orphaned capture session {session_id}, found {len(matches)}."
            )
        return matches[0]

    def _get_record(self, run_id: uuid.UUID):
        if self._reader is None:
            raise RuntimeError("Experiment reader is not available.")
        return self._reader.get_run(run_id)

    def _write_preinit_provenance(self, session_id: uuid.UUID, run: _AcquisitionRun) -> None:
        reader = ExperimentReader(self._data_path, "exposure")
        try:
            record = reader.get_run(run.run_id)
            write_capture_provenance(
                record.get_record(),
                session_id,
                run.calibration,
                run.chopper_frequency_hz,
                source_kind=run.source_kind,
                source_id=run.source_id,
                primary_source=run.primary_source,
            )
        finally:
            reader.close()

    def _require_run(self) -> _AcquisitionRun:
        if self._run is None:
            raise RuntimeError("No acquisition exposure is active.")
        return self._run

    def close(self) -> None:
        self._daemon.stop()
        self._waveforms.shutdown()
        self._close_capture_client()
        self._run_event_emitter.flush(5.0)
        self._run_event_emitter.close()
        self._dds_client.close()
        self._logger_socket.close()

    def ok(self) -> bool:
        return self._daemon.is_ok() and self._dds_client.ok()


def main(stop_event, *, source_key: SourceKey = DEFAULT_CAPTURE_SOURCE) -> None:
    subsystem = EuvAcquisitionSubsystem(source_key=source_key)
    try:
        while subsystem.ok() and not stop_event.is_set():
            time.sleep(0.1)
    finally:
        subsystem.close()
