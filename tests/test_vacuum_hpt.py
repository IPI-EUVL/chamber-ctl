import pytest

from chamber_ctl.subsystems.vacuum_hpt import (
    HPTFrameError,
    HPTProtocolError,
    parse_hpt_health,
    parse_hpt_payload,
    parse_hpt_pressure_payload,
)


def telegram(payload, *, address=13, action=10, parameter=303, length=None):
    raw = payload.encode("ascii") if isinstance(payload, str) else payload
    body = f"{address:03d}{action:02d}{parameter:03d}{len(raw) if length is None else length:02d}".encode("ascii") + raw
    return body + f"{sum(body) % 256:03d}\r".encode("ascii")


def test_pressure_decoder_matches_manufacturer_examples_and_retains_payload():
    for payload, expected in (("327022", 327.0), ("104223", 1042.0), ("750015", 7.5e-5)):
        raw = parse_hpt_payload(telegram(payload, parameter=740), 13, 740)
        assert raw == payload
        assert parse_hpt_pressure_payload(raw) == pytest.approx(expected)


def test_pressure_decoder_preserves_sub_millitorr_steps_at_two_mbar():
    # Four reported mantissa digits survive conversion. A 75 mTorr step would
    # have to be in the device's values, not rounding in this decoder.
    pressures = [parse_hpt_pressure_payload(value) for value in ("200020", "200120", "210020")]
    assert pressures == pytest.approx([2.0, 2.001, 2.1])
    assert (pressures[1] - pressures[0]) * 750.061683 == pytest.approx(0.750061683)
    assert (pressures[2] - pressures[0]) * 750.061683 == pytest.approx(75.0061683)


@pytest.mark.parametrize("code,severity,detail", [
    ("000000", "ok", "No gauge error"),
    ("Wrn001", "warning", "automatic fallback to filament 2"),
    ("Err001", "error", "Gauge defective"),
    ("Err002", "error", "memory defective"),
    ("Err003", "error", "Filament 1 defective"),
    ("Err004", "error", "Filament 2 defective"),
    ("Err005", "error", "Both filaments defective"),
    ("Wrn999", "warning", "Wrn999"),
])
def test_documented_health_codes_preserve_warning_and_error_severity(code, severity, detail):
    health = parse_hpt_health(telegram(code), 13)
    assert health.code == code
    assert health.severity == severity
    assert detail in health.message


@pytest.mark.parametrize("response", [
    telegram("000000")[:-1],
    telegram("000000")[:-4] + b"999\r",
    telegram("000000", address=14),
    telegram("000000", action=0),
    telegram("000000", parameter=740),
    telegram("000000", length=5),
    telegram(b"00000\xff"),
    telegram(b"00000\x01"),
    b"garbage\r",
])
def test_health_rejects_corrupt_or_unrelated_responses(response):
    with pytest.raises(HPTFrameError):
        parse_hpt_health(response, 13)


@pytest.mark.parametrize("payload", ["NO_DEF", "_RANGE", "_LOGIC"])
def test_device_protocol_error_is_not_a_health_status(payload):
    with pytest.raises(HPTProtocolError, match=f"parameter 303 error: {payload}") as raised:
        parse_hpt_health(telegram(payload), 13)
    assert not isinstance(raised.value, HPTFrameError)


@pytest.mark.parametrize("payload", ["", "00000", "0000000", "000 00", "???000"])
def test_malformed_health_codes_are_not_reported_as_ok(payload):
    with pytest.raises(HPTProtocolError, match="health code"):
        parse_hpt_health(telegram(payload), 13)


@pytest.mark.parametrize("payload", ["000000", "000023", "099920", "1000AA", "1000200", "１０００２０"])
def test_invalid_pressure_payload_is_rejected(payload):
    with pytest.raises(HPTProtocolError) as raised:
        parse_hpt_pressure_payload(payload)
    assert not isinstance(raised.value, HPTFrameError)


def test_readable_diagnostic_parameters_use_the_same_validated_envelope():
    for parameter, payload in ((22, "000"), (40, "0"), (41, "1"), (49, "002"), (312, "010100"), (349, "HPT200")):
        assert parse_hpt_payload(telegram(payload, parameter=parameter), 13, parameter) == payload
