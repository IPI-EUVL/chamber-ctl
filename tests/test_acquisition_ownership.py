"""Ownership boundaries using the real controller paths and fake hardware."""
import json
import queue
import threading
import uuid
from types import SimpleNamespace

import pytest
import segment_bytes

from ipi_ecs.core.completion import Completion
from ipi_ecs.dds.resource_client import _CommandContext
from ipi_ecs.subsystems.experiment_client import ExperimentClient
from chamber_ctl.cli import acquisition as acquisition_cli
from chamber_ctl.gui import acquisition as acquisition_gui
from chamber_ctl.subsystems.euv_acquisition_controller import (
    EuvAcquisitionSubsystem,
    _AcquisitionControlRequest,
    _DiagnosticCapture,
)


class Handle:
    def __init__(self, context=None):
        self.context = context
        self.result = None
        self.error = None

    def get_context(self):
        return self.context

    def ret(self, value):
        self.result = value

    def fail(self, value):
        self.error = value


def controller():
    result = object.__new__(EuvAcquisitionSubsystem)
    result._run_lock = threading.RLock()
    result._run = result._diagnostic = None
    result._diagnostic_start_pending = False
    result._deferred_finalization_detail = None
    result._board_status = {}
    result._ownership_cleanup_requests = queue.Queue()
    result._ownership_cleanup_pending = None
    result._control_requests = queue.Queue()
    result._log = lambda *_args, **_kwargs: None
    result._ensure_capture_client = lambda **_kwargs: None
    return result


def claim(mode):
    return SimpleNamespace(get_mode=lambda: mode)


def test_operator_release_leaves_managed_capture_running():
    subsystem = controller()
    subsystem._run = object()
    handle = Handle()

    subsystem._on_control_release(claim(b"operator"), b"window closed", handle)

    assert handle.result is not None
    assert subsystem._run is not None
    assert subsystem._ownership_cleanup_requests.empty()


def test_stopped_orphan_accepts_operator_recovery_but_rejects_new_activity():
    subsystem = controller()
    subsystem._board_status = {"session": {"purpose": "experiment"}, "capture_active": False}
    activity, operator = Handle(), Handle()

    subsystem._on_control_claim(uuid.uuid4(), claim(b"activity"), activity)
    subsystem._on_control_claim(uuid.uuid4(), claim(b"operator"), operator)

    assert b"retained experiment" in activity.error
    assert operator.result is not None


def test_activity_release_waits_for_diagnostic_artifact_drain():
    subsystem = controller()
    subsystem._diagnostic = _DiagnosticCapture(uuid.uuid4(), "continuous", "simulated", "test", 0.0)
    stopped = []

    def stop(reason):
        stopped.append(reason)
        subsystem._diagnostic.stop_sent = True
        subsystem._diagnostic.state = "finalizing"

    subsystem._stop_diagnostic = stop
    subsystem._capture_command = lambda command, payload: {"capture_active": False}
    handle = Handle()
    subsystem._on_control_release(claim(b"activity"), b"owner disconnected", handle)

    subsystem._process_ownership_cleanup()
    subsystem._process_ownership_cleanup()
    assert stopped == ["owner disconnected"]
    assert handle.result is None and handle.error is None

    # The existing import/acknowledgement pipeline clears this only when done.
    subsystem._diagnostic = None
    subsystem._process_ownership_cleanup()
    assert handle.result is not None


def test_activity_release_preserves_incomplete_experiment_and_confirms_stop():
    subsystem = controller()
    run = SimpleNamespace(release_pending=False, session_id=uuid.uuid4())
    subsystem._run = run
    deferred, commands = [], []

    def defer(actual_run, reason):
        deferred.append((actual_run, reason))
        subsystem._run = None

    subsystem._defer_finalization = defer
    statuses = iter(({"capture_active": True}, {}, {"capture_active": False}))
    subsystem._capture_command = lambda command, payload: commands.append(command) or next(statuses)
    handle = Handle()
    subsystem._on_control_release(claim(b"activity"), b"controller lost", handle)
    subsystem._process_ownership_cleanup()

    assert deferred == [(run, "controller lost")]
    assert commands == ["status", "stop_capture", "status"]
    assert handle.result is not None


def test_recovery_does_not_acknowledge_source_that_still_captures():
    subsystem = controller()
    subsystem._capture_command = lambda command, payload: {"capture_active": True}
    handle = Handle()
    subsystem._on_control_recover(None, handle)
    subsystem._process_ownership_cleanup()

    assert handle.result is None
    assert b"still reports active" in handle.error


