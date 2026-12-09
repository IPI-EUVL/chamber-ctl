from __future__ import annotations

from collections import deque
import threading
import time

import pytest

from chamber_ctl.subsystems.wf_laser import WFLaserSyncProvider


class _Clock:
    def __init__(self) -> None:
        self.value = 0.0

    def __call__(self) -> float:
        return self.value


class _FakeSerial:
    """MC2000B prompt protocol; state can change at the physical front panel."""

    def __init__(self, frequency_hz=0.0, *, target=190, enabled=False, chunk_size=None,
                 echo_prefix="", echo=True, blade=1, reference=0, output=1):
        self.frequency_hz = frequency_hz
        self.target = target
        self.enabled = enabled
        self.blade = blade
        self.reference = reference
        self.output = output
        self.chunk_size = chunk_size
        self.echo_prefix = echo_prefix
        self.echo = echo
        self.is_open = True
        self.writes = []
        self._responses = bytearray()
        self.rejected_commands = set()
        self.ignored_commands = set()
        self.missing_prompt = False
        self.fail_command = None

    def write(self, payload):
        command = payload.decode("ascii").strip()
        self.writes.append(command)
        if command == self.fail_command:
            raise OSError("USB disconnected")
        response = self.echo_prefix + (command + "\r\n" if self.echo else "")
        queries = {"enable?": int(self.enabled), "freq?": self.target,
                   "refoutfreq?": self.frequency_hz, "blade?": self.blade,
                   "ref?": self.reference, "output?": self.output}
        if command in self.rejected_commands:
            response += "Command error: out of range\r\n"
        elif command in queries:
            response += str(queries[command]) + "\r\n"
        elif command not in self.ignored_commands:
            if command.startswith("freq="):
                self.target = int(command.split("=")[1])
            elif command.startswith("enable="):
                self.enabled = bool(int(command.split("=")[1]))
            else:
                raise AssertionError(f"Unexpected command: {command}")
        if not self.missing_prompt:
            response += "> "
        self._responses.extend(response.encode("ascii"))
        return len(payload)

    def reset_input_buffer(self):
        self._responses.clear()

    def read_until(self, expected):
        end = self._responses.find(expected)
        length = end + len(expected) if end >= 0 else len(self._responses)
        if self.chunk_size is not None:
            length = min(length, self.chunk_size)
        chunk = bytes(self._responses[:length])
        del self._responses[:length]
        return chunk

    def flush(self):
        pass

    def close(self):
        self.is_open = False


class _FakeWaveform:
    def __init__(self):
        self.writes = []

    def write(self, command):
        self.writes.append(command)

    def query(self, _command):
        return "waveform"

    def close(self):
        pass


class _FakeVisaManager:
    def __init__(self, waveform):
        self.waveform = waveform

    def open_resource(self, _resource):
        return self.waveform


def _provider(clock, serial_device, waveform=None, **kwargs):
    # Most protocol tests isolate the instantaneous readback condition. The
    # continuous dwell is exercised explicitly below with a nonzero interval.
    kwargs.setdefault("chopper_settling_time", 0.0)
    return WFLaserSyncProvider(
        serial_factory=lambda *_args, **_kwargs: serial_device,
        visa_resource_manager_factory=lambda: _FakeVisaManager(waveform or _FakeWaveform()),
        monotonic=clock,
        **kwargs,
    )


def test_connect_reads_running_190_hz_controller_without_writing_defaults():
    clock = _Clock()
    device = _FakeSerial(190, target=190, enabled=True)
    provider = _provider(clock, device)
    before = provider.get_hardware_status()
    assert before.chopper_enabled is None
    assert before.target_chopper_frequency_hz is None
    status = provider.refresh_hardware_status()
    assert status.chopper_on is True
    assert status.chopper_enabled is True
    assert status.desired_chopper_on is True
    assert status.chopper_at_target is True
    assert status.chopper_spinning is True
    assert status.target_chopper_frequency_hz == 190
    assert status.measured_chopper_frequency_hz == 190
    assert status.frequency_tolerance_hz == 2
    assert provider.get_chopper_on() is True
    assert all(command.endswith("?") for command in device.writes)


