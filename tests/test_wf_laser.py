from __future__ import annotations

from collections import deque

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


def test_stale_cached_readback_cannot_enable_laser():
    clock = _Clock()
    device = _FakeSerial(190, enabled=True)
    waveform = _FakeWaveform()
    provider = _provider(clock, device, waveform)
    provider.refresh_hardware_status()
    clock.value += 3
    assert provider.get_hardware_status().chopper_enabled is None
    assert provider.get_chopper_frequency_hz() is None
    device.fail_command = "enable?"
    assert provider.set_laser_on(True)[0] is False
    assert waveform.writes == []


def test_laser_enable_checks_fresh_readback_even_with_recent_cached_ready_state():
    device = _FakeSerial(190, enabled=True)
    waveform = _FakeWaveform()
    provider = _provider(_Clock(), device, waveform)
    provider.refresh_hardware_status()
    device.enabled = False
    assert provider.set_laser_on(True)[0] is False
    assert waveform.writes == []


@pytest.mark.parametrize("fault", ["stop", "speed", "disconnect"])
def test_laser_shuts_down_on_chopper_fault(fault):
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
    assert status.laser_on is False
    assert waveform.writes[-1] == "OUTPut OFF"


def test_target_change_and_stop_remove_laser_output_immediately():
    device = _FakeSerial(190, enabled=True)
    waveform = _FakeWaveform()
    provider = _provider(_Clock(), device, waveform)
    assert provider.set_laser_on(True)[0] is True
    assert provider.set_chopper_frequency_hz(180)[0] is True
    assert provider.get_laser_on() is False
    assert waveform.writes[-1] == "OUTPut OFF"
    device.frequency_hz = 180
    assert provider.set_laser_on(True)[0] is True
    assert provider.set_chopper_on(False)[0] is True
    assert provider.get_laser_on() is False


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
    assert provider.set_laser_on(True)[0] is False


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
    assert status.chopper_at_target is None
    assert "different blade slots" in status.chopper_error


@pytest.mark.parametrize("setter", ["frequency", "enable"])
def test_failed_setter_immediately_disables_an_already_running_laser(setter):
    device = _FakeSerial(190, enabled=True)
    waveform = _FakeWaveform()
    provider = _provider(_Clock(), device, waveform)
    assert provider.set_laser_on(True)[0] is True
    device.fail_command = "enable?" if setter == "frequency" else "enable=1"
    if setter == "frequency":
        assert provider.set_chopper_frequency_hz(190)[0] is False
    else:
        assert provider.set_chopper_on(True)[0] is False
    assert provider.get_laser_on() is False
    assert waveform.writes[-1] == "OUTPut OFF"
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
