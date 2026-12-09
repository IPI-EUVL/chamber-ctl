import json
from dataclasses import FrozenInstanceError, asdict

import pytest

from chamber_ctl.subsystems.vacuum_provider import (
    GaugeConfig, MFCConfig, SerialBusConfig, VacuumConfig, load_config,
)


def mfc(**changes):
    values = dict(channel_id="gas", name="Chamber gas", address="A", full_scale=20,
                  units="SLPM", unit_code=7)
    values.update(changes)
    return MFCConfig(**values)


def test_missing_config_is_unconfigured_hardware_not_simulation(tmp_path, monkeypatch):
    monkeypatch.setenv("EUVL_PATH", str(tmp_path))
    config = load_config()
    assert config.gauges == config.mfcs == ()
    assert config.gauge_bus.port is config.mfc_bus.port is None
    assert config.mfc_bus.baudrate == 19200


def test_loads_two_distinct_buses_and_explicit_commissioning(tmp_path):
    path = tmp_path / "vacuum-settings.json"
    expected = VacuumConfig(
        gauge_bus=SerialBusConfig("COM4"), mfc_bus=SerialBusConfig("COM5", 19200),
        gauges=(GaugeConfig("chamber", "Chamber", 13),),
        mfcs=(mfc(writes_enabled=True, expected_gas="H2"),),
    )
    path.write_text(json.dumps(asdict(expected)), encoding="utf-8")
    assert load_config(path) == expected
    with pytest.raises(FrozenInstanceError):
        expected.poll_interval_s = 5


def test_mfc_bus_default_baud_is_consistent_when_a_port_is_supplied(tmp_path):
    path = tmp_path / "vacuum-settings.json"
    path.write_text('{"mfc_bus":{"port":"COM5"}}', encoding="utf-8")
    assert load_config(path).mfc_bus.baudrate == 19200


def test_new_polling_default_preserves_existing_explicit_interval(tmp_path):
    path = tmp_path / "vacuum-settings.json"
    path.write_text('{}', encoding="utf-8")
    assert load_config(path).poll_interval_s == 0.2
    path.write_text('{"poll_interval_s":0.5}', encoding="utf-8")
    assert load_config(path).poll_interval_s == 0.5


@pytest.mark.parametrize("text", ['[]', '{', '{"gauges":null}', '{"poll_interval_s":NaN}',
    '{"unknown_setting":1}', '{"mfc_bus":{"timeot_s":0.2}}'])
def test_malformed_config_identifies_file_and_never_falls_back(tmp_path, text):
    path = tmp_path / "bad-settings.json"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ValueError, match="bad-settings.json"):
        load_config(path)


@pytest.mark.parametrize("changes", [
    {"full_scale": 0}, {"full_scale": float("nan")}, {"full_scale": float("inf")},
    {"full_scale": True}, {"address": "a"}, {"address": "AA"}, {"units": ""},
    {"unit_code": None}, {"protocol_mode": "legacy"}, {"mass_flow_index": 0},
    {"setpoint_index": 4}, {"gas_index": 7}, {"writes_enabled": "yes"},
    {"writes_enabled": True},
])
def test_mfc_config_requires_known_units_layout_and_commissioning(changes):
    with pytest.raises(ValueError):
        mfc(**changes)


def test_devices_and_bus_identifiers_cannot_collide():
    with pytest.raises(ValueError, match="channel_id"):
        VacuumConfig(gauges=(GaugeConfig("gas", "Gauge"),), mfcs=(mfc(),))
    with pytest.raises(ValueError, match="addresses"):
        VacuumConfig(mfcs=(mfc(), mfc(channel_id="other")))
    with pytest.raises(ValueError, match="separate serial"):
        VacuumConfig(gauge_bus=SerialBusConfig("COM4"), mfc_bus=SerialBusConfig("com4"))
    with pytest.raises(ValueError, match="two gauges"):
        VacuumConfig(gauges=tuple(GaugeConfig(str(i), str(i), i + 1) for i in range(3)))
    with pytest.raises(ValueError, match="six MFCs"):
        VacuumConfig(mfcs=tuple(mfc(channel_id=str(i), address=chr(65 + i)) for i in range(7)))
    assert len(VacuumConfig(mfcs=tuple(mfc(channel_id=str(i), address=chr(65 + i)) for i in range(6))).mfcs) == 6


@pytest.mark.parametrize("kwargs", [{"timeout_s":0}, {"timeout_s":float("nan")},
    {"timeout_s":6}, {"baudrate":True}, {"port":""}])
def test_bus_rejects_unbounded_or_invalid_settings(kwargs):
    with pytest.raises(ValueError):
        SerialBusConfig(**kwargs)


def test_stale_cutoff_must_allow_at_least_one_poll():
    with pytest.raises(ValueError, match="stale_after_s"):
        VacuumConfig(poll_interval_s=2, stale_after_s=1)
def test_shipped_example_records_verified_process_ports_but_disables_unverified_writes():
    from pathlib import Path
    from chamber_ctl.subsystems.vacuum_provider import load_config

    config = load_config(Path(__file__).parents[1] / "examples" / "vacuum-settings.json")
    assert config.gauge_bus.port == "COM11" and config.mfc_bus.port == "COM7"
    assert config.mfcs[0].address == "N"
    assert config.mfcs[0].measurement_units is None
    assert config.mfcs[0].frame_setpoint_units is None
    assert config.gauges[0].address == 13
    assert config.mfcs[0].full_scale == 20.0
    assert config.mfcs[0].units == "SLPM"
    assert not config.mfcs[0].writes_enabled
