from pathlib import Path
from types import SimpleNamespace
import time
from uuid import uuid4

import pytest

from chamber_ctl.langmuir import LangmuirSettings
from chamber_ctl.subsystems.waveform_bridge import WaveformBridge
from euv_acquisition.service import AcquisitionClient


def local_request(**extra):
    return dict(action="open", deployment="local", source_kind="simulated", source_id="",
                host="unused", control_port=1, artifact_port=2, **extra)


@pytest.fixture
def bridge(tmp_path):
    messages, statuses = [], []
    owner = SimpleNamespace(_data_path=str(tmp_path / "datasets"), _capture_client=None,
        _run=None, _diagnostic=None, _log=lambda message, **kw: messages.append((message, kw)),
        _subsystem=SimpleNamespace(put_status_item=statuses.append))
    value = WaveformBridge(owner)
    value.test_messages, value.test_statuses = messages, statuses
    try:
        yield value
    finally:
        value.shutdown()


def capture(bridge):
    identity = str(uuid4())
    settings = LangmuirSettings()
    settings.data.update(sample_rate_hz=1e6, window_seconds=.0001)
    bridge.command(dict(action="start", capture_id=identity, count=3,
                        config=settings.capture_config().to_dict()))
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        status = bridge.command(dict(action="status", capture_id=identity))
        if status["state"] == "completed":
            return identity
        time.sleep(.01)
    pytest.fail("Managed capture did not finish")


def test_local_open_starts_one_child_and_reuses_it_across_activities(bridge):
    status = bridge.command(local_request())
    assert status["source_id"] == "simulated-local"
    worker = bridge._local_worker
    assert worker.status()["pid"] and bridge.worker_status["state"] == "running"
    assert worker.control_address[0] == "127.0.0.1"
    assert worker.control_address[1] not in (1, 2)
    identity = capture(bridge)
    fetched = bridge.command(dict(action="fetch", capture_id=identity))
    assert Path(fetched["path"]).is_file()
    bridge.command(dict(action="acknowledge", capture_id=identity))
    bridge.cleanup()
    bridge.command(local_request())
    assert bridge._local_worker is worker
    bridge.cleanup()
    bridge.shutdown()
    assert worker.status()["state"] == "stopped"


def test_local_retained_artifact_survives_subsystem_restart_and_blocks_switch(bridge):
    bridge.command(local_request())
    identity = capture(bridge)
    spool = bridge._local_worker.spool
    bridge.shutdown()
    replacement = WaveformBridge(bridge.owner)
    try:
        with pytest.raises(RuntimeError, match="retained"):
            replacement.command(local_request())
        assert replacement._local_worker.spool == spool
        request = local_request()
        request["source_id"] = "another-scope"
        with pytest.raises(RuntimeError, match="retained"):
            replacement.command(request)
        replacement.command(local_request(recovery_capture_id=identity))
        state = replacement.command(dict(action="recover", capture_id=identity))
        assert state["manifest"] is not None
        fetched = replacement.command(dict(action="fetch", capture_id=identity))
        assert Path(fetched["path"]).is_file()
        replacement.command(dict(action="acknowledge", capture_id=identity))
        replacement.cleanup()
        replacement.command(request)
        assert replacement._local_key == ("simulated", "another-scope")
    finally:
        replacement.shutdown()


def test_worker_crash_reports_failure_and_only_explicit_recovery_restarts(bridge):
    bridge.command(local_request())
    identity = capture(bridge)
    worker = bridge._local_worker
    worker._process.terminate()
    worker._process.join(5)
    bridge.process()
    assert bridge.worker_status["state"] == "failed"
    assert bridge._local_worker is worker
    assert any(fields.get("level") == "ERROR" for _, fields in bridge.test_messages)
    bridge.command(dict(action="recover", capture_id=identity))
    assert bridge._local_worker is not worker
    assert bridge.worker_status["state"] == "running"
    fetched = bridge.command(dict(action="fetch", capture_id=identity))
    assert Path(fetched["path"]).is_file()
    bridge.command(dict(action="acknowledge", capture_id=identity))
    bridge.cleanup()


