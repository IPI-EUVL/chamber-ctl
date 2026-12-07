import threading
from dataclasses import replace

import pytest

from chamber_ctl.subsystems.vacuum_gas import GasFlowGate, GatedVacuumProvider
from chamber_ctl.subsystems.vacuum_provider import MFCConfig, MFCStatus, VacuumConfig, VacuumStatus


class Provider:
    def __init__(self):
        self.config = VacuumConfig(mfcs=tuple(
            MFCConfig(name, name, address, 100, "SCCM", unit_code=12,
                      writes_enabled=True, expected_gas="H2")
            for name, address in (("one", "A"), ("two", "B"))))
        self.channels = {item.channel_id: MFCStatus(item.channel_id, item.name, item.address,
            item.units, item.full_scale, measured_flow=35, setpoint=35,
            connected=True, last_sample_time=10, writes_enabled=True, pid_ready=True)
            for item in self.config.mfcs}
        self.calls = []
        self.failures = set()

    def start(self):
        self.calls.append("start")

    def stop(self):
        self.calls.append("stop")

    def get_hardware_status(self):
        return VacuumStatus("simulation", (), tuple(self.channels.values()))

    def refresh_hardware_status(self):
        self.calls.append("refresh")
        return self.get_hardware_status()

    def set_mfc_setpoint(self, name, value):
        self.calls.append(("set", name, value))
        self.channels[name] = replace(self.channels[name], setpoint=value)
        return True, "Confirmed"

    def stop_mfc_flow(self, name):
        self.calls.append(("zero", name))
        if name in self.failures:
            return False, "No acknowledgement"
        self.channels[name] = replace(self.channels[name], setpoint=0, connected=True, last_sample_time=10)
        return True, "Zero confirmed"


def setup():
    provider = Provider()
    gate = GasFlowGate(clock=lambda: 10, initial_generation=0)
    wrapped = GatedVacuumProvider(provider, gate)
    return provider, gate, wrapped


def test_starts_disabled_and_enabling_only_grants_permission():
    provider, gate, wrapped = setup()
    assert not gate.enabled and gate.generation == 0
    assert not gate.state()["gas_stop_confirmed"]
    assert not wrapped.set_mfc_setpoint("one", 35)[0]
    assert provider.calls == []
    gate.enable()
    assert gate.enabled and provider.calls == []
    assert wrapped.set_mfc_setpoint("one", 35)[0]
    assert provider.calls == [("set", "one", 35)]


def test_new_process_uses_a_fresh_permission_generation(monkeypatch):
    monkeypatch.setattr("chamber_ctl.subsystems.vacuum_gas.secrets.randbits", lambda bits: 987654321)
    gate = GasFlowGate()
    assert gate.generation == 987654321
    with pytest.raises(ValueError, match="permission changed"):
        gate.enable(0)
    assert not gate.enabled


@pytest.mark.parametrize("value", [True, -1, .5, "1"])
def test_generation_must_be_a_nonnegative_integer(value):
    with pytest.raises(ValueError, match="generation"):
        GasFlowGate(initial_generation=value)
    gate = GasFlowGate(initial_generation=1)
    with pytest.raises(ValueError, match="generation"):
        gate.enable(value)
    gate.enable()
    assert not gate.allows_positive(value)


def test_zero_and_provider_lifecycle_are_available_with_permission_disabled():
    provider, gate, wrapped = setup()
    wrapped.start()
    assert wrapped.config is provider.config
    assert wrapped.refresh_hardware_status() == provider.get_hardware_status()
    assert wrapped.set_mfc_setpoint("one", 0)[0]
    assert wrapped.stop_mfc_flow("two")[0]
    wrapped.stop()
    assert provider.calls == ["start", "refresh", ("set", "one", 0), ("zero", "two"), "stop"]
    assert not gate.enabled


def test_no_automatic_zero_is_sent_until_an_off_request():
    provider, gate, wrapped = setup()
    assert gate.reconcile_zero(wrapped)[0]
    assert provider.calls == []
    gate.inhibit()
    assert gate.state()["gas_stop_pending"]
    assert gate.reconcile_zero(wrapped)[0]
    assert provider.calls == [("zero", "one"), ("zero", "two")]
    assert gate.state()["gas_stop_confirmed"]
    assert not gate.state()["gas_stop_pending"]


