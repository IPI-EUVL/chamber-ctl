import json
from types import SimpleNamespace
import uuid

import pytest
from ipi_ecs.core.completion import Completion
from ipi_ecs.dds.magics import EVENT_OK, EVENT_PENDING, EVENT_REJ
from chamber_ctl.subsystems import uuids
from chamber_ctl.subsystems.source_vacuum import SourceVacuum
from test_source_controller import Clock, Incoming, adapter_fixture


def report(sequence=1, *, boot="vacuum-a", requested=False, request_id=None, **control):
    return dict(heartbeat=dict(boot_id=boot, sequence=sequence), control=dict(
        shutdown_requested=requested, shutdown_request_id=request_id, **control))


def test_shutdown_is_observed_on_first_packet_and_frozen_worker_escalation():
    clock = Clock()
    monitor = SourceVacuum(clock=clock)
    monitor.observe(report())
    monitor.observe(report(2))
    assert monitor.fresh()
    clock.now = 4
    assert not monitor.fresh()
    monitor.observe(report(2, requested=True, request_id="stop-one", faults=["Worker stopped"]))
    assert monitor.shutdown_requested and monitor.request_id == "stop-one"
    assert not monitor.fresh()
    assert "Worker stopped" in monitor.reason
    monitor.observe(report(2))
    assert monitor.shutdown_requested  # Cached healthy status cannot clear it.
    monitor.observe(report(3))
    assert monitor.fresh() and not monitor.shutdown_requested


def test_invalid_heartbeat_stop_assertion_is_not_ignored():
    monitor = SourceVacuum()
    monitor.observe({"control": dict(shutdown_requested=True, shutdown_request_id="a")})
    assert monitor.shutdown_requested and monitor.request_id == "a"
    assert not monitor.fresh() and monitor.error
    monitor.observe({"heartbeat": [], "control": dict(shutdown_requested=False)})
    assert monitor.shutdown_requested


def test_restart_baseline_disconnect_and_replays_cannot_clear_pending_request():
    clock = Clock()
    monitor = SourceVacuum(clock=clock)
    monitor.observe(report(4, requested=True, request_id="old"))
    monitor.disconnect()
    monitor.observe(report(4))
    assert monitor.shutdown_requested
    monitor.observe(report(1, boot="vacuum-b"))
    assert monitor.shutdown_requested and not monitor.fresh()
    assert monitor.acknowledgement(True) is None  # Old boot request cannot be echoed.
    monitor.observe(report(99, boot="vacuum-a"))
    assert monitor.shutdown_requested
    monitor.observe(report(2, boot="vacuum-b"))
    assert not monitor.shutdown_requested and monitor.fresh()
    monitor.observe(report(100, boot="vacuum-a", requested=True, request_id="old"))
    assert not monitor.shutdown_requested


def test_delayed_advancing_clear_does_not_clear_request_or_prove_liveness():
    clock = Clock()
    monitor = SourceVacuum(clock=clock)
    monitor.observe(report(1, requested=True, request_id="a"))
    clock.now = 10
    monitor.observe(report(2), received_at=1)
    assert monitor.shutdown_requested and not monitor.fresh()
    monitor.observe(report(3))
    assert not monitor.shutdown_requested and monitor.fresh()


def test_reordered_old_requests_do_not_supersede_new_episode():
    monitor = SourceVacuum()
    monitor.observe(report(1, requested=True, request_id="old"))
    monitor.observe(report(2))
    monitor.observe(report(3, requested=True, request_id="new"))
    monitor.observe(report(1, requested=True, request_id="old"))
    assert monitor.request_id == "new"
    assert monitor.acknowledgement(False) is None
    assert monitor.acknowledgement(True) == "new"


def test_startup_has_no_pressure_gate_but_unresolved_shutdown_rejects_start():
    service, fixture, incoming = adapter_fixture()
    handle, claim = incoming()
    service._SourceController__claims[fixture.owner] = claim
    service._SourceController__message(("vacuum", json.dumps(report(
        requested=True, request_id="request")).encode(), fixture.clock()))
    service._SourceController__command(b"source_on", b"{}", handle)
    assert handle.error and fixture.core.pending is None
    fixture.clock.now = 5  # Stale unresolved request remains binding.
    handle, _ = incoming()
    service._SourceController__command(b"source_on", b"{}", handle)
    assert handle.error
    service._SourceController__message(("vacuum", json.dumps(report(2)).encode(), fixture.clock()))
    fixture.refresh()
    handle, _ = incoming()
    service._SourceController__command(b"source_on", b"{}", handle)
    assert handle.error is None and fixture.core.pending.kind == "acquire"
    assert service.get_status()["vacuum"]["startup_pressure_gating"] is False


def test_no_vacuum_data_does_not_add_a_startup_pressure_gate():
    service, fixture, incoming = adapter_fixture()
    handle, claim = incoming()
    service._SourceController__claims[fixture.owner] = claim
    service._SourceController__command(b"source_on", b"{}", handle)
    assert handle.error is None and fixture.core.pending.kind == "acquire"


