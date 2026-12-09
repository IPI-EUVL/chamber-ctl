from collections import deque
from dataclasses import replace

import pytest

from chamber_ctl.subsystems.vacuum_hardware import (
    HardwareVacuumProvider,
    VacuumProtocolError,
    _SerialBus,
    _parse_alicat_range,
    hpt_read_request,
    parse_alicat_frame,
    parse_alicat_setpoint,
    parse_hpt_pressure,
)
from chamber_ctl.subsystems.vacuum_provider import (
    GaugeConfig,
    MFCConfig,
    SerialBusConfig,
    VacuumConfig,
)


class Clock:
    def __init__(self):
        self.value = 1000.0

    def __call__(self):
        return self.value


class Serial:
    def __init__(self, responder):
        self.responder = responder
        self.writes = []
        self.pending = bytearray()
        self.closed = False

    def reset_input_buffer(self):
        self.pending.clear()

    def write(self, request):
        assert not self.closed
        self.writes.append(request)
        reply = self.responder(request)
        if isinstance(reply, Exception):
            raise reply
        self.pending.extend(reply)
        return len(request)

    def read(self, count):
        result = bytes(self.pending[:count])
        del self.pending[:count]
        return result

    def close(self):
        self.closed = True


class Alicat:
    def __init__(self, address="A", *, echo=False):
        self.address = address
        self.echo = echo
        self.setpoint = 0.0
        self.flow = 0.0
        self.gas = "H2"
        self.unit_code = 7
        self.units = "SLPM"
        self.variable = 37
        self.minimum = 0
        self.maximum = 20
        self.clamp = None
        self.override = {}
        self.ignore_write = False

    def __call__(self, request):
        command = request.decode("ascii").strip()
        if command in self.override:
            return self.override[command]
        if not command.startswith(self.address):
            return b""
        operation = command[1:]
        if operation == "LR":
            response = f"{self.address} {self.variable} {self.unit_code} {self.units} {self.minimum} {self.maximum}"
        elif operation.startswith("LS"):
            values = operation.split()
            requested = self.setpoint
            if len(values) > 1:
                requested = float(values[1])
                if not self.ignore_write:
                    self.setpoint = requested if self.clamp is None else self.clamp
            response = f"{self.address} {self.setpoint} {requested} {self.unit_code} {self.units}"
        elif operation == "":
            response = f"{self.address} 14.7 25.0 {self.flow} {self.flow} {self.setpoint} {self.gas}"
        else:
            raise AssertionError(f"Unexpected operation {operation}")
        return (request if self.echo else b"") + response.encode("ascii") + b"\r\n"


def telegram(payload=b"100023", *, address=13, action=10, parameter=740, length=None):
    length = len(payload) if length is None else length
    body = f"{address:03d}{action:02d}{parameter:03d}{length:02d}".encode("ascii") + payload
    return body + f"{sum(body) % 256:03d}\r".encode("ascii")


def mfc_config(**kwargs):
    values = dict(
        channel_id="hydrogen", name="Hydrogen", address="A", full_scale=20,
        units="SLPM", unit_code=7, writes_enabled=True, expected_gas="H2",
    )
    values.update(kwargs)
    return MFCConfig(**values)


def provider(*, gauge_response=None, alicat=None, config=None):
    clock = Clock()
    calls = []
    gauge = Serial(gauge_response or (lambda request: request + telegram()))
    mfc = Serial(alicat or Alicat())

    def factory(**kwargs):
        calls.append(kwargs)
        return {"TEST-GAUGE": gauge, "TEST-MFC": mfc}[kwargs["port"]]

    config = config or VacuumConfig(
        gauge_bus=SerialBusConfig("TEST-GAUGE"),
        mfc_bus=SerialBusConfig("TEST-MFC", baudrate=19200),
        gauges=(GaugeConfig("chamber", "Chamber", 13),),
        mfcs=(mfc_config(),),
    )
    instance = HardwareVacuumProvider(config, serial_factory=factory, clock=clock, monotonic=clock)
    return instance, clock, calls, gauge, mfc


def test_proven_hpt_exchange_and_pressure():
    assert hpt_read_request(13) == b"0130074002=?109\r"
    assert parse_hpt_pressure(b"0131074006100023028\r", 13) == 1000.0
    assert parse_hpt_pressure(telegram(b"235010"), 13) == pytest.approx(2.35e-10)


@pytest.mark.parametrize("reply", [
    b"0131074006100023027\r",  # Incorrect checksum.
    b"0131074006100023028",  # Missing terminator.
    telegram(address=14),
    telegram(parameter=741),
    telegram(action=0),
    telegram(length=5),
    telegram(b"NO_DEF"),
    telegram(b"_RANGE"),
    telegram(b"_LOGIC"),
    telegram(b"1000AA"),
    telegram(b"000023"),
    b"garbage\r",
])
def test_hpt_rejects_untrustworthy_pressure(reply):
    with pytest.raises(VacuumProtocolError):
        parse_hpt_pressure(reply, 13)


def test_explicit_alicat_profile_and_units():
    config = mfc_config()
    assert parse_alicat_setpoint(b"A 2.5 2.5 7 SLPM\r", config) == (2.5, 2.5)
    assert parse_alicat_frame(b"A 14.7 25 2.6 2.5 2.5 H2\r", config) == (2.5, 2.5, "H2")
    custom = replace(config, mass_flow_index=2, setpoint_index=1, gas_index=3, expected_fields=4)
    assert parse_alicat_frame(b"A 2.5 2.4 H2\r", custom) == (2.4, 2.5, "H2")


@pytest.mark.parametrize("reply", [
    b"B 2.5 2.5 7 SLPM\r",
    b"A 2.5 2.5 7 SCCM\r",
    b"A 2.5 2.5 12 SLPM\r",
    b"A 2.5 2.5 0 SCCM\r",
    b"A 2.5 2.5 42 NCCM\r",
    b"A 2.5 2.5 unknown SCCM\r",
    b"A nan 2.5 7 SLPM\r",
    b"A 2.5 inf 7 SLPM\r",
    b"A -1 -1 7 SLPM\r",
    b"A 2.5 7 SLPM\r",
    b"A ?\r",
])
def test_alicat_rejects_invalid_or_unsupported_setpoint_reply(reply):
    with pytest.raises(VacuumProtocolError):
        parse_alicat_setpoint(reply, mfc_config())


@pytest.mark.parametrize("configured,reply,expected", [
    ({}, b"A 2500 3000 12 SCCM\r", (2.5, 3.0)),
    ({"units": "SCCM", "unit_code": 12, "full_scale": 20000}, b"A 2.5 3 7 SLPM\r", (2500, 3000)),
])
def test_ls_reported_compatible_units_convert_actual_and_requested(configured, reply, expected):
    assert parse_alicat_setpoint(reply, mfc_config(**configured)) == expected


