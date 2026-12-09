import json
import threading
from types import SimpleNamespace

import pytest

from chamber_ctl.backends import Backend
from chamber_ctl.subsystems.langmuir_controller import LangmuirController
from chamber_ctl.subsystems.waveform_bridge import WaveformBridge


class Request:
    def __init__(self):
        self.done = threading.Event()
        self.value = self.error = None

    def ret(self, value):
        self.value = json.loads(value)
        self.done.set()

    def fail(self, reason):
        self.error = reason.decode()
        self.done.set()

    def feedback(self, value):
        pass


def controller():
    result = LangmuirController.__new__(LangmuirController)
    result.backend = Backend.HARDWARE
    result.sweep = SimpleNamespace(_operations=threading.Lock(), bias=None, capture=None)
    result._ExperimentController__current_run = None
    result._recovering = False
    return result


def test_bias_discovery_runs_off_dds_thread_and_serializes_with_instrument_work(monkeypatch):
    owner = controller()
    entered, finish = threading.Event(), threading.Event()
    def discover():
        entered.set()
        assert finish.wait(2)
        return ("USB0::KEITHLEY::INSTR",)
    monkeypatch.setattr("euv_acquisition.visa.discover_visa_resources", discover)
    result = Request()
    owner._discover_instruments(None, b"{}", result)
    try:
        assert entered.wait(2)
        assert owner.sweep._operations.locked()
        duplicate = Request()
        owner._discover_instruments(None, b"{}", duplicate)
        assert "already in progress" in duplicate.error
        assert not result.done.is_set()
    finally:
        finish.set()
    assert result.done.wait(2)
    assert result.error is None
    assert result.value["resources"] == ["USB0::KEITHLEY::INSTR"]
    assert result.value["host"]
    assert not owner.sweep._operations.locked()


@pytest.mark.parametrize("busy", ["run", "bias", "capture", "recovery", "simulation"])
def test_bias_discovery_does_not_touch_visa_during_run_or_cleanup(monkeypatch, busy):
    owner = controller()
    if busy in ("bias", "capture"):
        setattr(owner.sweep, busy, object())
    elif busy == "run":
        owner._ExperimentController__current_run = object()
    elif busy == "recovery":
        owner._recovering = True
    else:
        owner.backend = Backend.SIMULATION
    monkeypatch.setattr("euv_acquisition.visa.discover_visa_resources", lambda: pytest.fail("VISA touched"))
    result = Request()
    owner._discover_instruments(None, b"{}", result)
    assert result.done.wait(2)
    assert result.error
    assert not owner.sweep._operations.locked()


def test_bias_discovery_failure_releases_operation_lock(monkeypatch):
    owner = controller()
    def fail():
        raise RuntimeError("No VISA backend installed")
    monkeypatch.setattr("euv_acquisition.visa.discover_visa_resources", fail)
    result = Request()
    owner._discover_instruments(None, b"{}", result)
    assert result.done.wait(2)
    assert "No VISA backend" in result.error
    assert not owner.sweep._operations.locked()


class Client:
    control_address = ("scope-host", 11762)
    artifact_address = ("scope-host", 11763)

    def __init__(self):
        self.calls = []
        self.closed = self.connected = False
        self.status = {"source_kind": "mxo", "source_id": "test-scope", "capture_active": False,
                       "session": None, "waveform_capture": {"captures": []},
                       "capabilities": {"finite_waveforms": True, "visa_discovery": True}}

    def connect(self):
        self.connected = True

    def close(self):
        self.closed = True

    def command(self, name, payload):
        self.calls.append((name, payload))
        if name == "status":
            return self.status
        return {"resources": ["TCPIP0::scope::INSTR"], "selected_resource": None,
                "selection_supported": True, "host": "scope-host"}


def bridge(existing=None, factory=None):
    owner = SimpleNamespace(_capture_client=existing, _run=None, _diagnostic=None,
                            _log=lambda *_a, **_kw: None)
    return WaveformBridge(owner, client_factory=factory)


def request(action="discover", **extra):
    return dict(action=action, host="scope-host", control_port=11762, artifact_port=11763,
                source_kind="mxo", **extra)


def test_scope_discovery_borrows_current_connection_without_claims_or_reconfiguration():
    client = Client()
    instance = bridge(client)
    result = instance.command(request())
    assert result["resources"] == ["TCPIP0::scope::INSTR"]
    assert [name for name, _ in client.calls] == ["status", "waveform_instruments"]
    assert not client.closed
    assert instance.client is None and not instance.activity_used


def test_scope_discovery_closes_temporary_connection_on_error():
    client = Client()
    client.status["source_kind"] = "siglent"
    instance = bridge(factory=lambda *_args: client)
    with pytest.raises(ValueError, match="mismatch"):
        instance.command(request())
    assert client.connected and client.closed
    assert instance.client is None


def test_discovery_endpoint_uses_queue_without_protected_control_claim():
    instance = bridge(Client())
    result = Request()
    payload = request()
    del payload["action"]
    instance._called_discovery(None, json.dumps(payload).encode(), result)
    assert not result.done.is_set()
    instance.process()
    assert result.done.is_set() and not result.error


def test_scope_discovery_rejects_active_local_acquisition_without_contacting_service():
    client = Client()
    instance = bridge(client)
    instance.owner._run = object()
    with pytest.raises(RuntimeError, match="Stop acquisition"):
        instance.command(request())
    assert client.calls == []


@pytest.mark.parametrize("selected", ["", "TCPIP0::chosen-scope::INSTR"])
def test_owned_scope_selection_is_applied_only_when_explicit(selected):
    client = Client()
    instance = bridge(client)
    instance.command(request("open", source_id="", visa_resource=selected))
    assert [payload for name, payload in client.calls if name == "waveform_select_instrument"] == (
        [{"resource": selected}] if selected else [])
    instance.cleanup()
    assert not client.closed


def test_recovery_never_retargets_instrument_from_preset():
    from uuid import uuid4
    capture_id = str(uuid4())
    client = Client()
    client.status["waveform_capture"]["captures"] = [{"capture_id": capture_id}]
    instance = bridge(client)
    instance.command(request("open", source_id="", visa_resource="TCPIP0::other::INSTR",
                             recovery_capture_id=capture_id))
    assert not any(name == "waveform_select_instrument" for name, _ in client.calls)
    instance.capture_id = None
    instance.cleanup()
