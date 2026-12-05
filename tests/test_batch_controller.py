from __future__ import annotations

from collections import deque
import json
import threading
import uuid

import pytest

from chamber_ctl.subsystems.batch_controller import (
    BATCH_CHECKPOINT_INTERVAL_SECONDS,
    BatchControllerSubsystem,
    _assessment_value,
    decode_batch_command,
    encode_batch_command,
)
from chamber_ctl.subsystems.batch_storage import BatchManifestLoadError
from chamber_ctl.data.calibration import SourceCalibrationBinding, SourceKey
from chamber_ctl.data.batch_events import (
    CONTROLLER_ACTION_KIND,
    CONTROLLER_CHECKPOINT_KIND,
    CONTROLLER_PHASE_KIND,
    COORDINATOR_ASSESSMENT_KIND,
    STREAM_END_KIND,
    STREAM_START_KIND,
    BatchEventStream,
    decode_batch_event_journal,
)
from chamber_ctl.data.reference_rate import (
    DEFAULT_REFERENCE_RATE_POLICY,
    ReferenceRatePolicy,
    SourceReferenceRate,
)
from chamber_ctl.subsystems.batcher import (
    BatchAssessment,
    BatchBlockingComponent,
    BatchCoordinatorConfig,
    BatchDecision,
    BatchDecisionKind,
    BatchDecisionReasonCode,
    BatchManifest,
    BatchPlan,
    BatchPlanEntry,
    ControllerSnapshot,
    ExecutionMode,
    ExposureTemplate,
    ManifestStatus,
    TargetMode,
    batch_plan_to_dict,
)


class _Repository:
    def __init__(self):
        self.items = {}
        self.events = []
        self.event_error = None
        self.load_event_error = None

    def create(self, manifest):
        self.items[manifest.batch_uuid] = manifest

    def save_control_state(self, manifest):
        self.items[manifest.batch_uuid] = manifest

    def save_revision(self, manifest, *, expected_revision):
        if self.items[manifest.batch_uuid].revision != expected_revision:
            raise ValueError("revision conflict")
        self.items[manifest.batch_uuid] = manifest

    def load_event_timeline(self, _batch_uuid):
        from chamber_ctl.data.batch_events import BatchEventTimeline

        if self.load_event_error is not None:
            raise self.load_event_error
        events = tuple(event for event in self.events if event.batch_uuid == _batch_uuid)
        if not events:
            return BatchEventTimeline((), True, (), resource_present=False)
        return decode_batch_event_journal(b"".join(event.encode() + b"\n" for event in events))

    def append_event(self, event):
        if self.event_error is not None:
            raise self.event_error
        if event in self.events:
            return False
        self.events.append(event)
        return True


class _History:
    def load_attempts(self, _batch_uuid):
        return ()

    def repair_metrics(self, _run_uuid):
        raise AssertionError("No repair expected")


class _Controller:
    def __init__(self):
        self.state = ControllerSnapshot.stopped()
        self.starts = []
        self.lease_owned = False

    def snapshot(self):
        return self.state

    def acquire_automation(self, _owner_name):
        self.lease_owned = True
        return "acquired"

    def release_automation(self):
        self.lease_owned = False
        return "released"

    def start_exposure(self, settings, batch_uuid, run_tags=None):
        self.starts.append((settings, batch_uuid, run_tags))
        self.state = ControllerSnapshot.active(uuid.uuid4())
        return "started"


class _Logger:
    def __init__(self):
        self.records = []

    def log(self, *_args, **_kwargs):
        self.records.append((_args, _kwargs))
        return None


def _plan():
    return BatchPlan(
        ExposureTemplate("Managed batch", operator="Operator"),
        (BatchPlanEntry(0, TargetMode.DOSE, 10.0),),
    )