def test_stop_still_attempts_every_inlet_when_observations_fail():
    provider, gate, wrapped = setup()
    def unavailable():
        raise OSError("No usable status")
    provider.get_hardware_status = unavailable
    gate.inhibit()
    assert gate.reconcile_zero(wrapped)[0]
    assert provider.calls == [("zero", "one"), ("zero", "two")]


def test_off_cancels_old_enable_and_positive_command_generations():
    provider, gate, wrapped = setup()
    old_enable = gate.generation
    gate.enable(old_enable)
    old_command = gate.generation
    gate.inhibit()
    with pytest.raises(ValueError, match="permission changed"):
        gate.enable(old_enable)
    assert gate.reconcile_zero(wrapped)[0]
    gate.enable(gate.generation)
    provider.calls.clear()
    assert not wrapped.set_mfc_setpoint("one", 35, expected_generation=old_command)[0]
    assert provider.calls == []


def test_stop_all_attempts_every_inlet_and_does_not_reenable_after_failure():
    provider, gate, wrapped = setup()
    gate.enable()
    provider.failures.add("one")
    provider.channels = {name: replace(item, connected=False, setpoint=None) for name, item in provider.channels.items()}
    gate.inhibit()
    ok, message = gate.reconcile_zero(wrapped)
    assert not ok and "one" in message
    assert provider.calls == [("zero", "one"), ("zero", "two")]
    assert not gate.enabled and gate.state()["gas_stop_pending"]
    assert len(gate.state()["gas_faults"]) == 1
    with pytest.raises(ValueError, match="zero demand"):
        gate.enable()
    provider.failures.clear()
    provider.calls.clear()
    assert gate.reconcile_zero(wrapped)[0]
    assert provider.calls == [("zero", "one")]
    assert gate.state()["gas_faults"] == []
    assert gate.state()["gas_stop_confirmed"]


def test_confirmed_off_avoids_rewrites_but_corrects_a_new_nonzero_readback():
    provider, gate, wrapped = setup()
    gate.inhibit()
    assert gate.reconcile_zero(wrapped)[0]
    provider.calls.clear()
    assert gate.reconcile_zero(wrapped)[0]
    assert provider.calls == []
    provider.channels["two"] = replace(provider.channels["two"], setpoint=12)
    assert gate.reconcile_zero(wrapped)[0]
    assert provider.calls == [("zero", "two")]


def test_stale_zero_readback_requires_reverification():
    provider, gate, wrapped = setup()
    gate.inhibit()
    gate.reconcile_zero(wrapped)
    provider.calls.clear()
    provider.channels["one"] = replace(provider.channels["one"], last_sample_time=5)
    gate.reconcile_zero(wrapped)
    assert provider.calls == [("zero", "one")]


@pytest.mark.parametrize("value", [True, "35", float("nan"), float("inf"), 10 ** 400])
def test_invalid_setpoints_are_never_forwarded(value):
    provider, gate, wrapped = setup()
    gate.enable()
    assert not wrapped.set_mfc_setpoint("one", value)[0]
    assert provider.calls == []


@pytest.mark.parametrize("fails", [False, True])
def test_off_is_prompt_during_inflight_write_and_write_is_followed_by_zero(fails):
    provider, gate, wrapped = setup()
    gate.enable()
    entered, proceed = threading.Event(), threading.Event()
    result = []
    original = provider.set_mfc_setpoint

    def blocked(*args):
        entered.set()
        assert proceed.wait(2)
        original(*args)
        if fails:
            raise TimeoutError("Lost positive acknowledgement")
        return True, "Positive confirmed"

    provider.set_mfc_setpoint = blocked
    thread = threading.Thread(target=lambda: result.append(wrapped.set_mfc_setpoint("one", 35)))
    thread.start()
    try:
        assert entered.wait(2)
        gate.inhibit()
        assert not gate.enabled
        proceed.set()
        thread.join(2)
        assert not thread.is_alive()
        assert result and result[0][0] is False
        assert "permission changed" in result[0][1]
        assert provider.calls == [("set", "one", 35), ("zero", "one")]
    finally:
        proceed.set()
        thread.join(2)


def test_zero_failure_after_revoked_inflight_write_remains_explicit():
    provider, gate, wrapped = setup()
    gate.enable()
    provider.failures.add("one")

    def revoked(name, value):
        gate.inhibit()
        return True, "Positive sent"

    provider.set_mfc_setpoint = revoked
    ok, message = wrapped.set_mfc_setpoint("one", 35)
    assert not ok and "zero demand unconfirmed" in message
    assert not gate.enabled
