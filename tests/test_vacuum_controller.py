import json
import queue
import threading
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from chamber_ctl.subsystems import vacuum
from chamber_ctl.subsystems.vacuum_sim import SimulatedVacuumProvider
from chamber_ctl.subsystems.vacuum_gas import GasFlowGate, GatedVacuumProvider
from chamber_ctl.subsystems.vacuum_runtime import PressureRuntime
from chamber_ctl.subsystems.vacuum_sim import simulation_pressure_settings
from ipi_ecs.dds.magics import OP_OK
from ipi_ecs.dds.client import _EventHandler
from ipi_ecs.dds.resource_client import _Resource
from ipi_ecs.dds.resources import ActivityResourcePolicy
from ipi_ecs.dds.types import ByteTypeSpecifier


class Handle:
    def __init__(self):
        self.revoked = False
        self.begun = False
        self.replies = []
        self.context = self

    def get_context(self):
        return self.context

    def begin(self):
        if self.revoked:
            raise RuntimeError("Control claim revoked")
        self.begun = True

    def ret(self, value=None):
        self.replies.append(value)

    def result(self):
        assert self.replies[-1].startswith(OP_OK)
        return json.loads(self.replies[-1][len(OP_OK):])


def controller(provider=None):
    ctl = object.__new__(vacuum.VacuumControllerSubsystem)
    raw = provider or SimulatedVacuumProvider()
    ctl._gas = GasFlowGate(initial_generation=0)
    ctl._gas.enable(expected_generation=0)
    ctl._provider = GatedVacuumProvider(raw, ctl._gas)
    ctl._provider.start()
    ctl._config = ctl._provider.config
    ctl._snapshot = ctl._provider.get_hardware_status()
    ctl._queue = queue.Queue()
    ctl._gas_off_queue = queue.Queue()
    ctl._queue_lock = threading.Lock()
    ctl._worker_finished = False
    ctl._run = True
    ctl._worker_done = threading.Event()
    ctl._status_item = None
    ctl._startup_status_item = None
    ctl._remove_connection_listener = lambda: None
    ctl._source_epoch = 0
    return ctl


def pressure_controller(provider=None):
    ctl = controller(provider)
    ctl._pressure = PressureRuntime(ctl._provider, settings=simulation_pressure_settings())
    ctl._control_state = {**ctl._pressure.state, **ctl._gas.state()}
    ctl._sequence = 0
    ctl._control_error = None
    ctl._control_fault_recovered = False
    ctl._settings_pending = False
    ctl._settings_error = None
    ctl._settings_queue = queue.Queue()
    ctl.handle_exception = lambda exc: pytest.fail(f"Unexpected controller failure: {exc}")
    return ctl


def gas_command(ctl, action, *, generation=None):
    payload = {"action": action}
    if generation is not None:
        payload["gas_generation"] = generation
    handle = Handle()
    ctl._on_pressure_command(None, json.dumps(payload).encode(), handle)
    return handle


def recovered_fault_controller():
    ctl = pressure_controller()
    ctl._pressure.configure(replace(ctl._pressure.settings,
        pressure_min_mtorr=0, pressure_alarm_margin_mtorr=0))
    real_tick = ctl._pressure.tick
    errors = []
    ctl.handle_exception = errors.append
    ctl._pressure.tick = lambda _snapshot: (_ for _ in ()).throw(RuntimeError("injected control error"))
    ctl._control_tick()
    assert len(errors) == 1 and ctl._sequence == 0
    identity = ctl._control_state["shutdown_request_id"]
    assert identity and ctl._control_state["shutdown_requested"]
    ctl._pressure.tick = real_tick
    return ctl, identity


def test_controller_exception_stays_latched_through_healthy_ticks_and_configuration():
    ctl, identity = recovered_fault_controller()
    for _ in range(3):
        ctl._control_tick()
        assert ctl._control_error == "Pressure control failed: injected control error"
        assert ctl._control_state["shutdown_requested"]
        assert ctl._control_state["shutdown_request_id"] == identity
    configured = Handle()
    ctl._execute_pressure({"action": "configure", "settings": ctl._pressure.settings.to_dict()}, configured)
    assert ctl._settings_pending and not configured.replies
    assert ctl._control_error == "Pressure control failed: injected control error"
    assert ctl._control_state["shutdown_request_id"] == identity