def _subsystem():
    subsystem = object.__new__(BatchControllerSubsystem)
    subsystem._lock = threading.RLock()
    subsystem._repository = _Repository()
    subsystem._history = _History()
    subsystem._controller = _Controller()
    subsystem._coordinator = None
    subsystem._manifests = {}
    subsystem._manifest_load_errors = ()
    subsystem._active = None
    subsystem._display_manifest = None
    subsystem._assessment = None
    subsystem._attempts = ()
    subsystem._lease_owned = False
    subsystem._execution_mode = ExecutionMode.MANUAL
    subsystem._phase = "idle"
    subsystem._message = ""
    subsystem._last_error = ""
    subsystem._next_poll = 0.0
    subsystem._logger = _Logger()
    subsystem._controller_session_uuid = None
    subsystem._event_stream = None
    subsystem._pending_events = deque()
    subsystem._event_last_error = ""
    subsystem._next_event_retry = 0.0
    subsystem._next_checkpoint = 0.0
    subsystem._last_assessment_fingerprint = None
    subsystem._reference_rate_policy = DEFAULT_REFERENCE_RATE_POLICY
    subsystem._coordinator_config = BatchCoordinatorConfig()
    return subsystem


def _create_and_activate(subsystem, mode, plan=None):
    created = subsystem._execute_command(
        uuid.uuid4(),
        "create",
        {"plan": batch_plan_to_dict(_plan() if plan is None else plan), "mode": mode.value},
    )
    batch_uuid = created["batch_uuid"]
    subsystem._execute_command(uuid.uuid4(), "activate", {"batch_uuid": batch_uuid})
    return uuid.UUID(batch_uuid)


def test_command_codec_is_versioned_and_strict() -> None:
    assert decode_batch_command(encode_batch_command("pause", {"reason": "operator"})) == (
        "pause",
        {"reason": "operator"},
    )
    with pytest.raises(ValueError, match="only"):
        decode_batch_command(b'{"schema_version":1,"command":"pause","args":{},"extra":1}')


def test_assessment_state_exposes_structured_decision_attribution() -> None:
    assessment = BatchAssessment(
        (),
        BatchDecision(
            BatchDecisionKind.WAIT_CONTROLLER,
            "Exposure Controller is unavailable.",
            BatchDecisionReasonCode.CONTROLLER_UNAVAILABLE,
            BatchBlockingComponent.EXPOSURE_CONTROLLER,
        ),
    )

    value = _assessment_value(assessment)

    assert value is not None
    assert value["decision"]["reason_code"] == "controller_unavailable"
    assert value["decision"]["blocking_component"] == "exposure_controller"


def test_manual_activation_waits_for_continue_and_consumes_one_start() -> None:
    subsystem = _subsystem()
    batch_uuid = _create_and_activate(subsystem, ExecutionMode.MANUAL)

    assert subsystem._phase == "waiting_continue"
    assert subsystem._controller.starts == []

    subsystem._execute_command(uuid.uuid4(), "continue", {})

    assert subsystem._phase == "starting"
    assert len(subsystem._controller.starts) == 1
    settings, started_batch_uuid, run_tags = subsystem._controller.starts[0]
    assert settings.get_sample() == "0"
    assert started_batch_uuid == batch_uuid
    assert run_tags == {"batch_revision": 1}


def test_automatic_activation_starts_immediately() -> None:
    subsystem = _subsystem()

    subsystem._execute_command(uuid.uuid4(), "set_mode", {"mode": ExecutionMode.AUTOMATIC.value})
    _create_and_activate(subsystem, ExecutionMode.MANUAL)

    assert len(subsystem._controller.starts) == 1
    assert subsystem._phase == "starting"


def test_execution_mode_is_controller_owned_and_switches_the_active_batch() -> None:
    subsystem = _subsystem()
    batch_uuid = _create_and_activate(subsystem, ExecutionMode.MANUAL)

    result = subsystem._execute_command(
        uuid.uuid4(),
        "set_mode",
        {"mode": ExecutionMode.AUTOMATIC.value},
    )

    assert result == {"mode": ExecutionMode.AUTOMATIC.value}
    assert subsystem._execution_mode is ExecutionMode.AUTOMATIC
    assert subsystem._manifests[batch_uuid].mode is ExecutionMode.MANUAL
    assert len(subsystem._controller.starts) == 1