@pytest.mark.parametrize("reply,expected", [
    (b"A 37 12 SCCM 1000 5000\r", (1, 5)),
    (b"A 37 12 SCCM 0 30000\r", (0, 20)),
    (b"A 37 12 SCCM\r", (0, 20)),
])
def test_lr_native_units_are_converted_before_clipping_to_configured_range(reply, expected):
    assert _parse_alicat_range(reply, mfc_config()) == expected


@pytest.mark.parametrize("units,code,full_scale", [("SLPM", 7, 20), ("SCCM", 12, 20000)])
def test_lr_exact_process_mfc_reply_has_limits_before_units(units, code, full_scale):
    # Captured from the process MFC, not generated from our parser's assumptions.
    reply = b"N 37 +00000 +20000 12 SCCM\r"
    config = mfc_config(address="N", units=units, unit_code=code, full_scale=full_scale)
    assert _parse_alicat_range(reply, config) == (0, full_scale)


@pytest.mark.parametrize("reply,expected", [
    (b"A 37 +01000 +05000 12 SCCM\r", (1, 5)),
    (b"A 37 +00000 +30000 12 SCCM\r", (0, 20)),
    (b"A 37 7 12 12 SCCM\r", (0.007, 0.012)),
    (b"A 37 -1000 +5000 12 SCCM\r", (0, 5)),
])
def test_lr_limits_first_converts_and_caps_without_confusing_limits_with_unit_codes(reply, expected):
    assert _parse_alicat_range(reply, mfc_config()) == expected


@pytest.mark.parametrize("reply", [
    b"A 37 0 20000 7 SCCM\r",
    b"A 37 0 20000 42 NCCM\r",
    b"A 37 nan 20000 12 SCCM\r",
    b"A 37 0 inf 12 SCCM\r",
    b"A 37 20000 0 12 SCCM\r",
    b"A 37 20 20 12 SCCM\r",
    b"A 37 0 20 12 SCCM extra\r",
    b"A 34 0 20000 12 SCCM\r",
    b"B 37 0 20000 12 SCCM\r",
])
def test_lr_limits_first_keeps_protocol_and_range_validation(reply):
    with pytest.raises(VacuumProtocolError) as caught:
        _parse_alicat_range(reply, mfc_config())
    assert "LR readback" in str(caught.value)
    assert repr(reply) in str(caught.value)


@pytest.mark.parametrize("reply", [b"A 0 0 7 SCCM\r", b"A 0 0 42 NCCM\r", b"A 0 0 bad SLPM\r"])
def test_unit_failure_reports_operation_expected_and_received(reply):
    with pytest.raises(VacuumProtocolError) as caught:
        parse_alicat_setpoint(reply, mfc_config(), operation="LS zero acknowledgment")
    message = str(caught.value)
    assert "LS zero acknowledgment" in message and "expected configured 7 SLPM" in message
    assert "received " + " ".join(reply.decode().split()[-2:]) in message
    assert repr(reply) in message


@pytest.mark.parametrize("parser,reply,operation", [
    (parse_alicat_setpoint, b"A ?\r", "LS reply"),
    (parse_alicat_setpoint, b"B 0 0 7 SLPM\r", "LS reply"),
    (_parse_alicat_range, b"A 37 1 ---\r", "LR readback"),
    (_parse_alicat_range, b"A 34 7 SLPM\r", "LR readback"),
    (parse_alicat_frame, b"A ?\r", "data frame"),
])
def test_invalid_reply_identifies_operation_and_raw_response(parser, reply, operation):
    with pytest.raises(VacuumProtocolError) as caught:
        parser(reply, mfc_config())
    assert operation in str(caught.value)
    assert repr(reply) in str(caught.value)


def test_invalid_reply_diagnostic_is_bounded():
    reply = b"A " + b"bad " * 300 + b"\r"
    with pytest.raises(VacuumProtocolError) as caught:
        parse_alicat_setpoint(reply, mfc_config())
    message = str(caught.value)
    assert repr(reply[:160]) + "..." in message
    assert len(message) < 400


@pytest.mark.parametrize("code,description", [
    ("ADC", "internal communication error"), ("EXH", "exhaust override"),
    ("HLD", "valve hold"), ("LCK", "front display locked"),
    ("MOV", "mass flow outside"), ("OPL", "overpressure limit"),
    ("OVR", "totalizer overflow"), ("POV", "pressure outside"),
    ("TMF", "totalizer missed"), ("TOV", "temperature outside"),
    ("VOV", "volumetric flow outside"),
])
def test_documented_frame_status_is_named_instead_of_called_a_layout_error(code, description):
    reply = f"A +014.7 +025.0 +000.0 +000.0 +000.0 H2 {code}\r".encode()
    with pytest.raises(VacuumProtocolError) as caught:
        parse_alicat_frame(reply, mfc_config())
    message = str(caught.value)
    assert f"device status: {code}" in message and description in message
    assert repr(reply) in message


def test_documented_totalizer_frame_can_report_multiple_device_statuses():
    # Alicat's serial tutorial example, with its optional totalizer configured.
    reply = b"A +087.6 +025.0 +164.7 +981.6 +985.0 +022741.4 Air HLD MOV TMF\r"
    config = mfc_config(expected_fields=8, gas_index=7)
    with pytest.raises(VacuumProtocolError) as caught:
        parse_alicat_frame(reply, config)
    assert "device status: HLD" in str(caught.value)
    assert "MOV (mass flow" in str(caught.value)
    assert "TMF (totalizer" in str(caught.value)


def test_unconfigured_extra_field_is_not_silently_treated_as_a_status():
    with pytest.raises(VacuumProtocolError, match="configured layout"):
        parse_alicat_frame(b"A 14.7 25 0 0 0 H2 unknown\r", mfc_config())


class MixedUnitAlicat:
    """Instrument model whose query/ACK units differ from command units."""
    def __init__(self, reply_code, extended_range):
        self.reply_code = reply_code
        self.extended_range = extended_range
        self.setpoint_sccm = 1000.0

    def __call__(self, request):
        command = request.decode().strip()[1:]
        factor = 1000 if self.reply_code == 7 else 1
        label = "SLPM" if self.reply_code == 7 else "SCCM"
        if command == "LR":
            if self.extended_range == "limits_first":
                response = f"A 37 0 {5000 / factor} {self.reply_code} {label}"
            else:
                limits = f" 0 {5000 / factor}" if self.extended_range else ""
                response = f"A 37 {self.reply_code} {label}{limits}"
        elif command.startswith("LS"):
            fields = command.split()
            if len(fields) == 3:
                self.setpoint_sccm = float(fields[1]) * {7: 1000, 12: 1}[int(fields[2])]
            value = self.setpoint_sccm / factor
            response = f"A {value} {value} {self.reply_code} {label}"
        elif command == "":
            response = f"A 14.7 25 0 900 {self.setpoint_sccm} H2"
        else:
            raise AssertionError(command)
        return response.encode() + b"\r"


