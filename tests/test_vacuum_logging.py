import copy
import json
import queue
import threading
from dataclasses import replace
from types import SimpleNamespace

from chamber_ctl.subsystems import vacuum
from chamber_ctl.subsystems.vacuum_gas import GasFlowGate, GatedVacuumProvider
from chamber_ctl.subsystems.vacuum_provider import status_to_dict
from chamber_ctl.subsystems.vacuum_runtime import PressureRuntime
from chamber_ctl.subsystems.vacuum_sim import SimulatedVacuumProvider, simulation_pressure_settings
from ipi_ecs.dds.magics import OP_OK


class Handle:
    def __init__(self):
        self.replies = []

    def get_context(self):
        return self

    def begin(self):
        pass

    def ret(self, result):
        self.replies.append(json.loads(result[len(OP_OK):]))


def controller():
    ctl = object.__new__(vacuum.VacuumControllerSubsystem)
    ctl._gas = GasFlowGate(initial_generation=0)
    ctl._gas.enable(expected_generation=0)
    ctl._provider = GatedVacuumProvider(SimulatedVacuumProvider(), ctl._gas)
    ctl._provider.start()
    ctl._config = ctl._provider.config
    ctl._snapshot = ctl._provider.get_hardware_status()
    ctl._pressure = PressureRuntime(ctl._provider, settings=simulation_pressure_settings())
    ctl._control_state = {**ctl._pressure.state, **ctl._gas.state()}
    ctl._control_error = None
    ctl._control_fault_recovered = False
    ctl._sequence = 0
    ctl._run = True
    ctl._worker_finished = False
    ctl._queue_lock = threading.Lock()
    ctl._queue = queue.Queue()
    ctl._gas_off_queue = queue.Queue()
    ctl._settings_queue = queue.Queue()
    ctl._settings_done = threading.Event()
    ctl._settings_pending = False
    ctl._settings_error = None
    ctl._log_lock = threading.Lock()
    ctl._logged_states = {}
    records = []
    ctl._logger = SimpleNamespace(log=lambda message, **data: records.append({"message": message, **data}))
    return ctl, records


def test_setpoint_results_log_native_units_values_and_failure_reason():
    ctl, records = controller()
    handle = Handle()
    ctl._execute_setpoint(("gas_1", .010, ctl._gas.generation), handle)
    assert handle.replies[-1]["ok"]
    record = records[-1]
    assert record["event"] == "vacuum_command_result"
    assert record["subsystem"] == "Vacuum Controller" and record["l_type"] == "SW"
    assert record["channel_id"] == "gas_1" and record["requested_value"] == .010
    assert record["units"] == "SLPM" and record["ok"] and record["level"] == "INFO"

    ctl._provider.set_mfc_setpoint = lambda *args, **kwargs: (False, "LS 0.01 SLPM != frame 10 SLPM")
    ctl._execute_setpoint(("gas_1", .010, ctl._gas.generation), Handle())
    assert not records[-1]["ok"] and records[-1]["level"] == "WARNING"
    assert "LS 0.01 SLPM != frame 10 SLPM" in records[-1]["message"]


def test_rejected_admission_and_gas_off_are_logged():
    ctl, records = controller()
    rejected = Handle()
    ctl._on_setpoint(None, b"{}", rejected)
    assert not rejected.replies[-1]["ok"]
    assert records[-1]["phase"] == "admission" and records[-1]["action"] == "setpoint"
    off = Handle()
    ctl._on_pressure_command(None, b'{"action":"gas_disable"}', off)
    ctl._drain_gas_off()
    assert off.replies[-1]["ok"]
    assert records[-1]["action"] == "gas_disable" and records[-1]["ok"]
    assert records[-1]["gas_faults"] == []


def test_pressure_actions_and_async_settings_results_are_logged():
    ctl, records = controller()
    ctl._execute_pressure({"action": "gas_enable", "gas_generation": ctl._gas.generation}, Handle())
    assert records[-1]["action"] == "gas_enable" and records[-1]["ok"]
    handle = Handle()
    ctl._execute_pressure({"action": "configure", "settings": ctl._pressure.settings.to_dict()}, handle)
    assert not handle.replies
    ctl._settings_store = SimpleNamespace(save=lambda settings: None)
    iterations = iter([True, False])
    ctl._settings_worker(SimpleNamespace(run=lambda: next(iterations)))
    assert handle.replies[-1]["ok"]
    assert records[-1]["action"] == "configure" and records[-1]["ok"]
    assert records[-1]["settings"] == ctl._pressure.settings.to_dict()


def test_fault_and_recovery_logs_do_not_repeat_with_polling_telemetry(monkeypatch):
    ctl, records = controller()
    clock = [100.0]
    monkeypatch.setattr(vacuum.time, "monotonic", lambda: clock[0])
    state = status_to_dict(ctl._snapshot)
    state["control"] = {**ctl._control_state, "source_state": "stopped"}
    ctl._log_state(state)
    initial = len(records)
    for number in range(20):
        state["mfcs"][0]["measured_flow"] = number / 1000
        state["control"]["command_sccm"] = number
        ctl._log_state(state)
    assert len(records) == initial

    failed = copy.deepcopy(state)
    failed["mfcs"][0].update(connected=False, writes_enabled=False, error="Setpoint units disagree")
    ctl._log_state(failed)
    assert records[-1]["event"] == "vacuum_channel_state"
    assert "Setpoint units disagree" in records[-1]["message"]
    count = len(records)
    for _ in range(20):
        ctl._log_state(failed)
    assert len(records) == count
    # Even changing measured detail cannot cause a warning per poll.
    failed["mfcs"][0]["error"] = "Setpoint units disagree: 0.011 != 11"
    ctl._log_state(failed)
    assert len(records) == count
    clock[0] += 5
    ctl._log_state(failed)
    assert len(records) == count + 1
    assert "0.011 != 11" in records[-1]["message"]
    ctl._log_state(state)
    assert records[-1]["level"] == "INFO" and records[-1]["connected"]