@pytest.mark.parametrize("gas_enabled", [False, True])
def test_explicit_clear_removes_recovered_latch_without_restoring_gas_or_pid(gas_enabled):
    ctl, identity = recovered_fault_controller()
    if not gas_enabled:
        ctl._gas.inhibit()
    before_generation = ctl._gas.generation
    clear = Handle()
    ctl._execute_pressure({"action": "clear_fault"}, clear)
    assert clear.begun and clear.result()["ok"]
    assert ctl._control_error is None
    assert not ctl._control_state["shutdown_requested"]
    assert ctl._control_state["shutdown_request_id"] is None
    assert ctl._gas.enabled is gas_enabled and ctl._gas.generation == before_generation
    assert not ctl._pressure.owns_output and not ctl._pressure.regulator.enabled
    assert ctl._provider.get_hardware_status().mfcs[0].setpoint == 0


@pytest.mark.parametrize("condition", ["worker_error", "pressure_fault", "saving", "save_error", "unconfigured", "revoked"])
def test_clear_rejects_active_or_unresolved_fault_and_lost_authority(condition):
    ctl, identity = recovered_fault_controller()
    clear = Handle()
    if condition == "worker_error":
        ctl._pressure.tick = lambda _snapshot: (_ for _ in ()).throw(RuntimeError("still broken"))
    elif condition == "pressure_fault":
        ctl._pressure.configure(replace(ctl._pressure.settings, pressure_min_mtorr=800))
    elif condition == "saving":
        ctl._settings_pending = True
    elif condition == "save_error":
        ctl._settings_error = "settings storage unavailable"
    elif condition == "unconfigured":
        ctl._pressure.regulator = None
        ctl._pressure.state = ctl._pressure._empty_state()
    else:
        clear.revoked = True
    ctl._execute_pressure({"action": "clear_fault"}, clear)
    assert not clear.result()["ok"]
    assert ctl._control_error == "Pressure control failed: injected control error"
    assert ctl._pressure.shutdown_request_id == identity


def test_source_connection_loss_invalidates_cached_safe_state_without_replay():
    ctl = pressure_controller()
    report = dict(boot_id="source", running=False, safe_to_stop_flow=True, shutdown_request_id=None)
    for sequence in (1, 2):
        ctl._pressure.source.observe({**report, "sequence": sequence}, time.monotonic())
    assert ctl._pressure.source.state(time.monotonic(), None) == (False, True)
    ctl._on_source_connection(SimpleNamespace(ready=False))
    assert ctl._pressure.source.state(time.monotonic(), None) == (None, False)
    ctl._on_source_connection(SimpleNamespace(ready=True))
    ctl._pressure.source.observe({**report, "sequence": 2}, time.monotonic())
    assert ctl._pressure.source.state(time.monotonic(), None) == (None, False)
    ctl._pressure.source.observe({**report, "sequence": 3}, time.monotonic())
    assert ctl._pressure.source.state(time.monotonic(), None) == (False, True)


def test_gas_off_inhibits_immediately_and_disables_pid_before_confirmed_zero():
    ctl = pressure_controller()
    ctl._provider.set_mfc_setpoint("gas_1", .035)
    ctl._pressure.enable(ctl._provider.get_hardware_status())
    off = gas_command(ctl, "gas_disable")
    assert off.begun and not off.replies
    assert not ctl._gas.enabled and ctl._gas.state()["gas_stop_pending"]
    assert not ctl._provider.set_mfc_setpoint("gas_1", .040)[0]
    ctl._drain_gas_off()
    assert off.result()["ok"] and ctl._gas.state()["gas_stop_confirmed"]
    assert not ctl._pressure.owns_output and not ctl._control_state["enabled"]
    assert ctl._provider.get_hardware_status().mfcs[0].setpoint == 0