class RoundedAlicat(MixedUnitAlicat):
    """20 SLPM instrument reporting the documented finite numeric precision."""
    def __init__(self, reply_code=12):
        super().__init__(reply_code, "limits_first")
        self.acknowledged_offset_sccm = 0.0
        self.actual_offset_sccm = 0.0
        self.readback_offset_sccm = 0.0

    def __call__(self, request):
        fields = super().__call__(request).decode().split()
        command = request.decode().strip()[1:]
        factor, places = (1000, 3) if self.reply_code == 7 else (1, 0)
        if command.startswith("LS"):
            writing = len(command.split()) > 1
            actual_offset = self.actual_offset_sccm if writing else self.readback_offset_sccm
            fields[1] = f"{float(fields[1]) + actual_offset / factor:+.{places}f}"
            requested_offset = self.acknowledged_offset_sccm if writing else 0
            fields[2] = f"{float(fields[2]) + requested_offset / factor:+.{places}f}"
        elif command == "":
            fields[5] = f"{float(fields[5]) + self.readback_offset_sccm:+.0f}"
        return " ".join(fields).encode() + b"\r"


@pytest.mark.parametrize("reply_code", [7, 12])
@pytest.mark.parametrize("command_code", [7, 12])
@pytest.mark.parametrize("requested_sccm", [35.25, 35.49, 35.5, 35.51, 50.0])
def test_fractional_pid_setpoints_accept_rounded_ack_and_independent_readback(
        reply_code, command_code, requested_sccm):
    factor = 1000 if command_code == 7 else 1
    config = mfc_config(units="SLPM" if command_code == 7 else "SCCM", unit_code=command_code,
                        full_scale=20000 / factor, measurement_units="SCCM", frame_setpoint_units="SCCM")
    device = RoundedAlicat(reply_code)
    instance, _, _, _, serial = provider(alicat=device)
    instance.config = replace(instance.config, mfcs=(config,))
    instance.start()
    instance.refresh_hardware_status()
    ok, message = instance.set_mfc_setpoint("hydrogen", requested_sccm / factor)
    assert ok, message
    state = instance.get_hardware_status().mfcs[0]
    assert state.connected and state.pid_ready
    assert state.setpoint * factor == pytest.approx(requested_sccm, abs=0.5 + 1e-9)
    assert sum(request.startswith(b"ALS ") for request in serial.writes) == 1


@pytest.mark.parametrize("requested,printed", [
    (0.0345211130047, "+00.034"),
    (0.0304987826232, "+00.031"),
    (0.0325606065747, "+00.032"),
])
@pytest.mark.parametrize("commissioned_frame", [False, True])
def test_captured_process_ack_accepts_full_digit_difference_without_changing_command(
        requested, printed, commissioned_frame):
    # Captured process replies differ by more than half a printed digit in both
    # directions. They do not establish the device's internal control resolution.
    device = Alicat("N")
    command = f"NLS {requested:.12g} 7\r".encode()
    captured_ack = f"N {printed} {printed} 7 SLPM\r".encode()

    def respond(request):
        if request == command:
            device.setpoint = float(printed)
            return captured_ack
        return device(request)

    frame_units = "SLPM" if commissioned_frame else None
    config = mfc_config(address="N", measurement_units=frame_units, frame_setpoint_units=frame_units)
    instance, _, _, _, serial = provider(alicat=respond)
    instance.config = replace(instance.config, mfcs=(config,))
    instance.start()
    instance.refresh_hardware_status()
    serial.writes.clear()
    ok, message = instance.set_mfc_setpoint("hydrogen", requested)
    assert ok, message
    state = instance.get_hardware_status().mfcs[0]
    assert state.connected and state.setpoint == float(printed)
    assert serial.writes.count(command) == 1
    expected = [command, b"N\r"] if commissioned_frame else [
        b"NLR\r", b"NLS\r", b"N\r", command, b"NLR\r", b"NLS\r", b"N\r"]
    assert serial.writes == expected


@pytest.mark.parametrize("printed,reply_code", [("+00.035", 7), ("+00035", 12), ("+3.5e-2", 7)])
@pytest.mark.parametrize("command_code", [7, 12])
@pytest.mark.parametrize("requested_sccm,accepted", [
    (33.9999, False), (34.0, True), (34.4987826232, True),
    (35.9, True), (36.0, True), (36.0001, False),
])
def test_printed_digit_allowance_has_unit_converted_bounds(
        printed, reply_code, command_code, requested_sccm, accepted):
    command_factor = 1000 if command_code == 7 else 1
    label = "SLPM" if reply_code == 7 else "SCCM"
    command = f"ALS {requested_sccm / command_factor:.12g} {command_code}\r".encode()
    device = Alicat()

    def respond(request):
        if request == command:
            device.setpoint = 0.035 if command_code == 7 else 35
            return f"A {printed} {printed} {reply_code} {label}\r".encode()
        return device(request)

    units = "SLPM" if command_code == 7 else "SCCM"
    config = mfc_config(units=units, unit_code=command_code, full_scale=20000 / command_factor,
                        measurement_units=units, frame_setpoint_units=units)
    instance, _, _, _, serial = provider(alicat=respond)
    instance.config = replace(instance.config, mfcs=(config,))
    instance.start()
    instance.refresh_hardware_status()
    serial.writes.clear()
    ok, message = instance.set_mfc_setpoint("hydrogen", requested_sccm / command_factor)
    assert ok is accepted, message
    assert serial.writes == ([command, b"A\r"] if accepted else [command])
    if not accepted:
        assert "acknowledgement does not match" in message


@pytest.mark.parametrize("offset_field,offset,diagnostic", [
    ("acknowledged_offset_sccm", 2.0, "acknowledgement does not match"),
    ("actual_offset_sccm", 1.0, "limited the setpoint"),
    ("readback_offset_sccm", 2.0, "readback does not confirm"),
])
def test_rounded_reply_still_rejects_a_changed_setpoint_beyond_its_last_digit(offset_field, offset, diagnostic):
    device = RoundedAlicat()
    instance, _, _, _, serial = provider(alicat=device)
    instance.config = replace(instance.config, mfcs=(mfc_config(
        measurement_units="SCCM", frame_setpoint_units="SCCM"),))
    instance.start()
    instance.refresh_hardware_status()
    setattr(device, offset_field, offset)
    ok, message = instance.set_mfc_setpoint("hydrogen", 0.03525)
    assert not ok and diagnostic in message
    assert "reply b'A " in message
    assert serial.writes.count(b"ALS 0.03525 7\r") == 1
    assert not instance.get_hardware_status().mfcs[0].connected


def test_small_positive_request_can_confirm_a_readback_rounded_to_zero():
    device = RoundedAlicat()
    instance, _, _, _, _ = provider(alicat=device)
    instance.config = replace(instance.config, mfcs=(mfc_config(
        measurement_units="SCCM", frame_setpoint_units="SCCM"),))
    instance.start()
    instance.refresh_hardware_status()
    ok, message = instance.set_mfc_setpoint("hydrogen", 0.00025)
    assert ok, message
    assert instance.get_hardware_status().mfcs[0].setpoint == 0


