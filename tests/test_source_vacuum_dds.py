"""Source/vacuum handshakes through isolated DDS, with no installed services.

Every client connects to one OS-assigned loopback port. Laser/target are small
resource providers, vacuum instrumentation is simulated, settings stay in memory
and audio/logging are disabled. No physical provider is constructed.
"""
import json
import threading
import time
import uuid
from dataclasses import replace
from types import SimpleNamespace

import pytest

from ipi_ecs.dds import client, subsystem, types
from ipi_ecs.dds.command_watchdog import CommandWatchdog
from ipi_ecs.dds.magics import EVENT_OK, OP_OK
from ipi_ecs.dds.resource_session import ResourceSession
from ipi_ecs.dds.resources import ActivityResourcePolicy, ResourceRequirement, RESOURCE_READY
from ipi_ecs.dds.server import _DDSServer

from chamber_ctl.backends import Backend
from chamber_ctl.subsystems import uuids, vacuum
from chamber_ctl.subsystems.laser import LaserSyncStatus
from chamber_ctl.subsystems.source_controller import SourceController
from chamber_ctl.subsystems.target_controller import TargetMotionControllerState
from chamber_ctl.subsystems.vacuum_runtime import MBAR_TO_MTORR
from chamber_ctl.subsystems.vacuum_sim import (
    SimulatedVacuumProvider, simulation_config, simulation_pressure_settings,
)


