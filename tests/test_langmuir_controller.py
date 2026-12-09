"""Assembled Langmuir lifecycle over private DDS and simulated instruments."""
import threading
import time
from types import SimpleNamespace
import uuid

import pytest

from ipi_ecs.core.completion import Completion
from ipi_ecs.dds import client, subsystem, types
from ipi_ecs.dds.magics import EVENT_OK, EVENT_REJ
from ipi_ecs.dds.resources import RESOURCE_FAILED, RESOURCE_READY
from ipi_ecs.dds.server import _DDSServer
from ipi_ecs.gui import experiment_controller_gui as experiment_gui
from ipi_ecs.subsystems import experiment_controller as experiment_module
from ipi_ecs.subsystems.experiment_controller import ExperimentReader

from chamber_ctl.backends import Backend
from chamber_ctl.data.langmuir import iter_langmuir_waveforms
from chamber_ctl.data.langmuir_preview import LangmuirPreview
from chamber_ctl.langmuir import LangmuirSettings
from chamber_ctl.langmuir_bias import SimulatedBiasProvider
from chamber_ctl.subsystems import langmuir_controller as controller_module, uuids
from chamber_ctl.subsystems.source_session import _Task


def wait_until(predicate, timeout=12):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(.01)
    assert predicate(), "Langmuir test operation timed out"


def completed(operation, timeout=12):
    event = threading.Event()
    outcomes = []
    operation = operation.after() if hasattr(operation, "after") else operation
    operation.then(lambda value=None, **kwargs: (outcomes.append((True, value)), event.set())).catch(
        lambda *args, **kwargs: (outcomes.append((False, kwargs.get("reason", args))), event.set()))
    assert event.wait(timeout), "DDS completion timed out"
    assert outcomes[0][0], outcomes[0][1]
    return outcomes[0][1]


def finished(name, error=None):
    task = _Task(name, None)
    task.finish(error)
    return task


class NullLogger:
    def log(self, *_args, **_kwargs):
        pass

    def begin_event(self, *_args, **_kwargs):
        return str(uuid.uuid4())

    def end_event(self, *_args, **_kwargs):
        pass


class NullLogSocket:
    def connect(self, _address): pass
    def start(self): pass
    def close(self): pass


class Source:
    """Completed source effects; actual source ordering has its own DDS tests."""
    def __init__(self, get_subsystem):
        self.get_subsystem = get_subsystem
        self.calls = []
        self.active = False
        self.closed = False

    def acquire(self, _run=None):
        self.calls.append("acquire")
        return finished("Source ownership")

    def prepare(self, _run):
        self.calls.append("prepare")
        resource = completed(self.get_subsystem().get_resource(uuids.UUID_LANGMUIR_CONTROLLER, b"control"))
        status = completed(resource.get_status())
        assert any(claim.get_state() == b"active" for claim in status.get_claims()), "Preparation ran without ownership"
        return finished("Source prepare")

    def start(self, _run):
        self.active = True
        self.calls.append("start")
        return finished("Source start")

    def before_stop(self, _run):
        self.active = False
        self.calls.append("block")
        return finished("Source block")

    def cleanup(self, _run):
        self.active = False
        self.calls.append("cleanup")
        return finished("Source cleanup")

    def continue_run(self, _run):
        return self.active, "Source not running" if not self.active else None

    def close(self):
        self.closed = True
        return finished("Source close")