def test_active_plan_edit_is_rejected_while_exposure_is_running() -> None:
    subsystem = _subsystem()
    batch_uuid = _create_and_activate(subsystem, ExecutionMode.MANUAL)
    subsystem._controller.state = ControllerSnapshot.active(uuid.uuid4())
    manifest = subsystem._manifests[batch_uuid]

    with pytest.raises(ValueError, match="cannot be edited"):
        subsystem._execute_command(
            uuid.uuid4(),
            "update",
            {
                "batch_uuid": str(batch_uuid),
                "expected_revision": manifest.revision,
                "plan": batch_plan_to_dict(_plan()),
            },
        )


def test_cancel_does_not_stop_active_exposure() -> None:
    subsystem = _subsystem()
    batch_uuid = _create_and_activate(subsystem, ExecutionMode.MANUAL)
    subsystem._controller.state = ControllerSnapshot.active(uuid.uuid4())

    subsystem._execute_command(uuid.uuid4(), "cancel", {})

    assert subsystem._manifests[batch_uuid].status is ManifestStatus.ACTIVE
    assert subsystem._manifests[batch_uuid].cancel_pending is True
    assert subsystem._phase == "cancelling"


def test_cancelled_manifest_can_be_activated_again() -> None:
    subsystem = _subsystem()
    batch_uuid = _create_and_activate(subsystem, ExecutionMode.MANUAL)

    subsystem._execute_command(uuid.uuid4(), "cancel", {})

    assert subsystem._manifests[batch_uuid].status is ManifestStatus.CANCELLED
    assert subsystem._active is None

    subsystem._execute_command(uuid.uuid4(), "activate", {"batch_uuid": str(batch_uuid)})

    assert subsystem._manifests[batch_uuid].status is ManifestStatus.ACTIVE
    assert subsystem._active is not None


def test_withdrawn_manifest_can_be_restored_to_draft() -> None:
    subsystem = _subsystem()
    created = subsystem._execute_command(
        uuid.uuid4(),
        "create",
        {"plan": batch_plan_to_dict(_plan()), "mode": ExecutionMode.MANUAL.value},
    )
    batch_uuid = created["batch_uuid"]

    subsystem._execute_command(uuid.uuid4(), "withdraw", {"batch_uuid": batch_uuid})
    restored = subsystem._execute_command(uuid.uuid4(), "unwithdraw", {"batch_uuid": batch_uuid})

    assert restored["status"] == ManifestStatus.DRAFT.value
    assert subsystem._manifests[uuid.UUID(batch_uuid)].status is ManifestStatus.DRAFT


def test_activation_is_blocked_when_a_malformed_manifest_is_marked_active() -> None:
    subsystem = _subsystem()
    created = subsystem._execute_command(
        uuid.uuid4(),
        "create",
        {"plan": batch_plan_to_dict(_plan()), "mode": ExecutionMode.MANUAL.value},
    )
    subsystem._manifest_load_errors = (
        BatchManifestLoadError(uuid.uuid4(), "missing", ManifestStatus.ACTIVE.value, "invalid manifest"),
    )

    with pytest.raises(ValueError, match="unreadable active manifest"):
        subsystem._execute_command(uuid.uuid4(), "activate", {"batch_uuid": created["batch_uuid"]})


def test_activation_starts_event_stream_and_records_decision_and_phase() -> None:
    subsystem = _subsystem()

    batch_uuid = _create_and_activate(subsystem, ExecutionMode.MANUAL)
    pending = tuple(subsystem._pending_events)

    assert pending[0].kind == STREAM_START_KIND
    assert pending[0].batch_uuid == batch_uuid
    assert pending[0].payload["reason"] == "activation"
    assert pending[0].payload["reference_rate"]["source"] is None
    assert pending[0].payload["reference_rate"]["issue_code"] == "primary_source_missing"
    assert pending[0].payload["coordinator_config"] == {
        "schema_version": 1,
        "poll_interval_seconds": 10.0,
        "repair_attempt_limit": 3,
        "source_failure_limit": 3,
        "assessment": {
            "finalization_delay_seconds": 5.0,
            "dose_tolerance_mj_cm2": 1.0,
            "time_tolerance_seconds": 5.0,
            "minimum_dose_mj_cm2": -0.1,
            "minimum_runtime_seconds": -0.1,
        },
    }
    assert COORDINATOR_ASSESSMENT_KIND in {event.kind for event in pending}
    assert pending[-1].kind == CONTROLLER_PHASE_KIND
    assert pending[-1].payload["phase"] == "waiting_continue"
    actions = [event.payload for event in pending if event.kind == CONTROLLER_ACTION_KIND]
    assert {action["action"] for action in actions} >= {"batch.activate", "lease.acquire"}


