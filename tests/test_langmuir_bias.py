from collections import deque

import pytest

from chamber_ctl.langmuir_bias import (
    BiasError,
    BiasSettings,
    Keithley2450BiasProvider,
    SimulatedBiasProvider,
)


class Keithley:
    def __init__(self):
        self.commands = []
        self.voltage = 0.0
        self.limit = 0.01
        self.range = 200.0
        self.output = False
        self.closed = False
        self.override = {}
        self.errors = deque()
        self.identity = "KEITHLEY INSTRUMENTS,MODEL 2450,1234567,1.7.12"
        self.language = "SCPI"
        self.compliance = False

    def _record(self, command):
        assert not self.closed
        self.commands.append(command)
        if command in self.override:
            result = self.override[command]
            if isinstance(result, Exception):
                raise result
            return True, result
        return False, None

    def write(self, command):
        overridden, result = self._record(command)
        if overridden:
            return result
        if command.startswith("SOUR:VOLT "):
            self.voltage = float(command.split()[-1])
        elif command.startswith("SOUR:VOLT:ILIM "):
            self.limit = float(command.split()[-1])
        elif command.startswith("SOUR:VOLT:RANG "):
            self.range = float(command.split()[-1])
        elif command == "OUTP ON":
            self.output = True
        elif command == "OUTP OFF":
            self.output = False

    def query(self, command):
        overridden, result = self._record(command)
        if overridden:
            return result
        return {
            "*IDN?": self.identity,
            "*LANG?": self.language,
            "SOUR:VOLT?": str(self.voltage),
            "SOUR:FUNC?": "VOLT",
            "SENS:FUNC?": '"CURR:DC"',
            "SENS:CURR:UNIT?": "AMP",
            "SOUR:VOLT:RANG?": str(self.range),
            "SOUR:VOLT:ILIM?": str(self.limit),
            "SOUR:VOLT:READ:BACK?": "1",
            "OUTP?": str(int(self.output)),
            "OUTP:VOLT:SMOD?": "HIMP",
            "ROUT:TERM?": "FRON",
            'READ? "defbuffer1", SOUR, READ': f"{self.voltage},1.2e-6",
            "SOUR:VOLT:ILIM:TRIP?": str(int(self.compliance)),
            "SYST:ERR?": self.errors.popleft() if self.errors else '0,"No error;0;0 0"',
        }[command]

    def close(self):
        self.closed = True


class Manager:
    def __init__(self, device):
        self.device = device
        self.resources = []
        self.closed = False

    def open_resource(self, resource):
        self.resources.append(resource)
        return self.device

    def close(self):
        self.closed = True


def provider():
    device = Keithley()
    manager = Manager(device)
    bias = Keithley2450BiasProvider(visa_resource_manager_factory=lambda: manager)
    return bias, device, manager


def settings(**kwargs):
    return BiasSettings(**{"visa_resource": "USB0::TEST::INSTR", "current_limit_a": 0.005, **kwargs})


@pytest.mark.parametrize("values", [
    {"visa_resource": " "}, {"current_limit_a": 0}, {"current_limit_a": -0.1},
    {"current_limit_a": float("nan")}, {"current_limit_a": float("inf")},
    {"current_limit_a": True}, {"current_limit_a": 2},
    {"voltage_range_v": 201}, {"timeout_ms": 0}, {"timeout_ms": 2.5},
    {"timeout_ms": True},
])
def test_invalid_settings_are_rejected(values):
    with pytest.raises(ValueError):
        settings(**values)


def test_configure_confirms_off_before_setting_bias_and_preserves_terminal_and_off_mode():
    bias, device, manager = provider()
    device.output = True
    bias.configure(settings())
    assert manager.resources == ["USB0::TEST::INSTR"]
    assert device.timeout == 3000
    assert device.read_termination == device.write_termination == "\n"
    assert device.commands.index("OUTP OFF") < device.commands.index("SOUR:FUNC VOLT")
    assert device.commands.index('SENS:FUNC "CURR"') < device.commands.index("SOUR:FUNC VOLT")
    assert "OUTP ON" not in device.commands
    assert not device.output
    assert device.limit == 0.005
    result = bias.readback()
    assert result["measured_voltage_v"] is None
    assert result["output_off_mode"] == "HIMP"
    assert result["terminals"] == "FRON"
    assert not any(command.startswith(("ROUT:TERM ", "OUTP:VOLT:SMOD ", "*LANG "))
                   for command in device.commands)