def test_front_panel_start_stop_and_frequency_changes_are_not_overwritten():
    clock = _Clock()
    device = _FakeSerial()
    provider = _provider(clock, device)
    provider.refresh_hardware_status()
    device.enabled = True
    device.target = device.frequency_hz = 185
    clock.value += 1
    status = provider.refresh_hardware_status()
    assert status.chopper_at_target is True
    assert status.target_chopper_frequency_hz == 185
    device.enabled = False
    for _ in range(10):
        clock.value += 5
        status = provider.refresh_hardware_status()
    assert status.chopper_enabled is False
    assert status.chopper_spinning is True
    assert status.chopper_at_target is False
    assert status.desired_chopper_on is False
    assert all(command.endswith("?") for command in device.writes)


@pytest.mark.parametrize("measured,ready", [(190, True), (192, True), (192.01, False), (0, False)])
def test_running_state_is_independent_of_frequency_tolerance(measured, ready):
    provider = _provider(_Clock(), _FakeSerial(measured, enabled=True))
    status = provider.refresh_hardware_status()
    assert status.chopper_on is True
    assert status.chopper_at_target is ready
    assert provider.get_chopper_on() is ready


@pytest.mark.parametrize("echo", [True, False])
@pytest.mark.parametrize("prefix,chunk_size", [("", None), ("> \r\n", None), ("> ", 1), ("\r\n", 3)])
def test_serial_echo_prompt_and_fragmented_responses(echo, prefix, chunk_size):
    device = _FakeSerial(190, enabled=True, echo=echo, echo_prefix=prefix, chunk_size=chunk_size)
    provider = _provider(_Clock(), device)
    assert provider.refresh_hardware_status().chopper_at_target is True
    assert provider.set_chopper_frequency_hz(185)[0] is True
    assert device.target == 185


def test_target_set_writes_hardware_and_confirms_readback_without_changing_enable():
    device = _FakeSerial(190, enabled=True)
    provider = _provider(_Clock(), device)
    ok, message = provider.set_chopper_frequency_hz(185)
    assert ok is True
    assert "confirmed" in message
    assert device.target == 185
    status = provider.get_hardware_status()
    assert status.target_chopper_frequency_hz == 185
    assert status.requested_chopper_frequency_hz is None
    assert status.measured_chopper_frequency_hz == 190
    assert status.chopper_enabled is True
    assert status.chopper_at_target is False
    assert "freq=185" in device.writes
    assert not any(command.startswith("enable=") for command in device.writes)


def test_controller_error_after_echo_is_not_reported_as_target_success():
    device = _FakeSerial(190, enabled=True, chunk_size=2)
    device.rejected_commands.add("freq=99999")
    provider = _provider(_Clock(), device)
    ok, message = provider.set_chopper_frequency_hz(99999)
    assert ok is False
    assert "out of range" in message
    assert device.target == 190
    assert provider.get_hardware_status().chopper_at_target is None


def test_ignored_frequency_write_retains_actual_target_and_returns_failure():
    device = _FakeSerial(190, enabled=True)
    device.ignored_commands.add("freq=185")
    provider = _provider(_Clock(), device)
    ok, message = provider.set_chopper_frequency_hz(185)
    assert ok is False
    assert "read back 190" in message
    status = provider.get_hardware_status()
    assert status.target_chopper_frequency_hz == 190
    assert status.requested_chopper_frequency_hz == 185


def test_enable_commands_are_verified_and_never_retried_in_background():
    clock = _Clock()
    device = _FakeSerial()
    provider = _provider(clock, device)
    assert provider.set_chopper_on(True)[0] is True
    assert provider.get_hardware_status().chopper_enabled is True
    assert provider.get_hardware_status().chopper_at_target is False
    assert provider.set_chopper_on(False)[0] is True
    device.ignored_commands.add("enable=1")
    assert provider.set_chopper_on(True)[0] is False
    for _ in range(10):
        clock.value += 5
        provider.refresh_hardware_status()
    assert device.writes.count("enable=1") == 2


@pytest.mark.parametrize("bad", ["garbage", "nan", "inf", -1])
def test_invalid_frequency_invalidates_entire_observation(bad):
    clock = _Clock()
    device = _FakeSerial(190, enabled=True)
    provider = _provider(clock, device)
    assert provider.refresh_hardware_status().chopper_at_target is True
    device.frequency_hz = bad
    clock.value += 1
    status = provider.refresh_hardware_status()
    assert status.chopper_connected is False
    assert status.chopper_enabled is None
    assert status.target_chopper_frequency_hz is None
    assert status.measured_chopper_frequency_hz is None
    assert status.chopper_at_target is None


def test_missing_prompt_is_a_failed_poll_not_successful_echo():
    device = _FakeSerial(190, enabled=True)
    device.missing_prompt = True
    status = _provider(_Clock(), device).refresh_hardware_status()
    assert status.chopper_connected is False
    assert status.chopper_enabled is None