def pid_provider(device=None):
    instance, clock, calls, gauge, serial = provider(alicat=device)
    instance.config = replace(instance.config, poll_interval_s=0.5, mfcs=(mfc_config(
        measurement_units="SLPM", frame_setpoint_units="SLPM"),))
    instance.start()
    instance.refresh_hardware_status()
    serial.writes.clear()
    return instance, clock, serial


def test_fresh_commissioned_poll_needs_only_write_and_independent_frame():
    instance, _, serial = pid_provider()
    ok, message = instance.set_mfc_setpoint("hydrogen", 2.5)
    assert ok, message
    assert serial.writes == [b"ALS 2.5 7\r", b"A\r"]
    assert instance.get_hardware_status().mfcs[0].setpoint == 2.5


def test_expired_full_validation_is_repeated_and_fast_writes_do_not_extend_it():
    instance, clock, serial = pid_provider()
    clock.value += 0.25
    assert instance.set_mfc_setpoint("hydrogen", 1)[0]
    clock.value += 0.25
    assert instance.set_mfc_setpoint("hydrogen", 2)[0]
    assert serial.writes == [b"ALS 1 7\r", b"A\r",
                             b"ALR\r", b"ALS\r", b"A\r", b"ALS 2 7\r", b"A\r"]


def test_normal_poll_revalidates_configuration_after_fast_write():
    device = Alicat()
    instance, clock, serial = pid_provider(device)
    assert instance.set_mfc_setpoint("hydrogen", 1)[0]
    device.variable = 36
    clock.value += instance.config.poll_interval_s
    state = instance.refresh_hardware_status().mfcs[0]
    assert not state.connected and "variable" in state.error
    count = len(serial.writes)
    assert not instance.set_mfc_setpoint("hydrogen", 2)[0]
    assert len(serial.writes) == count


def test_config_change_requires_full_validation_even_with_fresh_cache():
    device = Alicat()
    instance, _, serial = pid_provider(device)
    device.gas = "N2"
    instance.config = replace(instance.config, mfcs=(replace(instance.config.mfcs[0], expected_gas="N2"),))
    ok, message = instance.set_mfc_setpoint("hydrogen", 2)
    assert ok, message
    assert serial.writes == [b"ALR\r", b"ALS\r", b"A\r", b"ALS 2 7\r", b"A\r"]


def test_cached_range_is_checked_before_write_and_changed_range_on_expiry():
    device = Alicat()
    device.maximum = 3
    instance, clock, serial = pid_provider(device)
    ok, message = instance.set_mfc_setpoint("hydrogen", 4)
    assert not ok and "allowable setpoints" in message
    assert serial.writes == []
    device.maximum = 1
    clock.value += instance.config.poll_interval_s
    ok, message = instance.set_mfc_setpoint("hydrogen", 2)
    assert not ok and "allowable setpoints 0 to 1" in message
    assert serial.writes == [b"ALR\r", b"ALS\r", b"A\r"]


@pytest.mark.parametrize("reply,diagnostic", [
    (b"A 14.7 25 0 0 2 N2\r", "does not match expected gas"),
    (b"A 14.7 25 0 0 2 H2 MOV\r", "device status: MOV"),
    (b"A 14.7 25 0 0 1 H2\r", "readback does not confirm"),
    (b"A 14.7 25 0 0 2 H2 extra\r", "configured layout"),
])
def test_fast_write_rejects_invalid_independent_frame_and_requires_full_recovery(reply, diagnostic):
    device = Alicat()
    instance, clock, serial = pid_provider(device)
    device.override["A"] = reply
    ok, message = instance.set_mfc_setpoint("hydrogen", 2)
    assert not ok and diagnostic in message
    assert "outcome is unconfirmed and was not retried" in message
    assert serial.writes == [b"ALS 2 7\r", b"A\r"]
    assert not instance.get_hardware_status().mfcs[0].connected
    device.override.clear()
    assert not instance.set_mfc_setpoint("hydrogen", 3)[0]
    clock.value += instance.config.poll_interval_s
    assert instance.refresh_hardware_status().mfcs[0].pid_ready
    assert serial.writes[-3:] == [b"ALR\r", b"ALS\r", b"A\r"]
    assert instance.set_mfc_setpoint("hydrogen", 3)[0]
    assert serial.writes[-2:] == [b"ALS 3 7\r", b"A\r"]


def test_fast_write_rejects_material_device_clamp():
    device = Alicat()
    instance, _, serial = pid_provider(device)
    device.clamp = 1
    ok, message = instance.set_mfc_setpoint("hydrogen", 2)
    assert not ok and "limited the setpoint" in message
    assert serial.writes == [b"ALS 2 7\r"]


def test_restarting_provider_requires_full_validation():
    instance, _, serial = pid_provider()
    instance.start()
    assert instance.set_mfc_setpoint("hydrogen", 2)[0]
    assert serial.writes == [b"ALR\r", b"ALS\r", b"A\r", b"ALS 2 7\r", b"A\r"]
    instance.stop()
    assert not instance.set_mfc_setpoint("hydrogen", 3)[0]
    assert not instance._mfc_verified


@pytest.mark.parametrize("emergency", [False, True])
@pytest.mark.parametrize("operation,reply", [
    ("ALS 0 7", b"A 0.000001 0 7 SLPM\r"),
    ("ALS 0 7", b"A 0 0.000001 7 SLPM\r"),
    ("ALS", b"A 0.000001 0.000001 7 SLPM\r"),
    ("A", b"A 14.7 25 0 0 0.000001 H2\r"),
])
def test_explicit_zero_remains_exact_in_ack_and_both_independent_readbacks(emergency, operation, reply):
    device = Alicat()
    instance, _, serial = pid_provider(device)
    device.override[operation] = reply
    ok, message = (instance.stop_mfc_flow("hydrogen") if emergency
                   else instance.set_mfc_setpoint("hydrogen", 0))
    assert not ok and "does not confirm zero setpoint" in message
    assert serial.writes.count(b"ALS 0 7\r") == 1


def test_zero_command_keeps_full_confirmation_despite_fresh_cache():
    instance, _, serial = pid_provider()
    assert instance.set_mfc_setpoint("hydrogen", 0)[0]
    assert serial.writes == [b"ALR\r", b"ALS\r", b"A\r", b"ALS 0 7\r",
                             b"ALR\r", b"ALS\r", b"A\r"]