def wait_until(predicate, timeout=8.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    assert predicate(), "Isolated source/vacuum operation did not complete"


def completed(operation, timeout=8.0):
    done, values, errors = threading.Event(), [], []
    operation.then(lambda *args, **kwargs: (values.append(args[0] if args else kwargs), done.set())).catch(
        lambda *args, **kwargs: (errors.append((args, kwargs)), done.set()))
    assert done.wait(timeout), "Isolated DDS completion timed out"
    assert not errors, errors
    return values[0]


class SilentTone:
    error = None
    def set_active(self, _active): pass
    def set_mode(self, _mode): pass
    def close(self): pass


class MemorySettings:
    def load(self): return simulation_pressure_settings()
    def save(self, _settings): pass


class NullLogger:
    def log(self, *args, **kwargs): pass


class NullLogSocket:
    def connect(self, _address): pass
    def start(self): pass
    def close(self): pass


class SteadyVacuum(SimulatedVacuumProvider):
    """A stable, commissioned simulated inlet with an optional blocked poll."""
    def __init__(self):
        super().__init__(replace(simulation_config(), poll_interval_s=0.03))
        self.block_poll = False
        self.entered, self.proceed = threading.Event(), threading.Event()
        self.zero_times = []

    def refresh_hardware_status(self):
        if self.block_poll:
            self.entered.set()
            assert self.proceed.wait(5), "Test did not release its blocked instrument poll"
        with self._lock:
            self._pressure = 1000.0 / MBAR_TO_MTORR
            self._flows = dict(self._targets)
            self._status = self._snapshot()
            return self._status

    def set_mfc_setpoint(self, channel_id, value):
        result = super().set_mfc_setpoint(channel_id, value)
        if result[0] and value == 0:
            self.zero_times.append(time.monotonic())
        return result

    def unblock(self):
        self.block_poll = False
        self.proceed.set()


class TestDevices:
    """Real DDS resource handlers; deterministic device effects for the test."""
    __test__ = False

    def __init__(self, dds):
        self.dds = dds
        self.lock = threading.RLock()
        self.laser = LaserSyncStatus(False, False, False, False, 10.0, 10.0,
            preinit_phase=10.0, configured_target_phase=30.0, chopper_frequency_hz=192.0,
            waveform_connected=True, chopper_connected=True, chopper_spinning=False,
            chopper_at_target=False, chopper_settled=False)
        self.target = TargetMotionControllerState((0, 0), (0, 0), False, False, False,
            False, 0, 0, (0, 0))
        self.hold_off = False
        self.off_waiter = None
        self.off_entered = threading.Event()
        self.off_times, self.on_count = [], 0
        self.handles, self.publishers, self.watchdogs = {}, {}, {}
        for identity in (uuids.UUID_LASER_CONTROLLER, uuids.UUID_TARGET_CONTROLLER):
            handle = self.handles[identity] = dds.register_subsystem("Isolated test device", identity)
            watchdog = self.watchdogs[identity] = CommandWatchdog(2.0)
            control = handle.add_resource(b"control", ActivityResourcePolicy())
            control.on_claim(lambda _requester, _claim, incoming: incoming.ret())
            control.on_release(lambda claim, _reason, incoming, identity=identity:
                               self.cleanup(identity, claim, incoming))
            control.on_recover(lambda _action, incoming: incoming.ret())
            heartbeat = handle.add_kv_handler(b"control_heartbeat")
            heartbeat.set_type(types.ByteTypeSpecifier())
            heartbeat.set_write_resources([ResourceRequirement(b"control", (b"activity",))])
            heartbeat.on_set_request(lambda _requester, value, incoming, watchdog=watchdog:
                                     self.heartbeat(watchdog, value, incoming))
            publisher = self.publishers[identity] = handle.get_kv_property(b"status", False, True, True)
            publisher.set_type(types.ByteTypeSpecifier() if identity == uuids.UUID_LASER_CONTROLLER
                               else types.VectorTypeSpecifier(types.ByteTypeSpecifier(), 2))
            for kind, (provider, endpoint) in SourceController.COMMANDS.items():
                if provider == identity:
                    event = handle.add_event_handler(endpoint)
                    event.set_resources([ResourceRequirement(b"control", (b"activity", b"operator"))])
                    event.on_called(lambda _requester, _value, incoming, kind=kind: self.command(kind, incoming))
            completed(handle.register_resources())
        self.stopped = threading.Event()
        self.worker = threading.Thread(target=self.run, daemon=True)
        self.worker.start()

    def heartbeat(self, watchdog, value, incoming):
        incoming.get_context().begin()
        watchdog.accept(incoming.get_context(), value)
        # Device OFF requests remain explicit test effects, allowing a delayed
        # acknowledgement/readback to exercise the real source cleanup barrier.
        watchdog.acknowledge_stop()
        incoming.ret()

    def cleanup(self, identity, claim, incoming):
        with self.lock:
            self.watchdogs[identity].invalidate(claim.get_uuid())
            if identity == uuids.UUID_LASER_CONTROLLER:
                self.laser.laser_on = False
                self.laser.chopper_on = self.laser.chopper_spinning = False
            else:
                self.target.is_running = False
        incoming.ret()

    def command(self, kind, incoming):
        incoming.get_context().begin()
        with self.lock:
            if kind == "laser_off" and self.hold_off:
                self.off_waiter = incoming
                self.off_entered.set()
                return
            if kind == "laser_on":
                assert self.watchdogs[uuids.UUID_LASER_CONTROLLER].is_permitted()
                self.laser.laser_on = True
                self.on_count += 1
            elif kind == "laser_off":
                self.laser.laser_on = False
                self.off_times.append(time.monotonic())
            elif kind in ("chopper_on", "chopper_off"):
                enabled = kind == "chopper_on"
                self.laser.chopper_on = self.laser.chopper_spinning = enabled
                self.laser.chopper_at_target = self.laser.chopper_settled = enabled
            elif kind in ("target_start", "target_stop"):
                self.target.is_running = kind == "target_start"
            elif kind in ("open", "block"):
                phase = self.laser.configured_target_phase if kind == "open" else self.laser.preinit_phase
                self.laser.current_phase = self.laser.target_phase = phase
        incoming.ret(OP_OK)

    def finish_off(self):
        with self.lock:
            self.hold_off = False
            incoming, self.off_waiter = self.off_waiter, None
            if incoming is not None:
                self.laser.laser_on = False
                self.off_times.append(time.monotonic())
        if incoming is not None:
            incoming.ret(OP_OK)

    def run(self):
        while not self.stopped.is_set():
            with self.lock:
                self.publishers[uuids.UUID_LASER_CONTROLLER].value = self.laser.encode()
                self.publishers[uuids.UUID_TARGET_CONTROLLER].value = [self.target.encode(), b""]
            self.stopped.wait(0.03)

    def close(self):
        self.finish_off()
        self.stopped.set()
        self.worker.join(2)


@pytest.fixture
def isolated_bus(monkeypatch):
    logger = NullLogger()
    server = _DDSServer(host="127.0.0.1", port=0, logger=logger)
    server.start()
    port = server._DDSServer__server._TCPServer__socket.getsockname()[1]
    original_client = client.DDSClient
    clients, services = [], []

    def new_client():
        dds = original_client(uuid.uuid4(), ip="127.0.0.1", port=port, logger=logger)
        clients.append(dds)
        completed(dds.when_ready())
        return dds

    monkeypatch.setattr(vacuum.client, "DDSClient", lambda _identity, **_kwargs: new_client())
    monkeypatch.setattr(vacuum, "tcp", SimpleNamespace(TCPClientSocket=NullLogSocket))
    monkeypatch.setattr(vacuum, "LogClient", lambda *args, **kwargs: logger)
    provider = SteadyVacuum()
    ctl = vacuum.VacuumControllerSubsystem(lambda: provider, alarm_tone_factory=SilentTone,
                                           settings_store=MemorySettings())
    operator = new_client().register_subsystem("Isolated test operator", uuid.uuid4(), temporary=True)
    commands = {name: operator.add_event_provider(name.encode())
                for name in ("pressure_control", "set_mfc_setpoint", "source_on")}
    vacuum_states, source_states, acknowledgments = [], [], []
    for provider_id, key, results in (
            (uuids.UUID_VACUUM_CONTROLLER, b"state", vacuum_states),
            (uuids.UUID_SOURCE_CONTROLLER, b"status", source_states),
            (uuids.UUID_SOURCE_CONTROLLER, b"vacuum_interlock", acknowledgments)):
        remote = operator.add_remote_kv(provider_id,
            subsystem.KVDescriptor(types.ByteTypeSpecifier(), key, True, True, False))
        remote.on_new_data_received(lambda value, results=results: results.append(json.loads(bytes(value))))
    wait_until(lambda: bool(vacuum_states))
    resource = completed(operator.get_resource(uuids.UUID_VACUUM_CONTROLLER, b"control"))
    wait_until(lambda: completed(resource.get_status()).get_state() == RESOURCE_READY)
    vacuum_scope = ResourceSession(operator, [(uuids.UUID_VACUUM_CONTROLLER, b"control")], mode=b"operator")
    try:
        yield SimpleNamespace(new_client=new_client, services=services, ctl=ctl, provider=provider,
            operator=operator, commands=commands, vacuum_scope=vacuum_scope,
            vacuum_states=vacuum_states, source_states=source_states, acknowledgments=acknowledgments)
    finally:
        provider.unblock()
        for service in services:
            if isinstance(service, TestDevices):
                service.finish_off()
        for service in reversed(services):
            service.close()
        ctl.close()
        for dds in reversed(clients):
            # Controllers close their injected client themselves. DDS.close is
            # not an idempotent public operation; do not disconnect it twice.
            if not dds._DDSClient__socket.is_closed():
                dds.close()
        server.close()


def call(bus, scope, name, target, payload):
    event = scope.call(bus.commands[name], json.dumps(payload).encode(), target=[target])
    completed(event.after())
    assert event.get_state(target) == EVENT_OK, event.get_result(target)
    value = bytes(event.get_result(target))
    if value.startswith(OP_OK):
        value = value[len(OP_OK):]
    return json.loads(value)


def pressure_call(bus, action, **fields):
    result = call(bus, bus.vacuum_scope, "pressure_control", uuids.UUID_VACUUM_CONTROLLER,
                  dict(action=action, **fields))
    assert result["ok"], result
    return result


def start_regulation(bus):
    generation = bus.vacuum_states[-1]["control"]["gas_generation"]
    pressure_call(bus, "gas_enable", gas_generation=generation)
    # Permission changes on enable: read the published generation again.
    wait_until(lambda: bus.vacuum_states[-1]["control"].get("gas_flow_enabled") is True)
    generation = bus.vacuum_states[-1]["control"]["gas_generation"]
    result = call(bus, bus.vacuum_scope, "set_mfc_setpoint", uuids.UUID_VACUUM_CONTROLLER,
                  dict(channel_id="gas_1", value=0.035, gas_generation=generation))
    assert result["ok"], result
    pressure_call(bus, "enable", gas_generation=generation)
    wait_until(lambda: bus.vacuum_states[-1]["control"].get("enabled") is True)
    assert bus.provider.get_hardware_status().mfcs[0].setpoint > 0


def managed_source(bus):
    devices = TestDevices(bus.new_client())
    bus.services.append(devices)
    source = SourceController(backend=Backend.SIMULATION, dds_client=bus.new_client())
    bus.services.append(source)
    wait_until(lambda: bool(bus.acknowledgments) and bool(bus.source_states))
    resource = completed(bus.operator.get_resource(uuids.UUID_SOURCE_CONTROLLER, b"control"))
    wait_until(lambda: completed(resource.get_status()).get_state() == RESOURCE_READY)
    scope = ResourceSession(bus.operator, [(uuids.UUID_SOURCE_CONTROLLER, b"control")], mode=b"activity")
    result = call(bus, scope, "source_on", uuids.UUID_SOURCE_CONTROLLER, {})
    assert uuid.UUID(result["session_id"])
    wait_until(lambda: bus.source_states[-1]["state"] == "ready")
    return source, devices, scope


def test_managed_source_off_ack_precedes_pressure_stop(isolated_bus):
    bus = isolated_bus
    start_regulation(bus)
    _source, devices, _scope = managed_source(bus)
    wait_until(lambda: bus.acknowledgments[-1]["running"] is True)
    devices.hold_off = True
    zero_count = len(bus.provider.zero_times)
    pressure_call(bus, "disable")
    wait_until(lambda: bus.vacuum_states[-1]["control"].get("shutdown_requested") is True)
    request_id = bus.vacuum_states[-1]["control"]["shutdown_request_id"]
    assert request_id
    assert devices.off_entered.wait(5)
    assert bus.ctl._pressure.owns_output
    assert len(bus.provider.zero_times) == zero_count
    assert bus.provider.get_hardware_status().mfcs[0].setpoint > 0
    assert not any(report["safe_to_stop_flow"] and report["shutdown_request_id"] == request_id
                   for report in bus.acknowledgments)

    devices.finish_off()
    wait_until(lambda: any(report["safe_to_stop_flow"] and not report["running"]
                          and report["shutdown_request_id"] == request_id for report in bus.acknowledgments))
    wait_until(lambda: not bus.ctl._pressure.owns_output)
    assert bus.provider.get_hardware_status().mfcs[0].setpoint == 0
    assert bus.provider.zero_times[zero_count] >= devices.off_times[-1]
    assert devices.on_count == 1


def test_wrong_replayed_and_stale_source_ack_cannot_stop_flow(isolated_bus, monkeypatch):
    bus = isolated_bus
    publisher_handle = bus.new_client().register_subsystem("Source acknowledgment fixture", uuids.UUID_SOURCE_CONTROLLER)
    publisher = publisher_handle.get_kv_property(b"vacuum_interlock", False, True, True)
    publisher.set_type(types.ByteTypeSpecifier())
    start_regulation(bus)
    bus.ctl._pressure.source.timeout_s = 0.15
    observed = []
    original_observe = bus.ctl._pressure.source.observe

    def record_observation(value, received):
        original_observe(value, received)
        observed.append((value["boot_id"], value["sequence"]))

    monkeypatch.setattr(bus.ctl._pressure.source, "observe", record_observation)

    def report(boot, sequence, request=None, safe=False):
        previous = len(observed)
        publisher.value = json.dumps(dict(boot_id=boot, sequence=sequence,
            running=not safe, safe_to_stop_flow=safe, shutdown_request_id=request)).encode()
        wait_until(lambda: (boot, sequence) in observed[previous:])

    report("old", 1, safe=True)
    report("old", 2, safe=True)
    wait_until(lambda: bus.ctl._pressure.source.sequence == 2)
    pressure_call(bus, "disable")
    wait_until(lambda: bus.vacuum_states[-1]["control"].get("shutdown_request_id") is not None)
    request = bus.vacuum_states[-1]["control"]["shutdown_request_id"]
    # The prior idle-safe/None report must not satisfy this new Stop request.
    assert bus.ctl._pressure.owns_output
    assert bus.provider.get_hardware_status().mfcs[0].setpoint > 0
    report("old", 3, "another-request", True)
    time.sleep(0.06)
    assert bus.ctl._pressure.owns_output
    report("new", 1, request, True)  # A new boot must first establish a baseline.
    report("old", 4, request, True)  # A retired publisher cannot re-establish authority.
    report("old", 5, request, True)
    time.sleep(0.06)
    assert bus.ctl._pressure.owns_output

    bus.provider.block_poll = True
    assert bus.provider.entered.wait(3)
    publisher.value = json.dumps(dict(boot_id="new", sequence=2, running=False,
        safe_to_stop_flow=True, shutdown_request_id=request)).encode()
    wait_until(lambda: not bus.ctl._queue.empty())
    time.sleep(0.2)  # Receipt ages while the serial worker is blocked.
    bus.provider.unblock()
    wait_until(lambda: bus.ctl._queue.empty())
    time.sleep(0.06)
    assert bus.ctl._pressure.owns_output
    assert bus.provider.get_hardware_status().mfcs[0].setpoint > 0

    report("new", 3, request, True)
    wait_until(lambda: not bus.ctl._pressure.owns_output)
    assert bus.provider.get_hardware_status().mfcs[0].setpoint == 0


def test_controller_error_needs_explicit_clear_and_does_not_restart_source(isolated_bus, monkeypatch):
    bus = isolated_bus
    start_regulation(bus)
    _source, devices, scope = managed_source(bus)
    original_tick = bus.ctl._pressure.tick
    failed = threading.Event()

    def fail_once(snapshot):
        if not failed.is_set():
            failed.set()
            raise OSError("Injected isolated pressure-control error")
        return original_tick(snapshot)

    monkeypatch.setattr(bus.ctl._pressure, "tick", fail_once)
    wait_until(lambda: bus.vacuum_states[-1]["control"].get("controller_fault_latched") is True)
    request = bus.vacuum_states[-1]["control"]["shutdown_request_id"]
    assert request
    sequence = bus.vacuum_states[-1]["heartbeat"]["sequence"]
    wait_until(lambda: bus.vacuum_states[-1]["heartbeat"]["sequence"] > sequence + 3)
    assert bus.vacuum_states[-1]["control"]["controller_fault_latched"] is True
    assert bus.vacuum_states[-1]["control"]["shutdown_request_id"] == request
    wait_until(lambda: any(report["safe_to_stop_flow"] and report["shutdown_request_id"] == request
                          for report in bus.acknowledgments))
    wait_until(lambda: not bus.source_states[-1]["device_claims_held"])
    assert devices.on_count == 1
    assert bus.ctl._pressure.owns_output  # Healthy PID continues while the source stays off.

    rejected = scope.call(bus.commands["source_on"], b"{}", target=[uuids.UUID_SOURCE_CONTROLLER])
    rejected_done = threading.Event()
    rejected.after().then(lambda *_args, **_kwargs: rejected_done.set()).catch(
        lambda *_args, **_kwargs: rejected_done.set())
    assert rejected_done.wait(5)
    assert rejected.get_event_state() != EVENT_OK
    assert b"Vacuum shutdown" in rejected.get_result(uuids.UUID_SOURCE_CONTROLLER)

    pressure_call(bus, "clear_fault")
    wait_until(lambda: bus.vacuum_states[-1]["control"].get("controller_fault_latched") is False)
    wait_until(lambda: bus.source_states[-1]["vacuum"]["shutdown_requested"] is False)
    assert bus.vacuum_states[-1]["control"]["shutdown_request_id"] is None
    assert bus.ctl._pressure.owns_output
    assert bus.source_states[-1]["fault_latched"] is True
    assert devices.on_count == 1

    # Clearing permits a new explicit start; it never replays the old activity.
    call(bus, scope, "source_on", uuids.UUID_SOURCE_CONTROLLER, {})
    wait_until(lambda: bus.source_states[-1]["state"] == "ready")
    assert devices.on_count == 2