def test_shutdown_and_gas_fault_logs_include_acknowledgement_identity():
    ctl, records = controller()
    state = status_to_dict(ctl._snapshot)
    state["control"] = {**ctl._control_state, "faults": ["Cannot confirm zero"],
                        "shutdown_requested": True, "shutdown_request_id": "request-1",
                        "source_state": "running", "gas_stop_pending": True, "gas_stop_confirmed": False}
    ctl._log_state(state)
    fault = next(record for record in records if record["event"] == "vacuum_fault_state")
    assert fault["level"] == "ERROR" and fault["faults"] == ["Cannot confirm zero"]
    transition = records[-1]
    assert transition["event"] == "vacuum_control_state"
    assert transition["shutdown_request_id"] == "request-1" and transition["source_state"] == "running"


def test_gauge_health_reports_changes_independently_of_pressure_and_deduplicates():
    ctl, records = controller()
    state = status_to_dict(ctl._snapshot)
    state["control"] = ctl._control_state
    gauge = state["gauges"][0]
    gauge.update(health_code=0, health_severity="info", health_message="Normal", health_sample_time=1000)
    ctl._log_state(state)
    records.clear()
    gauge.update(health_code=1, health_severity="warning", health_message="Filament warning")
    ctl._log_state(state)
    ctl._log_state(state)
    assert len(records) == 1 and records[0]["event"] == "vacuum_gauge_health"
    assert records[0]["level"] == "WARNING" and records[0]["health_code"] == 1
    assert gauge["connected"] and not state["control"]["faults"]
    gauge.update(health_code=0, health_severity="info", health_message="Normal")
    ctl._log_state(state)
    assert records[-1]["level"] == "INFO"
    gauge["health_error"] = "Health read timeout"
    ctl._log_state(state)
    assert records[-1]["health_error"] == "Health read timeout" and records[-1]["level"] == "WARNING"


def test_poll_overrun_is_logged_once_until_recovery():
    ctl, records = controller()
    state = status_to_dict(ctl._snapshot)
    state["control"] = ctl._control_state
    state["polling"] = dict(configured_interval_s=.5, cycle_duration_s=.7,
                            actual_interval_s=1, actual_rate_hz=1, overrun=True)
    ctl._log_state(state)
    for duration in (.8, .9, .75):
        state["polling"]["cycle_duration_s"] = duration
        ctl._log_state(state)
    timing = [item for item in records if item["event"] == "vacuum_poll_timing"]
    assert len(timing) == 1 and timing[0]["level"] == "WARNING"
    state["polling"].update(cycle_duration_s=.2, actual_interval_s=.5, actual_rate_hz=2, overrun=False)
    ctl._log_state(state)
    assert records[-1]["event"] == "vacuum_poll_timing" and records[-1]["level"] == "INFO"


def test_startup_reports_missing_frame_units_with_full_configuration():
    ctl, records = controller()
    ctl._snapshot = replace(ctl._snapshot, backend="hardware")
    ctl._config = replace(ctl._config, mfcs=(replace(ctl._config.mfcs[0],
        measurement_units=None, frame_setpoint_units=None),))
    ctl._log_configuration()
    assert records[0]["event"] == "vacuum_started" and records[0]["backend"] == "hardware"
    config = records[0]["configuration"]
    assert config["mfcs"][0]["unit_code"] == 7 and "mfc_bus" in config
    assert records[1]["missing_settings"] == ["measurement_units", "frame_setpoint_units"]
    assert records[1]["level"] == "WARNING" and "legacy manual readback assumes SLPM" in records[1]["message"]


def test_logger_failure_cannot_turn_successful_flow_command_into_failure():
    ctl, _ = controller()
    def fail(*args, **kwargs):
        raise OSError("Logger unavailable")
    ctl._logger.log = fail
    handle = Handle()
    ctl._execute_setpoint(("gas_1", .010, ctl._gas.generation), handle)
    assert len(handle.replies) == 1 and handle.replies[0]["ok"]
    assert ctl._provider.get_hardware_status().mfcs[0].setpoint == .010


def test_settings_save_failure_is_logged_and_returned_without_stopping_worker():
    ctl, records = controller()
    handle = Handle()
    ctl._execute_pressure({"action": "configure", "settings": ctl._pressure.settings.to_dict()}, handle)
    def fail_save(settings):
        raise OSError("Library disk unavailable")
    ctl._settings_store = SimpleNamespace(save=fail_save)
    iterations = iter([True, False])
    ctl._settings_worker(SimpleNamespace(run=lambda: next(iterations)))
    assert not handle.replies[-1]["ok"]
    assert records[-1]["action"] == "configure" and not records[-1]["ok"]
    assert "Library disk unavailable" in records[-1]["message"]
    assert ctl._settings_done.is_set() and not ctl._settings_pending