@pytest.mark.parametrize("command_code", [7, 12])
@pytest.mark.parametrize("extended_range", [False, True, "limits_first"])
def test_mixed_native_and_command_units_allow_verified_read_write_and_gas_off(command_code, extended_range):
    factor = 1000 if command_code == 7 else 1
    configured = mfc_config(units="SLPM" if command_code == 7 else "SCCM", unit_code=command_code,
        full_scale=20000 / factor, measurement_units="SCCM", frame_setpoint_units="SCCM")
    device = MixedUnitAlicat(12 if command_code == 7 else 7, extended_range)
    instance, _, _, _, serial = provider(alicat=device)
    instance.config = replace(instance.config, mfcs=(configured,))
    instance.start()
    state = instance.refresh_hardware_status().mfcs[0]
    assert state.connected and state.pid_ready
    assert state.setpoint == 1000 / factor and state.measured_flow == 900 / factor
    ok, message = instance.set_mfc_setpoint("hydrogen", 2500 / factor)
    assert ok, message
    assert device.setpoint_sccm == 2500
    assert instance.get_hardware_status().mfcs[0].setpoint == 2500 / factor
    if extended_range:
        before = len(serial.writes)
        ok, message = instance.set_mfc_setpoint("hydrogen", 6000 / factor)
        assert not ok and "allowable setpoints" in message
        assert all(not request.startswith(b"ALS ") for request in serial.writes[before:])
    ok, message = instance.stop_mfc_flow("hydrogen")
    assert ok, message
    assert instance.get_hardware_status().mfcs[0].setpoint == 0
    assert serial.writes.count(f"ALS 0 {command_code}\r".encode()) == 1
    assert instance.config.mfcs[0] == configured


def test_start_only_observes_when_polled_and_separate_configured_ports():
    instance, _, calls, gauge, mfc = provider(alicat=Alicat(echo=True))
    assert not calls
    instance.start()
    assert not calls
    state = instance.refresh_hardware_status()
    assert state.backend == "hardware"
    assert state.gauges[0].pressure_mbar == 1000
    assert state.mfcs[0].setpoint == 0
    assert state.mfcs[0].reported_gas == "H2"
    assert state.mfcs[0].writes_enabled
    assert {call["port"] for call in calls} == {"TEST-GAUGE", "TEST-MFC"}
    assert all(call["bytesize"] == 8 and call["parity"] == "N" for call in calls)
    assert gauge.writes == [b"0130074002=?109\r"]
    assert mfc.writes == [b"ALR\r", b"ALS\r", b"A\r"]


def test_setpoint_requires_acknowledgement_and_fresh_independent_readback():
    device = Alicat(echo=True)
    instance, _, _, _, serial = provider(alicat=device)
    instance.start()
    instance.refresh_hardware_status()
    ok, message = instance.set_mfc_setpoint("hydrogen", 2.5)
    assert ok, message
    assert instance.get_hardware_status().mfcs[0].setpoint == 2.5
    assert serial.writes[-7:] == [
        b"ALR\r", b"ALS\r", b"A\r", b"ALS 2.5 7\r", b"ALR\r", b"ALS\r", b"A\r",
    ]


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -0.01, 20.01, True, "1"])
def test_rejected_setpoint_does_not_send_any_command(value):
    instance, _, calls, _, serial = provider()
    instance.start()
    ok, _ = instance.set_mfc_setpoint("hydrogen", value)
    assert not ok
    assert not calls
    assert not serial.writes


def test_zero_setpoint_is_valid():
    instance, _, _, _, serial = provider()
    instance.start()
    instance.refresh_hardware_status()
    assert instance.set_mfc_setpoint("hydrogen", 0)[0]
    assert b"ALS 0 7\r" in serial.writes


def test_disconnected_and_stale_commands_are_not_queued():
    instance, clock, _, _, serial = provider()
    instance.start()
    assert not instance.set_mfc_setpoint("hydrogen", 1)[0]
    assert not serial.writes
    instance.refresh_hardware_status()
    count = len(serial.writes)
    clock.value += 4
    state = instance.get_hardware_status()
    assert state.mfcs[0].setpoint is None
    assert state.gauges[0].pressure_mbar is None
    assert not state.mfcs[0].writes_enabled
    assert not instance.set_mfc_setpoint("hydrogen", 1)[0]
    assert len(serial.writes) == count
    instance.refresh_hardware_status()
    assert b"ALS 1 7\r" not in serial.writes


def test_commissioning_is_required_but_readings_remain_visible():
    instance, _, _, _, serial = provider()
    instance.config = replace(instance.config, mfcs=(mfc_config(writes_enabled=False),))
    instance.start()
    state = instance.refresh_hardware_status()
    assert state.mfcs[0].connected
    assert not state.mfcs[0].writes_enabled
    assert "commissioned" in state.mfcs[0].error
    count = len(serial.writes)
    assert not instance.set_mfc_setpoint("hydrogen", 1)[0]
    assert len(serial.writes) == count


def test_gas_change_between_poll_and_command_blocks_write():
    device = Alicat()
    instance, _, _, _, serial = provider(alicat=device)
    instance.start()
    instance.refresh_hardware_status()
    device.gas = "N2"
    ok, message = instance.set_mfc_setpoint("hydrogen", 1)
    assert not ok
    assert "N2" in message and "H2" in message
    assert b"ALS 1 7\r" not in serial.writes
    state = instance.get_hardware_status().mfcs[0]
    assert state.reported_gas == "N2"
    assert not state.writes_enabled
    assert state.connected  # Read-only observations are still valid.


@pytest.mark.parametrize("mutation", [
    lambda device: setattr(device, "unit_code", 12),
    lambda device: setattr(device, "units", "SCCM"),
    lambda device: setattr(device, "variable", 34),
    lambda device: device.override.update({"ALS": b"A ?\r"}),
    lambda device: device.override.update({"A": b"A 14.7 25 1 1 0 H2 MOV\r"}),
])
def test_unsupported_mode_units_and_frame_are_not_available(mutation):
    device = Alicat()
    mutation(device)
    instance, _, _, _, serial = provider(alicat=device)
    instance.start()
    state = instance.refresh_hardware_status()
    assert not state.mfcs[0].connected
    assert state.mfcs[0].setpoint is None
    assert not instance.set_mfc_setpoint("hydrogen", 1)[0]
    assert b"ALS 1 7\r" not in serial.writes
    assert state.gauges[0].connected


def test_device_range_is_checked_immediately_before_write():
    device = Alicat()
    instance, _, _, _, serial = provider(alicat=device)
    instance.start()
    instance.refresh_hardware_status()
    device.maximum = 5
    ok, message = instance.set_mfc_setpoint("hydrogen", 10)
    assert not ok and "5" in message
    assert b"ALS 10 7\r" not in serial.writes


@pytest.mark.parametrize("reply", [b"", b"A 2.5 2.5 7 SLPM", b"B 2.5 2.5 7 SLPM\r", b"A 2.5 2.5 12 SCCM\r"])
def test_uncertain_command_clears_confirmed_state_without_retry(reply):
    device = Alicat()
    instance, clock, _, _, serial = provider(alicat=device)
    instance.start()
    instance.refresh_hardware_status()
    device.override["ALS 2.5 7"] = reply
    ok, message = instance.set_mfc_setpoint("hydrogen", 2.5)
    assert not ok and "not retried" in message
    state = instance.get_hardware_status().mfcs[0]
    assert state.setpoint is None and not state.connected
    assert serial.writes.count(b"ALS 2.5 7\r") == 1
    clock.value += 1
    instance.refresh_hardware_status()
    assert serial.writes.count(b"ALS 2.5 7\r") == 1
    assert instance.get_hardware_status().mfcs[0].setpoint == 0


