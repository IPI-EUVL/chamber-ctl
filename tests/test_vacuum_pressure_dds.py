"""Pressure event and worker regressions using real ECS dispatch and loopback DDS.

These tests open an isolated ephemeral loopback port. Instrument I/O, settings
storage and audio are explicitly simulated; no installed service is contacted.
"""

import json
import threading
import time
import uuid
from dataclasses import replace
from types import SimpleNamespace

import pytest

from ipi_ecs.dds import client, subsystem, types
from ipi_ecs.dds.client import _EventHandler
from ipi_ecs.dds.magics import EVENT_OK, OP_OK
from ipi_ecs.dds.resource_session import ResourceSession
from ipi_ecs.dds.server import _DDSServer

from chamber_ctl.subsystems import uuids, vacuum
from chamber_ctl.subsystems.vacuum_sim import SimulatedVacuumProvider, simulation_config


TARGET = uuids.UUID_VACUUM_CONTROLLER


def wait_until(predicate, timeout=6.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    assert predicate(), "Timed out waiting for asynchronous DDS/worker operation"


def completed(operation, timeout=6.0):
    done = threading.Event()
    results, failures = [], []

    def success(*args, **kwargs):
        results.append(args[0] if args else kwargs)
        done.set()

    def failure(*args, **kwargs):
        failures.append((args, kwargs))
        done.set()

    operation.then(success).catch(failure)
    assert done.wait(timeout), "DDS completion timed out"
    assert not failures, failures
    return results[0]


class SilentTone:
    error = None

    def __init__(self):
        self.active = False
        self.mode = "off"

    def set_active(self, active):
        self.active = active

    def set_mode(self, mode):
        self.mode = mode
        self.active = mode != "off"

    def close(self):
        self.active = False
        self.mode = "off"


class MemoryStore:
    def __init__(self):
        self.saved = []

    def load(self):
        return None

    def save(self, settings):
        self.saved.append(settings)


class NullLogger:
    def log(self, *args, **kwargs):
        pass


class NullLogSocket:
    def connect(self, address):
        pass

    def start(self):
        pass

    def close(self):
        pass


class PollGateProvider(SimulatedVacuumProvider):
    def __init__(self):
        super().__init__(replace(simulation_config(), poll_interval_s=0.05))
        self.block_poll = False
        self.entered = threading.Event()
        self.proceed = threading.Event()

    def refresh_hardware_status(self):
        if self.block_poll:
            self.entered.set()
            assert self.proceed.wait(6), "Test did not release blocked instrument poll"
        return super().refresh_hardware_status()

    def unblock(self):
        self.block_poll = False
        self.proceed.set()


@pytest.fixture
def dds_controller(monkeypatch):
    logger = NullLogger()
    server = _DDSServer(host="127.0.0.1", port=0, logger=logger)
    server.start()
    # The DDS server does not expose the port assigned by the OS publicly.
    port = server._DDSServer__server._TCPServer__socket.getsockname()[1]
    original_client = client.DDSClient
    monkeypatch.setattr(vacuum.client, "DDSClient", lambda identity, **kwargs:
                        original_client(identity, ip="127.0.0.1", port=port, **kwargs))
    monkeypatch.setattr(vacuum, "tcp", SimpleNamespace(TCPClientSocket=NullLogSocket))
    monkeypatch.setattr(vacuum, "LogClient", lambda *args, **kwargs: logger)
    provider, store = PollGateProvider(), MemoryStore()
    ctl = operator = source_client = source_thread = None
    source_stop = threading.Event()
    try:
        ctl = vacuum.VacuumControllerSubsystem(lambda: provider,
            alarm_tone_factory=SilentTone, settings_store=store)
        operator = original_client(uuid.uuid4(), ip="127.0.0.1", port=port, logger=logger)
        completed(operator.when_ready())
        handle = operator.register_subsystem("Pressure test operator", uuid.uuid4(), temporary=True)
        event = handle.add_event_provider(b"pressure_control")
        event.set_types(types.ByteTypeSpecifier(), types.ByteTypeSpecifier())
        state = handle.add_remote_kv(TARGET,
            subsystem.KVDescriptor(types.ByteTypeSpecifier(), b"state", True, True, False))
        observed = []
        state.on_new_data_received(lambda value: observed.append(json.loads(bytes(value))))
        source_client = original_client(uuid.uuid4(), ip="127.0.0.1", port=port, logger=logger)
        completed(source_client.when_ready())
        source_handle = source_client.register_subsystem("Explicit test source", uuids.UUID_SOURCE_CONTROLLER)
        source_kv = source_handle.get_kv_property(b"vacuum_interlock", False, True, True)
        source_kv.set_type(types.ByteTypeSpecifier())
        source_status = SimpleNamespace(running=False)

        def publish_source():
            sequence = 0
            while not source_stop.is_set():
                sequence += 1
                request_id = observed[-1]["control"].get("shutdown_request_id") if observed else None
                running = source_status.running
                source_kv.value = json.dumps(dict(boot_id="explicit-test-source", sequence=sequence,
                    running=running, safe_to_stop_flow=not running,
                    shutdown_request_id=None if running else request_id)).encode()
                source_stop.wait(.05)

        source_thread = threading.Thread(target=publish_source)
        source_thread.start()
        wait_until(lambda: ctl._subsystem is not None and observed and ctl._sequence > 0)
        # Discovery confirms resource registration, not merely client handshake.
        completed(handle.get_resource(TARGET, b"control"))
        yield SimpleNamespace(ctl=ctl, provider=provider, store=store,
                              operator=operator, handle=handle, event=event, observed=observed,
                              source_status=source_status)
    finally:
        provider.unblock()
        source_stop.set()
        if source_thread is not None:
            source_thread.join(timeout=2)
        if source_client is not None:
            source_client.close()
        if operator is not None:
            operator.close()
        if ctl is not None:
            ctl.close()
        server.close()


def pressure_call(bus, session, payload):
    if payload["action"] in {"enable", "gas_enable"} and "gas_generation" not in payload:
        payload = {**payload, "gas_generation": bus.ctl._gas.generation}
    operation = session.call(bus.event, json.dumps(payload).encode(), target=[TARGET])
    completed(operation.after())
    assert operation.get_state(TARGET) == EVENT_OK, operation.get_result(TARGET)
    raw = bytes(operation.get_result(TARGET))
    if raw.startswith(OP_OK):
        raw = raw[len(OP_OK):]
    result = json.loads(raw)
    assert result["ok"], result
    return result


def new_session(bus):
    return ResourceSession(bus.handle, [(TARGET, b"control")], mode=b"operator",
                           purpose="Pressure integration regression")


def test_real_dds_configure_enable_disable_and_gui_disconnect(dds_controller):
    bus = dds_controller
    assert not bus.ctl._pressure.owns_output
    assert not bus.ctl._gas.enabled
    wait_until(lambda: bus.ctl._gas.state()["gas_stop_confirmed"])
    unclaimed = bus.event.call(b'{"action":"enable"}', target=[TARGET])
    wait_until(lambda: not unclaimed.is_in_progress())
    assert unclaimed.get_state(TARGET) != EVENT_OK
    assert not bus.ctl._pressure.owns_output
    settings = bus.ctl._pressure.settings.to_dict()
    settings["setpoint_mtorr"] = 1050.0
    session = new_session(bus)
    pressure_call(bus, session, {"action": "configure", "settings": settings})
    assert bus.store.saved[-1].setpoint_mtorr == 1050
    assert not bus.ctl._pressure.owns_output
    pressure_call(bus, session, {"action": "gas_enable"})
    pressure_call(bus, session, {"action": "enable"})
    wait_until(lambda: bus.ctl._control_state["enabled"])
    pressure_call(bus, session, {"action": "disable"})
    wait_until(lambda: not bus.ctl._control_state["enabled"] and
               not bus.ctl._pressure.owns_output)
    assert bus.provider.get_hardware_status().mfcs[0].setpoint == 0
    pressure_call(bus, session, {"action": "enable"})

    completed(session.close())
    before = bus.ctl._sequence
    wait_until(lambda: bus.ctl._sequence >= before + 3)
    assert bus.ctl._control_state["enabled"]
    assert bus.ctl._pressure.owns_output

    # A GUI disconnect with an active claim must also leave autonomous control
    # running, while DDS cleans up that GUI's resource claim through the barrier.
    second = new_session(bus)
    pressure_call(bus, second, {"action": "enable"})
    bus.operator.close()
    before = bus.ctl._sequence
    wait_until(lambda: bus.ctl._sequence >= before + 3)
    assert bus.ctl._control_state["enabled"] and bus.ctl._pressure.owns_output
    assert bus.provider.get_hardware_status().mfcs[0].setpoint > 0


class RevocableHandle:
    def __init__(self):
        self.revoked = False
        self.begun = False
        self.replies = []

    def get_context(self):
        return self

    def begin(self):
        if self.revoked:
            raise RuntimeError("Control claim expired while queued")
        self.begun = True

    def ret(self, value):
        self.replies.append(value)


def test_typed_pressure_command_rechecks_expired_claim_in_serial_worker(dds_controller):
    bus = dds_controller
    bus.provider.block_poll = True
    assert bus.provider.entered.wait(3)
    event = _EventHandler(SimpleNamespace(), b"pressure_control")
    event.on_call(bus.ctl._on_pressure_command)
    event.set_types(types.ByteTypeSpecifier(), types.ByteTypeSpecifier())
    handle = RevocableHandle()
    event.handle_resource_call("test-requester", json.dumps(
        {"action": "enable", "gas_generation": bus.ctl._gas.generation}).encode(), handle)
    assert not handle.begun and not handle.replies
    handle.revoked = True
    bus.provider.unblock()
    wait_until(lambda: bool(handle.replies))
    result = json.loads(handle.replies[0][len(OP_OK):])
    assert not result["ok"] and "expired" in result["message"]
    assert not handle.begun
    assert not bus.ctl._pressure.owns_output
    assert bus.provider.get_hardware_status().mfcs[0].setpoint == 0


def test_published_heartbeat_does_not_advance_during_blocked_poll(dds_controller):
    bus = dds_controller
    bus.provider.block_poll = True
    assert bus.provider.entered.wait(3)
    sequence = bus.ctl._sequence
    wait_until(lambda: bus.observed[-1]["heartbeat"]["sequence"] == sequence)
    before_publications = len(bus.observed)
    wait_until(lambda: len(bus.observed) >= before_publications + 2)
    assert bus.ctl._sequence == sequence
    assert all(state["heartbeat"]["sequence"] == sequence
               for state in bus.observed[before_publications:])
    bus.provider.unblock()
    wait_until(lambda: bus.ctl._sequence > sequence)
    wait_until(lambda: bus.observed[-1]["heartbeat"]["sequence"] > sequence)


def test_settings_storage_does_not_block_regulation_or_acknowledge_before_save(dds_controller, monkeypatch):
    bus = dds_controller
    entered, proceed = threading.Event(), threading.Event()
    original_save = bus.store.save

    def delayed_save(settings):
        entered.set()
        assert proceed.wait(5), "Test did not release settings persistence"
        original_save(settings)

    session = new_session(bus)
    pressure_call(bus, session, {"action": "gas_enable"})
    pressure_call(bus, session, {"action": "enable"})
    monkeypatch.setattr(bus.store, "save", delayed_save)
    settings = bus.ctl._pressure.settings.to_dict()
    settings["setpoint_mtorr"] = 1100
    operation = session.call(bus.event, json.dumps(
        {"action": "configure", "settings": settings}).encode(), target=[TARGET])
    try:
        assert entered.wait(3)
        before = bus.ctl._sequence
        wait_until(lambda: bus.ctl._sequence >= before + 3)
        assert operation.is_in_progress()
        assert bus.ctl._pressure.owns_output and bus.ctl._control_state["enabled"]
        assert bus.ctl._pressure.settings.setpoint_mtorr == 1100
    finally:
        proceed.set()
    completed(operation.after())
    assert operation.get_state(TARGET) == EVENT_OK
    assert bus.store.saved[-1].setpoint_mtorr == 1100
    completed(session.close())


def test_real_dds_gas_off_overrides_running_source_and_requires_fresh_enable(dds_controller):
    bus = dds_controller
    wait_until(lambda: bus.ctl._gas.state()["gas_stop_confirmed"])
    session = new_session(bus)
    pressure_call(bus, session, {"action": "gas_enable"})
    old_generation = bus.ctl._gas.generation
    assert bus.provider.get_hardware_status().mfcs[0].setpoint == 0
    pressure_call(bus, session, {"action": "enable"})
    wait_until(lambda: bus.provider.get_hardware_status().mfcs[0].setpoint > 0)
    bus.source_status.running = True
    wait_until(lambda: bus.ctl._pressure.source.state(time.monotonic(), None)[0] is True)
    pressure_call(bus, session, {"action": "gas_disable"})
    assert not bus.ctl._gas.enabled and not bus.ctl._pressure.owns_output
    assert bus.ctl._gas.state()["gas_stop_confirmed"]
    assert bus.provider.get_hardware_status().mfcs[0].setpoint == 0
    assert bus.ctl._control_state["shutdown_requested"]
    operation = session.call(bus.event, json.dumps(
        {"action": "gas_enable", "gas_generation": old_generation}).encode(), target=[TARGET])
    completed(operation.after())
    result = json.loads(bytes(operation.get_result(TARGET))[len(OP_OK):])
    assert not result["ok"] and not bus.ctl._gas.enabled
    pressure_call(bus, session, {"action": "gas_enable"})
    before = bus.ctl._sequence
    wait_until(lambda: bus.ctl._sequence > before + 2)
    assert not bus.ctl._pressure.owns_output
    assert bus.provider.get_hardware_status().mfcs[0].setpoint == 0
    completed(session.close())


def test_real_dds_gas_off_does_not_wait_for_pending_settings_save(dds_controller, monkeypatch):
    bus = dds_controller
    entered, proceed = threading.Event(), threading.Event()
    original_save = bus.store.save

    def delayed_save(settings):
        entered.set()
        assert proceed.wait(5), "Test did not release settings persistence"
        original_save(settings)

    session = new_session(bus)
    pressure_call(bus, session, {"action": "gas_enable"})
    pressure_call(bus, session, {"action": "enable"})
    wait_until(lambda: bus.provider.get_hardware_status().mfcs[0].setpoint > 0)
    monkeypatch.setattr(bus.store, "save", delayed_save)
    settings = bus.ctl._pressure.settings.to_dict()
    settings["setpoint_mtorr"] = 1100
    operation = session.call(bus.event, json.dumps(
        {"action": "configure", "settings": settings}).encode(), target=[TARGET])
    try:
        assert entered.wait(3)
        pressure_call(bus, session, {"action": "gas_disable"})
        assert operation.is_in_progress()
        assert not bus.ctl._gas.enabled and not bus.ctl._pressure.owns_output
        assert bus.ctl._gas.state()["gas_stop_confirmed"]
        assert bus.provider.get_hardware_status().mfcs[0].setpoint == 0
    finally:
        proceed.set()
    completed(operation.after())
    completed(session.close())
