"""Device-local watchdogs; automated source policy lives in test_source_controller."""
from dataclasses import replace
import threading
import time
from types import SimpleNamespace
import uuid

import pytest

from ipi_ecs.dds.command_watchdog import CommandHeartbeat, CommandWatchdog
from ipi_ecs.dds.resource_client import _CommandContext
from ipi_ecs.dds.resources import CLAIM_ACTIVE, ResourceClaimInfo, ResourceCommandContext
from ipi_ecs.dds.magics import OP_OK
from ipi_ecs.subsystems.experiment_client import ExperimentClient
from chamber_ctl.subsystems.laser import LaserSyncSubsystem, DummyLaserSyncProvider
from chamber_ctl.subsystems.target_controller import TargetController
from test_control_ownership import Handle, laser


class Authority:
    def __init__(self):
        self.now = 10.0
        self.active = True
        self.claim = ResourceClaimInfo(uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), b"control",
            uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), mode=b"activity", state=CLAIM_ACTIVE)
        self.owner = SimpleNamespace(lock=threading.RLock(), is_ready=lambda: True,
            context_active=lambda wire: self.active, command_finished=lambda context: None)
        self.watchdog = CommandWatchdog(1.5, clock=lambda: self.now)
        self.nonce = uuid.uuid4()

    def context(self, claim=None):
        claim = self.claim if claim is None else claim
        return _CommandContext(self.owner, ResourceCommandContext(claim.server_epoch, claim.provider_epoch,
            uuid.uuid4(), claim.requester_uuid, (claim,), b"kv_write", b"control_heartbeat"))

    def accept(self, sequence=0, allowed=True, nonce=None):
        self.watchdog.accept(self.context(), CommandHeartbeat(self.nonce if nonce is None else nonce, sequence, allowed).encode())


@pytest.fixture
def managed_laser():
    authority = Authority()
    device = laser()
    sync = DummyLaserSyncProvider(laser_warmup_time=0)
    device._LaserSyncSubsystem__sync = sync
    device._LaserSyncSubsystem__subsystem = None
    device._LaserSyncSubsystem__command_watchdog = authority.watchdog
    device._LaserSyncSubsystem__control_claims = {authority.claim.claim_id: authority.claim}
    return authority, device, sync


def enable(authority, device, sync):
    return device._LaserSyncSubsystem__provider_set(Handle(authority.context()), "Manual ON", sync.set_laser_on, True)


def service(device):
    device._LaserSyncSubsystem__watchdog_next_stop_attempt = 0.0
    device._LaserSyncSubsystem__service_command_watchdog()


def test_devices_are_not_exposure_lifecycle_clients():
    assert not issubclass(LaserSyncSubsystem, ExperimentClient)
    assert not issubclass(TargetController, ExperimentClient)
    assert not hasattr(LaserSyncSubsystem, "_LaserSyncSubsystem__update_acquisition_watchdog")
    assert not hasattr(TargetController, "_TargetController__update_acquisition_interlock")


def test_explicit_manual_authority_can_enable_without_target_or_chopper_policy(managed_laser):
    authority, device, sync = managed_laser
    assert not enable(authority, device, sync)[0]
    authority.accept()
    sync.set_current_phase(19.0)
    sync.set_target_phase(19.0)
    assert enable(authority, device, sync)[0]
    assert sync.get_current_phase() == 19.0
    assert not sync.get_chopper_on()
    service(device)
    assert sync.get_laser_on()


@pytest.mark.parametrize("blocked", [False, True])
def test_expiry_disables_laser_even_when_phase_is_blocked_and_never_restarts(managed_laser, blocked):
    authority, device, sync = managed_laser
    authority.accept()
    sync.set_current_phase(0.0 if blocked else 10.0)
    assert enable(authority, device, sync)[0]
    authority.now += 1.6
    service(device)
    assert not sync.get_laser_on()
    with pytest.raises(ValueError, match="expired"):
        authority.accept(1)
    authority.accept(nonce=uuid.uuid4())
    service(device)
    assert not sync.get_laser_on()
    assert enable(authority, device, sync)[0]


def test_permission_withdrawal_survives_rapid_true_refresh_until_off_is_done(managed_laser):
    authority, device, sync = managed_laser
    authority.accept()
    assert enable(authority, device, sync)[0]
    authority.accept(1, False)
    authority.accept(2, True)
    assert not enable(authority, device, sync)[0]
    service(device)
    assert not sync.get_laser_on()
    assert authority.watchdog.is_permitted()


def test_failed_watchdog_off_preserves_state_and_retries(managed_laser):
    authority, device, sync = managed_laser
    authority.accept()
    assert enable(authority, device, sync)[0]
    original = sync.set_laser_on
    sync.set_laser_on = lambda on: (False, "communication failed")
    authority.now += 2
    service(device)
    assert sync.get_laser_on()
    assert authority.watchdog.needs_stop()
    sync.set_laser_on = original
    service(device)
    assert not sync.get_laser_on()
    assert not authority.watchdog.needs_stop()


