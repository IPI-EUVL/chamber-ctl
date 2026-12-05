import uuid

from chamber_ctl.subsystems import uuids
from chamber_ctl.subsystems.laser import DummyLaserSyncProvider, LaserSyncStatus, LaserSyncSubsystem


class _StoppedChopperProvider:
    def get_laser_on(self) -> bool:
        return True

    def get_laser_warming_up(self) -> bool:
        return False

    def get_chopper_on(self) -> bool:
        return False

    def get_chopper_starting_up(self) -> bool:
        return False

    def get_current_phase(self) -> float:
        return 0.0

    def get_chopper_frequency_hz(self) -> float:
        return 0.0


def test_dummy_laser_frequency_drives_neutral_timing_status_contract() -> None:
    provider = DummyLaserSyncProvider()
    provider.set_chopper_frequency_hz(180.0)

    assert provider.get_chopper_frequency_hz() == 180.0


def test_dummy_provider_status_separates_requested_and_physical_chopper_state() -> None:
    provider = DummyLaserSyncProvider(chopper_startup_time=60.0)
    provider.set_chopper_on(True)

    status = provider.get_hardware_status()

    assert status.desired_chopper_on is True
    assert status.chopper_on is True
    assert status.chopper_spinning is True
    assert status.target_chopper_frequency_hz == 192
    assert status.measured_chopper_frequency_hz == 192.0


def test_laser_timing_status_accepts_a_stopped_chopper() -> None:
    subsystem = object.__new__(LaserSyncSubsystem)
    subsystem._LaserSyncSubsystem__sync = _StoppedChopperProvider()
    subsystem._LaserSyncSubsystem__preinit_phase = 0.0
    subsystem._LaserSyncSubsystem__target_phase = 10.0

    timing = subsystem._LaserSyncSubsystem__get_timing_status()

    assert timing.chopper_frequency_hz == 0.0
    assert timing.triggers_enabled is False
    assert timing.euv_transmitting() is False


def test_laser_diagnostic_stream_records_only_categorical_transitions() -> None:
    class _Emitter:
        def __init__(self) -> None:
            self.events = []

        def emit(self, event) -> None:
            self.events.append(event)

    def status(**changes) -> LaserSyncStatus:
        values = {
            "laser_on": False,
            "laser_warming_up": False,
            "chopper_on": False,
            "chopper_starting_up": False,
            "current_phase": 0.0,
            "target_phase": 0.0,
            "preinit_phase": 0.0,
            "configured_target_phase": 10.0,
            "chopper_frequency_hz": 0.0,
            "desired_laser_on": False,
            "desired_chopper_on": False,
            "chopper_spinning": False,
            "target_chopper_frequency_hz": 192,
            "chopper_connected": True,
            "waveform_connected": True,
            "chopper_recovery_exhausted": False,
            "chopper_error": None,
            "waveform_error": None,
        }
        values.update(changes)
        return LaserSyncStatus(**values)

    subsystem = object.__new__(LaserSyncSubsystem)
    subsystem._LaserSyncSubsystem__run_event_emitter = _Emitter()
    subsystem._LaserSyncSubsystem__diagnostic_stream = None
    subsystem._LaserSyncSubsystem__diagnostic_run_id = None
    subsystem._LaserSyncSubsystem__diagnostic_phase = None
    subsystem._LaserSyncSubsystem__last_diagnostic_fingerprint = None
    subsystem._LaserSyncSubsystem__last_laser_status = None
    subsystem._LaserSyncSubsystem__preinit_phase = 0.0
    subsystem._LaserSyncSubsystem__target_phase = 10.0
    subsystem._LaserSyncSubsystem__requested_chopper_frequency_hz = 192.0

    run_id = uuid.uuid4()
    subsystem._LaserSyncSubsystem__open_diagnostic_stream(run_id)
    initial = status()
    subsystem._LaserSyncSubsystem__record_diagnostic_state(initial)
    subsystem._LaserSyncSubsystem__record_diagnostic_state(
        status(current_phase=0.001, chopper_frequency_hz=0.1)
    )
    subsystem._LaserSyncSubsystem__record_diagnostic_state(
        status(
            desired_chopper_on=True,
            chopper_connected=False,
            chopper_error="serial unavailable",
        )
    )
    subsystem._LaserSyncSubsystem__record_diagnostic_state(
        status(
            desired_chopper_on=True,
            chopper_connected=False,
            chopper_recovery_exhausted=True,
            chopper_error="retry limit reached",
        )
    )
    ready = status(
        laser_on=True,
        chopper_on=True,
        chopper_frequency_hz=192.0,
        desired_laser_on=True,
        desired_chopper_on=True,
        chopper_spinning=True,
    )
    subsystem._LaserSyncSubsystem__record_diagnostic_state(ready)
    subsystem._LaserSyncSubsystem__set_diagnostic_phase("INIT")
    subsystem._LaserSyncSubsystem__record_diagnostic_state(
        status(
            laser_on=True,
            chopper_on=True,
            current_phase=10.0,
            target_phase=10.0,
            chopper_frequency_hz=192.0,
            desired_laser_on=True,
            desired_chopper_on=True,
            chopper_spinning=True,
        )
    )
    subsystem._LaserSyncSubsystem__set_diagnostic_phase("STOPPING")
    subsystem._LaserSyncSubsystem__record_diagnostic_state(status())
    subsystem._LaserSyncSubsystem__close_diagnostic_stream("STOPPED")

    events = subsystem._LaserSyncSubsystem__run_event_emitter.events
    assert [event.sequence for event in events] == list(range(len(events)))
    assert events[0].kind == "stream.start"
    assert events[-1].kind == "stream.end"
    assert events[0].stream_name == LaserSyncSubsystem.DIAGNOSTIC_STREAM_NAME
    assert events[0].producer_id == uuids.UUID_LASER_CONTROLLER
    readiness = [event for event in events if event.kind == "laser.readiness"]
    assert len(readiness) == 8
    assert readiness[0].payload["blockers"] == ["chopper_off", "laser_off"]
    assert readiness[1].payload["diagnostics"] == [
        "chopper_disconnected",
        "chopper_recovery_active",
        "chopper_error",
    ]
    assert readiness[2].payload["diagnostics"] == [
        "chopper_disconnected",
        "chopper_recovery_exhausted",
        "chopper_error",
    ]
    assert readiness[3].payload["gate_ready"] is True
    assert readiness[4].payload["phase"] == "INIT"
    assert readiness[4].payload["blockers"] == ["phase_positioning"]
    assert readiness[5].payload["gate_ready"] is True
    assert readiness[6].payload["phase"] == "STOPPING"
    assert readiness[6].payload["blockers"] == ["laser_on"]
    assert readiness[7].payload["gate_ready"] is True