def test_initial_ownership_recovery_does_not_require_an_unselected_primary_digitizer():
    from chamber_ctl.subsystems.waveform_bridge import WaveformBridge

    subsystem = controller()
    subsystem._capture_client = None
    subsystem._waveforms = WaveformBridge(subsystem)
    subsystem._ensure_capture_client = lambda **_kw: pytest.fail("unselected offline primary was contacted")
    handle = Handle()
    subsystem._on_control_recover(None, handle)
    subsystem._process_ownership_cleanup()
    assert handle.error is None
    assert b"Local acquisition ownership is idle" in handle.result
    assert subsystem._ownership_cleanup_pending is None


@pytest.mark.parametrize("board_status,deferred", [
    ({"capture_active": True}, None),
    ({"capture_active": False, "session": {"session_id": "retained"}}, None),
    ({}, "Unconfirmed artifact finalization"),
])
def test_offline_primary_recovery_preserves_known_continuous_session_debt(board_status, deferred):
    from chamber_ctl.subsystems.waveform_bridge import WaveformBridge

    subsystem = controller()
    subsystem._capture_client = None
    subsystem._waveforms = WaveformBridge(subsystem)
    subsystem._board_status = board_status
    subsystem._deferred_finalization_detail = deferred
    def offline(**_kw):
        raise ConnectionError("Primary digitizer is offline")
    subsystem._ensure_capture_client = offline
    handle = Handle()
    subsystem._on_control_recover(None, handle)
    subsystem._process_ownership_cleanup()
    assert handle.result is None
    assert b"Primary digitizer is offline" in handle.error
    assert subsystem._board_status is board_status
    assert subsystem._deferred_finalization_detail == deferred


def test_rejected_preflight_reservation_does_not_create_orphan_recovery_debt():
    subsystem = controller()
    run = SimpleNamespace(session_id=None)
    subsystem._run = run
    completed = []

    def complete(actual_run):
        completed.append(actual_run)
        subsystem._run = None

    subsystem._complete_stop_without_capture = complete
    subsystem._defer_finalization = lambda *_args: pytest.fail("a capture was never opened")
    subsystem._capture_command = lambda *_args: {"capture_active": False, "session": None}
    handle = Handle()
    subsystem._on_control_release(claim(b"activity"), b"preflight failed", handle)
    subsystem._process_ownership_cleanup()

    assert completed == [run]
    assert subsystem._deferred_finalization_detail is None
    assert handle.result is not None


def test_stop_before_preinit_completes_lifecycle_once_and_allows_another_stop():
    subsystem = controller()
    ExperimentClient.__init__(subsystem, "exposure", "EUV Acquisition", SimpleNamespace(log=lambda *_a, **_k: None))
    subsystem._capture_command = lambda *_a: pytest.fail("no capture was opened")

    for _attempt in range(2):
        begun, completed, feedback = [], [], []
        handle = SimpleNamespace(
            get_context=lambda: SimpleNamespace(begin=lambda: begun.append(True)),
            ret=lambda value: completed.append(value),
            fail=lambda reason: pytest.fail(reason.decode()),
            feedback=lambda value: feedback.append(value),
        )
        payload = segment_bytes.encode([b"\x01", uuid.uuid4().bytes, b"Calibration check failed."])

        subsystem._ExperimentClient__on_stop_event(uuid.uuid4(), payload, handle)

        assert begun == [True]
        assert completed == [b"EUV acquisition had no active capture to stop."]
        assert feedback == []
        assert subsystem._ExperimentClient__stop_handle is None
        assert subsystem._run is None


def test_simulator_change_rechecks_authority_after_status_response():
    subsystem = controller()
    commands = []
    subsystem._capture_command = lambda command, payload: commands.append(command) or {
        "capabilities": {"simulator_controls": True},
    }

    def cancelled():
        raise RuntimeError("operator disconnected")

    with pytest.raises(RuntimeError, match="operator disconnected"):
        subsystem._set_simulator_control(
            {"name": "laser_enabled", "enabled": True},
            handle=Handle(SimpleNamespace(check_active=cancelled)),
        )
    assert commands == ["status"]


