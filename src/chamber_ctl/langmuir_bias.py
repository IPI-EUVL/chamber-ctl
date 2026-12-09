"""Voltage-bias providers for Langmuir sweeps, independent of DDS and acquisition.

The hardware provider uses the native 2450 SCPI command set, as documented in
Keithley 2450-901-01 Rev. E (sections 12 and 15). It never changes the command
language, terminal selection, or output-off mode, and never reconnects/replays a
voltage after an uncertain command outcome.
"""

from __future__ import annotations

import math
import threading
from dataclasses import dataclass
from typing import Callable


class BiasError(RuntimeError):
    """Bias configuration, command, or readback could not be confirmed."""


@dataclass(frozen=True)
class BiasSettings:
    visa_resource: str
    current_limit_a: float | None = None
    voltage_range_v: float = 200.0
    timeout_ms: int = 3000

    def __post_init__(self):
        if not isinstance(self.visa_resource, str) or not self.visa_resource.strip():
            raise ValueError("A Keithley VISA resource is required.")
        if (self.current_limit_a is not None and (isinstance(self.current_limit_a, bool)
                or not math.isfinite(self.current_limit_a)
                or not 1e-9 <= self.current_limit_a <= 1.05)):
            raise ValueError("Current limit must be between 1 nA and 1.05 A, or blank to preserve it.")
        if self.voltage_range_v not in (0.02, 0.2, 2.0, 20.0, 200.0):
            raise ValueError("Select a Keithley voltage range: 0.02, 0.2, 2, 20, or 200 V.")
        if (isinstance(self.timeout_ms, bool) or not isinstance(self.timeout_ms, int)
                or not 100 <= self.timeout_ms <= 60000):
            raise ValueError("Bias I/O timeout must be between 100 and 60000 ms.")


def _voltage(value: float, settings: BiasSettings) -> float:
    if isinstance(value, bool) or not math.isfinite(value):
        raise ValueError("Bias voltage must be finite.")
    if abs(value) > settings.voltage_range_v:
        raise ValueError(f"Bias exceeds the configured {settings.voltage_range_v:g} V range.")
    return float(value)


