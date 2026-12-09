import copy
import json
from types import SimpleNamespace

import pytest

from chamber_ctl.langmuir_telemetry import LangmuirTelemetry
from chamber_ctl.subsystems import uuids


class Clock:
    now = 0.

    def __call__(self):
        return self.now

    def unix_time_ns(self):
        return int((1_800_000_000 + self.now) * 1e9)


class Property:
    callback = None

    def on_new_data_received(self, callback):
        self.callback = callback


class Handle:
    def __init__(self, *, ready=True):
        self.ready, self.listener = ready, None
        self.removed = False
        self.properties = []

    def get_client(self):
        return self

    def is_ready(self):
        return self.ready

    def add_connection_epoch_listener(self, callback, *, replay_current):
        self.listener = callback
        if replay_current:
            callback(SimpleNamespace(ready=self.ready))
        def remove():
            self.removed, self.listener = True, None
        return remove

    def add_remote_kv(self, provider, descriptor):
        assert provider == uuids.UUID_VACUUM_CONTROLLER
        assert descriptor.get_key() == b"state"
        assert descriptor.get_readable() and descriptor.get_published()
        assert not descriptor.get_writable()
        value = Property()
        self.properties.append(value)
        return value

    def connection(self, ready):
        self.ready = ready
        self.listener(SimpleNamespace(ready=ready))


def report(sequence=1, *, boot="vacuum-a", **changes):
    state = dict(backend="hardware", heartbeat=dict(boot_id=boot, sequence=sequence),
        gauges=[dict(channel_id="chamber", name="HPT200", connected=True, pressure_mbar=1.7,
                     last_sample_time=1_800_000_000., error=None, communication_error=None,
                     health_code="0", health_severity="warning", health_message="Spare filament",
                     health_sample_time=1_800_000_000., health_error=None)],
        mfcs=[dict(channel_id="hydrogen", connected=True, measured_flow=.037, setpoint=.038,
                   units="SLPM", reported_gas="H2", last_sample_time=1_800_000_000., error=None)],
        control=dict(readings_valid=True, pressure_mtorr=1275., flow_sccm=37., command_sccm=38.,
                     settings=dict(gauge_id="chamber", mfc_id="hydrogen"), mode="regulating"))
    state.update(changes)
    return state


def fixture(**kwargs):
    clock, handle = Clock(), Handle()
    telemetry = LangmuirTelemetry(handle, clock=clock, unix_time_ns=clock.unix_time_ns, **kwargs)
    telemetry.drain()
    return telemetry, handle, clock


def test_read_only_subscription_preserves_pressure_gas_and_gauge_health():
    telemetry, handle, clock = fixture()
    assert len(handle.properties) == 1
    initial = telemetry.snapshot()
    assert not initial["available"] and not initial["fresh"] and initial["state"] is None
    handle.properties[0].callback(json.dumps(report()).encode())
    assert not telemetry.snapshot()["fresh"]
    clock.now = .2
    handle.properties[0].callback(list(json.dumps(report(2)).encode()))
    value = telemetry.snapshot()
    assert value["fresh"] and value["available"]
    assert value["received_at_unix_ns"] == clock.unix_time_ns()
    assert value["state"]["gauges"][0]["pressure_mbar"] == 1.7
    assert value["state"]["gauges"][0]["health_message"] == "Spare filament"
    assert value["state"]["gauges"][0]["sample_age_seconds"] == pytest.approx(.2)
    assert value["state"]["mfcs"][0]["measured_flow"] == .037
    assert value["state"]["mfcs"][0]["reported_gas"] == "H2"
    assert value["publisher_state"] == report(2)
    assert len(telemetry.drain()) == 2
    assert telemetry.drain() == []
    json.dumps(value, allow_nan=False)


def test_frozen_heartbeat_and_disconnection_never_present_stale_values_as_live():
    telemetry, handle, clock = fixture()
    telemetry.observe(report())
    telemetry.observe(report(2))
    clock.now = 4
    telemetry.observe(report(2))
    value = telemetry.snapshot()
    assert not value["fresh"] and value["receipt_age_seconds"] == 0
    assert value["heartbeat_age_seconds"] == 4
    assert value["state"]["gauges"][0]["pressure_mbar"] is None
    assert value["state"]["mfcs"][0]["measured_flow"] is None
    assert value["state"]["control"]["pressure_mtorr"] is None
    assert value["publisher_state"]["gauges"][0]["pressure_mbar"] == 1.7
    telemetry.observe(report(3))
    assert telemetry.snapshot()["fresh"]
    handle.connection(False)
    telemetry.observe(report(4))
    assert not telemetry.snapshot()["connected"] and not telemetry.snapshot()["fresh"]
    assert telemetry.snapshot()["ignored_observations"] == 1


def test_reconnect_requires_advancing_heartbeat_and_subscribes_once():
    telemetry, handle, _clock = fixture()
    telemetry.observe(report(1))
    telemetry.observe(report(2))
    handle.connection(False)
    handle.connection(True)
    telemetry.observe(report(2))
    assert not telemetry.snapshot()["fresh"]
    telemetry.observe(report(3))
    assert telemetry.snapshot()["fresh"]
    assert len(handle.properties) == 1


def test_not_ready_handle_defers_subscription_until_ready():
    handle = Handle(ready=False)
    telemetry = LangmuirTelemetry(handle)
    assert not handle.properties
    handle.connection(True)
    assert len(handle.properties) == 1
    telemetry.close()