def test_cancelled_queued_diagnostic_cannot_rearm_hardware():
    subsystem = controller()
    subsystem._diagnostic_start_pending = True

    def cancelled():
        raise RuntimeError("claim was revoked")

    handle = Handle(SimpleNamespace(begin=cancelled))
    subsystem._start_diagnostic = lambda *_args, **_kwargs: pytest.fail("cancelled command reached hardware")
    subsystem._control_requests.put(_AcquisitionControlRequest("diagnostic_start", {}, handle))
    subsystem._process_control_requests()

    assert handle.error == b"claim was revoked"
    assert not subsystem._diagnostic_start_pending


@pytest.mark.parametrize("action", ["start", "status", "stop", "recover"])
@pytest.mark.parametrize("cancelled", [False, True])
def test_intensity_commands_begin_once_when_worker_executes(action, cancelled):
    subsystem = controller()
    active, calls = [True], []
    owner = SimpleNamespace(lock=threading.RLock(), context_active=lambda _wire: active[0])
    context = _CommandContext(owner, object())
    handle = Handle(context)
    handle.feedback = lambda _value: None
    run_id = uuid.uuid4()
    subsystem._intensity_command = lambda payload, _handle: calls.append(payload) or b"completed"

    subsystem._on_intensity_command(uuid.uuid4(), json.dumps(dict(action=action, run_id=str(run_id))).encode(), handle)
    assert handle.error is None and calls == []
    # Authority can be revoked between receipt and execution. The worker must
    # begin the queued command exactly once, checking its current authority.
    active[0] = not cancelled
    subsystem._process_control_requests()

    if cancelled:
        assert calls == [] and handle.result is None
        assert b"cancelled or its claim is no longer active" in handle.error
    else:
        assert handle.error is None and handle.result == b"completed"
        assert calls == [dict(action=action, run_id=run_id, calibration=None)]
    assert subsystem._control_requests.empty()


def test_malformed_intensity_request_is_rejected_before_execution():
    subsystem = controller()
    handle = Handle(SimpleNamespace(begin=lambda: pytest.fail("Malformed command began")))
    handle.feedback = lambda _value: None
    subsystem._on_intensity_command(uuid.uuid4(), b'{"action":"stop"}', handle)
    assert handle.error is not None
    assert subsystem._control_requests.empty()


def test_cancelled_preinit_clears_queue_before_opening_capture():
    subsystem = controller()
    run = SimpleNamespace(session_id=None, run_id=uuid.uuid4())

    def cancelled():
        raise RuntimeError("claim was revoked")

    handle = Handle(SimpleNamespace(check_active=cancelled))
    subsystem._pending_preinit = (run, handle)
    subsystem._ExperimentClient__preinit_handle = handle
    subsystem._capture_command = lambda *_args: pytest.fail("cancelled preinit reached hardware")
    subsystem._process_pending_preinit()

    assert subsystem._pending_preinit is None
    assert b"claim was revoked" in handle.error


class Session:
    instances = []

    def __init__(self, subsystem, resources, *, mode, purpose):
        self.mode, self.closed, self.calls = mode, False, []
        self.state = "active"
        self.instances.append(self)

    def is_active(self):
        return not self.closed

    def get_state(self):
        return self.state

    def call(self, provider, payload, target):
        self.calls.append(provider)
        return object()

    def close(self):
        self.closed = True
        self.state = "released"
        completion = Completion()
        completion.call(self)
        return completion.get_handle()


def test_gui_retains_activity_for_followup_diagnostic_commands(monkeypatch):
    monkeypatch.setattr(acquisition_gui, "ResourceSession", Session)
    gui = object.__new__(acquisition_gui.AcquisitionGUI)
    gui._AcquisitionGUI__subsystem = object()
    gui._AcquisitionGUI__operator_session = SimpleNamespace(get_state=lambda: "active")
    gui._AcquisitionGUI__diagnostic_session = None
    select = gui._AcquisitionGUI__session_for_event

    activity = select(b"acquisition_test_start")
    assert activity.mode == b"activity"
    assert select(b"acquisition_test_flush") is activity
    assert select(b"acquisition_test_stop") is activity
    assert select(b"recover_orphaned_capture_session") is gui._AcquisitionGUI__operator_session