class Keithley2450BiasProvider:
    def __init__(self, *, visa_resource_manager_factory: Callable[[], object] | None = None):
        self._manager_factory = visa_resource_manager_factory
        self._manager = None
        self._device = None
        self._settings: BiasSettings | None = None
        self._last_settings: BiasSettings | None = None
        self._identity = ""
        self._scpi_verified = False
        self._voltage_configured = False
        self._armed = False
        self._enabled = False
        self._failed = False
        self._current_limit = None
        self._expected_voltage = 0.0
        self._shutdown_unconfirmed = False
        self._lock = threading.RLock()

    def _write(self, command: str):
        try:
            self._device.write(command)
        except Exception as exc:
            raise BiasError(f"Keithley command {command!r} failed: {exc}") from exc

    def _query(self, command: str) -> str:
        try:
            result = self._device.query(command)
        except Exception as exc:
            raise BiasError(f"Keithley query {command!r} failed: {exc}") from exc
        if not isinstance(result, str) or not result.strip() or len(result) > 4096:
            raise BiasError(f"Invalid Keithley reply to {command!r}: {str(result)[:160]!r}")
        return result.strip()

    def _number(self, command: str) -> float:
        text = self._query(command)
        try:
            result = float(text)
        except ValueError as exc:
            raise BiasError(f"Invalid Keithley numeric reply to {command!r}: {text!r}") from exc
        if not math.isfinite(result) or abs(result) >= 9e36:
            raise BiasError(f"Invalid Keithley numeric reply to {command!r}: {text!r}")
        return result

    def _boolean(self, command: str) -> bool:
        result = self._number(command)
        if result not in (0, 1):
            raise BiasError(f"Invalid Keithley boolean reply to {command!r}: {result!r}")
        return bool(result)

    def _confirm_configuration(self, operation: str) -> dict:
        result = {}
        for command, key, accepted, expected in (
            ("SOUR:FUNC?", "source_function", ("VOLT", "VOLTAGE"), "VOLT"),
            # Native 2450 SCPI returns the measure function as a quoted string;
            # CURRent[:DC] is documented in 2450-901-01E, section 12-68.
            ("SENS:FUNC?", "measurement_function", ("CURR", "CURRENT", "CURR:DC", "CURRENT:DC"), "CURR or CURR:DC"),
            ("SENS:CURR:UNIT?", "measurement_unit", ("AMP",), "AMP"),
        ):
            reply = self._query(command)
            token = reply.upper()
            if len(token) >= 2 and token[0] == token[-1] == '"':
                token = token[1:-1].strip()
            if token not in accepted:
                raise BiasError(f"Keithley {operation}: {command} expected {expected}; received {reply!r}.")
            result[key] = reply
        result["source_readback_enabled"] = self._boolean("SOUR:VOLT:READ:BACK?")
        if not result["source_readback_enabled"]:
            raise BiasError(f"Keithley {operation}: SOUR:VOLT:READ:BACK? expected 1 (enabled); received 0.")
        return result

    def _check_error(self, operation: str):
        reply = self._query("SYST:ERR?")
        try:
            code = int(reply.split(",", 1)[0])
        except ValueError as exc:
            raise BiasError(f"Invalid Keithley error reply: {reply!r}") from exc
        if code:
            raise BiasError(f"Keithley {operation}: {reply}")

    def _connect(self, settings):
        factory = self._manager_factory
        if factory is None:
            import pyvisa
            factory = pyvisa.ResourceManager
        self._manager = factory()
        self._device = self._manager.open_resource(settings.visa_resource)
        self._device.timeout = settings.timeout_ms
        self._device.read_termination = "\n"
        self._device.write_termination = "\n"
        self._identity = self._query("*IDN?")
        identity = self._identity.upper().split(",")
        if (len(identity) < 2 or "KEITHLEY" not in identity[0]
                or identity[1].strip().removeprefix("MODEL ") != "2450"):
            raise BiasError(f"Expected a Keithley 2450; received {self._identity!r}.")
        language = self._query("*LANG?").upper()
        if language != "SCPI":
            raise BiasError(f"Keithley requires native SCPI mode; instrument reports {language!r}.")
        self._scpi_verified = True

    def configure(self, settings: BiasSettings):
        with self._lock:
            if self._device is not None:
                self.close()
            self._settings = None
            self._last_settings = settings
            self._failed = False
            self._shutdown_unconfirmed = True
            try:
                self._connect(settings)
                self._write("ABOR")
                self._write("OUTP OFF")
                if self._boolean("OUTP?"):
                    raise BiasError("Keithley output OFF was not confirmed before configuration.")
                self._check_error("initial output OFF")
                self._shutdown_unconfirmed = False
                self._current_limit = (self._number("SOUR:VOLT:ILIM?")
                                       if settings.current_limit_a is None else settings.current_limit_a)
                if not 1e-9 <= self._current_limit <= 1.05:
                    raise BiasError("Keithley existing current limit is outside the supported range.")
                # Select measurement first: it can also change the source
                # function (2450-901-01E, section 4-20).
                self._write('SENS:FUNC "CURR"')
                self._write("SOUR:FUNC VOLT")
                self._voltage_configured = True
                for command in (
                    "SOUR:VOLT 0", f"SOUR:VOLT:RANG {settings.voltage_range_v:g}",
                    "SENS:CURR:UNIT AMP", "SENS:CURR:RANG:AUTO ON",
                    "SENS:CURR:NPLC 1", "SENS:CURR:AVER OFF", "SENS:COUN 1",
                    "SOUR:VOLT:READ:BACK ON", "FORM:DATA ASC",
                ):
                    self._write(command)
                if settings.current_limit_a is not None:
                    self._write(f"SOUR:VOLT:ILIM {settings.current_limit_a:.12g}")
                self._check_error("configuration")
                self._confirm_configuration("configuration was not confirmed")
                for command, expected, label in (
                    ("SOUR:VOLT?", 0.0, "zero voltage"),
                    ("SOUR:VOLT:RANG?", settings.voltage_range_v, "voltage range"),
                    ("SOUR:VOLT:ILIM?", self._current_limit, "current limit"),
                ):
                    actual = self._number(command)
                    if not math.isclose(actual, expected, rel_tol=1e-6, abs_tol=1e-12):
                        raise BiasError(f"Keithley {label} mismatch: requested {expected:g}, read {actual:g}.")
                self._settings = settings
                self._armed = True
                self._enabled = False
                self._expected_voltage = 0.0
            except Exception:
                self._failed = True
                # Keep the connection available for the caller's independent
                # output_off/close attempts; neither method opens a connection.
                raise

    def set_voltage(self, voltage_v: float):
        with self._lock:
            if self._settings is None or self._failed or not self._armed:
                raise BiasError("Keithley bias must be configured before setting voltage.")
            voltage_v = _voltage(voltage_v, self._settings)
            try:
                if self._enabled and not self._boolean("OUTP?"):
                    raise BiasError("Keithley output was turned OFF during the sweep; it will not be re-enabled.")
                self._write(f"SOUR:VOLT {voltage_v:.12g}")
                self._check_error("voltage command")
                actual = self._number("SOUR:VOLT?")
                if not math.isclose(actual, voltage_v, rel_tol=1e-6, abs_tol=1e-9):
                    raise BiasError(f"Keithley bias setting mismatch: requested {voltage_v:g} V, read {actual:g} V.")
                if not self._enabled:
                    self._shutdown_unconfirmed = True
                    self._write("OUTP ON")
                    self._check_error("output ON")
                    if not self._boolean("OUTP?"):
                        raise BiasError("Keithley output ON was not confirmed.")
                    self._enabled = True
                self._expected_voltage = voltage_v
            except Exception:
                self._failed = True
                raise

    def readback(self) -> dict:
        with self._lock:
            if self._settings is None or self._failed:
                raise BiasError("Keithley bias is not configured or has failed.")
            try:
                output_on = self._boolean("OUTP?")
                if self._enabled and not output_on:
                    raise BiasError("Keithley output was turned OFF during the sweep.")
                configuration = self._confirm_configuration("configuration changed during readback")
                result = {
                    **configuration,
                    "identity": self._identity,
                    "visa_resource": self._settings.visa_resource,
                    "output_on": output_on,
                    "programmed_voltage_v": self._number("SOUR:VOLT?"),
                    "current_limit_a": self._number("SOUR:VOLT:ILIM?"),
                    "voltage_range_v": self._number("SOUR:VOLT:RANG?"),
                    "output_off_mode": self._query("OUTP:VOLT:SMOD?"),
                    "terminals": self._query("ROUT:TERM?"),
                    "measured_voltage_v": None,
                    "measured_current_a": None,
                    "current_limit_tripped": False,
                    "simulated": False,
                }
                if output_on:
                    reply = self._query('READ? "defbuffer1", SOUR, READ')
                    try:
                        voltage, current = map(float, reply.split(","))
                    except ValueError as exc:
                        raise BiasError(f"Invalid Keithley source/current measurement: {reply!r}") from exc
                    if any(not math.isfinite(x) or abs(x) >= 9e36 for x in (voltage, current)):
                        raise BiasError(f"Invalid Keithley source/current measurement: {reply!r}")
                    result.update(measured_voltage_v=voltage, measured_current_a=current,
                                  current_limit_tripped=self._boolean("SOUR:VOLT:ILIM:TRIP?"))
                self._check_error("readback")
                if not math.isclose(result["current_limit_a"], self._current_limit,
                                    rel_tol=1e-6, abs_tol=1e-12):
                    raise BiasError("Keithley current limit changed during the sweep.")
                if output_on and not math.isclose(result["programmed_voltage_v"], self._expected_voltage,
                                                  rel_tol=1e-6, abs_tol=1e-9):
                    raise BiasError("Keithley bias setting changed during the sweep.")
                if result["current_limit_tripped"]:
                    raise BiasError("Keithley current limit is active; requested probe bias is not confirmed.")
                return result
            except Exception:
                self._failed = True
                raise

    def output_off(self):
        with self._lock:
            self._armed = False
            self._enabled = False
            if self._device is None or not self._scpi_verified:
                if self._shutdown_unconfirmed:
                    raise BiasError("Keithley output OFF remains unconfirmed; explicit bias recovery must reconnect and verify it.")
                return
            errors = []
            if self._voltage_configured:
                try:
                    self._write("SOUR:VOLT 0")
                except Exception as exc:
                    errors.append(str(exc))
            # Always attempt OFF, including after a failed zero command.
            try:
                self._write("OUTP OFF")
            except Exception as exc:
                errors.append(str(exc))
            try:
                if self._boolean("OUTP?"):
                    errors.append("Keithley output is still ON")
                self._check_error("output OFF")
            except Exception as exc:
                errors.append(str(exc))
            if errors:
                self._failed = True
                self._shutdown_unconfirmed = True
                raise BiasError("Keithley shutdown could not be fully confirmed: " + "; ".join(errors))
            self._shutdown_unconfirmed = False

    def recover(self):
        """Explicitly reconnect for shutdown verification, never for resuming bias."""
        with self._lock:
            if self._last_settings is None:
                return
            if self._device is not None and self._scpi_verified:
                try:
                    self.output_off()
                    return
                except BiasError:
                    pass
            # Ordinary cleanup never reopens a connection. Only this explicit
            # action may replace a failed transport and obtain fresh OFF proof.
            for resource in (self._device, self._manager):
                if resource is not None:
                    resource.close()
            self._device = self._manager = None
            self._scpi_verified = self._voltage_configured = False
            self._shutdown_unconfirmed = True
            self._connect(self._last_settings)
            self._write("ABOR")
            self._voltage_configured = self._query("SOUR:FUNC?").upper() in ("VOLT", "VOLTAGE")
            self.output_off()

    def close(self):
        with self._lock:
            errors = []
            try:
                self.output_off()
            except Exception as exc:
                errors.append(str(exc))
            for resource in (self._device, self._manager):
                if resource is not None:
                    try:
                        resource.close()
                    except Exception as exc:
                        errors.append(str(exc))
            self._device = self._manager = self._settings = None
            self._scpi_verified = self._voltage_configured = False
            if errors:
                raise BiasError("Keithley close: " + "; ".join(errors))