def test_stale_chopper_readback_does_not_gate_raw_laser_command():
    clock = _Clock()
    device = _FakeSerial(190, enabled=True)
    waveform = _FakeWaveform()
    provider = _provider(clock, device, waveform)
    provider.refresh_hardware_status()
    clock.value += 3
    assert provider.get_hardware_status().chopper_enabled is None
    assert provider.get_chopper_frequency_hz() is None
    device.fail_command = "enable?"
    assert provider.set_laser_on(True)[0] is True
    assert waveform.writes[-1] == "OUTPut ON"


def test_raw_laser_enable_does_not_require_chopper_readiness():
    device = _FakeSerial(190, enabled=True)
    waveform = _FakeWaveform()
    provider = _provider(_Clock(), device, waveform)
    provider.refresh_hardware_status()
    device.enabled = False
    assert provider.set_laser_on(True)[0] is True
    assert waveform.writes[-1] == "OUTPut ON"


@pytest.mark.parametrize("fault", ["stop", "speed", "disconnect"])
def test_chopper_fault_is_reported_without_implicit_laser_command(fault):
    clock = _Clock()
    device = _FakeSerial(190, enabled=True)
    waveform = _FakeWaveform()
    provider = _provider(clock, device, waveform)
    provider.refresh_hardware_status()
    assert provider.set_laser_on(True)[0] is True
    if fault == "stop":
        device.enabled = False
    elif fault == "speed":
        device.frequency_hz = 180
    else:
        device.fail_command = "enable?"
    clock.value += 1
    status = provider.refresh_hardware_status()
    assert status.laser_on is True
    assert "OUTPut OFF" not in waveform.writes


def test_chopper_target_change_and_stop_do_not_implicitly_command_laser():
    device = _FakeSerial(190, enabled=True)
    waveform = _FakeWaveform()
    provider = _provider(_Clock(), device, waveform)
    assert provider.set_laser_on(True)[0] is True
    assert provider.set_chopper_frequency_hz(180)[0] is True
    assert provider.get_laser_on() is True
    assert "OUTPut OFF" not in waveform.writes
    device.frequency_hz = 180
    assert provider.set_laser_on(True)[0] is True
    assert provider.set_chopper_on(False)[0] is True
    assert provider.get_laser_on() is True


def test_disconnected_commands_fail_and_reconnect_adopts_controller_state():
    clock = _Clock()
    device = _FakeSerial(180, target=180, enabled=True)
    attempts = deque([OSError("unplugged"), device])

    def connect(*_args, **_kwargs):
        result = attempts.popleft()
        if isinstance(result, Exception):
            raise result
        return result

    provider = WFLaserSyncProvider(serial_factory=connect, monotonic=clock,
        visa_resource_manager_factory=lambda: _FakeVisaManager(_FakeWaveform()))
    assert provider.set_chopper_frequency_hz(190)[0] is False
    assert provider.set_chopper_on(True)[0] is False
    clock.value += 2
    status = provider.refresh_hardware_status()
    assert status.target_chopper_frequency_hz == 180
    assert status.chopper_at_target is True
    assert all(command.endswith("?") for command in device.writes)


def test_target_reference_output_is_not_a_measurement():
    device = _FakeSerial(190, enabled=True, output=0)
    provider = _provider(_Clock(), device)
    status = provider.refresh_hardware_status()
    assert status.chopper_connected is True
    assert status.chopper_enabled is True
    assert status.target_chopper_frequency_hz == 190
    assert status.measured_chopper_frequency_hz is None
    assert status.chopper_at_target is None
    assert "TARGET" in status.chopper_error
    assert provider.set_laser_on(True)[0] is True


@pytest.mark.parametrize("blade,reference", [(1, 1), (6, 2), (0, 3)])
def test_external_reference_does_not_present_internal_setpoint_as_active_target(blade, reference):
    device = _FakeSerial(190, enabled=True, blade=blade, reference=reference)
    provider = _provider(_Clock(), device)
    status = provider.refresh_hardware_status()
    assert status.chopper_enabled is True
    assert status.target_chopper_frequency_hz is None
    assert status.chopper_at_target is None
    ok, message = provider.set_chopper_frequency_hz(180)
    assert ok is False
    assert "external reference" in message
    assert all(command.endswith("?") for command in device.writes)