def test_clamped_setpoint_is_not_reported_successful_or_retried():
    device = Alicat()
    device.clamp = 1.5
    instance, clock, _, _, serial = provider(alicat=device)
    instance.start()
    instance.refresh_hardware_status()
    ok, message = instance.set_mfc_setpoint("hydrogen", 2.5)
    assert not ok and "limited" in message
    assert instance.get_hardware_status().mfcs[0].setpoint is None
    clock.value += 1
    assert instance.refresh_hardware_status().mfcs[0].setpoint == 1.5
    assert serial.writes.count(b"ALS 2.5 7\r") == 1


def test_successful_write_response_without_matching_later_readback_fails():
    device = Alicat()
    device.override["ALS 2.5 7"] = b"A 2.5 2.5 7 SLPM\r"
    instance, _, _, _, _ = provider(alicat=device)
    instance.start()
    instance.refresh_hardware_status()
    ok, message = instance.set_mfc_setpoint("hydrogen", 2.5)
    assert not ok and "readback" in message
    assert instance.get_hardware_status().mfcs[0].setpoint is None


def test_one_missing_gauge_does_not_disconnect_the_other_or_mfc():
    config = VacuumConfig(
        gauge_bus=SerialBusConfig("TEST-GAUGE"), mfc_bus=SerialBusConfig("TEST-MFC"),
        gauges=(GaugeConfig("one", "One", 13), GaugeConfig("two", "Two", 14)),
        mfcs=(mfc_config(),),
    )
    instance, _, _, gauge, _ = provider(
        config=config, gauge_response=lambda request: telegram() if request[:3] == b"013" else b""
    )
    instance.start()
    state = instance.refresh_hardware_status()
    assert state.gauges[0].connected
    assert not state.gauges[1].connected
    assert state.mfcs[0].connected
    assert not gauge.closed


def test_missing_mfc_does_not_hide_another_mfc_on_the_same_bus():
    config = VacuumConfig(
        mfc_bus=SerialBusConfig("TEST-MFC"),
        mfcs=(mfc_config(), mfc_config(channel_id="second", name="Second", address="B")),
    )
    device = Alicat(address="B")
    instance, _, _, _, serial = provider(config=config, alicat=device)
    instance.start()
    state = instance.refresh_hardware_status()
    assert not state.mfcs[0].connected
    assert state.mfcs[1].connected
    assert state.mfcs[1].reported_gas == "H2"
    assert not serial.closed
    assert instance.set_mfc_setpoint("second", 1)[0]


@pytest.mark.parametrize("failure,reconnect", [
    (OSError("USB disconnected"), True),
    (b"", False),
    (b"A 0 0 99 UNKNOWN\r", False),
])
def test_shared_bus_reconnect_revalidates_other_mfc_but_quiet_unit_does_not(failure, reconnect):
    clock = Clock()
    devices = {"A": Alicat("A"), "B": Alicat("B")}
    serials = []

    def factory(**kwargs):
        serial = Serial(lambda request: devices[request[:1].decode()](request))
        serials.append(serial)
        return serial

    config = VacuumConfig(
        mfc_bus=SerialBusConfig("TEST-MFC"), poll_interval_s=2, stale_after_s=4,
        mfcs=tuple(mfc_config(channel_id=channel, address=address,
                             measurement_units="SLPM", frame_setpoint_units="SLPM")
                   for channel, address in (("first", "A"), ("second", "B"))),
    )
    instance = HardwareVacuumProvider(config, serial_factory=factory, clock=clock, monotonic=clock)
    instance.start()
    assert all(status.pid_ready for status in instance.refresh_hardware_status().mfcs)
    devices["A"].override["ALS 1 7"] = failure
    assert not instance.set_mfc_setpoint("first", 1)[0]
    assert serials[0].closed is reconnect
    serials[0].writes.clear()
    clock.value += 1  # Reconnect delay has elapsed, but B's validation is still young.
    ok, message = instance.set_mfc_setpoint("second", 2)
    assert ok, message
    verification = [b"BLR\r", b"BLS\r", b"B\r"] if reconnect else []
    assert serials[-1].writes == verification + [b"BLS 2 7\r", b"B\r"]
    assert len(serials) == (2 if reconnect else 1)


def test_failed_serial_open_can_recover_without_writing_outputs():
    clock = Clock()
    serial = Serial(Alicat())
    attempts = []

    def factory(**kwargs):
        attempts.append(kwargs)
        if len(attempts) == 1:
            raise OSError("Port unavailable")
        return serial

    config = VacuumConfig(mfc_bus=SerialBusConfig("TEST-MFC"), mfcs=(mfc_config(),))
    instance = HardwareVacuumProvider(config, serial_factory=factory, clock=clock, monotonic=clock)
    instance.start()
    assert not instance.refresh_hardware_status().mfcs[0].connected
    clock.value += 0.5
    assert not instance.refresh_hardware_status().mfcs[0].connected
    assert len(attempts) == 1
    clock.value += 0.5
    assert instance.refresh_hardware_status().mfcs[0].connected
    assert serial.writes == [b"ALR\r", b"ALS\r", b"A\r"]


def test_wrong_address_and_echo_are_skipped_but_matching_checksum_is_checked():
    reply = b"0131074006100023027\r"
    instance, _, _, _, _ = provider(gauge_response=lambda request: request + telegram(address=14) + reply)
    instance.start()
    state = instance.refresh_hardware_status()
    assert state.gauges[0].pressure_mbar is None
    assert "checksum" in state.gauges[0].error
    assert state.mfcs[0].connected


def test_reply_size_is_bounded():
    instance, _, _, _, _ = provider(gauge_response=lambda _: b"x" * 1024)
    instance.start()
    state = instance.refresh_hardware_status()
    assert state.gauges[0].pressure_mbar is None
    assert "line length" in state.gauges[0].error


def test_reconnection_only_polls_and_never_replays_failed_write():
    clock = Clock()
    first_device, second_device = Alicat(), Alicat()
    first_device.override["ALS 2.5 7"] = OSError("USB disconnected")
    first, second = Serial(first_device), Serial(second_device)
    connections = deque((first, second))
    calls = []

    def factory(**kwargs):
        calls.append(kwargs)
        return connections.popleft()

    config = VacuumConfig(mfc_bus=SerialBusConfig("TEST-MFC"), mfcs=(mfc_config(),))
    instance = HardwareVacuumProvider(config, serial_factory=factory, clock=clock, monotonic=clock)
    instance.start()
    instance.refresh_hardware_status()
    assert not instance.set_mfc_setpoint("hydrogen", 2.5)[0]
    assert first.closed
    clock.value += 1
    state = instance.refresh_hardware_status()
    assert len(calls) == 2
    assert state.mfcs[0].connected
    assert state.mfcs[0].setpoint == 0
    assert second.writes == [b"ALR\r", b"ALS\r", b"A\r"]