def test_public_subsystem_handle_accepts_explicit_dds_client():
    client = Handle()
    public_handle = SimpleNamespace(add_remote_kv=client.add_remote_kv)
    telemetry = LangmuirTelemetry(public_handle, dds_client=client)
    telemetry.observe(report())
    telemetry.observe(report(2))
    assert telemetry.snapshot()["fresh"] and len(client.properties) == 1
    telemetry.close()


def test_new_boot_requires_baseline_and_old_boot_or_out_of_order_updates_are_ignored():
    telemetry, _handle, _clock = fixture()
    telemetry.observe(report(9))
    telemetry.observe(report(10))
    telemetry.observe(report(8))
    assert telemetry.snapshot()["publisher_state"]["heartbeat"]["sequence"] == 10
    telemetry.observe(report(0, boot="vacuum-b"))
    assert not telemetry.snapshot()["fresh"]
    telemetry.observe(report(1, boot="vacuum-b"))
    assert telemetry.snapshot()["fresh"]
    telemetry.observe(report(11))
    assert telemetry.snapshot()["publisher_state"]["heartbeat"]["boot_id"] == "vacuum-b"
    assert telemetry.snapshot()["ignored_observations"] == 2


@pytest.mark.parametrize("bad", [b"broken JSON", {"heartbeat": None}, report(heartbeat={}),
    report(gauges=[dict(channel_id="chamber", pressure_mbar=float("nan"))]),
    report(gauges=[dict(channel_id="same"), dict(channel_id="same")]),
    report(heartbeat=dict(boot_id="a", sequence=True))])
def test_invalid_observations_record_error_without_poisoning_json(bad):
    telemetry, _handle, _clock = fixture()
    telemetry.observe(report(1))
    telemetry.observe(report(2))
    telemetry.observe(bad)
    value = telemetry.snapshot()
    assert not value["fresh"] and value["invalid_observations"] == 1
    assert value["error"].startswith("Invalid vacuum observation:")
    assert value["state"]["gauges"][0]["pressure_mbar"] is None
    assert telemetry.drain()[-1]["kind"] == "vacuum_error"
    json.dumps(value, allow_nan=False)


def test_unavailable_gauge_remains_unavailable_even_with_fresh_controller():
    telemetry, _handle, _clock = fixture()
    telemetry.observe(report())
    state = report(2)
    state["gauges"][0].update(connected=False, error="Reading stale", pressure_mbar=1.7)
    state["control"]["readings_valid"] = False
    telemetry.observe(state)
    value = telemetry.snapshot()
    assert value["fresh"]
    assert not value["state"]["gauges"][0]["fresh"]
    assert value["state"]["gauges"][0]["pressure_mbar"] is None
    assert value["state"]["gauges"][0]["error"] == "Reading stale"
    assert value["state"]["control"]["pressure_mtorr"] is None


def test_queue_overflow_is_explicit_and_records_do_not_alias_mutable_inputs():
    telemetry, _handle, _clock = fixture(queue_limit=2)
    for sequence in range(1, 5):
        state = report(sequence)
        telemetry.observe(state)
        state["gauges"][0]["pressure_mbar"] = 0
    records = telemetry.drain()
    assert len(records) == 2 and records[-1]["dropped_observations"] == 2
    assert records[-1]["state"]["gauges"][0]["pressure_mbar"] == 1.7
    records[-1]["state"]["gauges"][0]["pressure_mbar"] = 0
    snapshot = telemetry.snapshot()
    snapshot["publisher_state"]["gauges"][0]["pressure_mbar"] = 0
    assert telemetry.snapshot()["publisher_state"]["gauges"][0]["pressure_mbar"] == 1.7


def test_close_removes_callbacks_and_records_final_unavailability():
    telemetry, handle, _clock = fixture()
    telemetry.observe(report())
    telemetry.observe(report(2))
    callback = handle.properties[0].callback
    telemetry.close()
    assert handle.removed and handle.properties[0].callback is None
    final = copy.deepcopy(telemetry.snapshot())
    callback(report(3))
    telemetry.close()
    assert telemetry.snapshot()["publisher_state"] == final["publisher_state"]
    assert not telemetry.snapshot()["fresh"]
    assert telemetry.drain()[-1]["kind"] == "vacuum_closed"


def test_new_run_clears_idle_backlog_and_counters_without_forging_freshness():
    telemetry, handle, clock = fixture(queue_limit=2)
    telemetry.observe(report())
    telemetry.observe(report(2))
    telemetry.observe(report(3))
    telemetry.observe(b"invalid")
    telemetry.observe(report(1))
    telemetry.observe(report(4))
    assert telemetry.snapshot()["dropped_observations"] > 0
    assert telemetry.snapshot()["invalid_observations"] == 1
    assert telemetry.snapshot()["ignored_observations"] == 1
    assert telemetry.snapshot()["fresh"]
    telemetry.begin_run()
    records = telemetry.drain()
    assert len(records) == 1 and records[0]["kind"] == "vacuum_run_start"
    assert records[0]["fresh"]
    assert records[0]["publisher_state"] == report(4)
    assert all(records[0][key] == 0 for key in
               ("dropped_observations", "invalid_observations", "ignored_observations"))
    clock.now = 4
    telemetry.begin_run()
    assert not telemetry.snapshot()["fresh"]
    assert telemetry.drain()[0]["state"]["gauges"][0]["pressure_mbar"] is None
    assert len(handle.properties) == 1
    telemetry.close()
    with pytest.raises(RuntimeError, match="closed"):
        telemetry.begin_run()