def test_cli_continuous_capture_keeps_activity_until_interrupt_then_stops(monkeypatch):
    Session.instances = []

    class Client:
        def __init__(self, *_args, **_kwargs):
            self.closed = False

        def when_ready(self):
            completion = Completion()
            completion.call()
            return completion.get_handle()

        def register_subsystem(self, *_args, **_kwargs):
            return SimpleNamespace(
                add_event_provider=lambda name: name,
                add_remote_kv=lambda *_args: SimpleNamespace(on_new_data_received=lambda _callback: None),
            )

        def ok(self):
            return True

        def close(self):
            self.closed = True

    monkeypatch.setattr(acquisition_cli.client, "DDSClient", Client)
    monkeypatch.setattr(acquisition_cli, "ResourceSession", Session)
    monkeypatch.setattr(acquisition_cli, "_wait_event_result", lambda *_args: "completed")

    def interrupt(_seconds):
        session = Session.instances[0]
        assert session.mode == b"activity" and not session.closed
        assert session.calls == [b"acquisition_test_start"]
        raise KeyboardInterrupt

    monkeypatch.setattr(acquisition_cli.time, "sleep", interrupt)
    assert acquisition_cli._call_acquisition_event(b"acquisition_test_start", b"", 1.0) == "completed"
    session = Session.instances[0]
    assert session.calls == [b"acquisition_test_start", b"acquisition_test_stop"]
    assert session.closed


@pytest.mark.parametrize("state", ["released", "failed", "invalid"])
def test_gui_explicit_operator_retry_replaces_failed_or_disconnected_session(monkeypatch, state):
    monkeypatch.setattr(acquisition_gui, "ResourceSession", Session)
    gui = object.__new__(acquisition_gui.AcquisitionGUI)
    gui._AcquisitionGUI__subsystem = object()
    old = Session(None, (), mode=b"operator", purpose="old")
    old.state = state
    gui._AcquisitionGUI__operator_session = old
    gui._AcquisitionGUI__diagnostic_session = None

    retry = gui._AcquisitionGUI__session_for_event(b"recover_orphaned_capture_session")

    assert retry is not old
    assert retry.mode == b"operator"
    assert old.closed


def test_gui_stop_after_disconnect_uses_new_operator_authority(monkeypatch):
    monkeypatch.setattr(acquisition_gui, "ResourceSession", Session)
    gui = object.__new__(acquisition_gui.AcquisitionGUI)
    gui._AcquisitionGUI__subsystem = object()
    activity = Session(None, (), mode=b"activity", purpose="interrupted capture")
    activity.state = "invalid"
    gui._AcquisitionGUI__diagnostic_session = activity
    gui._AcquisitionGUI__operator_session = None

    retry = gui._AcquisitionGUI__session_for_event(b"acquisition_test_stop")

    assert retry.mode == b"operator"
    assert activity.closed
    assert gui._AcquisitionGUI__diagnostic_session is None


@pytest.mark.parametrize("terminal_state", ["idle", "diagnostic_error"])
def test_cli_observes_capture_before_releasing_after_external_stop(monkeypatch, terminal_state):
    import json

    Session.instances = []
    callbacks = []

    class Client:
        def __init__(self, *_args, **_kwargs):
            pass

        def when_ready(self):
            completion = Completion()
            completion.call()
            return completion.get_handle()

        def register_subsystem(self, *_args, **_kwargs):
            return SimpleNamespace(
                add_event_provider=lambda name: name,
                add_remote_kv=lambda *_args: SimpleNamespace(on_new_data_received=callbacks.append),
            )

        def ok(self):
            return True

        def close(self):
            pass

    monkeypatch.setattr(acquisition_cli.client, "DDSClient", Client)
    monkeypatch.setattr(acquisition_cli, "ResourceSession", Session)

    def started(*_args):
        # A stale diagnostic/idle pair before the start response cannot release
        # the newly acquired activity.
        callbacks[0](b'{"state":"diagnostic_running"}')
        callbacks[0](b'{"state":"idle"}')
        return "capture armed"

    monkeypatch.setattr(acquisition_cli, "_wait_event_result", started)
    updates = iter(("idle", "diagnostic_running", "diagnostic_finalizing", terminal_state))
    observed = []

    def publish(_seconds):
        state = next(updates)
        observed.append(state)
        assert not Session.instances[0].closed
        callbacks[0](json.dumps({"state": state}).encode())

    monkeypatch.setattr(acquisition_cli.time, "sleep", publish)

    assert acquisition_cli._call_acquisition_event(b"acquisition_test_start", b"", 1.0) == "Diagnostic capture stopped; control released."
    assert observed == ["idle", "diagnostic_running", "diagnostic_finalizing", terminal_state]
    assert Session.instances[0].calls == [b"acquisition_test_start"]
    assert Session.instances[0].closed