@pytest.mark.parametrize("kind", ["setpoint", "enable", "gas_enable"])
def test_gas_off_on_cannot_replay_older_queued_positive_intent(kind):
    ctl = pressure_controller()
    old_generation = ctl._gas.generation
    old = Handle()
    if kind == "setpoint":
        ctl._on_setpoint(None, json.dumps(dict(channel_id="gas_1", value=.035,
                                              gas_generation=old_generation)).encode(), old)
    else:
        old = gas_command(ctl, kind, generation=old_generation)
    queued_kind, queued, queued_handle = ctl._queue.get_nowait()
    off = gas_command(ctl, "gas_disable")
    ctl._drain_gas_off()
    assert off.result()["ok"]
    on = Handle()
    ctl._execute_pressure({"action": "gas_enable", "gas_generation": ctl._gas.generation}, on)
    assert on.result()["ok"] and ctl._gas.enabled
    assert ctl._gas.generation != old_generation
    if queued_kind == "setpoint":
        ctl._execute_setpoint(queued, queued_handle)
    else:
        ctl._execute_pressure(queued, queued_handle)
    assert not old.result()["ok"]
    assert ctl._provider.get_hardware_status().mfcs[0].setpoint == 0
    assert not ctl._pressure.owns_output


@pytest.mark.parametrize("authorized", [False, True])
def test_gas_off_needs_current_authority_before_inhibiting(authorized):
    ctl = pressure_controller()
    handle = Handle()
    if authorized:
        handle.revoked = True
    else:
        handle.context = None
    ctl._on_pressure_command(None, b'{"action":"gas_disable"}', handle)
    assert not handle.result()["ok"] and ctl._gas.enabled
    assert ctl._gas_off_queue.empty()


def test_gas_off_failure_stays_inhibited_and_prevents_reenable(monkeypatch):
    ctl = pressure_controller()
    ctl._pressure.enable(ctl._provider.get_hardware_status())
    monkeypatch.setattr(ctl._provider.provider, "stop_mfc_flow", lambda _channel: (False, "No acknowledgement"))
    off = gas_command(ctl, "gas_disable")
    ctl._drain_gas_off()
    assert not off.result()["ok"] and not ctl._gas.enabled
    assert not ctl._control_state["enabled"] and not ctl._pressure.owns_output
    assert not ctl._gas.state()["gas_stop_confirmed"]
    assert "No acknowledgement" in ctl._control_state["faults"][-1]
    on = Handle()
    ctl._execute_pressure({"action": "gas_enable", "gas_generation": ctl._gas.generation}, on)
    assert not on.result()["ok"] and not ctl._gas.enabled


def test_concurrent_gas_off_cannot_report_enable_success(monkeypatch):
    ctl = pressure_controller()
    gas_command(ctl, "gas_disable")
    ctl._drain_gas_off()
    original_tick = ctl._control_tick

    def off_during_enable():
        gas_command(ctl, "gas_disable")
        original_tick()

    monkeypatch.setattr(ctl, "_control_tick", off_during_enable)
    on = Handle()
    ctl._execute_pressure({"action": "gas_enable", "gas_generation": ctl._gas.generation}, on)
    assert not on.result()["ok"] and "superseded" in on.result()["message"]
    assert not ctl._gas.enabled and not ctl._pressure.owns_output
    assert ctl._provider.get_hardware_status().mfcs[0].setpoint == 0


def test_gas_off_shutdown_request_survives_loss_of_control_heartbeat():
    ctl = pressure_controller()
    ctl._pressure.enable(ctl._provider.get_hardware_status())
    off = gas_command(ctl, "gas_disable")
    ctl._drain_gas_off()
    assert off.result()["ok"]
    assert ctl._control_state["shutdown_requested"] and not ctl._control_state["owns_output"]
    request_id = ctl._control_state["shutdown_request_id"]
    ctl._boot_id = "test-boot"
    ctl._settings_error = None
    ctl._settings_pending = False
    ctl._alarm_monitor = SimpleNamespace(observe=lambda _: None,
        snapshot=lambda: SimpleNamespace(armed=True, regulation_enabled=False, alarm_active=True, healthy=False,
                                         reason="Controller heartbeat lost"))
    modes = []
    ctl._alarm = SimpleNamespace(error=None, set_mode=modes.append)
    ctl._publisher = SimpleNamespace(value=None)
    ctl._subsystem = None
    ctl._publish()
    published = json.loads(ctl._publisher.value)["control"]
    assert published["shutdown_requested"] and published["shutdown_request_id"] == request_id
    assert modes == ["off"]