def test_operator_cannot_refresh_automation_heartbeat(managed_laser):
    authority, device, sync = managed_laser
    authority.accept()
    operator = replace(authority.claim, claim_id=uuid.uuid4(), mode=b"operator")
    done = Handle(authority.context(operator))
    device._LaserSyncSubsystem__on_control_heartbeat(None, CommandHeartbeat(uuid.uuid4(), 0).encode(), done)
    assert done.result is None and b"activity" in done.error
    assert authority.watchdog.get_binding().claim_id == authority.claim.claim_id


def test_activity_release_revokes_permission_while_operator_claim_survives(managed_laser):
    authority, device, sync = managed_laser
    authority.accept()
    assert enable(authority, device, sync)[0]
    operator = replace(authority.claim, claim_id=uuid.uuid4(), mode=b"operator")
    device._LaserSyncSubsystem__control_claims[operator.claim_id] = operator
    done = Handle()
    device._LaserSyncSubsystem__on_control_release(authority.claim, b"source lost", done)
    assert not authority.watchdog.is_permitted()
    service(device)
    assert not sync.get_laser_on()
    assert operator.claim_id in device._LaserSyncSubsystem__control_claims
    assert not enable(authority, device, sync)[0]


def test_heartbeat_handler_does_not_wait_behind_setter_queue(managed_laser):
    authority, device, sync = managed_laser
    device._LaserSyncSubsystem__setter_queue.put(("long-running command", None))
    done = Handle(authority.context())
    device._LaserSyncSubsystem__on_control_heartbeat(None, CommandHeartbeat(authority.nonce, 0).encode(), done)
    assert done.result == OP_OK
    assert authority.watchdog.is_permitted()
    assert device._LaserSyncSubsystem__setter_queue.qsize() == 1


def test_initial_inhibit_acknowledges_known_off_before_ready_heartbeat(managed_laser):
    authority, device, sync = managed_laser
    for sequence, allowed in ((0, False), (1, True)):
        done = Handle(authority.context())
        device._LaserSyncSubsystem__on_control_heartbeat(None,
            CommandHeartbeat(authority.nonce, sequence, allowed).encode(), done)
        assert done.result == OP_OK
    assert authority.watchdog.is_permitted()
    assert not sync.get_laser_on()
    assert enable(authority, device, sync)[0]


def target(authority):
    device = object.__new__(TargetController)
    device._TargetController__control_lock = threading.RLock()
    device._TargetController__command_watchdog = authority.watchdog
    device._TargetController__control_claims = {authority.claim.claim_id: authority.claim}
    device._TargetController__control_used = set()
    device._TargetController__logger = SimpleNamespace(log=lambda *a, **k: None)
    state = SimpleNamespace(running=False, starts=0, stops=0)
    def start():
        state.running = True
        state.starts += 1
        return True
    def stop():
        state.running = False
        state.stops += 1
    device._TargetController__motion_controller = SimpleNamespace(
        continue_move=start, stop=stop, is_running=lambda: state.running,
        is_moving=lambda: state.running, is_moving_to_start=lambda: False, can_modify=lambda: not state.running)
    return device, state


def test_target_profile_needs_heartbeat_and_stops_on_expiry_without_laser_dependency():
    authority = Authority()
    device, state = target(authority)
    denied = Handle(authority.context())
    device._TargetController__on_start_move_event(None, b"", denied)
    assert denied.error and not state.running
    authority.accept()
    started = Handle(authority.context())
    device._TargetController__on_start_move_event(None, b"", started)
    assert started.result and state.running
    authority.now += 2
    device._TargetController__service_command_watchdog()
    assert not state.running and state.stops == 1
    authority.accept(nonce=uuid.uuid4())
    device._TargetController__service_command_watchdog()
    assert state.starts == 1
    stopped = Handle(authority.context())
    device._TargetController__on_stop_move_event(None, b"", stopped)
    assert stopped.result.startswith(OP_OK)


def test_timed_raw_operation_drains_after_watchdog_off(managed_laser):
    authority, device, sync = managed_laser
    authority.accept()
    sync.set_skew_rate(1000)
    sync.start()
    assert enable(authority, device, sync)[0]
    finished = []
    worker = threading.Thread(target=lambda: finished.append(sync.do_single_shot(0, 10, 600)))
    worker.start()
    try:
        deadline = time.monotonic() + 1
        while sync.get_current_phase() != 10 and time.monotonic() < deadline:
            time.sleep(0.01)
        authority.now += 2
        service(device)
        worker.join(1)
        assert not worker.is_alive()
        assert finished and finished[0][0] is False
    finally:
        sync.set_laser_on(False)
        worker.join(1)
        sync.stop()