def test_unconfigured_ports_never_choose_development_com_port():
    def forbidden(**_):
        raise AssertionError("Unconfigured hardware must not open a serial port")

    config = VacuumConfig(gauges=(GaugeConfig("one", "Chamber"),), mfcs=(mfc_config(),))
    instance = HardwareVacuumProvider(config, serial_factory=forbidden)
    instance.start()
    state = instance.refresh_hardware_status()
    assert "not configured" in state.gauges[0].error
    assert "not configured" in state.mfcs[0].error


def test_stop_closes_connections_invalidates_readings_and_blocks_writes():
    instance, _, calls, gauge, serial = provider()
    instance.start()
    instance.refresh_hardware_status()
    instance.stop()
    assert gauge.closed and serial.closed
    assert instance.refresh_hardware_status().mfcs[0].setpoint is None
    assert instance.get_hardware_status().gauges[0].pressure_mbar is None
    assert not instance.set_mfc_setpoint("hydrogen", 1)[0]
    assert len(calls) == 2
    assert b"ALS 0 7\r" not in serial.writes


def test_commissioned_frame_units_convert_measurement_and_setpoint_independently():
    config = mfc_config(measurement_units="SCCM", frame_setpoint_units="SCCM")
    assert parse_alicat_frame(b"A 14.7 25 2.6 2500 2000 H2\r", config) == (2.5, 2.0, "H2")
    config = mfc_config(units="SCCM", unit_code=12, full_scale=20000,
                        measurement_units="SLPM", frame_setpoint_units="SCCM")
    assert parse_alicat_frame(b"A 14.7 25 2.6 2.5 2000 H2\r", config) == (2500, 2000, "H2")


def test_physical_pid_needs_commissioned_frame_units_but_manual_remains_compatible():
    device = Alicat()
    instance, _, _, _, _ = provider(alicat=device)
    instance.start()
    legacy = instance.refresh_hardware_status().mfcs[0]
    assert legacy.writes_enabled and not legacy.pid_ready
    assert instance.set_mfc_setpoint("hydrogen", 1)[0]
    instance.config = replace(instance.config, mfcs=(mfc_config(
        measurement_units="SCCM", frame_setpoint_units="SCCM"),))
    device.override["A"] = b"A 14.7 25 1.2 1200 1000 H2\r"
    assert instance.set_mfc_setpoint("hydrogen", 1)[0]
    ready = instance.get_hardware_status().mfcs[0]
    assert ready.pid_ready
    assert ready.measured_flow == pytest.approx(1.2)
    assert ready.setpoint == 1


def test_unset_frame_units_hide_at_zero_but_explain_nonzero_comparison_failure():
    device = MixedUnitAlicat(12, "limits_first")
    device.setpoint_sccm = 0
    instance, _, _, _, serial = provider(alicat=device)
    instance.start()
    assert instance.refresh_hardware_status().mfcs[0].connected
    ok, message = instance.set_mfc_setpoint("hydrogen", 0.01)
    assert not ok
    assert device.setpoint_sccm == 10  # The write succeeded; independent validation failed.
    assert "LS=0.01 SLPM" in message
    assert "ordinary field 5=10.0" in message and "-> 10 SLPM" in message
    assert "frame_setpoint_units is unset" in message
    assert "Check frame_setpoint_units and setpoint_index" in message
    assert repr(b"A 10.0 10.0 12 SCCM\r") in message
    assert repr(b"A 14.7 25 0 900 10.0 H2\r") in message
    assert serial.writes.count(b"ALS 0.01 7\r") == 1

    # Explicitly declaring the ordinary-frame units fixes the comparison.
    configured = mfc_config(measurement_units="SCCM", frame_setpoint_units="SCCM")
    corrected, _, _, _, _ = provider(alicat=device)
    corrected.config = replace(corrected.config, mfcs=(configured,))
    corrected.start()
    state = corrected.refresh_hardware_status().mfcs[0]
    assert state.connected and state.pid_ready
    assert state.setpoint == 0.01 and state.measured_flow == 0.9
    assert corrected.set_mfc_setpoint("hydrogen", 0.01)[0]


def test_genuine_frame_disagreement_reports_declared_units_and_values():
    device = Alicat()
    device.setpoint = 1
    device.override["A"] = b"A 14.7 25 0 900 2000 H2\r"
    instance, _, _, _, _ = provider(alicat=device)
    instance.config = replace(instance.config, mfcs=(mfc_config(
        measurement_units="SCCM", frame_setpoint_units="SCCM"),))
    instance.start()
    state = instance.refresh_hardware_status().mfcs[0]
    assert not state.connected
    assert "LS=1 SLPM" in state.error and "2000 (SCCM) -> 2 SLPM" in state.error
    assert "assumed" not in state.error


def test_incomplete_unit_commissioning_and_stale_readings_cannot_enable_pid():
    instance, clock, _, _, _ = provider()
    instance.config = replace(instance.config, mfcs=(mfc_config(measurement_units="SLPM"),))
    instance.start()
    assert not instance.refresh_hardware_status().mfcs[0].pid_ready
    instance.config = replace(instance.config, mfcs=(mfc_config(
        measurement_units="SLPM", frame_setpoint_units="SLPM"),))
    clock.value += 1
    assert instance.refresh_hardware_status().mfcs[0].pid_ready
    clock.value += 4
    assert not instance.get_hardware_status().mfcs[0].pid_ready


def test_pid_readiness_clears_on_gas_change_or_command_uncertainty():
    device = Alicat()
    instance, clock, _, _, _ = provider(alicat=device)
    instance.config = replace(instance.config, mfcs=(mfc_config(
        measurement_units="SLPM", frame_setpoint_units="SLPM"),))
    instance.start()
    assert instance.refresh_hardware_status().mfcs[0].pid_ready
    device.gas = "N2"
    clock.value += 1
    assert not instance.refresh_hardware_status().mfcs[0].pid_ready
    device.gas = "H2"
    clock.value += 1
    assert instance.refresh_hardware_status().mfcs[0].pid_ready
    device.override["ALS 1 7"] = b""
    assert not instance.set_mfc_setpoint("hydrogen", 1)[0]
    assert not instance.get_hardware_status().mfcs[0].pid_ready


def test_emergency_zero_ignores_missing_pressure_and_positive_operating_minimum():
    device = Alicat()
    device.minimum = 2
    device.setpoint = 3
    instance, _, _, _, serial = provider(alicat=device, gauge_response=lambda _: b"")
    instance.start()
    # A fresh MFC poll is deliberately absent: shutdown is still attempted.
    ok, message = instance.stop_mfc_flow("hydrogen")
    assert ok, message
    assert serial.writes == [b"ALS 0 7\r", b"ALR\r", b"ALS\r", b"A\r"]
    assert device.setpoint == 0
    assert instance.get_hardware_status().mfcs[0].setpoint == 0