def test_gas_off_during_inflight_positive_io_follows_it_with_zero():
    raw = SimulatedVacuumProvider()
    entered, proceed = threading.Event(), threading.Event()
    calls = []
    original = raw.set_mfc_setpoint
    def blocked(channel, value):
        calls.append(value)
        if value > 0:
            entered.set()
            assert proceed.wait(3)
        return original(channel, value)
    raw.set_mfc_setpoint = blocked
    ctl = pressure_controller(raw)
    command = Handle()
    worker = threading.Thread(target=ctl._execute_setpoint,
                              args=(("gas_1", .035, ctl._gas.generation), command))
    worker.start()
    try:
        assert entered.wait(2)
        off = gas_command(ctl, "gas_disable")
        assert not ctl._gas.enabled and not off.replies
        proceed.set()
        worker.join(3)
        assert not worker.is_alive()
        assert calls == [.035, 0]
        assert not command.result()["ok"]
        assert raw.get_hardware_status().mfcs[0].setpoint == 0
        ctl._drain_gas_off()
        assert off.result()["ok"] and not ctl._control_state["enabled"]
    finally:
        proceed.set()
        worker.join(3)


def test_worker_prioritizes_off_over_previously_queued_setpoint():
    ctl = pressure_controller()
    old = Handle()
    ctl._on_setpoint(None, json.dumps(dict(channel_id="gas_1", value=.035,
                                          gas_generation=ctl._gas.generation)).encode(), old)
    off = gas_command(ctl, "gas_disable")
    order = []
    ordinary_return, off_return = old.ret, off.ret
    old.ret = lambda value=None: (order.append("setpoint"), ordinary_return(value))
    off.ret = lambda value=None: (order.append("off"), off_return(value))
    worker = threading.Thread(target=ctl._worker, kwargs={"stop_flag": SimpleNamespace(run=lambda: True)})
    worker.start()
    try:
        deadline = time.monotonic() + 3
        while not old.replies and time.monotonic() < deadline:
            time.sleep(.01)
        assert order[:2] == ["off", "setpoint"]
        assert off.result()["ok"] and not old.result()["ok"]
        assert ctl._provider.get_hardware_status().mfcs[0].setpoint == 0
    finally:
        ctl._run = False
        worker.join(3)
    assert not worker.is_alive()


@pytest.mark.parametrize("shutdown_signal", ["run", "stop_flag"])
@pytest.mark.parametrize("zero_confirmed", [True, False])
def test_shutdown_completes_accepted_gas_off_before_closing_provider(shutdown_signal, zero_confirmed):
    raw = SimulatedVacuumProvider()
    ctl = pressure_controller(raw)
    assert ctl._provider.set_mfc_setpoint("gas_1", .035)[0]
    entered, release, stopped = threading.Event(), threading.Event(), threading.Event()
    operations, closed_setpoints, late_requests, failures = [], [], [], []
    original_zero, original_stop = raw.stop_mfc_flow, raw.stop

    class HeldEmptyQueue(queue.Queue):
        def get(self, block=True, timeout=None):
            if not block:
                return super().get(block=False)
            entered.set()
            assert release.wait(3), "Test did not release the worker's queue wait"
            raise queue.Empty

    def stop_flow(channel):
        operations.append("zero")
        if not zero_confirmed:
            return False, "MFC did not confirm zero"
        return original_zero(channel)

    def close_provider():
        operations.append("close")
        closed_setpoints.append(raw.get_hardware_status().mfcs[0].setpoint)
        # Shutdown must close admission before closing the serial connection,
        # even when the daemon stop flag initiated it without changing _run.
        late_requests.append(gas_command(ctl, "gas_disable"))
        original_stop()

    def run_worker():
        try:
            ctl._worker(SimpleNamespace(run=lambda: not stopped.is_set()))
        except BaseException as exc:
            failures.append(exc)

    raw.stop_mfc_flow, raw.stop = stop_flow, close_provider
    ctl._queue = HeldEmptyQueue()
    worker = threading.Thread(target=run_worker)
    worker.start()
    try:
        assert entered.wait(2)
        off = gas_command(ctl, "gas_disable")
        assert not ctl._gas.enabled and not off.replies
        if shutdown_signal == "run":
            with ctl._queue_lock:
                ctl._run = False
        else:
            stopped.set()
        release.set()
        worker.join(3)
        assert not worker.is_alive() and not failures
        assert operations and operations[-1] == "close"
        assert "zero" in operations[:-1]
        assert closed_setpoints == [0 if zero_confirmed else .035]
        assert off.result()["ok"] is zero_confirmed
        assert ctl._gas.state()["gas_stop_confirmed"] is zero_confirmed
        assert not ctl._pressure.owns_output and not ctl._gas.enabled
        assert len(late_requests) == 1 and not late_requests[0].result()["ok"]
        assert ctl._gas_off_queue.empty() and ctl._worker_done.is_set()
    finally:
        ctl._run = False
        stopped.set()
        release.set()
        worker.join(3)