@pytest.fixture
def stack(monkeypatch, tmp_path):
    logger = NullLogger()
    server = _DDSServer("127.0.0.1", port=0, logger=logger)
    server.start()
    port = server._DDSServer__server._TCPServer__socket.getsockname()[1]
    original = client.DDSClient
    clients = []
    def connect(*_args, **_kwargs):
        peer = original(uuid.uuid4(), "127.0.0.1", port=port, logger=logger)
        clients.append(peer)
        return peer
    monkeypatch.setattr(client, "DDSClient", connect)
    monkeypatch.setattr(experiment_module, "tcp", SimpleNamespace(TCPClientSocket=NullLogSocket))
    monkeypatch.setattr(experiment_module, "LogClient", lambda *_args, **_kwargs: logger)
    monkeypatch.setattr(experiment_gui, "TCPClientSocket", NullLogSocket)
    monkeypatch.setattr(experiment_gui, "LogClient", lambda *_args, **_kwargs: logger)
    monkeypatch.setattr(controller_module, "SourceSession", Source)
    # Keep the completion adapter used during explicit recovery on the fake.
    from chamber_ctl.subsystems.source_session import SourceSession
    Source._await = staticmethod(SourceSession._await)
    directory = tmp_path / "datasets"
    directory.mkdir()
    controller = controller_module.LangmuirController(str(directory), backend=Backend.SIMULATION)
    stop = threading.Event()
    def publish():
        while not stop.wait(.03):
            controller.bind()
    publisher = threading.Thread(target=publish, daemon=True)
    publisher.start()
    interface = experiment_gui.ExperimentInterface("langmuir", uuids.UUID_LANGMUIR_CONTROLLER,
                                                     exp_settings_type=LangmuirSettings)
    observer = connect()
    completed(observer.when_ready())
    observer_handle = observer.register_subsystem("Isolated Langmuir test observer", uuid.uuid4())
    wait_until(lambda: controller._bound and interface.get_state() is not None)
    resource = completed(observer_handle.get_resource(uuids.UUID_LANGMUIR_CONTROLLER, b"control"))
    wait_until(lambda: completed(resource.get_status()).get_state() == RESOURCE_READY)
    for key, value in dict(bias_start_v=-1, bias_stop_v=1, bias_step_v=1, captures_per_bias=3,
                           settle_seconds=0, sample_rate_hz=1e6).items():
        completed(interface.set_kw(key, str(value)))
    try:
        yield SimpleNamespace(controller=controller, interface=interface, resource=resource,
                              directory=directory, observer=observer_handle)
    finally:
        controller.close()
        stop.set()
        publisher.join(2)
        interface.close()
        for peer in reversed(clients):
            if not peer._DDSClient__socket.is_closed():
                peer.close()
        server.close()


def wait_run_finished(stack):
    wait_until(lambda: stack.controller._ExperimentController__current_run is None
               and stack.controller._ExperimentController__resource_session is None)
    assert stack.controller.sweep.snapshot()["output_off_confirmed"]
    assert not stack.controller.sweep.snapshot()["recovery_required"]
    assert stack.controller.source is None or not stack.controller.source.active


def test_complete_simulated_sweep_persists_all_waveforms_and_can_run_again(stack):
    identities = []
    for _ in range(2):
        event = stack.interface.start_experiment()
        completed(event)
        assert event.get_state(uuids.UUID_LANGMUIR_CONTROLLER) == EVENT_OK, event.get_result(uuids.UUID_LANGMUIR_CONTROLLER)
        wait_run_finished(stack)
        state = stack.controller.sweep.snapshot()
        assert state["captured"] == state["requested"] == 9
        assert state["state"] == "completed"
        identities.append(state["run_id"])
    assert identities[0] != identities[1]
    reader = ExperimentReader(str(stack.directory), "langmuir")
    try:
        for identity in identities:
            record = reader.get_run(uuid.UUID(identity))
            batches = list(iter_langmuir_waveforms(record.get_record()))
            assert len(batches) == 3
            assert sum(batch.count for batch in batches) == 9
            assert [batch.metadata["bias_v"] for batch in batches] == [-1, 0, 1]
            assert all(set(batch.channels) == {1, 2} for batch in batches)
    finally:
        reader.close()
    assert stack.controller.source.calls.count("prepare") == 2
    assert stack.controller.source.calls[:3] == ["acquire", "prepare", "start"]
    assert stack.controller.source.calls.count("cleanup") >= 2