def test_emergency_zero_still_attempted_after_mfc_readback_failure():
    device = Alicat()
    device.setpoint = 3
    device.override["ALR"] = b""
    instance, _, _, _, serial = provider(alicat=device)
    instance.start()
    assert not instance.refresh_hardware_status().mfcs[0].connected
    ok, message = instance.stop_mfc_flow("hydrogen")
    assert not ok and "unconfirmed" in message and "not retried" in message
    assert device.setpoint == 0  # The failed observation did not prevent the stop attempt.
    assert serial.writes.count(b"ALS 0 7\r") == 1
    assert all(not request.startswith(b"ALS 3") for request in serial.writes)
    assert instance.get_hardware_status().mfcs[0].setpoint is None


@pytest.mark.parametrize("reply", [b"", b"A 0 0 12 SLPM\r", b"A 0.000001 0 7 SLPM\r",
                                   b"A 5e-324 0 12 SCCM\r"])
def test_emergency_zero_rejects_missing_wrong_units_and_small_positive_acknowledgement(reply):
    device = Alicat()
    device.override["ALS 0 7"] = reply
    instance, _, _, _, serial = provider(alicat=device)
    instance.start()
    ok, message = instance.stop_mfc_flow("hydrogen")
    assert not ok and "unconfirmed" in message
    assert serial.writes == [b"ALS 0 7\r"]


def test_emergency_zero_needs_independent_readback_and_does_not_replay():
    device = Alicat()
    device.setpoint = 3
    device.override["ALS 0 7"] = b"A 0 0 7 SLPM\r"
    instance, clock, _, _, serial = provider(alicat=device)
    instance.start()
    ok, message = instance.stop_mfc_flow("hydrogen")
    assert not ok and "readback" in message
    clock.value += 1
    instance.refresh_hardware_status()
    assert serial.writes.count(b"ALS 0 7\r") == 1
    assert instance.get_hardware_status().mfcs[0].setpoint == 3


def test_failed_zero_confirmation_identifies_native_unit_readback():
    device = Alicat()
    device.override["ALR"] = b"A 37 1 ---\r"
    instance, _, _, _, serial = provider(alicat=device)
    instance.start()
    ok, message = instance.stop_mfc_flow("hydrogen")
    assert not ok
    assert "LR readback" in message and "received 1 ---" in message
    assert repr(b"A 37 1 ---\r") in message
    assert "zero command outcome is unconfirmed" in message
    assert serial.writes == [b"ALS 0 7\r", b"ALR\r"]
    assert not instance.get_hardware_status().mfcs[0].connected


def test_gas_off_confirmation_accepts_exact_process_mfc_range_reply():
    device = Alicat(address="N")
    device.setpoint = 3
    device.override["NLR"] = b"N 37 +00000 +20000 12 SCCM\r"
    instance, _, _, _, serial = provider(alicat=device)
    instance.config = replace(instance.config, mfcs=(mfc_config(address="N"),))
    instance.start()
    ok, message = instance.stop_mfc_flow("hydrogen")
    assert ok, message
    state = instance.get_hardware_status().mfcs[0]
    assert state.connected and state.setpoint == 0
    assert serial.writes == [b"NLS 0 7\r", b"NLR\r", b"NLS\r", b"N\r"]


def test_emergency_zero_requires_configured_authorization_and_running_provider():
    instance, _, calls, _, serial = provider()
    assert not instance.stop_mfc_flow("hydrogen")[0]
    instance.start()
    assert not instance.stop_mfc_flow("missing")[0]
    instance.config = replace(instance.config, mfcs=(mfc_config(writes_enabled=False),))
    assert not instance.stop_mfc_flow("hydrogen")[0]
    assert not calls and not serial.writes


def test_serial_exchange_deadline_includes_write_and_limits_each_read():
    clock = Clock()

    class SlowSerial(Serial):
        def __init__(self):
            super().__init__(lambda _: b"X\r")
            self.read_timeouts = []

        def write(self, request):
            assert self.write_timeout == pytest.approx(0.25)
            clock.value += 0.15
            return super().write(request)

        def read(self, count):
            self.read_timeouts.append(self.timeout)
            clock.value += min(self.timeout, 0.08)
            if self.timeout < 0.08:
                return b""
            return super().read(count)

    serial = SlowSerial()
    bus = _SerialBus(SerialBusConfig("TEST", timeout_s=0.25), lambda **_: serial, clock)
    with pytest.raises(TimeoutError):
        bus.exchange(b"Q\r", lambda _: True)
    assert clock.value == pytest.approx(1000.25)
    assert serial.read_timeouts == pytest.approx([0.1, 0.02])
    assert serial.writes == [b"Q\r"]


def test_serial_reply_arriving_after_budget_is_not_accepted():
    clock = Clock()

    class LateSerial(Serial):
        def read(self, count):
            clock.value += 1
            return super().read(count)

    serial = LateSerial(lambda _: b"X\r")
    bus = _SerialBus(SerialBusConfig("TEST", timeout_s=0.25), lambda **_: serial, clock)
    with pytest.raises(TimeoutError):
        bus.exchange(b"Q\r", lambda _: True)


@pytest.mark.parametrize("missing_second_mfc", [False, True])
def test_pressure_is_sampled_after_all_mfc_reads_without_additional_queries(missing_second_mfc):
    clock = Clock()
    order = []
    devices = {"A": Alicat("A"), "B": Alicat("B")}

    def mfc_reply(request):
        order.append(("mfc", request))
        clock.value += 0.1
        address = request[:1].decode()
        if missing_second_mfc and address == "B":
            return b""
        return devices[address](request)

    def gauge_reply(request):
        order.append(("gauge", request))
        return telegram(address=int(request[:3]))

    ports = {"TEST-MFC": Serial(mfc_reply), "TEST-GAUGE": Serial(gauge_reply)}
    config = VacuumConfig(
        mfc_bus=SerialBusConfig("TEST-MFC"), gauge_bus=SerialBusConfig("TEST-GAUGE"),
        mfcs=(mfc_config(), mfc_config(channel_id="second", name="Second", address="B")),
        gauges=(GaugeConfig("one", "One", 13), GaugeConfig("two", "Two", 14)),
    )
    instance = HardwareVacuumProvider(config, serial_factory=lambda **kwargs: ports[kwargs["port"]],
                                      clock=clock, monotonic=clock)
    instance.start()
    state = instance.refresh_hardware_status()
    mfc_commands = [b"ALR\r", b"ALS\r", b"A\r", b"BLR\r"]
    if not missing_second_mfc:
        mfc_commands.extend([b"BLS\r", b"B\r"])
    assert order == [("mfc", command) for command in mfc_commands] + [
        ("gauge", hpt_read_request(13)), ("gauge", hpt_read_request(14)),
    ]
    assert all(gauge.connected and gauge.last_sample_time == clock.value for gauge in state.gauges)
    assert state.mfcs[0].last_sample_time < state.gauges[0].last_sample_time
    assert state.mfcs[1].connected is not missing_second_mfc