def test_phase_events_are_transition_only_while_messages_still_update() -> None:
    subsystem = _subsystem()
    _create_and_activate(subsystem, ExecutionMode.MANUAL)
    initial_count = sum(event.kind == CONTROLLER_PHASE_KIND for event in subsystem._pending_events)

    subsystem._transition_phase("waiting_continue", "Updated wait detail.")
    assert subsystem._message == "Updated wait detail."
    assert sum(event.kind == CONTROLLER_PHASE_KIND for event in subsystem._pending_events) == initial_count

    subsystem._transition_phase("paused", "Operator paused the batch.")
    assert sum(event.kind == CONTROLLER_PHASE_KIND for event in subsystem._pending_events) == initial_count + 1


def test_checkpoint_is_periodic_only_while_batch_is_active() -> None:
    subsystem = _subsystem()
    _create_and_activate(subsystem, ExecutionMode.MANUAL)
    subsystem._next_checkpoint = 0.0

    subsystem._maybe_checkpoint()
    checkpoint_count = sum(event.kind == CONTROLLER_CHECKPOINT_KIND for event in subsystem._pending_events)

    assert checkpoint_count == 1
    assert subsystem._next_checkpoint >= BATCH_CHECKPOINT_INTERVAL_SECONDS
    subsystem._maybe_checkpoint()
    assert sum(event.kind == CONTROLLER_CHECKPOINT_KIND for event in subsystem._pending_events) == 1


def test_event_persistence_failure_does_not_change_control_state_and_retries() -> None:
    subsystem = _subsystem()
    _create_and_activate(subsystem, ExecutionMode.MANUAL)
    phase = subsystem._phase
    pending_count = len(subsystem._pending_events)
    subsystem._repository.event_error = OSError("storage unavailable")

    subsystem._flush_pending_events()

    assert subsystem._phase == phase
    assert len(subsystem._pending_events) == pending_count
    assert "storage unavailable" in subsystem._event_last_error

    subsystem._repository.event_error = None
    subsystem._next_event_retry = 0.0
    subsystem._flush_pending_events()
    assert subsystem._pending_events == deque()
    assert subsystem._event_last_error == ""
    sequences = [event.sequence for event in subsystem._repository.events]
    assert sequences == list(range(len(sequences)))


def test_terminal_transition_records_actions_and_closes_stream() -> None:
    subsystem = _subsystem()
    _create_and_activate(subsystem, ExecutionMode.MANUAL)

    subsystem._finish_active(ManifestStatus.CANCELLED, "Cancelled.")

    assert subsystem._event_stream is None
    assert subsystem._controller_session_uuid is None
    assert subsystem._pending_events[-1].kind == STREAM_END_KIND
    assert subsystem._pending_events[-1].payload["outcome"] == ManifestStatus.CANCELLED.value
    terminal_actions = [
        event.payload
        for event in subsystem._pending_events
        if event.kind == CONTROLLER_ACTION_KIND and event.payload["action"] == "batch.terminal"
    ]
    assert [action["stage"] for action in terminal_actions] == ["start", "result"]