@pytest.mark.parametrize("reply", ['"CURR:DC"', '"CURRENT:DC"', "CURR:DC", '"curr:dc"', '"CURR"', "CURRENT"])
def test_documented_dc_current_function_is_accepted_and_recorded(reply):
    bias, device, _ = provider()
    device.override["SENS:FUNC?"] = reply
    bias.configure(settings())
    assert "SENS:FUNC?" in device.commands and "OUTP ON" not in device.commands
    bias.set_voltage(50)
    result = bias.readback()
    assert result["measurement_function"] == reply
    assert result["measurement_unit"] == "AMP"
    assert result["source_function"] == "VOLT"
    assert result["source_readback_enabled"]
    assert result["programmed_voltage_v"] == 50


@pytest.mark.parametrize("command,reply,expected", [
    ("SOUR:FUNC?", "CURR", "VOLT"),
    ("SENS:FUNC?", '"VOLT:DC"', "CURR"),
    ("SENS:FUNC?", '"CURR:AC"', "CURR"),
    ("SENS:FUNC?", '"CURR:DC", "VOLT:DC"', "CURR"),
    ("SENS:FUNC?", '"CURR:DC', "CURR"),
    ("SENS:CURR:UNIT?", "OHM", "AMP"),
    ("SENS:CURR:UNIT?", "A", "AMP"),
    ("SOUR:VOLT:READ:BACK?", "0", "1"),
])
def test_configuration_mismatch_is_detailed_and_detected_while_output_is_off(command, reply, expected):
    bias, device, _ = provider()
    device.override[command] = reply
    with pytest.raises(BiasError) as error:
        bias.configure(settings())
    reason = str(error.value)
    assert command in reason and reply in reason and f"expected {expected}" in reason
    assert not device.output and "OUTP ON" not in device.commands
    bias.output_off()


def test_changed_measurement_configuration_reports_the_actual_reply():
    bias, device, _ = provider()
    bias.configure(settings())
    bias.set_voltage(50)
    device.override["SENS:FUNC?"] = '"VOLT:DC"'
    with pytest.raises(BiasError) as error:
        bias.readback()
    assert 'SENS:FUNC? expected CURR or CURR:DC; received' in str(error.value)
    assert '"VOLT:DC"' in str(error.value)
    assert 'READ? "defbuffer1", SOUR, READ' not in device.commands
    bias.output_off()
    assert not device.output


def test_bias_and_measurements_preserve_sign_and_return_instrument_metadata():
    bias, device, _ = provider()
    bias.configure(settings())
    for voltage in (-150, 0, 60):
        bias.set_voltage(voltage)
        result = bias.readback()
        assert result["programmed_voltage_v"] == voltage
        assert result["measured_voltage_v"] == voltage
        assert result["measured_current_a"] == 1.2e-6
        assert result["output_on"]
        assert not result["simulated"]
    assert device.commands.count("OUTP ON") == 1
    bias.output_off()
    assert not device.output
    assert device.voltage == 0


@pytest.mark.parametrize("attribute,value", [("identity", "ACME,MODEL 2450,1,1"),
                                          ("identity", "KEITHLEY,MODEL 2460,1,1"),
                                          ("language", "SCPI2400"), ("language", "TSP")])
def test_incompatible_instrument_receives_no_scpi_setup_or_shutdown(attribute, value):
    bias, device, manager = provider()
    setattr(device, attribute, value)
    with pytest.raises(BiasError):
        bias.configure(settings())
    with pytest.raises(BiasError, match="OFF remains unconfirmed"):
        bias.close()
    assert set(device.commands) <= {"*IDN?", "*LANG?"}
    assert device.closed and manager.closed


def test_no_connection_is_opened_by_cleanup_of_unused_provider():
    def forbidden():
        raise AssertionError("No connection should be opened")
    bias = Keithley2450BiasProvider(visa_resource_manager_factory=forbidden)
    bias.output_off()
    bias.close()