def test_different_blade_slots_are_not_compared_as_equal_frequencies():
    provider = _provider(_Clock(), _FakeSerial(190, enabled=True, blade=6, reference=0, output=2))
    status = provider.refresh_hardware_status()
    assert status.chopper_enabled is True
    assert status.measured_chopper_frequency_hz == 190
    assert status.chopper_at_target is False
    assert status.chopper_error is None


@pytest.mark.parametrize("blade,inner_slots", [(0, 2), (6, 10), (7, 2)])
@pytest.mark.parametrize("reference,output", [(0, 1), (0, 2), (1, 1), (1, 2)])
def test_high_precision_blade_compares_selected_slot_frequencies(blade, inner_slots, reference, output):
    reference_slots = 100 if reference == 0 else inner_slots
    output_slots = 100 if output == 1 else inner_slots
    target = reference_slots * 95
    measured = output_slots * 95
    device = _FakeSerial(measured, target=target, enabled=True,
                         blade=blade, reference=reference, output=output)
    provider = _provider(_Clock(), device)
    status = provider.refresh_hardware_status()
    assert status.chopper_at_target is True
    assert status.chopper_error is None
    assert status.target_chopper_frequency_hz == target
    # Acquisition timing must retain the actual selected output, not the
    # controller reference used to derive the expected output for readiness.
    assert status.expected_output_frequency_hz == measured
    assert status.output_frequency_tolerance_hz == 2.0
    assert status.measured_chopper_frequency_hz == measured
    assert provider.get_chopper_frequency_hz() == measured
    assert all(command.endswith("?") for command in device.writes)


@pytest.mark.parametrize("blade,expected", [(0, 190), (6, 950), (7, 190)])
@pytest.mark.parametrize("delta,ready", [(0, True), (-2, True), (2, True), (-2.01, False), (2.01, False)])
def test_cross_slot_tolerance_uses_selected_output_hz(blade, expected, delta, ready):
    device = _FakeSerial(expected + delta, target=9500, enabled=True,
                         blade=blade, reference=0, output=2)
    status = _provider(_Clock(), device).refresh_hardware_status()
    assert status.chopper_at_target is ready
    assert status.target_chopper_frequency_hz == 9500
    assert status.expected_output_frequency_hz == expected
    assert status.measured_chopper_frequency_hz == expected + delta
    assert status.output_frequency_tolerance_hz == 2


def test_output_tolerance_configuration_rechecks_readiness_without_hardware_write():
    clock = _Clock()
    device = _FakeSerial(191, target=9500, enabled=True, blade=7, reference=0, output=2)
    provider = _provider(clock, device, chopper_settling_time=1)
    provider.refresh_hardware_status()
    clock.value = 1
    assert provider.refresh_hardware_status().chopper_settled
    device.writes.clear()
    assert provider.set_chopper_output_tolerance_hz(0.5)[0]
    status = provider.get_hardware_status()
    assert not status.chopper_at_target
    assert not status.chopper_settled
    assert status.output_frequency_tolerance_hz == 0.5
    assert provider.get_chopper_output_tolerance_hz() == 0.5
    assert provider.set_chopper_output_tolerance_hz(2)[0]
    assert not provider.get_hardware_status().chopper_settled
    assert device.writes == []
    clock.value = 2
    assert not provider.refresh_hardware_status().chopper_settled
    clock.value = 3
    assert provider.refresh_hardware_status().chopper_settled


@pytest.mark.parametrize("value", [0, -1, float("nan"), float("inf"), True])
def test_invalid_output_tolerance_is_rejected(value):
    provider = _provider(_Clock(), _FakeSerial())
    assert not provider.set_chopper_output_tolerance_hz(value)[0]
    assert provider.get_chopper_output_tolerance_hz() == 2


def test_slot_configuration_change_restarts_settling_dwell():
    clock = _Clock()
    device = _FakeSerial(9500, target=9500, enabled=True, blade=6, reference=0, output=1)
    provider = _provider(clock, device, chopper_settling_time=1.0)
    provider.refresh_hardware_status()
    clock.value = 1
    assert provider.refresh_hardware_status().chopper_settled
    device.output = 2
    device.frequency_hz = 950
    clock.value = 2
    status = provider.refresh_hardware_status()
    assert status.chopper_at_target is True
    assert not status.chopper_settled
    clock.value = 3
    assert provider.refresh_hardware_status().chopper_settled


@pytest.mark.parametrize("output", [2, 3, 4])
def test_unimplemented_dual_frequency_comparison_remains_explicit(output):
    device = _FakeSerial(190, enabled=True, blade=10, output=output)
    status = _provider(_Clock(), device).refresh_hardware_status()
    assert status.chopper_at_target is None
    assert "does not support target comparison" in status.chopper_error


