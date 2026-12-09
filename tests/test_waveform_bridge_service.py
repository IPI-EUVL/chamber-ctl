from types import SimpleNamespace
import threading
import time
import queue
from uuid import uuid4

import pytest

from chamber_ctl.interfaces.waveform_capture import OwnedWaveformSource
from chamber_ctl.langmuir import LangmuirSettings
from chamber_ctl.subsystems.waveform_bridge import WaveformBridge
from chamber_ctl.subsystems.euv_acquisition_controller import EuvAcquisitionSubsystem
from euv_acquisition.service import AcquisitionClient
from euv_acquisition.waveform_service import build_server
from euv_acquisition.waveform_store import WaveformManifest, read_waveforms
from euv_acquisition.waveforms import WaveformCaptureError


@pytest.fixture
def connected(tmp_path):
    server = build_server(backend="simulated", spool=tmp_path / "spool", source_id="bridge-test",
                          control_port=0, artifact_port=0)
    server.start()
    client = AcquisitionClient(server.control_address, server.artifact_address)
    client.connect()
    owner = SimpleNamespace(_capture_client=client, _run=None, _diagnostic=None, _log=lambda *_a, **_kw: None)
    bridge = WaveformBridge(owner)
    request = dict(action="open", host=server.control_address[0], control_port=server.control_address[1],
                   artifact_port=server.artifact_address[1], source_kind="simulated", source_id="bridge-test")
    try:
        yield server, client, bridge, request
    finally:
        client.close()
        server.close()


def completed(bridge, identity):
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        status = bridge.command(dict(action="status", capture_id=identity))
        if status["state"] != "capturing":
            return status
        time.sleep(.01)
    pytest.fail("Capture did not complete")


def test_bridge_reuses_existing_service_connection_and_preserves_all_channels(connected):
    _, client, bridge, request = connected
    status = bridge.command(request)
    assert bridge.borrowed and bridge.client is client
    assert status["source_id"] == "bridge-test"
    identity = str(uuid4())
    settings = LangmuirSettings()
    bridge.command(dict(action="start", capture_id=identity, count=4, config=settings.capture_config().to_dict()))
    assert completed(bridge, identity)["state"] == "completed"
    result = bridge.command(dict(action="fetch", capture_id=identity))
    batch = read_waveforms(result["path"], manifest=WaveformManifest.from_dict(result["manifest"]))
    assert batch.count == 4 and set(batch.channels) == {1, 2}
    with pytest.raises(RuntimeError, match="unacknowledged"):
        bridge.cleanup()
    bridge.command(dict(action="acknowledge", capture_id=identity))
    bridge.cleanup()
    assert client.command("status")["source_id"] == "bridge-test"


def test_rejected_start_clears_identity_after_confirmed_absence(connected):
    _, _, bridge, request = connected
    bridge.command(request)
    with pytest.raises(RuntimeError, match="positive"):
        bridge.command(dict(action="start", capture_id=str(uuid4()), count=0,
                            config=LangmuirSettings().capture_config().to_dict()))
    assert bridge.capture_id is None
    bridge.cleanup()


def test_start_uncertainty_preserves_identity():
    bridge = WaveformBridge(SimpleNamespace())
    class Broken:
        def command(self, *_):
            raise ConnectionError("lost connection")
    bridge.client = Broken()
    identity = str(uuid4())
    with pytest.raises(ConnectionError):
        bridge.command(dict(action="start", capture_id=identity, count=1, config={}))
    assert bridge.capture_id == identity


def test_failed_open_without_artifact_is_acknowledged_before_exception(connected):
    server, _, bridge, request = connected
    class Broken:
        def open(self):
            raise RuntimeError("instrument unplugged")
        def close(self):
            pass
    server._waveforms._factory = lambda config: Broken()
    bridge.command(request)
    source = object.__new__(OwnedWaveformSource)
    source.settings = LangmuirSettings()
    source._stop = threading.Event()
    source._command = lambda action, **value: bridge.command(dict(action=action, **value))
    source.capture_id = None
    with pytest.raises(WaveformCaptureError, match="instrument unplugged") as error:
        source.capture(2, threading.Event())
    assert error.value.partial is None
    assert source.capture_id is None and bridge.capture_id is None
    bridge.cleanup()


