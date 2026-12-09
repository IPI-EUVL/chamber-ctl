"""Operator startup/cancellation through isolated DDS and finite target motion.

The existing isolated-bus fixture supplies an ephemeral localhost DDS authority
and simulated vacuum instrumentation. These tests construct no physical driver
and never connect to the installed DDS or a running user simulator.
"""
import threading
import time

import pytest

from ipi_ecs.dds.magics import OP_OK
from ipi_ecs.dds.resources import RESOURCE_READY

from chamber_ctl.backends import Backend
from chamber_ctl.interfaces.source_controller_interface import SourceControlInterface
from chamber_ctl.subsystems import uuids
from chamber_ctl.subsystems.source_controller import SourceController
from chamber_ctl.subsystems.target_motion import MotionSegment, MotionState, TargetMotionProfile

from test_source_vacuum_dds import TestDevices, completed, isolated_bus, wait_until


class Outcome:
    def __init__(self, completion):
        self.done = threading.Event()
        self.value = None
        self.error = None
        completion.then(self.success).catch(self.failure)

    def success(self, value):
        self.value = value
        self.done.set()

    def failure(self, *args, **kwargs):
        reason = kwargs.get("reason", args[-1] if args else b"Unknown failure")
        self.error = reason.decode(errors="replace") if isinstance(reason, bytes) else str(reason)
        self.done.set()

    def wait(self, timeout=8):
        assert self.done.wait(timeout), "Source interface operation did not settle"
        return self


class StartupDevices(TestDevices):
    """Finite motion, delayed chopper settling, and a drainable ON exchange."""
    def __init__(self, dds):
        self.finite_seconds = 0.4
        self.settle_seconds = 6.0
        self.target_started = None
        self.chopper_started = None
        self.target_finished = threading.Event()
        self.on_entered = threading.Event()
        self.hold_on = False
        self.on_waiter = None
        self.commands = []
        self.motion = MotionState(TargetMotionProfile.from_segments([MotionSegment(1, 0, 1, 0)]))
        super().__init__(dds)

    def command(self, kind, incoming):
        with self.lock:
            self.commands.append(kind)
            if kind == "laser_on" and self.hold_on:
                incoming.get_context().begin()
                self.on_waiter = incoming
                self.on_entered.set()
                return
            super().command(kind, incoming)
            if kind == "target_start":
                self.target_started = time.monotonic()
            if kind == "chopper_on":
                self.chopper_started = time.monotonic()
                self.laser.chopper_settled = False

    def finish_on_exchange(self):
        with self.lock:
            incoming, self.on_waiter = self.on_waiter, None
            self.hold_on = False
            if incoming is not None:
                # A physical exchange already entered before cancellation may
                # finish. Source OFF must follow its drain before Stop returns.
                self.laser.laser_on = True
                self.on_count += 1
        if incoming is not None:
            incoming.ret(OP_OK)

    def run(self):
        while not self.stopped.is_set():
            with self.lock:
                now = time.monotonic()
                if (self.target_started is not None and self.finite_seconds is not None
                        and now - self.target_started >= self.finite_seconds and self.target.is_running):
                    self.target.is_running = False
                    self.target.current_time = 1.0
                    self.motion.set_position(1.0)
                    self.target_finished.set()
                if self.chopper_started is not None and self.laser.chopper_on:
                    self.laser.chopper_settled = now - self.chopper_started >= self.settle_seconds
                self.publishers[uuids.UUID_LASER_CONTROLLER].value = self.laser.encode()
                self.publishers[uuids.UUID_TARGET_CONTROLLER].value = [self.target.encode(), self.motion.encode()]
            self.stopped.wait(0.03)

    def close(self):
        self.finish_on_exchange()
        super().close()


@pytest.fixture
def startup_stack(isolated_bus):
    bus = isolated_bus
    devices = StartupDevices(bus.new_client())
    bus.services.append(devices)
    source = SourceController(backend=Backend.SIMULATION, dds_client=bus.new_client())
    bus.services.append(source)
    source._SourceController__core.startup_seconds = 4.0
    source._SourceController__core.command_seconds = 3.0
    wait_until(lambda: bool(bus.source_states))
    resource = completed(bus.operator.get_resource(uuids.UUID_SOURCE_CONTROLLER, b"control"))
    wait_until(lambda: completed(resource.get_status()).get_state() == RESOURCE_READY)
    interface = SourceControlInterface(client_factory=lambda *_args, **_kwargs: bus.new_client())
    interface.START_TIMEOUT = 7.0
    interface.STOP_TIMEOUT = 7.0
    try:
        wait_until(lambda: all(interface.snapshot()["fresh"][name] for name in ("source", "laser", "target")))
        yield bus, devices, source, interface
    finally:
        devices.finish_on_exchange()
        closed = Outcome(interface.close()).wait(9)
        assert closed.error is None, closed.error