@pytest.mark.parametrize("setter", ["frequency", "enable"])
def test_failed_chopper_setter_does_not_change_laser_output(setter):
    device = _FakeSerial(190, enabled=True)
    waveform = _FakeWaveform()
    provider = _provider(_Clock(), device, waveform)
    assert provider.set_laser_on(True)[0] is True
    device.fail_command = "enable?" if setter == "frequency" else "enable=1"
    if setter == "frequency":
        assert provider.set_chopper_frequency_hz(190)[0] is False
    else:
        assert provider.set_chopper_on(True)[0] is False
    assert provider.get_laser_on() is True
    assert "OUTPut OFF" not in waveform.writes
    assert "USB disconnected" in provider.get_hardware_status().chopper_error


def test_mode_diagnostic_does_not_log_recovery_on_every_poll(caplog):
    clock = _Clock()
    provider = _provider(clock, _FakeSerial(190, enabled=True, output=0))
    for _ in range(3):
        provider.refresh_hardware_status()
        clock.value += 1
    assert len([record for record in caplog.records if "TARGET" in record.message]) == 1


def test_completed_target_request_does_not_look_pending_after_front_panel_change():
    clock = _Clock()
    device = _FakeSerial(190, enabled=True)
    provider = _provider(clock, device)
    assert provider.set_chopper_frequency_hz(185)[0] is True
    device.target = device.frequency_hz = 180
    clock.value += 1
    status = provider.refresh_hardware_status()
    assert status.target_chopper_frequency_hz == 180
    assert status.requested_chopper_frequency_hz is None
    assert status.chopper_at_target is True


def test_chopper_settling_requires_continuous_in_tolerance_observations():
    clock, device = _Clock(), _FakeSerial(190, enabled=True)
    provider = _provider(clock, device, chopper_settling_time=3.0)
    assert provider.refresh_hardware_status().chopper_settling_remaining == 3.0
    assert not provider.get_chopper_settled()
    for second in (1, 2):
        clock.value = second
        assert not provider.refresh_hardware_status().chopper_settled
    device.frequency_hz = 185
    clock.value = 3
    assert not provider.refresh_hardware_status().chopper_settled
    device.frequency_hz = 190
    for second in (4, 5, 6):
        clock.value = second
        assert not provider.refresh_hardware_status().chopper_settled
    clock.value = 7
    assert provider.refresh_hardware_status().chopper_settled
    assert provider.set_laser_on(True)[0]


@pytest.mark.parametrize("interruption", ["stale", "disconnect", "disabled", "target_change"])
def test_chopper_settling_resets_when_valid_observation_is_interrupted(interruption):
    clock, device = _Clock(), _FakeSerial(190, enabled=True)
    provider = _provider(clock, device, chopper_settling_time=1.0)
    provider.refresh_hardware_status()
    clock.value = 1
    assert provider.refresh_hardware_status().chopper_settled
    if interruption == "stale":
        clock.value = 4
        assert not provider.get_hardware_status().chopper_settled
    elif interruption == "disconnect":
        device.fail_command = "enable?"
        clock.value = 2
        assert not provider.refresh_hardware_status().chopper_settled
        device.fail_command = None
        device.is_open = True
        clock.value = 5
    elif interruption == "disabled":
        provider.set_chopper_on(False)
        assert not provider.get_chopper_settled()
        device.enabled = True
        clock.value = 2
    else:
        device.target = device.frequency_hz = 191
        clock.value = 2
    assert not provider.refresh_hardware_status().chopper_settled
    clock.value += 1
    assert provider.refresh_hardware_status().chopper_settled


@pytest.mark.parametrize("value", [-1.0, float("nan"), float("inf")])
def test_invalid_settling_time_is_rejected(value):
    provider = _provider(_Clock(), _FakeSerial())
    assert not provider.set_chopper_settling_time(value)[0]
    assert provider.get_chopper_settling_time() == 0.0
    with pytest.raises(ValueError):
        _provider(_Clock(), _FakeSerial(), chopper_settling_time=value)


def test_physical_provider_defaults_keep_startup_and_settling_separate():
    provider = WFLaserSyncProvider()
    assert provider.get_chopper_startup_time() == 5.0
    assert provider.get_chopper_settling_time() == 5.0
    provider.set_chopper_settling_time(2.0)
    assert provider.get_chopper_startup_time() == 5.0