class SimulatedBiasProvider:
    """Bias state only; acquisition simulation supplies the waveform physics."""

    def __init__(self, *, current_limit_a: float = 0.01):
        self._settings: BiasSettings | None = None
        self._voltage = 0.0
        self._enabled = False
        self._current_limit = current_limit_a

    def configure(self, settings: BiasSettings):
        self._settings = settings
        self._voltage = 0.0
        self._enabled = False
        if settings.current_limit_a is not None:
            self._current_limit = settings.current_limit_a

    def set_voltage(self, voltage_v: float):
        if self._settings is None:
            raise BiasError("Simulated bias must be configured before setting voltage.")
        self._voltage = _voltage(voltage_v, self._settings)
        self._enabled = True

    def readback(self) -> dict:
        if self._settings is None:
            raise BiasError("Simulated bias is not configured.")
        return {
            "identity": "Simulated Keithley 2450",
            "visa_resource": self._settings.visa_resource,
            "output_on": self._enabled,
            "programmed_voltage_v": self._voltage,
            "current_limit_a": self._current_limit,
            "voltage_range_v": self._settings.voltage_range_v,
            "output_off_mode": "SIMULATED",
            "terminals": "SIMULATED",
            "measured_voltage_v": self._voltage if self._enabled else None,
            "measured_current_a": 0.0 if self._enabled else None,
            "current_limit_tripped": False,
            "simulated": True,
        }

    def output_off(self):
        self._voltage = 0.0
        self._enabled = False

    def close(self):
        self.output_off()
        self._settings = None