def test_actual_source_identity_is_checked_before_capture(connected):
    _, client, bridge, request = connected
    with pytest.raises(ValueError, match="mismatch"):
        bridge.command(request | {"source_id": "wrong-instrument"})
    assert bridge.client is None
    assert client.command("status")["source_id"] == "bridge-test"


def test_matching_control_port_with_wrong_artifact_port_is_rejected(connected):
    _, _, bridge, request = connected
    with pytest.raises(ValueError, match="artifact port"):
        bridge.command(request | {"artifact_port": request["artifact_port"] + 1})


def test_lost_acknowledgement_reply_can_be_recovered_after_artifact_was_saved(connected):
    _, client, bridge, request = connected
    bridge.command(request)
    identity = str(uuid4())
    bridge.command(dict(action="start", capture_id=identity, count=2,
                        config=LangmuirSettings().capture_config().to_dict()))
    completed(bridge, identity)
    bridge.command(dict(action="fetch", capture_id=identity))
    class LostReply:
        first = True
        def command(self, name, payload):
            result = client.command(name, payload)
            if name == "waveform_acknowledge" and self.first:
                self.first = False
                raise TimeoutError("acknowledgement reply lost")
            return result
    bridge.client = LostReply()
    source = object.__new__(OwnedWaveformSource)
    source.capture_id = identity
    source._command = lambda action, **value: bridge.command(dict(action=action, **value))
    with pytest.raises(TimeoutError):
        source.acknowledge()
    assert bridge.capture_id == identity
    assert source.recover()["state"] == "acknowledged"
    assert bridge.capture_id is None and source.capture_id is None
    bridge.cleanup()


def test_explicit_recovery_adopts_retained_capture_without_starting_another(connected):
    server, client, bridge, request = connected
    bridge.command(request)
    identity = str(uuid4())
    bridge.command(dict(action="start", capture_id=identity, count=2,
                        config=LangmuirSettings().capture_config().to_dict()))
    completed(bridge, identity)
    bridge.cleanup(allow_retained=True)
    replacement = WaveformBridge(bridge.owner)
    with pytest.raises(RuntimeError, match="retained"):
        replacement.command(request)
    replacement.command(request | {"recovery_capture_id": identity})
    source = object.__new__(OwnedWaveformSource)
    source.capture_id = identity
    source._command = lambda action, **value: replacement.command(dict(action=action, **value))
    batch = source.fetch_recovery()
    assert batch.count == 2
    assert source.recovery_status["state"] == "completed"
    assert server._waveforms.status()["captures"][0]["capture_id"] == identity
    source.acknowledge()
    replacement.cleanup()
    assert client.command("status")["waveform_capture"]["captures"] == []


def test_capture_intent_must_persist_before_sending_start():
    source = object.__new__(OwnedWaveformSource)
    source.capture_id = None
    commands = []
    source._command = lambda *args, **kwargs: commands.append((args, kwargs))
    def failed_intent(capture_id, count):
        assert capture_id and count == 3
        raise OSError("experiment library full")
    source.before_capture = failed_intent
    with pytest.raises(OSError, match="library full"):
        source.capture(3, threading.Event())
    assert commands == [] and source.capture_id is None


def test_alternate_waveform_cleanup_does_not_require_primary_digitizer_connection():
    owner = object.__new__(EuvAcquisitionSubsystem)
    owner._run_lock = threading.RLock()
    owner._run = owner._diagnostic = None
    owner._ownership_cleanup_requests = queue.Queue()
    completed = []
    handle = SimpleNamespace(ret=completed.append, fail=lambda reason: pytest.fail(str(reason)))
    owner._ownership_cleanup_pending = (b"Langmuir activity ended", handle)
    owner._ensure_capture_client = lambda **_kw: pytest.fail("unselected primary digitizer was contacted")
    owner._waveforms = SimpleNamespace(activity_used=True, cleanup=lambda **_kw: None)

    owner._process_ownership_cleanup()

    assert completed and owner._ownership_cleanup_pending is None
    assert not owner._waveforms.activity_used