def assert_released(bus, interface):
    wait_until(lambda: interface.snapshot()["busy"] is None and not interface.snapshot()["owned"])
    for identity in (uuids.UUID_SOURCE_CONTROLLER, uuids.UUID_LASER_CONTROLLER, uuids.UUID_TARGET_CONTROLLER):
        resource = completed(bus.operator.get_resource(identity, b"control"))
        wait_until(lambda: not completed(resource.get_status()).get_claims())


def test_finite_target_completion_rejects_start_with_reason_then_allows_retry(startup_stack):
    bus, devices, source, interface = startup_stack
    result = Outcome(interface.start())
    assert devices.target_finished.wait(4), "Finite target profile did not finish"
    assert result.done.wait(2.5), "Target stopped during startup, but Source did not promptly fail and clean up"
    assert result.error and "target" in result.error.lower(), result.error
    assert "completed" in result.error.lower(), result.error
    assert "timed out" not in result.error.lower()
    assert devices.on_count == 0
    assert_released(bus, interface)
    snapshot = interface.snapshot()
    assert snapshot["error"] and "target" in snapshot["error"].lower(), snapshot
    assert not snapshot["permitted"] and snapshot["session_id"] is None
    assert source.get_status()["fault_latched"]

    exhausted = Outcome(interface.start()).wait()
    assert exhausted.error and "reset or extend" in exhausted.error.lower(), exhausted.error
    assert devices.commands.count("target_start") == 1
    assert_released(bus, interface)

    # An explicit retry with a continuing target profile must work in the same
    # panel, without releasing other clients or restarting DDS/the subsystem.
    with devices.lock:
        devices.finite_seconds, devices.settle_seconds = None, 0.0
        devices.motion.reset()
        devices.target.current_time = 0.0
    wait_until(lambda: source._SourceController__core.target.get("profile_completed") is False)
    retry = Outcome(interface.start()).wait()
    assert retry.error is None, retry.error
    assert interface.snapshot()["owned"]
    assert devices.on_count == 1
    stopped = Outcome(interface.stop()).wait()
    assert stopped.error is None, stopped.error
    assert_released(bus, interface)


def test_stop_during_inflight_on_waits_for_drain_and_allows_explicit_retry(startup_stack):
    bus, devices, _source, interface = startup_stack
    devices.finite_seconds, devices.settle_seconds = None, 0.0
    devices.hold_on = True
    started = Outcome(interface.start())
    assert devices.on_entered.wait(5), "Startup did not reach the held laser ON exchange"
    stopped = Outcome(interface.stop())
    wait_until(lambda: interface.snapshot()["busy"] == "stop")
    assert not stopped.done.wait(0.25), "Stop completed before its earlier laser ON exchange drained"
    premature = Outcome(interface.start()).wait()
    assert premature.error and "current source operation" in premature.error.lower()
    assert devices.commands.count("target_start") == 1

    devices.finish_on_exchange()
    stopped.wait()
    assert stopped.error is None, stopped.error
    assert started.wait().error and "cancel" in started.error.lower()
    assert not devices.laser.laser_on
    assert devices.commands.index("laser_on") < len(devices.commands) - 1 - devices.commands[::-1].index("laser_off")
    assert_released(bus, interface)

    retried = Outcome(interface.start()).wait()
    assert retried.error is None, retried.error
    assert devices.on_count == 2
    assert Outcome(interface.stop()).wait().error is None
    assert_released(bus, interface)


def test_completed_manual_source_run_can_start_again_in_same_panel(startup_stack):
    bus, devices, source, interface = startup_stack
    devices.finite_seconds, devices.settle_seconds = None, 0.0
    sessions = []
    for expected_count in (1, 2):
        started = Outcome(interface.start()).wait()
        assert started.error is None, started.error
        sessions.append(interface.snapshot()["session_id"])
        assert devices.on_count == expected_count
        assert source.get_status()["state"] == "ready"
        stopped = Outcome(interface.stop()).wait()
        assert stopped.error is None, stopped.error
        assert_released(bus, interface)
        if expected_count == 1:
            # The GUI stays connected while idle. Its requester-only resource
            # client must not declare DDS lost merely because no claims need
            # renewing between source runs.
            time.sleep(26)
    assert sessions[0] != sessions[1]