def test_single_point_saves_all_batches_publishes_completed_point_and_preserves_sweep(stack):
    previews = []
    preview = stack.observer.add_remote_kv(uuids.UUID_LANGMUIR_CONTROLLER, subsystem.KVDescriptor(
        types.ByteTypeSpecifier(), b"langmuir_preview", True, True, False))
    preview.on_new_data_received(lambda value: previews.append(LangmuirPreview.decode(value)))
    for key, value in dict(acquisition_mode="single_point", test_bias_v=-17.5, test_captures=503).items():
        completed(stack.interface.set_kw(key, str(value)))
    completed(stack.interface.start_experiment())
    wait_run_finished(stack)
    state = stack.controller.sweep.snapshot()
    assert state["captured"] == state["requested"] == 503
    assert stack.controller.source is None
    wait_until(lambda: any(item.metadata["run_id"] == state["run_id"] for item in previews))
    displayed = [item for item in previews if item.metadata["run_id"] == state["run_id"]]
    assert len(displayed) == 1
    assert displayed[0].metadata["bias_v"] == -17.5
    assert displayed[0].metadata["total_count"] == 503
    reader = ExperimentReader(str(stack.directory), "langmuir")
    try:
        record = reader.get_run(uuid.UUID(state["run_id"]))
        batches = list(iter_langmuir_waveforms(record.get_record()))
        assert [batch.count for batch in batches] == [500, 3]
        assert [batch.metadata["shot_start"] for batch in batches] == [0, 500]
        assert all(batch.metadata["bias_v"] == -17.5 for batch in batches)
        assert all(set(batch.channels) == {1, 2} for batch in batches)
    finally:
        reader.close()

    completed(stack.interface.set_kw("acquisition_mode", "sweep"))
    completed(stack.interface.start_experiment())
    wait_run_finished(stack)
    next_state = stack.controller.sweep.snapshot()
    assert next_state["run_id"] != state["run_id"]
    assert next_state["captured"] == next_state["requested"] == 9
    reader = ExperimentReader(str(stack.directory), "langmuir")
    try:
        batches = list(iter_langmuir_waveforms(reader.get_run(uuid.UUID(next_state["run_id"])).get_record()))
        assert [batch.metadata["bias_v"] for batch in batches] == [-1., 0., 1.]
    finally:
        reader.close()
    assert stack.controller.source.calls.count("prepare") == 1
    assert stack.controller.source.calls.count("cleanup") == 1
    source_calls = list(stack.controller.source.calls)
    completed(stack.interface.set_kw("acquisition_mode", "single_point"))
    completed(stack.interface.start_experiment())
    wait_run_finished(stack)
    assert stack.controller.sweep.snapshot()["captured"] == 503
    assert stack.controller.source.calls == source_calls


@pytest.mark.parametrize("mode", ["sweep", "single_point"])
def test_cancel_during_bias_settling_turns_output_off_and_allows_next_run(stack, mode):
    completed(stack.interface.set_kw("acquisition_mode", mode))
    completed(stack.interface.set_kw("settle_seconds", "5"))
    completed(stack.interface.start_experiment())
    wait_until(lambda: stack.controller.sweep.snapshot()["state"] == "settling")
    stop = stack.interface.stop_experiment("Cancel settling test")
    completed(stop)
    assert stop.get_state(uuids.UUID_LANGMUIR_CONTROLLER) == EVENT_OK
    wait_run_finished(stack)
    assert stack.controller.sweep.snapshot()["captured"] == 0
    assert stack.controller.sweep.snapshot()["state"] == "cancelled"
    if mode == "single_point":
        assert stack.controller.source is None


def test_single_point_bias_failure_does_not_connect_to_source(stack):
    class FaultyBias(SimulatedBiasProvider):
        def readback(self):
            raise RuntimeError("Test Keithley configuration mismatch")
    stack.controller.sweep.bias_factory = FaultyBias
    completed(stack.interface.set_kw("acquisition_mode", "single_point"))
    completed(stack.interface.start_experiment())
    wait_run_finished(stack)
    assert stack.controller.sweep.snapshot()["state"] == "failed"
    assert "configuration mismatch" in stack.controller.sweep.snapshot()["reason"]
    assert stack.controller.source is None


def test_single_point_close_has_no_source_helper_to_shutdown(stack):
    completed(stack.interface.set_kw("acquisition_mode", "single_point"))
    completed(stack.interface.set_kw("test_captures", "3"))
    completed(stack.interface.start_experiment())
    wait_run_finished(stack)
    operation = stack.controller._close()
    completed(operation)
    assert operation.get_event_state() == EVENT_OK
    assert stack.controller.source is None