def test_off_must_be_confirmed_before_setup():
    bias, device, _ = provider()
    device.override["OUTP?"] = "1"
    with pytest.raises(BiasError, match="OFF was not confirmed"):
        bias.configure(settings())
    assert "SOUR:FUNC VOLT" not in device.commands


def test_current_limit_adjustment_is_reported_before_enabling_output():
    bias, device, _ = provider()
    device.override["SOUR:VOLT:ILIM?"] = "0.01"
    with pytest.raises(BiasError, match="current limit mismatch"):
        bias.configure(settings())
    assert "OUTP ON" not in device.commands


def test_default_preserves_existing_current_limit_without_sending_limit_command():
    bias, device, _ = provider()
    device.limit = 0.025
    bias.configure(BiasSettings("USB0::TEST::INSTR"))
    assert not any(command.startswith("SOUR:VOLT:ILIM ") for command in device.commands)
    assert bias.readback()["current_limit_a"] == 0.025


def test_preserved_limit_change_due_to_range_selection_rejects_configuration():
    bias, device, _ = provider()
    original_write = device.write
    def write(command):
        original_write(command)
        if command.startswith("SOUR:VOLT:RANG "):
            device.limit = 0.1
    device.write = write
    with pytest.raises(BiasError, match="current limit mismatch"):
        bias.configure(BiasSettings("USB0::TEST::INSTR"))
    assert "OUTP ON" not in device.commands


@pytest.mark.parametrize("command,reply", [
    ("SOUR:FUNC?", "CURR"), ("SENS:FUNC?", '"VOLT"'),
    ("SENS:CURR:UNIT?", "OHM"), ("SOUR:VOLT:READ:BACK?", "0"),
    ("SOUR:VOLT:ILIM?", "0.2"), ("SOUR:VOLT?", "50"),
])
def test_manual_bias_configuration_change_is_not_mislabeled_as_requested_bias(command, reply):
    bias, device, _ = provider()
    bias.configure(settings())
    bias.set_voltage(-150)
    device.override[command] = reply
    with pytest.raises(BiasError, match="changed"):
        bias.readback()


@pytest.mark.parametrize("voltage", [201, -201, float("nan"), float("inf"), True])
def test_bad_voltages_do_not_reach_instrument(voltage):
    bias, device, _ = provider()
    bias.configure(settings())
    before = list(device.commands)
    with pytest.raises(ValueError):
        bias.set_voltage(voltage)
    assert device.commands == before


def test_readback_mismatch_does_not_enable_output():
    bias, device, _ = provider()
    bias.configure(settings())
    device.override["SOUR:VOLT?"] = "-149"
    with pytest.raises(BiasError, match="bias setting mismatch"):
        bias.set_voltage(-150)
    assert "OUTP ON" not in device.commands


def test_manual_output_off_is_not_reversed_on_next_bias_step():
    bias, device, _ = provider()
    bias.configure(settings())
    bias.set_voltage(-150)
    device.output = False
    with pytest.raises(BiasError, match="will not be re-enabled"):
        bias.set_voltage(-149)
    assert device.commands.count("OUTP ON") == 1


def test_compliance_is_a_visible_failure_and_does_not_replay_voltage():
    bias, device, _ = provider()
    bias.configure(settings())
    bias.set_voltage(-150)
    device.compliance = True
    with pytest.raises(BiasError, match="current limit is active"):
        bias.readback()
    with pytest.raises(BiasError, match="configured"):
        bias.set_voltage(-149)
    assert "SOUR:VOLT -149" not in device.commands
    bias.output_off()
    assert not device.output


@pytest.mark.parametrize("reply", ["nan,0", "1,inf", "1", "1,2,3", "9.9e37,0", "oops"])
def test_bad_measurement_replies_are_visible(reply):
    bias, device, _ = provider()
    bias.configure(settings())
    bias.set_voltage(-150)
    device.override['READ? "defbuffer1", SOUR, READ'] = reply
    with pytest.raises(BiasError, match="measurement"):
        bias.readback()