def test_vacuum_shutdown_stops_managed_source_and_never_automatically_restarts():
    service, fixture, _incoming = adapter_fixture()
    fixture.ready()
    service._SourceController__vacuum.observe(report(requested=True, request_id="stop"))
    service._SourceController__process_vacuum()
    assert fixture.core._stopping and fixture.core.fault_latched
    fixture.until(lambda: fixture.core.pending is None and not fixture.core.claims_held)
    service._SourceController__vacuum.observe(report(2))
    service._SourceController__process_vacuum()
    assert fixture.core.state == "faulted" and not fixture.core.take_actions()


@pytest.mark.parametrize("condition", ["on", "stale", "disconnected", "unknown", "pending", "claimed"])
def test_off_state_alone_never_confirms_flow_may_stop(condition):
    service, fixture, _incoming = adapter_fixture()
    assert fixture.core.state == "off"
    if condition == "on": fixture.laser["laser_on"] = True
    elif condition == "disconnected": fixture.laser["waveform_connected"] = False
    elif condition == "unknown": fixture.laser["laser_on"] = None
    fixture.refresh()
    if condition == "stale": fixture.clock.now += 3
    elif condition == "pending": fixture.core.start(fixture.owner)
    elif condition == "claimed": fixture.core.claims_held = True
    service._SourceController__update_vacuum_report()
    assert not service.get_status()["vacuum_interlock"]["safe_to_stop_flow"]


def test_safe_ack_requires_current_request_and_fresh_post_request_laser_off():
    service, fixture, _incoming = adapter_fixture()
    fixture.clock.now = 1
    service._SourceController__vacuum.observe(report(requested=True, request_id="a"))
    service._SourceController__update_vacuum_report()
    assert service.get_status()["vacuum_interlock"]["shutdown_request_id"] is None
    fixture.refresh()
    service._SourceController__update_vacuum_report()
    current = service.get_status()["vacuum_interlock"]
    assert current["safe_to_stop_flow"] and current["shutdown_request_id"] == "a"
    fixture.clock.now += .1
    service._SourceController__vacuum.observe(report(2, requested=True, request_id="b"))
    service._SourceController__update_vacuum_report()
    assert service.get_status()["vacuum_interlock"]["shutdown_request_id"] is None
    fixture.refresh()
    service._SourceController__update_vacuum_report()
    assert service.get_status()["vacuum_interlock"]["shutdown_request_id"] == "b"


def test_published_heartbeat_advances_only_on_completed_decision_cycles():
    service, fixture, _incoming = adapter_fixture()
    publisher = SimpleNamespace(value=None)
    service._SourceController__vacuum_publisher = publisher
    service.process_once()
    first = json.loads(publisher.value)
    fixture.clock.now += .1
    for _ in range(3): service.get_status()
    assert json.loads(publisher.value) == first
    service.process_once()
    second = json.loads(publisher.value)
    assert second["boot_id"] == first["boot_id"] and second["sequence"] == first["sequence"] + 1
    assert set(second) == {"boot_id", "sequence", "running", "safe_to_stop_flow", "shutdown_request_id"}
    service._SourceController__message(("connection", False))
    service.process_once()
    assert not json.loads(publisher.value)["safe_to_stop_flow"]


class ManualOff:
    def __init__(self):
        self.state = EVENT_PENDING
        self.cancelled = False
    def is_in_progress(self): return self.state == EVENT_PENDING
    def get_event_state(self): return self.state
    def get_reason(self): return b"Laser OFF failed" if self.state == EVENT_REJ else None
    def cancel(self, reason): self.cancelled = True


def manual_fixture():
    service, fixture, _incoming = adapter_fixture()
    event, released = ManualOff(), Completion()
    calls = []
    scope = SimpleNamespace(
        call=lambda provider, payload, targets: calls.append((provider, payload, targets)) or event,
        release=lambda reason: calls.append("release") or released.get_handle())
    def factory(handle, resources, mode, purpose):
        assert resources == [(uuids.UUID_LASER_CONTROLLER, b"control")]
        assert mode == b"operator"
        return scope
    service._SourceController__session_factory = factory
    service._SourceController__subsystem = object()
    service._SourceController__providers = {"laser_off": b"laser_test_laser_off"}
    fixture.laser["laser_on"] = True
    fixture.refresh()
    service._SourceController__vacuum.observe(report(requested=True, request_id="stop"))
    return service, fixture, event, released, calls, scope


def test_raw_manual_laser_shutdown_uses_operator_off_with_independent_cleanup():
    service, fixture, event, released, calls, _scope = manual_fixture()
    service.process_once()
    assert calls == [(b"laser_test_laser_off", b"", [uuids.UUID_LASER_CONTROLLER])]
    assert not service.get_status()["vacuum_interlock"]["safe_to_stop_flow"]
    event.state = EVENT_OK
    fixture.laser["laser_on"] = False
    fixture.refresh()
    service.process_once()
    assert calls[-1] == "release"
    assert not service.get_status()["vacuum_interlock"]["safe_to_stop_flow"]
    fixture.clock.now += .1
    released.call(None)
    service.process_once()
    assert not service.get_status()["vacuum_interlock"]["safe_to_stop_flow"]
    fixture.refresh()
    service.process_once()
    assert service.get_status()["vacuum_interlock"]["shutdown_request_id"] == "stop"
    assert not fixture.core.claims_held and fixture.core.state == "off"