@pytest.mark.parametrize("flow_fault", [False, True])
def test_startup_bypass_has_separate_status_item_and_preserves_other_alarm_priority(flow_fault):
    ctl = controller()
    ctl._boot_id, ctl._sequence = "test-boot", 1
    ctl._control_error = ctl._settings_error = None
    ctl._settings_pending = False
    ctl._control_state = dict(settings=None, configured=True, enabled=True, mode="regulating", owns_output=True,
                              low_pressure_bypass=True, alarms=[], alarm_active=flow_fault,
                              faults=["Flow above maximum"] if flow_fault else [])
    ctl._alarm_monitor = SimpleNamespace(observe=lambda _: None,
        snapshot=lambda: SimpleNamespace(armed=True, regulation_enabled=True, alarm_active=False, healthy=True))
    modes, items, clears = [], [], []
    ctl._alarm = SimpleNamespace(error=None, set_mode=modes.append)
    ctl._publisher = SimpleNamespace(value=None)
    ctl._subsystem = SimpleNamespace(put_status_item=items.append, clear_status_item=clears.append)
    ctl._publish()
    published = {item.get_code(): item for item in items}
    assert published[1].get_severity() == vacuum.StatusItem.STATE_INFO
    assert "low-pressure warning temporarily bypassed" in published[1].get_message()
    assert published[0].get_message() == ("Flow above maximum" if flow_fault else "Building pressure")
    assert published[0].get_severity() == (vacuum.StatusItem.STATE_ALARM if flow_fault else vacuum.StatusItem.STATE_INFO)
    assert modes[-1] == ("alarm" if flow_fault else "startup")
    assert json.loads(ctl._publisher.value)["control"]["low_pressure_bypass"] is True
    ctl._publish()
    assert len(items) == 2 and not clears
    ctl._control_state["low_pressure_bypass"] = False
    ctl._sequence += 1
    ctl._publish()
    assert clears == [1]
    assert modes[-1] == ("alarm" if flow_fault else "off")
    ctl._publish()
    assert clears == [1]


def test_startup_audio_never_overrides_controller_watchdog_alarm():
    ctl = pressure_controller()
    ctl._boot_id, ctl._sequence = "test-boot", 1
    ctl._control_error = ctl._settings_error = None
    ctl._settings_pending = False
    ctl._control_state = dict(settings=None, configured=True, enabled=True, mode="regulating", owns_output=True,
                              low_pressure_bypass=True, alarms=[], alarm_active=False, faults=[])
    ctl._alarm_monitor = SimpleNamespace(observe=lambda _: None,
        snapshot=lambda: SimpleNamespace(armed=True, regulation_enabled=True, alarm_active=True, healthy=False,
                                         reason="Controller heartbeat lost"))
    modes = []
    ctl._alarm = SimpleNamespace(error=None, set_mode=modes.append)
    ctl._publisher = SimpleNamespace(value=None)
    ctl._subsystem = None
    ctl._publish()
    assert modes == ["alarm"]
    first = json.loads(ctl._publisher.value)
    assert first["control"]["shutdown_requested"]
    assert first["control"]["shutdown_request_id"]
    ctl._publish()
    repeated = json.loads(ctl._publisher.value)
    assert repeated["heartbeat"] == first["heartbeat"]
    assert repeated["control"]["shutdown_request_id"] == first["control"]["shutdown_request_id"]