def test_recovery_stream_bounds_gap_from_previous_event() -> None:
    subsystem = _subsystem()
    manifest = BatchManifest(
        batch_uuid=uuid.uuid4(),
        revision=1,
        status=ManifestStatus.ACTIVE,
        mode=ExecutionMode.MANUAL,
        plan=_plan(),
        created_at=100.0,
        updated_at=100.0,
    )
    subsystem._repository.items[manifest.batch_uuid] = manifest
    previous_stream = BatchEventStream(manifest.batch_uuid, uuid.uuid4())
    previous = previous_stream.event(
        STREAM_START_KIND,
        producer_unix_ns=100,
        producer_monotonic_ns=100,
        ingest_unix_ns=100,
    )
    subsystem._repository.events.append(previous)

    assert subsystem._start_event_stream(manifest, recovered=True) is True

    recovered = subsystem._pending_events[-1]
    assert recovered.kind == STREAM_START_KIND
    assert recovered.payload["reason"] == "recovery"
    assert recovered.payload["prior_timeline_complete"] is False
    assert recovered.payload["prior_issue_codes"] == ["stream_end"]
    assert recovered.payload["recovery_gap"]["previous_event_id"] == str(previous.event_id)
    assert recovered.payload["recovery_gap"]["lower_bound_seconds"] == 0.0
    assert recovered.payload["recovery_gap"]["upper_bound_seconds"] >= 0.0


def test_reference_rate_is_snapshotted_at_activation_and_active_plan_revision() -> None:
    source_key = SourceKey("red_pitaya", "primary")
    binding = SourceCalibrationBinding(
        source_key.source_kind,
        source_key.source_id,
        uuid.uuid4(),
        1,
    )
    plan = BatchPlan(
        ExposureTemplate(
            "Managed batch",
            operator="Operator",
            source_calibrations=(binding,),
            primary_source=source_key,
        ),
        (BatchPlanEntry(0, TargetMode.DOSE, 10.0),),
    )
    subsystem = _subsystem()
    subsystem._reference_rate_policy = ReferenceRatePolicy(
        "fixture-reference-rate",
        2,
        15.0,
        (SourceReferenceRate(source_key, 12.5),),
    )

    batch_uuid = _create_and_activate(subsystem, ExecutionMode.MANUAL, plan)

    activation_snapshot = subsystem._pending_events[0].payload["reference_rate"]
    assert activation_snapshot["manifest_revision"] == 1
    assert activation_snapshot["source"] == source_key.to_dict()
    assert activation_snapshot["value_mj_cm2_min"] == pytest.approx(12.5)
    assert activation_snapshot["resolution"] == "source_override"
    assert activation_snapshot["policy_hash"] == subsystem._reference_rate_policy.policy_hash

    subsystem._execute_command(
        uuid.uuid4(),
        "update",
        {
            "batch_uuid": str(batch_uuid),
            "expected_revision": 1,
            "plan": batch_plan_to_dict(plan),
        },
    )

    revision_snapshot = next(
        event.payload["reference_rate"]
        for event in reversed(subsystem._pending_events)
        if event.kind == CONTROLLER_ACTION_KIND
        and event.payload["action"] == "reference_rate.snapshot"
    )
    assert revision_snapshot == activation_snapshot | {"manifest_revision": 2}


def test_corrupt_event_journal_degrades_telemetry_without_blocking_activation() -> None:
    subsystem = _subsystem()
    subsystem._repository.load_event_error = ValueError("invalid journal")

    batch_uuid = _create_and_activate(subsystem, ExecutionMode.MANUAL)

    assert subsystem._active is not None
    assert subsystem._active.batch_uuid == batch_uuid
    assert subsystem._phase == "waiting_continue"
    assert subsystem._event_stream is None
    assert "invalid journal" in subsystem._event_last_error


def test_batch_event_log_mirror_uses_same_identity_and_payload() -> None:
    subsystem = _subsystem()
    _create_and_activate(subsystem, ExecutionMode.MANUAL)
    event = subsystem._pending_events[0]

    mirrored = next(
        kwargs
        for _args, kwargs in subsystem._logger.records
        if kwargs.get("event_id") == str(event.event_id)
    )

    assert mirrored["batch_uuid"] == str(event.batch_uuid)
    assert mirrored["controller_session_uuid"] == str(event.controller_session_uuid)
    assert mirrored["stream_id"] == str(event.stream_id)
    assert mirrored["sequence"] == event.sequence
    assert mirrored["event_kind"] == event.kind
    assert json.loads(mirrored["event_payload"]) == event.payload