def test_failed_zero_still_attempts_off_and_close_always_closes_resources():
    bias, device, manager = provider()
    bias.configure(settings())
    bias.set_voltage(-150)
    device.override["SOUR:VOLT 0"] = TimeoutError("zero timed out")
    with pytest.raises(BiasError, match="zero timed out"):
        bias.close()
    assert device.commands[-3:] == ["OUTP OFF", "OUTP?", "SYST:ERR?"]
    assert not device.output
    assert device.closed and manager.closed


def test_failed_close_cannot_be_mistaken_for_confirmed_off_on_later_cleanup():
    bias, device, manager = provider()
    bias.configure(settings())
    bias.set_voltage(-150)
    device.override["OUTP OFF"] = TimeoutError("OFF write timed out")
    device.override["OUTP?"] = TimeoutError("OFF readback timed out")
    with pytest.raises(BiasError, match="timed out"):
        bias.close()
    assert device.closed and manager.closed
    count = len(device.commands)
    with pytest.raises(BiasError, match="OFF remains unconfirmed"):
        bias.output_off()
    with pytest.raises(BiasError, match="OFF remains unconfirmed"):
        bias.close()
    assert len(device.commands) == count
    assert len(manager.resources) == 1


def test_explicit_recovery_reconnects_for_fresh_off_confirmation_without_restoring_bias():
    first, second = Keithley(), Keithley()
    managers = [Manager(first), Manager(second)]
    factories = iter(managers)
    bias = Keithley2450BiasProvider(visa_resource_manager_factory=lambda: next(factories))
    bias.configure(settings())
    bias.set_voltage(-150)
    first.override["OUTP?"] = TimeoutError("readback lost")
    with pytest.raises(BiasError):
        bias.close()
    second.voltage, second.output, second.limit = -150, True, 0.025
    bias.recover()
    assert not second.output and second.voltage == 0
    assert "OUTP ON" not in second.commands
    assert not any(command.startswith(("SOUR:VOLT:ILIM ", "SOUR:VOLT:RANG ")) for command in second.commands)
    assert second.limit == 0.025
    assert second.commands[:2] == ["*IDN?", "*LANG?"]
    bias.close()
    bias.output_off()
    assert second.closed


def test_shutdown_detects_ignored_off_command():
    bias, device, _ = provider()
    bias.configure(settings())
    bias.set_voltage(-150)
    device.override["OUTP OFF"] = None
    with pytest.raises(BiasError, match="still ON"):
        bias.output_off()


def test_timeout_latches_failure_without_reconnect_or_retry():
    bias, device, manager = provider()
    bias.configure(settings())
    device.override["SOUR:VOLT -150"] = TimeoutError("VISA timed out")
    with pytest.raises(BiasError, match="VISA timed out"):
        bias.set_voltage(-150)
    with pytest.raises(BiasError):
        bias.set_voltage(-150)
    assert device.commands.count("SOUR:VOLT -150") == 1
    assert len(manager.resources) == 1
    bias.output_off()


def test_error_queue_detail_reaches_caller():
    bias, device, _ = provider()
    bias.configure(settings())
    device.errors.append('-222,"Data out of range"')
    with pytest.raises(BiasError, match="Data out of range"):
        bias.set_voltage(-150)
    assert "OUTP ON" not in device.commands


def test_simulated_bias_has_same_readback_and_shutdown_contract():
    bias = SimulatedBiasProvider()
    with pytest.raises(BiasError):
        bias.set_voltage(-150)
    bias.configure(settings())
    for voltage in (-150, 0, 60):
        bias.set_voltage(voltage)
        result = bias.readback()
        assert result["simulated"] and result["output_on"]
        assert result["measured_voltage_v"] == voltage
        assert result["current_limit_a"] == 0.005
    bias.output_off()
    assert not bias.readback()["output_on"]
    assert bias.readback()["programmed_voltage_v"] == 0
    bias.close()
    with pytest.raises(BiasError):
        bias.readback()


def test_simulated_existing_limit_is_preserved_when_override_is_blank():
    bias = SimulatedBiasProvider(current_limit_a=0.024)
    bias.configure(BiasSettings("SIMULATED"))
    assert bias.readback()["current_limit_a"] == 0.024