@pytest.mark.parametrize("mode,owns_output", [("monitor", False), ("protecting", True)])
def test_local_disabled_regulation_is_quiet_even_with_retained_output_or_watchdog_fault(mode, owns_output):
    ctl = pressure_controller()
    ctl._boot_id, ctl._sequence = "test-boot", 1
    ctl._control_error = ctl._settings_error = None
    ctl._settings_pending = False
    ctl._control_state = dict(settings=None, configured=True, enabled=False, mode=mode, owns_output=owns_output,
                              low_pressure_bypass=False, alarms=["pressure_near_low"], alarm_active=True,
                              faults=["pressure_low"])
    # The local worker state is authoritative immediately, even before its next
    # advancing heartbeat updates the watchdog's last trusted enabled state.
    ctl._alarm_monitor = SimpleNamespace(observe=lambda _: None,
        snapshot=lambda: SimpleNamespace(armed=True, regulation_enabled=True, alarm_active=True, healthy=False,
                                         reason="Controller heartbeat lost"))
    modes, items = [], []
    ctl._alarm = SimpleNamespace(error=None, set_mode=modes.append)
    ctl._publisher = SimpleNamespace(value=None)
    ctl._subsystem = SimpleNamespace(put_status_item=items.append, clear_status_item=lambda code: None)
    ctl._publish()
    assert modes == ["off"]
    assert items[0].get_severity() == vacuum.StatusItem.STATE_ALARM
    assert "pressure_low" in items[0].get_message()
    assert json.loads(ctl._publisher.value)["control"]["enabled"] is False


def test_dds_byte_list_request_is_decoded_and_validated():
    assert vacuum.decode_setpoint_request(list(b'{"channel_id":"gas_1","value":0}')) == ("gas_1", 0, None)
    assert vacuum.decode_setpoint_request(list(b'{"channel_id":"gas_1","value":1,"gas_generation":3}')) == ("gas_1", 1, 3)
    for payload in (b'{}', b'[]', b'{"channel_id":"gas_1","value":NaN}',
                    b'{"channel_id":"gas_1","value":true}', b'{"channel_id":"gas_1","value":"1"}',
                    b'{"channel_id":"gas_1","value":1}',
                    b'{"channel_id":"gas_1","value":1,"gas_generation":true}'):
        with pytest.raises((TypeError, ValueError)):
            vacuum.decode_setpoint_request(payload)


def test_actual_ecs_lifecycle_dispatch_matches_all_callback_signatures():
    ctl = controller()
    resource = _Resource(SimpleNamespace(registered=False), b"control", ActivityResourcePolicy())
    resource.on_claim(ctl._on_claim).on_release(ctl._on_release).on_recover(ctl._on_recover)
    claim = SimpleNamespace(get_requester_uuid=lambda: "requester")
    action = SimpleNamespace(get_claim=lambda: claim, get_reason=lambda: b"released")
    acquired, released, recovered = Handle(), Handle(), Handle()
    resource._call(b"acquire", action, acquired)
    assert acquired.replies == [None]
    resource._call(b"release", action, released)
    resource._call(b"recover", action, recovered)
    assert ctl._queue.get_nowait() == ("barrier", None, released)
    assert ctl._queue.get_nowait() == ("barrier", None, recovered)


def test_actual_ecs_typed_event_dispatch_queues_then_checks_authority():
    ctl = controller()
    event = _EventHandler(SimpleNamespace(), b"set_mfc_setpoint")
    event.on_call(ctl._on_setpoint)
    event.set_types(ByteTypeSpecifier(), ByteTypeSpecifier())
    handle = Handle()
    event.handle_resource_call("requester", b'{"channel_id":"gas_1","value":3,"gas_generation":1}', handle)
    assert not handle.begun and handle.replies == []
    kind, command, typed_handle = ctl._queue.get_nowait()
    assert kind == "setpoint"
    ctl._execute_setpoint(command, typed_handle)
    assert handle.begun and handle.result()["ok"]