@pytest.mark.parametrize("pending", [False, True])
def test_finite_activity_or_queued_open_skips_offline_primary_reconnection(pending):
    owner = object.__new__(EuvAcquisitionSubsystem)
    owner._capture_client = None
    owner._waveforms = WaveformBridge(owner)
    owner._waveforms.activity_used = not pending
    if pending:
        owner._waveforms.requests.put((dict(action="open"), None))
    owner._ensure_capture_client = lambda **_kw: pytest.fail("unrelated connection retry would stall finite capture")
    owner._maintain_capture_connection()


def test_finite_activity_keeps_connected_idle_primary_heartbeat_without_status_poll():
    owner = object.__new__(EuvAcquisitionSubsystem)
    heartbeats = []
    owner._capture_client = SimpleNamespace(heartbeat_if_due=lambda: heartbeats.append(True),
        command=lambda *_a, **_kw: pytest.fail("primary status polling must not block waveform capture"))
    owner._waveforms = WaveformBridge(owner)
    owner._waveforms.activity_used = True
    owner._maintain_capture_connection()
    assert heartbeats == [True]


def test_failed_heartbeat_does_not_starve_queued_close_command():
    messages, commands, completed = [], [], []
    owner = SimpleNamespace(_log=lambda message, **_kw: messages.append(message),
                            _check_control_request=lambda _handle: None)
    bridge = WaveformBridge(owner)
    def failed():
        raise ConnectionError("disconnected")
    bridge.client = SimpleNamespace(heartbeat_if_due=failed)
    bridge.command = lambda request, **_kw: commands.append(request) or {"closed": True}
    bridge.requests.put((dict(action="close"), SimpleNamespace(ret=completed.append, fail=pytest.fail)))
    bridge.process()
    assert commands == [dict(action="close")] and completed
    assert len(messages) == 1


def test_waveform_download_reports_progress_without_flooding_dds(tmp_path, monkeypatch):
    import chamber_ctl.subsystems.waveform_bridge as module

    clock = [0.0]
    feedback, completed = [], []
    owner = SimpleNamespace(_check_control_request=lambda _: None,
                            _log=lambda *_a, **_kw: None)
    bridge = WaveformBridge(owner)
    identity = str(uuid4())
    bridge.capture_id = identity
    bridge.directory = tmp_path
    def fetch(capture_id, destination, *, progress):
        assert str(capture_id) == identity and destination == tmp_path
        for timestamp, received in ((.1, 100), (.6, 200), (.7, 300), (1.2, 400), (1.21, 500)):
            clock[0] = timestamp
            progress(received, 500)
        return SimpleNamespace(to_dict=lambda: {}, filename="wave.h5")
    bridge.client = SimpleNamespace(heartbeat_if_due=lambda: None, fetch_waveform=fetch)
    handle = SimpleNamespace(feedback=lambda value: feedback.append((clock[0], value)),
                             ret=completed.append, fail=lambda reason: pytest.fail(str(reason)))
    bridge.requests.put((dict(action="fetch", capture_id=identity), handle))
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    bridge.process()
    assert [timestamp for timestamp, _ in feedback] == [.6, 1.2, 1.21]
    assert all(b"Downloading waveforms" in message for _, message in feedback)
    assert len(completed) == 1


@pytest.mark.parametrize("action,capture_timeout,duration,times_out", [
    ("fetch", 60, 60, False), ("fetch", 60, 310, True),
    ("fetch", 600, 400, False), ("status", 60, 40, True),
])
def test_waveform_download_has_a_longer_bounded_deadline(action, capture_timeout, duration, times_out, monkeypatch):
    import chamber_ctl.interfaces.waveform_capture as module
    from ipi_ecs.dds.magics import EVENT_OK

    clock, cancelled = [0.0], []
    def sleep(_seconds):
        clock[0] += 10
    event = SimpleNamespace(is_in_progress=lambda: clock[0] < duration,
        cancel=cancelled.append, get_state=lambda _: EVENT_OK, get_result=lambda _: b"{}")
    source = object.__new__(OwnedWaveformSource)
    source.settings = SimpleNamespace(data={"capture_timeout_seconds": capture_timeout})
    source.provider = object()
    source.scope = SimpleNamespace(call=lambda *_a, **_kw: event)
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: clock[0], sleep=sleep))
    if times_out:
        with pytest.raises(TimeoutError, match="requires recovery"):
            source._command(action)
        assert len(cancelled) == 1
    else:
        assert source._command(action) == {}
        assert cancelled == []