def test_laser_enable_writes_explicit_pending_phase_before_output_on():
    waveform = _FakeWaveform()
    provider = _provider(_Clock(), _FakeSerial(190, enabled=True), waveform)
    provider.set_current_phase(17.0)
    assert provider.set_laser_on(True)[0]
    assert waveform.writes == ["BURSt:PHASe 17.0", "OUTPut ON"]


class _FailingWaveform(_FakeWaveform):
    fail_command = None

    def write(self, command):
        super().write(command)
        if command == self.fail_command:
            raise OSError("USB write failed")


def test_failed_pending_phase_write_never_enables_output():
    waveform = _FailingWaveform()
    waveform.fail_command = "BURSt:PHASe 0.0"
    provider = _provider(_Clock(), _FakeSerial(190, enabled=True), waveform)
    assert not provider.set_laser_on(True)[0]
    assert waveform.writes == ["BURSt:PHASe 0.0"]


def test_failed_laser_off_preserves_uncertainty_across_reconnect_without_reenabling():
    clock, waveform = _Clock(), _FailingWaveform()
    provider = _provider(clock, _FakeSerial(190, enabled=True), waveform)
    assert provider.set_laser_on(True)[0]
    waveform.fail_command = "OUTPut OFF"
    assert not provider.set_laser_on(False)[0]
    status = provider.get_hardware_status()
    assert status.laser_on is True and status.desired_laser_on is False
    assert status.waveform_connected is False
    before = list(waveform.writes)
    waveform.fail_command = None
    clock.value = 2
    provider.refresh_hardware_status()
    assert waveform.writes == before + ["OUTPut OFF"]
    assert provider.get_laser_on() is False  # Only the accepted OFF clears it.
    assert provider.set_laser_on(False)[0]
    assert provider.get_laser_on() is False


def test_reconnect_shutdown_failure_retains_potentially_enabled_output():
    clock, waveform = _Clock(), _FailingWaveform()
    provider = _provider(clock, _FakeSerial(190, enabled=True), waveform)
    assert provider.set_laser_on(True)[0]
    waveform.fail_command = "OUTPut OFF"
    assert not provider.set_laser_on(False)[0]
    clock.value = 2
    provider.refresh_hardware_status()
    status = provider.get_hardware_status()
    assert status.laser_on is True and status.waveform_connected is False
    assert waveform.writes.count("OUTPut ON") == 1


def test_phase_readback_advances_only_after_successful_generator_write():
    waveform = _FailingWaveform()
    provider = _provider(_Clock(), _FakeSerial(190, enabled=True), waveform)
    assert provider.set_laser_on(True)[0]
    provider.set_target_phase(5.0)
    provider._WFLaserSyncProvider__advance_phase_locked(1.0)
    assert waveform.writes[-1] == "BURSt:PHASe 1.0"
    assert provider.get_current_phase() == 1.0
    waveform.fail_command = "BURSt:PHASe 2.0"
    provider._WFLaserSyncProvider__advance_phase_locked(1.0)
    assert provider.get_current_phase() == 1.0
    assert provider.get_hardware_status().waveform_connected is False


@pytest.mark.parametrize("action", ["stop", "frequency"])
def test_chopper_commands_are_independent_of_laser_off_command(action):
    device, waveform = _FakeSerial(190, enabled=True), _FailingWaveform()
    provider = _provider(_Clock(), device, waveform)
    assert provider.set_laser_on(True)[0]
    waveform.fail_command = "OUTPut OFF"
    if action == "stop":
        assert provider.set_chopper_on(False)[0]
        assert "enable=0" in device.writes
    else:
        assert provider.set_chopper_frequency_hz(180)[0]
        assert "freq=180" in device.writes
    assert provider.get_laser_on() is True


def test_timed_exposure_finishes_promptly_after_interlock_disables_output():
    provider = _provider(time.monotonic, _FakeSerial(190, enabled=True), laser_warmup_time=0.0)
    assert provider.set_laser_on(True)[0]
    result, entered = [], threading.Event()
    def expose():
        entered.set()
        result.append(provider.do_single_shot(0.0, 0.0, 600.0))
    worker = threading.Thread(target=expose, daemon=True)
    worker.start()
    try:
        assert entered.wait(1.0)
        assert provider.set_laser_on(False)[0]
        worker.join(1.0)
        assert not worker.is_alive()
        assert result[0][0] is False
        assert "output stopped" in result[0][1]
    finally:
        provider.set_laser_on(False)
        worker.join(1.0)