def test_queued_command_rechecks_claim_before_execution(monkeypatch):
    ctl = controller()
    calls = []
    monkeypatch.setattr(ctl._provider, "set_mfc_setpoint", lambda *args, **kwargs: calls.append(args))
    handle = Handle()
    ctl._on_setpoint(None, b'{"channel_id":"gas_1","value":5,"gas_generation":1}', handle)
    handle.revoked = True
    kind, command, queued_handle = ctl._queue.get_nowait()
    assert kind == "setpoint"
    ctl._execute_setpoint(command, queued_handle)
    assert calls == []
    assert not handle.result()["ok"] and "revoked" in handle.result()["message"]


def test_confirmed_command_uses_authority_and_publishes_observed_setpoint():
    ctl = controller()
    handle = Handle()
    ctl._execute_setpoint(("gas_1", 4.0, ctl._gas.generation), handle)
    assert handle.begun and handle.result()["ok"]
    assert ctl._snapshot.mfcs[0].setpoint == 4


@pytest.mark.parametrize("command", [("gas_1", -1), ("gas_1", 21), ("missing", 1)])
def test_bad_command_never_reaches_provider(monkeypatch, command):
    ctl = controller()
    monkeypatch.setattr(ctl._provider, "set_mfc_setpoint", lambda *args, **kwargs: pytest.fail("Unexpected physical command"))
    handle = Handle()
    ctl._execute_setpoint((*command, ctl._gas.generation), handle)
    assert not handle.result()["ok"] and not handle.begun


def test_disconnected_and_uncommissioned_channels_cannot_write(monkeypatch):
    ctl = controller()
    good = ctl._snapshot
    for changed in (replace(good.mfcs[0], connected=False), replace(good.mfcs[0], writes_enabled=False),
                    replace(good.mfcs[0], last_sample_time=time.time() - 10)):
        state = replace(good, mfcs=(changed,))
        monkeypatch.setattr(ctl._provider, "get_hardware_status", lambda: state)
        monkeypatch.setattr(ctl._provider, "set_mfc_setpoint", lambda *args, **kwargs: pytest.fail("Unexpected physical command"))
        handle = Handle()
        ctl._execute_setpoint(("gas_1", 1, ctl._gas.generation), handle)
        assert not handle.result()["ok"]


def test_provider_failure_is_not_replayed(monkeypatch):
    ctl = controller()
    calls = []
    def failed(*args, **kwargs):
        calls.append(args)
        raise TimeoutError("No acknowledgement; setpoint result uncertain")
    monkeypatch.setattr(ctl._provider, "set_mfc_setpoint", failed)
    handle = Handle()
    ctl._execute_setpoint(("gas_1", 1, ctl._gas.generation), handle)
    ctl._refresh()
    assert len(calls) == 1 and ctl._queue.empty()
    assert not handle.result()["ok"]


@pytest.mark.parametrize("duration,expected", [(.2, [0, .5, 1]), (.5, [0, .5, 1]), (.75, [0, 1, 2])])
def test_poll_interval_is_start_to_start_and_skips_missed_slots(monkeypatch, duration, expected):
    ctl = controller()
    ctl._config = replace(ctl._config, poll_interval_s=.5)
    clock, starts = [0.0], []
    monkeypatch.setattr(vacuum.time, "monotonic", lambda: clock[0])

    class ClockQueue(queue.Queue):
        def get(self, block=True, timeout=None):
            if not block:
                return super().get(block=False)
            clock[0] += timeout
            raise queue.Empty

    ctl._queue = ClockQueue()
    ctl._control_tick = lambda: None

    def refresh():
        starts.append(clock[0])
        clock[0] += duration
        if len(starts) == 3:
            ctl._run = False

    ctl._refresh = refresh
    ctl._worker(SimpleNamespace(run=lambda: True))
    assert starts == pytest.approx(expected)
    assert ctl._poll_timing["cycle_duration_s"] == pytest.approx(duration)
    assert ctl._poll_timing["actual_interval_s"] == pytest.approx(expected[1])
    assert ctl._poll_timing["actual_rate_hz"] == pytest.approx(1 / expected[1])
    assert ctl._poll_timing["overrun"] is (duration > .5)