def test_idle_progress_is_republished_and_active_run_rejects_recovery(stack):
    original = stack.controller._last_publish
    wait_until(lambda: stack.controller._last_publish > original + .8)
    completed(stack.interface.set_kw("settle_seconds", "5"))
    completed(stack.interface.start_experiment())
    recovery = stack.observer.add_event_provider(b"recover_langmuir").call(b"", [uuids.UUID_LANGMUIR_CONTROLLER])
    completed(recovery)
    assert recovery.get_state(uuids.UUID_LANGMUIR_CONTROLLER) == EVENT_REJ
    assert b"Stop the active" in recovery.get_result(uuids.UUID_LANGMUIR_CONTROLLER)
    completed(stack.interface.stop_experiment("Finish recovery-admission test"))
    wait_run_finished(stack)


def test_close_hook_attempts_source_close_even_when_cleanup_fails():
    controller = object.__new__(controller_module.LangmuirController)
    source = Source(lambda: None)
    controller.source = source
    controller.sweep = SimpleNamespace(close_preview=lambda: None)
    controller._cleanup = lambda _run: finished("Failed cleanup", RuntimeError("Bias state uncertain"))
    operation = controller._close()
    completed(operation)
    assert operation.get_event_state() == EVENT_REJ
    assert b"Bias state uncertain" in operation.get_reason()
    assert source.closed


def test_source_cleanup_obligation_survives_failure_until_explicit_recovery():
    controller = object.__new__(controller_module.LangmuirController)
    calls = []
    controller._source_cleanup_required = True
    def cleanup_source(run):
        calls.append(run)
        return finished("Source cleanup", RuntimeError("Source OFF unconfirmed") if len(calls) == 1 else None)
    controller.source = SimpleNamespace(cleanup=cleanup_source)
    controller.sweep = SimpleNamespace(request_stop=lambda: None,
        cleanup=lambda _run: finished("Bias cleanup"), _update=lambda **_kwargs: None)
    operation = controller._cleanup("original sweep")
    completed(operation)
    assert operation.get_event_state() == EVENT_REJ
    assert controller._source_cleanup_required
    operation = controller._cleanup(None)
    completed(operation)
    assert operation.get_event_state() == EVENT_OK
    assert not controller._source_cleanup_required
    # Further instrument recovery does not revisit the released source.
    completed(controller._cleanup(None))
    assert calls == ["original sweep", None]


@pytest.mark.parametrize("mode", ["sweep", "single_point"])
def test_failed_release_requires_explicit_recovery_then_second_run_succeeds(stack, mode):
    completed(stack.interface.set_kw("acquisition_mode", mode))
    stack.controller._control.on_release(lambda _claim, _reason, request: request.fail(b"Test cleanup unconfirmed"))
    completed(stack.interface.start_experiment())
    wait_until(lambda: any(claim.get_state() == b"cleanup_failed" for claim in completed(stack.resource.get_status()).get_claims()))
    wait_until(lambda: stack.controller.sweep.snapshot()["recovery_required"])
    assert stack.controller._ExperimentController__resource_session is not None
    rejected = stack.interface.start_experiment()
    completed(rejected)
    assert rejected.get_state(uuids.UUID_LANGMUIR_CONTROLLER) == EVENT_REJ
    stack.controller._control.on_release(stack.controller._release)
    recovery = stack.observer.add_event_provider(b"recover_langmuir").call(b"", [uuids.UUID_LANGMUIR_CONTROLLER])
    completed(recovery)
    assert recovery.get_state(uuids.UUID_LANGMUIR_CONTROLLER) == EVENT_OK, recovery.get_result(uuids.UUID_LANGMUIR_CONTROLLER)
    wait_run_finished(stack)
    assert completed(stack.resource.get_status()).get_state() == RESOURCE_READY
    second = stack.interface.start_experiment()
    completed(second)
    assert second.get_state(uuids.UUID_LANGMUIR_CONTROLLER) == EVENT_OK
    wait_run_finished(stack)
    if mode == "single_point":
        assert stack.controller.source is None
