import pytest

from chamber_ctl.subsystems.vacuum_hardware import _SerialBus, hpt_read_request
from chamber_ctl.subsystems.vacuum_provider import SerialBusConfig
from test_vacuum_hardware import Alicat, Clock, Serial, provider, telegram


@pytest.mark.parametrize("response,reason", [
    (b"", "serial timeout"),
    (telegram(b"200020")[:-4] + b"999\r", "checksum"),
    (telegram(b"200020", length=5), "payload length"),
    (telegram(b"20002\xff"), "ASCII"),
])
def test_missed_gauge_sample_keeps_last_good_timestamp_expires_and_recovers(response, reason):
    instance, clock, _, gauge, _ = provider(gauge_response=lambda _: telegram(b"200120"))
    instance.start()
    initial = instance.refresh_hardware_status().gauges[0]
    assert initial.pressure_mbar == pytest.approx(2.001)
    assert initial.pressure_raw == "200120"
    sampled_at = initial.last_sample_time

    gauge.responder = lambda _: response
    clock.value += 0.5
    missed = instance.refresh_hardware_status().gauges[0]
    assert missed.connected
    assert missed.pressure_mbar == initial.pressure_mbar
    assert missed.last_sample_time == sampled_at
    assert reason in missed.communication_error

    clock.value = sampled_at + instance.config.stale_after_s + 0.01
    expired = instance.get_hardware_status().gauges[0]
    assert not expired.connected
    assert expired.pressure_mbar is None
    assert expired.last_sample_time == sampled_at
    assert expired.communication_error == missed.communication_error
    assert "stale" in expired.error

    gauge.responder = lambda _: telegram(b"210020")
    recovered = instance.refresh_hardware_status().gauges[0]
    assert recovered.connected
    assert recovered.pressure_mbar == pytest.approx(2.1)
    assert recovered.pressure_raw == "210020"
    assert recovered.last_sample_time == clock.value
    assert recovered.error is None
    assert recovered.communication_error is None


@pytest.mark.parametrize("response,reason", [
    (telegram(b"000020"), "mantissa"),
    (telegram(b"_RANGE"), "_RANGE"),
])
def test_explicit_invalid_pressure_is_not_held_as_a_transient_timeout(response, reason):
    instance, clock, _, gauge, _ = provider(gauge_response=lambda _: telegram(b"200020"))
    instance.start()
    original = instance.refresh_hardware_status().gauges[0]
    gauge.responder = lambda _: response
    clock.value += 0.5
    failed = instance.refresh_hardware_status().gauges[0]
    assert failed.pressure_mbar is None
    assert not failed.connected
    assert failed.communication_error is None
    assert reason in failed.error
    assert failed.last_sample_time == original.last_sample_time


def test_unknown_mfc_write_outcome_recovers_by_reading_without_replaying():
    device = Alicat()
    command = b"ALS 2.5 7\r"

    def lose_acknowledgement(request):
        reply = device(request)
        return b"" if request == command else reply

    instance, clock, _, _, serial = provider(alicat=lose_acknowledgement)
    instance.start()
    initial = instance.refresh_hardware_status().mfcs[0]
    ok, message = instance.set_mfc_setpoint("hydrogen", 2.5)
    assert not ok
    assert "outcome is unconfirmed" in message and "not retried" in message
    uncertain = instance.get_hardware_status().mfcs[0]
    assert uncertain.setpoint is None and uncertain.measured_flow is None
    assert not uncertain.connected and not uncertain.writes_enabled
    assert uncertain.communication_error == message
    assert uncertain.last_sample_time == initial.last_sample_time
    assert device.setpoint == 2.5  # The command arrived; only its reply was lost.
    assert serial.writes.count(command) == 1

    previous_commands = len(serial.writes)
    clock.value += 0.5
    recovered = instance.refresh_hardware_status().mfcs[0]
    assert recovered.connected and recovered.writes_enabled
    assert recovered.setpoint == 2.5
    assert recovered.error is None and recovered.communication_error is None
    assert recovered.last_sample_time == clock.value
    assert serial.writes[previous_commands:] == [b"ALR\r", b"ALS\r", b"A\r"]
    assert serial.writes.count(command) == 1


def test_filament_warning_is_slowly_polled_and_preserves_valid_pressure():
    def respond(request):
        parameter = int(request[5:8])
        return telegram(b"Wrn001" if parameter == 303 else b"200020", parameter=parameter)

    instance, clock, _, serial, _ = provider(gauge_response=respond)
    instance.start()
    first = instance.refresh_hardware_status().gauges[0]
    assert first.health_code is None
    assert serial.writes == [hpt_read_request(13)]
    clock.value += 5.0
    observed = instance.refresh_hardware_status().gauges[0]
    assert observed.health_code == "Wrn001"
    assert observed.health_severity == "warning"
    assert "filament 2" in observed.health_message
    assert observed.health_sample_time == clock.value
    assert observed.health_error is None
    assert observed.connected and observed.pressure_mbar == 2.0
    assert observed.communication_error is None and observed.error is None
    assert serial.writes[-2:] == [hpt_read_request(13, 303), hpt_read_request(13)]

    clock.value += 0.5
    latest = instance.refresh_hardware_status().gauges[0]
    assert serial.writes.count(hpt_read_request(13, 303)) == 1
    assert latest.health_sample_time == observed.health_sample_time
    assert latest.last_sample_time == clock.value


def test_missing_health_reply_does_not_invalidate_pressure_or_refresh_health_age():
    health_reply = [telegram(b"000000", parameter=303)]

    def respond(request):
        return health_reply[0] if request == hpt_read_request(13, 303) else telegram(b"200020")

    instance, clock, _, _, _ = provider(gauge_response=respond)
    instance.start()
    clock.value += 5.0
    initial = instance.refresh_hardware_status().gauges[0]
    assert initial.health_code == "000000"
    assert initial.health_sample_time == clock.value
    health_reply[0] = b""
    clock.value += 5.0
    missing = instance.refresh_hardware_status().gauges[0]
    assert missing.connected and missing.pressure_mbar == 2.0
    assert missing.last_sample_time == clock.value
    assert missing.error is None and missing.communication_error is None
    assert missing.health_code == initial.health_code
    assert missing.health_sample_time == initial.health_sample_time
    assert "serial timeout" in missing.health_error


def test_late_health_reply_cannot_be_mistaken_for_pressure():
    instance, _, _, _, _ = provider(gauge_response=lambda _: (
        telegram(b"Wrn001", parameter=303) + telegram(b"200120")))
    instance.start()
    state = instance.refresh_hardware_status().gauges[0]
    assert state.connected and state.pressure_mbar == pytest.approx(2.001)
    assert state.pressure_raw == "200120"
    assert state.health_code is None
    assert state.error is None


def test_timeout_diagnostic_bounds_received_bytes_and_identifies_exchange():
    clock = Clock()
    serial = Serial(lambda _: b"unrelated diagnostic line\r" * 60)
    bus = _SerialBus(SerialBusConfig("TEST-GAUGE", timeout_s=0.25), lambda **_: serial, clock)
    request = hpt_read_request(13)
    with pytest.raises(TimeoutError) as raised:
        bus.exchange(request, lambda line: line.startswith(b"01310740"))
    message = str(raised.value)
    assert "TEST-GAUGE, 0.25 s" in message
    assert repr(request) in message
    assert "unrelated diagnostic line" in message
    assert message.endswith("...")
    assert len(message) < 400
    assert len(serial.pending) > 0  # Reading is bounded even with a noisy device.
    assert not serial.closed