def test_remote_endpoint_does_not_construct_local_worker(bridge, monkeypatch):
    def forbidden(**kwargs):
        pytest.fail("Remote acquisition must not launch a local worker")
    bridge._worker_factory = forbidden
    request = dict(local_request(), deployment="remote")
    monkeypatch.setattr(AcquisitionClient, "connect", lambda *_: (_ for _ in ()).throw(ConnectionError("remote unavailable")))
    with pytest.raises(ConnectionError, match="remote unavailable"):
        bridge.command(request)
    assert bridge._local_worker is None


def test_discovery_starts_worker_without_claim_or_instrument_selection(bridge):
    # A simulation worker has no VISA enumerator, but reaches capability checking
    # without claiming the resource or opening/starting a waveform capture.
    request = dict(local_request(), action="discover")
    with pytest.raises(ValueError, match="does not support VISA"):
        bridge.command(request)
    assert bridge.client is None and not bridge.activity_used
    assert bridge._local_client.command("status", {})["waveform_capture"]["captures"] == []


def test_local_spool_identity_cannot_escape_the_data_library(bridge):
    request = dict(local_request(), source_id="../../elsewhere")
    bridge.command(request)
    spool = Path(bridge._local_worker.spool)
    assert spool.is_relative_to(Path(bridge.owner._data_path).parent / "acquisition-spool")
    assert "elsewhere" not in spool.parts


def test_explicit_recovery_replaces_live_worker_after_transport_timeout(bridge, monkeypatch):
    bridge.command(local_request())
    identity = capture(bridge)
    worker = bridge._local_worker
    command = bridge.client.command
    def timeout_on_stop(name, payload):
        if name == "waveform_stop":
            raise TimeoutError("Timed out waiting for waveform_stop response.")
        return command(name, payload)
    monkeypatch.setattr(bridge.client, "command", timeout_on_stop)
    with pytest.raises(TimeoutError):
        bridge.cleanup()
    assert bridge._local_transport_error
    bridge.command(dict(action="recover", capture_id=identity))
    assert bridge._local_worker is not worker
    assert worker.status()["state"] == "stopped"
    assert bridge._local_transport_error is None
    bridge.command(dict(action="acknowledge", capture_id=identity))
    bridge.cleanup()


def test_disconnected_primary_scope_still_prevents_duplicate_owner(bridge):
    from chamber_ctl.data.calibration import SourceKey
    bridge.owner._source_key = SourceKey("siglent", "siglent-primary")
    with pytest.raises(ValueError, match="existing owner"):
        bridge.command(dict(local_request(), source_kind="siglent"))
    assert bridge._local_worker is None


def test_shutdown_during_start_waits_for_child_and_blocks_late_commands(bridge):
    import threading
    entered, release = threading.Event(), threading.Event()
    closed, failures = [], []
    class Worker:
        def __init__(self, **_kwargs):
            self.control_address = ("127.0.0.1", 1)
            self.artifact_address = ("127.0.0.1", 2)
        def start(self):
            entered.set()
            assert release.wait(3)
            return self.control_address, self.artifact_address
        def status(self):
            return dict(state="stopped" if closed else "running", pid=1234, error=None)
        def close(self):
            closed.append(True)
    class Client:
        def __init__(self, address, artifact):
            self.control_address, self.artifact_address = address, artifact
        def connect(self): pass
        def close(self): pass
        def command(self, *_args):
            return dict(source_kind="simulated", source_id="simulated-local", capabilities=dict(finite_waveforms=True))
    bridge._worker_factory, bridge.client_factory = Worker, Client
    def start():
        try:
            bridge.command(local_request())
        except Exception as exc:
            failures.append(exc)
    starter = threading.Thread(target=start)
    starter.start()
    assert entered.wait(3)
    shutdown = threading.Thread(target=bridge.shutdown)
    shutdown.start()
    assert bridge._closing.wait(3)
    release.set()
    starter.join(3)
    shutdown.join(3)
    assert not starter.is_alive() and not shutdown.is_alive()
    assert closed and bridge.client is None
    with pytest.raises(RuntimeError, match="shutting down"):
        bridge.command(local_request())