def test_manual_off_timeout_retains_unconfirmed_cleanup_without_ack():
    service, fixture, event, released, calls, _scope = manual_fixture()
    service.process_once()
    fixture.clock.now += fixture.core.command_seconds
    fixture.refresh()
    service.process_once()
    assert event.cancelled and calls[-1] == "release"
    assert not service.get_status()["vacuum_interlock"]["safe_to_stop_flow"]
    released.throw(reason=b"Provider cleanup failed")
    service.process_once()
    assert "unconfirmed" in service.get_status()["vacuum"]["shutdown_error"]
    fixture.laser["laser_on"] = False
    fixture.clock.now += .1
    fixture.refresh()
    service.process_once()
    # Operator cleanup remains failed, but fresh physical OFF independently
    # confirms gas may stop; it is not a pending laser-enable operation.
    assert service.get_status()["vacuum_interlock"]["safe_to_stop_flow"]


@pytest.mark.parametrize("target_success", [True, False])
def test_target_cleanup_does_not_delay_or_revoke_fresh_laser_off_ack(target_success):
    service, fixture, _incoming = adapter_fixture()
    fixture.ready()
    service._SourceController__vacuum.observe(report(requested=True, request_id="stop"))
    service._SourceController__process_vacuum()
    off, = fixture.tick(apply=False)
    assert off.kind == "laser_off"
    fixture.apply(off)
    fixture.refresh()
    target_stop, = fixture.tick(apply=False)
    assert target_stop.kind == "target_stop"
    service._SourceController__update_vacuum_report()
    current = service.get_status()["vacuum_interlock"]
    assert not current["running"] and current["safe_to_stop_flow"]
    assert current["shutdown_request_id"] == "stop"
    fixture.core.complete(target_stop.id, target_success, "Target stop failed")
    service._SourceController__update_vacuum_report()
    assert service.get_status()["vacuum_interlock"]["safe_to_stop_flow"]


def test_inflight_laser_on_cannot_be_mistaken_for_safe_off_during_cancellation():
    service, fixture, _incoming = adapter_fixture()
    fixture.core.start(fixture.owner)
    for _ in range(100):
        actions = fixture.tick(apply=False)
        if actions and actions[0].kind == "laser_on":
            break
        for action in actions: fixture.apply(action)
    assert fixture.core.pending.kind == "laser_on"
    service._SourceController__vacuum.observe(report(requested=True, request_id="stop"))
    service._SourceController__process_vacuum()
    fixture.refresh()  # Still OFF while the accepted ON is in flight.
    service._SourceController__update_vacuum_report()
    assert not service.get_status()["vacuum_interlock"]["safe_to_stop_flow"]


def test_failed_off_after_late_on_requires_new_off_evidence_not_cached_report():
    service, fixture, _incoming = adapter_fixture()
    fixture.core.start(fixture.owner)
    for _ in range(100):
        actions = fixture.tick(apply=False)
        if actions and actions[0].kind == "laser_on": break
        for action in actions: fixture.apply(action)
    pending_on = fixture.core.pending
    service._SourceController__vacuum.observe(report(requested=True, request_id="stop"))
    service._SourceController__process_vacuum()
    fixture.clock.now += .1
    fixture.refresh()  # Cached OFF after the request, before accepted ON drains.
    service._SourceController__message(("complete", pending_on.id, True, "Late ON completed", True))
    fixture.core.take_actions()  # Cancel request already drained with the ON.
    fixture.core.tick()
    off, = fixture.core.take_actions()
    assert off.kind == "laser_off"
    fixture.clock.now += .1
    service._SourceController__message(("complete", off.id, False, "OFF failed", True))
    assert fixture.core._stage == "stop_target"
    service._SourceController__update_vacuum_report()
    assert not service.get_status()["vacuum_interlock"]["safe_to_stop_flow"]
    fixture.clock.now += .1
    fixture.refresh()  # Fresh independent OFF readback after failed command.
    service._SourceController__update_vacuum_report()
    assert service.get_status()["vacuum_interlock"]["safe_to_stop_flow"]


def test_close_waits_for_manual_operator_cleanup_before_dds_close():
    service, fixture, event, released, calls, _scope = manual_fixture()
    service.process_once()
    event.state = EVENT_OK
    fixture.laser["laser_on"] = False
    fixture.refresh()
    service.process_once()
    iterations = []
    original = service.process_once
    def step():
        iterations.append(True)
        if len(iterations) == 2: released.call(None)
        original()
    service.process_once = step
    service.close(timeout=1)
    assert len(iterations) >= 2
    assert service._SourceController__vacuum_manual is None