def test_release_barrier_waits_for_active_io_and_does_not_zero_flow():
    entered, release = threading.Event(), threading.Event()
    provider = SimulatedVacuumProvider()
    original = provider.set_mfc_setpoint
    def blocked(*args):
        entered.set()
        assert release.wait(2)
        return original(*args)
    provider.set_mfc_setpoint = blocked
    ctl = controller(provider)
    command = Handle()
    cleanup = Handle()
    ctl._queue.put(("setpoint", ("gas_1", 2, ctl._gas.generation), command))
    worker = threading.Thread(target=ctl._worker, kwargs={"stop_flag":SimpleNamespace(run=lambda:True)})
    worker.start()
    try:
        assert entered.wait(2)
        ctl._on_release(None, None, cleanup)
        assert cleanup.replies == []
        release.set()
        deadline = time.monotonic() + 2
        while not cleanup.replies and time.monotonic() < deadline:
            time.sleep(.01)
        assert cleanup.replies == [None]
        assert provider.get_hardware_status().mfcs[0].setpoint == 2
    finally:
        release.set()
        ctl._run = False
        worker.join(2)
    assert not worker.is_alive()


def test_cleanup_callbacks_after_worker_exit_are_acknowledged_without_queueing():
    ctl = controller()
    queued, late, recover = Handle(), Handle(), Handle()
    ctl._on_release(None, None, queued)
    assert not queued.replies
    ctl._finish_worker()
    ctl._on_release(None, None, late)
    ctl._on_recover(None, recover)
    assert queued.replies == late.replies == recover.replies == [None]
    assert ctl._queue.empty()
    command = Handle()
    ctl._on_setpoint(None, b'{"channel_id":"gas_1","value":5,"gas_generation":1}', command)
    assert not command.result()["ok"]
    assert ctl._queue.empty()


def test_cleanup_arriving_during_final_drain_cannot_be_orphaned():
    ctl = controller()
    entered, release = threading.Event(), threading.Event()
    queued, late = Handle(), Handle()
    def delayed_return(value=None):
        entered.set()
        assert release.wait(2)
        queued.replies.append(value)
    queued.ret = delayed_return
    ctl._on_release(None, None, queued)
    worker = threading.Thread(target=ctl._finish_worker)
    worker.start()
    try:
        assert entered.wait(2)
        ctl._on_release(None, None, late)
        assert late.replies == [None]
        assert ctl._queue.empty()
    finally:
        release.set()
        worker.join(2)
    assert queued.replies == [None] and ctl._worker_done.is_set()


def test_close_does_not_finalize_dds_before_serial_worker_stops():
    ctl = controller()
    ctl._closed = False
    closed = []
    ctl._daemon = SimpleNamespace(stop=lambda: None)
    ctl._client = SimpleNamespace(close=lambda: closed.append("dds"))
    ctl._logger_sock = SimpleNamespace(close=lambda: closed.append("logger"))
    budgets = []
    ctl._worker_done = SimpleNamespace(wait=lambda budget: budgets.append(budget) or False)
    with pytest.raises(RuntimeError, match="serial worker"):
        ctl.close()
    assert not closed and budgets[0] >= 5
    ctl._worker_done = SimpleNamespace(wait=lambda budget: True)
    ctl._worker_finished = True
    ctl.close()
    assert closed == ["dds", "logger"]


def test_default_factory_failure_does_not_fall_back_to_simulation(monkeypatch):
    def failed():
        raise ValueError("Invalid physical configuration")
    monkeypatch.setattr(vacuum, "create_hardware_provider", failed)
    monkeypatch.setattr(vacuum, "create_simulated_provider", lambda: pytest.fail("Implicit simulation"))
    with pytest.raises(ValueError, match="physical configuration"):
        vacuum.VacuumControllerSubsystem()


def test_simulated_factory_does_not_load_physical_configuration(monkeypatch):
    monkeypatch.setattr(vacuum, "load_config", lambda: pytest.fail("Simulation loaded physical ports"))
    provider = vacuum.create_simulated_provider()
    assert isinstance(provider, SimulatedVacuumProvider)
