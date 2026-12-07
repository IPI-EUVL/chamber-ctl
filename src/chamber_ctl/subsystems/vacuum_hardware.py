"""HPT200 pressure reads and commissioned Alicat ASCII mass-flow control.

The Alicat profile deliberately targets LS-capable firmware (9v00 or later).
Its ordinary data-frame layout and engineering units must be commissioned in
configuration; ordinary frames do not identify their own units. No command in
this module changes gas, address, units, setpoint source, or power-up settings.
"""

from __future__ import annotations

import math
import threading
import time
from dataclasses import replace
from typing import Callable

from .vacuum_provider import (
    GaugeConfig,
    GaugeStatus,
    MFCConfig,
    MFCStatus,
    SerialBusConfig,
    VacuumConfig,
    VacuumProvider,
    VacuumStatus,
    convert_flow_units,
)


class VacuumProtocolError(ValueError):
    """A device response cannot be used as a trustworthy observation."""


# Alicat Serial Primer Rev. 2, p. 8: statuses may follow the ordinary frame.
_ALICAT_STATUS_CODES = {
    "ADC": "internal communication error",
    "EXH": "exhaust override active",
    "HLD": "valve hold active",
    "LCK": "front display locked",
    "MOV": "mass flow outside measurable range",
    "OPL": "overpressure limit status",
    "OVR": "totalizer overflow",
    "POV": "pressure outside measurable range",
    "TMF": "totalizer missed flow data",
    "TOV": "temperature outside measurable range",
    "VOV": "volumetric flow outside measurable range",
}


def hpt_read_request(address: int, parameter: int = 740) -> bytes:
    """Build a Pfeiffer telegram without writing a gauge parameter."""
    if not 1 <= address <= 255 or not 0 <= parameter <= 999:
        raise ValueError("Invalid HPT200 address or parameter")
    body = f"{address:03d}00{parameter:03d}02=?".encode("ascii")
    return body + f"{sum(body) % 256:03d}\r".encode("ascii")


def parse_hpt_pressure(response: bytes, address: int) -> float:
    """Validate the complete parameter-740 reply and decode pressure in mbar."""
    if not response.endswith(b"\r"):
        raise VacuumProtocolError("HPT200 reply is missing its terminator")
    body, checksum = response[:-4], response[-4:-1]
    if len(body) < 10 or not checksum.isdigit():
        raise VacuumProtocolError("Malformed HPT200 reply")
    if sum(body) % 256 != int(checksum):
        raise VacuumProtocolError("HPT200 checksum mismatch")
    if not body[:10].isdigit():
        raise VacuumProtocolError("Malformed HPT200 header")
    if body[:3] != f"{address:03d}".encode("ascii"):
        raise VacuumProtocolError("HPT200 address mismatch")
    if body[3:8] != b"10740":
        raise VacuumProtocolError("Unexpected HPT200 action or parameter")
    payload = body[10:]
    if int(body[8:10]) != len(payload):
        raise VacuumProtocolError("HPT200 payload length mismatch")
    if payload in (b"NO_DEF", b"_RANGE", b"_LOGIC"):
        raise VacuumProtocolError(f"HPT200 error: {payload.decode('ascii')}")
    if len(payload) != 6 or not payload.isdigit():
        raise VacuumProtocolError("Invalid HPT200 pressure payload")
    pressure = int(payload[:4]) / 1000.0 * 10.0 ** (int(payload[4:]) - 20)
    if not math.isfinite(pressure) or pressure <= 0:
        raise VacuumProtocolError("HPT200 pressure is not a positive finite value")
    return pressure


def _finite_number(value: str, description: str) -> float:
    try:
        result = float(value)
    except (ValueError, TypeError) as exc:
        raise VacuumProtocolError(f"Invalid Alicat {description}") from exc
    if not math.isfinite(result):
        raise VacuumProtocolError(f"Nonfinite Alicat {description}")
    return result


def _alicat_reply_text(response: bytes) -> str:
    return repr(response[:160]) + ("..." if len(response) > 160 else "")


def _alicat_reply_error(response: bytes, operation: str, message: str) -> VacuumProtocolError:
    return VacuumProtocolError(f"Alicat {operation}: {message}; reply {_alicat_reply_text(response)}")


def _alicat_fields(response: bytes, address: str, operation="data frame") -> list[str]:
    try:
        fields = response.decode("ascii").strip().split()
    except UnicodeDecodeError as exc:
        raise _alicat_reply_error(response, operation, "Non-ASCII Alicat reply") from exc
    if not fields or fields[0] != address:
        raise _alicat_reply_error(response, operation, f"Alicat address mismatch; expected {address}")
    return fields


def _check_units(code: str, label: str, config: MFCConfig, operation: str, response: bytes) -> None:
    # LR's default units and an LS reply's explicitly reported units need not
    # equal our configured command units. Validate BOTH code/label pairs before
    # converting standard volumes; never infer normal-flow or unknown units.
    supported = {7: "slpm", 12: "sccm"}
    received = int(code) if code.isdigit() else None
    if (supported.get(config.unit_code) != config.units.casefold()
            or supported.get(received) != label.casefold()):
        raise _alicat_reply_error(response, operation,
            "engineering-unit mismatch: expected configured "
            f"{config.unit_code} {config.units}; received {code} {label}; "
            "only consistent 7 SLPM or 12 SCCM pairs are supported")


def _flow_value(value: str, label: str, config: MFCConfig, description: str) -> float:
    native = _finite_number(value, description)
    converted = convert_flow_units(native, label, config.units)
    if not math.isfinite(converted) or (native != 0.0 and converted == 0.0):
        raise VacuumProtocolError(f"Alicat {description} cannot be represented in configured {config.units}")
    return converted


def parse_alicat_setpoint(response: bytes, config: MFCConfig, *, operation="LS reply") -> tuple[float, float]:
    """Validate LS units and return actual/requested in configured command units."""
    fields = _alicat_fields(response, config.address, operation)
    if len(fields) != 5:
        raise _alicat_reply_error(response, operation,
            "Unsupported Alicat LS response; expected address, actual, requested, unit code, label")
    _check_units(fields[3], fields[4], config, operation, response)
    actual = _flow_value(fields[1], fields[4], config, f"{operation} actual setpoint")
    requested = _flow_value(fields[2], fields[4], config, f"{operation} requested setpoint")
    if actual < 0:
        raise VacuumProtocolError("Negative Alicat setpoint is outside this MFC profile")
    return actual, requested


def parse_alicat_frame(response: bytes, config: MFCConfig) -> tuple[float, float, str]:
    """Parse only the explicitly configured ordinary-frame profile."""
    fields = _alicat_fields(response, config.address)
    if len(fields) != config.expected_fields:
        statuses = fields[config.expected_fields:]
        if statuses and all(code in _ALICAT_STATUS_CODES for code in statuses):
            detail = ", ".join(f"{code} ({_ALICAT_STATUS_CODES[code]})" for code in statuses)
            # Preserve rejection of status-bearing frames until their control
            # policy is explicit. Do not silently discard a valve override.
            raise _alicat_reply_error(response, "data frame", f"device status: {detail}")
        raise _alicat_reply_error(response, "data frame",
            f"Alicat data frame differs from the configured layout; expected {config.expected_fields} fields")
    flow = _finite_number(fields[config.mass_flow_index], "mass flow")
    setpoint = _finite_number(fields[config.setpoint_index], "frame setpoint")
    if config.measurement_units is not None:
        flow = convert_flow_units(flow, config.measurement_units, config.units)
    if config.frame_setpoint_units is not None:
        setpoint = convert_flow_units(setpoint, config.frame_setpoint_units, config.units)
    if not math.isfinite(flow) or not math.isfinite(setpoint):
        raise VacuumProtocolError("Nonfinite Alicat converted flow or setpoint")
    gas = fields[config.gas_index]
    if not gas or gas.replace(".", "", 1).isdigit():
        raise VacuumProtocolError("Alicat gas field differs from the configured layout")
    return flow, setpoint, gas


def _parse_alicat_range(response: bytes, config: MFCConfig) -> tuple[float, float]:
    """Read LR limits in either the documented or observed firmware layout."""
    fields = _alicat_fields(response, config.address, "LR readback")
    if len(fields) not in (4, 6) or fields[1] != "37":
        raise _alicat_reply_error(response, "LR readback",
            "Alicat must report mass-flow control variable 37 with 4 or 6 fields")
    if len(fields) == 4:
        _check_units(fields[2], fields[3], config, "LR readback", response)
        return 0.0, config.full_scale

    # Serial Primer Rev. 2 (February 2023), p. 15 puts units before limits.
    # The process MFC instead replies: N 37 +00000 +20000 12 SCCM.
    # The unit label distinguishes these layouts; numeric limits themselves
    # can equal unit codes, so they must not be used to guess the ordering.
    if fields[3].casefold() in ("slpm", "sccm"):
        code, label, minimum, maximum = fields[2:]
    else:
        minimum, maximum, code, label = fields[2:]
    _check_units(code, label, config, "LR readback", response)
    try:
        lower = _flow_value(minimum, label, config, "LR minimum setpoint")
        upper = _flow_value(maximum, label, config, "LR maximum setpoint")
        if upper <= lower:
            raise VacuumProtocolError("Invalid Alicat setpoint limits")
    except VacuumProtocolError as exc:
        raise _alicat_reply_error(response, "LR readback", str(exc)) from exc
    return max(0.0, lower), min(config.full_scale, upper)


class _SerialBus:
    """One half-duplex owner; input and reply bounds apply to every exchange."""

    def __init__(self, config: SerialBusConfig, serial_factory, monotonic):
        self.config = config
        self.lock = threading.RLock()
        self._factory = serial_factory
        self._monotonic = monotonic
        self._serial = None
        self._next_open = float("-inf")

    def close(self) -> None:
        with self.lock:
            connection, self._serial = self._serial, None
            if connection is not None:
                try:
                    connection.close()
                except (OSError, ValueError):
                    pass

    def _connect(self) -> None:
        if self._serial is not None:
            return
        if not self.config.port:
            raise OSError("Serial port is not configured")
        now = self._monotonic()
        if now < self._next_open:
            raise OSError("Waiting to reconnect serial port")
        self._next_open = now + 1.0
        factory = self._factory
        if factory is None:
            import serial

            factory = serial.Serial
        self._serial = factory(
            port=self.config.port,
            baudrate=self.config.baudrate,
            bytesize=8,
            parity="N",
            stopbits=1,
            timeout=self.config.timeout_s,
            write_timeout=self.config.timeout_s,
        )

    def exchange(self, request: bytes, matches: Callable[[bytes], bool]) -> bytes:
        with self.lock:
            self._connect()
            try:
                deadline = self._monotonic() + self.config.timeout_s
                self._serial.reset_input_buffer()
                remaining = deadline - self._monotonic()
                if remaining <= 0:
                    raise TimeoutError("Serial timeout elapsed before the command could be written")
                self._serial.write_timeout = remaining
                if self._serial.write(request) != len(request):
                    raise OSError("Incomplete serial write; command outcome is unknown")
                received = 0
                line = bytearray()
                while received < 1024:
                    remaining = deadline - self._monotonic()
                    if remaining <= 0:
                        break
                    self._serial.timeout = remaining
                    chunk = self._serial.read(1)
                    if not chunk or self._monotonic() > deadline:
                        break
                    received += len(chunk)
                    line.extend(chunk)
                    if len(line) > 256:
                        raise VacuumProtocolError("Serial reply exceeds the supported line length")
                    if chunk == b"\r":
                        response = bytes(line).lstrip(b"\n")
                        line.clear()
                        if response == request or response == b"\r":
                            continue  # Some USB adapters echo their own transmitted bytes.
                        if matches(response):
                            return response
                raise TimeoutError("No complete matching reply before the serial timeout")
            except OSError as exc:
                # A quiet device must not disconnect another unit on the same bus.
                if not isinstance(exc, TimeoutError):
                    self.close()
                raise


class HardwareVacuumProvider(VacuumProvider):
    """Physical provider; construction/start do not open ports or alter outputs."""

    def __init__(
        self,
        config: VacuumConfig,
        *,
        serial_factory=None,
        monotonic: Callable[[], float] = time.monotonic,
        clock: Callable[[], float] = time.time,
    ):
        self.config = config
        self._monotonic = monotonic
        self._clock = clock
        self._lock = threading.RLock()
        self._poll_lock = threading.Lock()
        self._gauge_bus = _SerialBus(config.gauge_bus, serial_factory, monotonic)
        self._mfc_bus = _SerialBus(config.mfc_bus, serial_factory, monotonic)
        self._started = False
        self._last_poll = float("-inf")
        self._gauges = {
            item.channel_id: GaugeStatus(item.channel_id, item.name, item.address)
            for item in config.gauges
        }
        self._mfcs = {
            item.channel_id: MFCStatus(
                item.channel_id, item.name, item.address, item.units, item.full_scale
            )
            for item in config.mfcs
        }

    def start(self) -> None:
        with self._lock:
            self._started = True
            self._last_poll = float("-inf")

    def stop(self) -> None:
        # Serialize shutdown with a poll/command so it cannot reopen a closed port.
        with self._poll_lock:
            with self._mfc_bus.lock, self._gauge_bus.lock, self._lock:
                self._started = False
                self._mfc_bus.close()
                self._gauge_bus.close()
                for key, status in self._gauges.items():
                    self._gauges[key] = replace(
                        status, pressure_mbar=None, connected=False, error="Provider stopped"
                    )
                for key, status in self._mfcs.items():
                    self._mfcs[key] = replace(
                        status, measured_flow=None, setpoint=None, connected=False,
                        writes_enabled=False, pid_ready=False, error="Provider stopped"
                    )

    def get_hardware_status(self) -> VacuumStatus:
        with self._lock:
            now = self._clock()
            gauges = tuple(self._fresh_gauge(status, now) for status in self._gauges.values())
            mfcs = tuple(self._fresh_mfc(status, now) for status in self._mfcs.values())
            return VacuumStatus(backend="hardware", gauges=gauges, mfcs=mfcs)

    def _fresh_gauge(self, status: GaugeStatus, now: float) -> GaugeStatus:
        if status.connected and (
            status.last_sample_time is None
            or now - status.last_sample_time > self.config.stale_after_s
        ):
            return replace(status, pressure_mbar=None, connected=False, error="Pressure sample is stale")
        return status

    def _fresh_mfc(self, status: MFCStatus, now: float) -> MFCStatus:
        if status.connected and (
            status.last_sample_time is None
            or now - status.last_sample_time > self.config.stale_after_s
        ):
            return replace(
                status, measured_flow=None, setpoint=None, connected=False,
                writes_enabled=False, pid_ready=False, error="MFC sample is stale"
            )
        return status

    def refresh_hardware_status(self) -> VacuumStatus:
        with self._poll_lock:
            with self._lock:
                if not self._started or self._monotonic() - self._last_poll < self.config.poll_interval_s:
                    return self.get_hardware_status()
                self._last_poll = self._monotonic()
            # Read pressure after the slower MFC metadata exchanges so the next
            # control decision uses the most recent available chamber sample.
            for config in self.config.mfcs:
                with self._mfc_bus.lock:
                    try:
                        status, _ = self._read_mfc(config)
                        with self._lock:
                            self._mfcs[config.channel_id] = status
                    except (OSError, ValueError) as exc:
                        self._mfc_failure(config, exc)
            for config in self.config.gauges:
                try:
                    pressure = self._read_gauge(config)
                    with self._lock:
                        self._gauges[config.channel_id] = GaugeStatus(
                            config.channel_id, config.name, config.address,
                            pressure_mbar=pressure, connected=True, last_sample_time=self._clock()
                        )
                except (OSError, ValueError) as exc:
                    with self._lock:
                        self._gauges[config.channel_id] = replace(
                            self._gauges[config.channel_id], pressure_mbar=None,
                            connected=False, error=str(exc)
                        )
            return self.get_hardware_status()

    def _read_gauge(self, config: GaugeConfig) -> float:
        response = self._gauge_bus.exchange(
            hpt_read_request(config.address),
            lambda line: line.startswith(f"{config.address:03d}".encode("ascii")),
        )
        return parse_hpt_pressure(response, config.address)

    def _mfc_exchange(self, config: MFCConfig, command: str) -> bytes:
        prefix = config.address.encode("ascii") + b" "
        return self._mfc_bus.exchange(
            f"{config.address}{command}\r".encode("ascii"),
            lambda line: line.startswith(prefix),
        )

    def _read_mfc(self, config: MFCConfig) -> tuple[MFCStatus, tuple[float, float]]:
        if config.protocol_mode != "ls" or config.unit_code is None:
            raise VacuumProtocolError("Only explicitly configured Alicat LS profiles are supported")
        limits = _parse_alicat_range(self._mfc_exchange(config, "LR"), config)
        setpoint_reply = self._mfc_exchange(config, "LS")
        actual, _ = parse_alicat_setpoint(setpoint_reply, config, operation="LS readback")
        frame_reply = self._mfc_exchange(config, "")
        flow, frame_setpoint, gas = parse_alicat_frame(frame_reply, config)
        if not self._same_setpoint(actual, frame_setpoint, config):
            raw_setpoint = _alicat_fields(frame_reply, config.address)[config.setpoint_index]
            frame_units = (config.frame_setpoint_units if config.frame_setpoint_units is not None else
                           f"{config.units} assumed because frame_setpoint_units is unset")
            raise _alicat_reply_error(frame_reply, "setpoint comparison",
                "Alicat LS and ordinary-frame setpoints disagree: "
                f"LS={actual:g} {config.units}; ordinary field {config.setpoint_index}="
                f"{raw_setpoint} ({frame_units}) -> {frame_setpoint:g} {config.units}. "
                "Check frame_setpoint_units and setpoint_index in vacuum-settings.json; "
                f"LS reply {_alicat_reply_text(setpoint_reply)}")
        enabled = bool(
            config.writes_enabled and config.expected_gas
            and gas.casefold() == config.expected_gas.casefold()
        )
        error = None
        if config.expected_gas and gas.casefold() != config.expected_gas.casefold():
            error = f"Reported gas {gas} does not match expected gas {config.expected_gas}"
        elif not config.writes_enabled or not config.expected_gas:
            error = "Setpoint writes are disabled until this MFC is commissioned"
        return MFCStatus(
            config.channel_id, config.name, config.address, config.units, config.full_scale,
            measured_flow=flow, setpoint=actual, connected=True,
            last_sample_time=self._clock(), error=error, reported_gas=gas,
            writes_enabled=enabled,
            pid_ready=bool(
                enabled and config.measurement_units and config.frame_setpoint_units
                and {"sccm": 12, "slpm": 7}.get(config.units.casefold()) == config.unit_code
            ),
        ), limits

    @staticmethod
    def _same_setpoint(left: float, right: float, config: MFCConfig) -> bool:
        # Allow display quantization without accepting a materially clamped value.
        return math.isclose(left, right, rel_tol=1e-6, abs_tol=config.full_scale * 1e-5)

    def _mfc_failure(self, config: MFCConfig, error: Exception) -> None:
        with self._lock:
            self._mfcs[config.channel_id] = replace(
                self._mfcs[config.channel_id], measured_flow=None, setpoint=None,
                connected=False, writes_enabled=False, pid_ready=False, error=str(error)
            )

    def set_mfc_setpoint(self, channel_id: str, value: float) -> tuple[bool, str]:
        config = next((item for item in self.config.mfcs if item.channel_id == channel_id), None)
        if config is None:
            return False, f"Unknown MFC: {channel_id}"
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            return False, "MFC setpoint must be a finite number"
        if not 0 <= value <= config.full_scale:
            return False, f"MFC setpoint must be between 0 and {config.full_scale:g} {config.units}"
        if not config.writes_enabled or not config.expected_gas:
            return False, "Setpoint writes are disabled until this MFC is commissioned"
        with self._mfc_bus.lock:
            with self._lock:
                current = self._fresh_mfc(self._mfcs[channel_id], self._clock())
                if not self._started or not current.connected:
                    return False, "MFC has no fresh connection; command was not queued"
            attempted = False
            try:
                # Refresh gas, control variable and limits at execution, not GUI entry.
                before, (lower, upper) = self._read_mfc(config)
                with self._lock:
                    self._mfcs[channel_id] = before
                if not before.writes_enabled:
                    return False, before.error or "MFC setpoint writes are disabled"
                if not lower <= value <= upper:
                    return False, f"MFC reports allowable setpoints {lower:g} to {upper:g} {config.units}"
                attempted = True
                acknowledgement = self._mfc_exchange(config, f"LS {value:.12g} {config.unit_code}")
                actual, requested = parse_alicat_setpoint(
                    acknowledgement, config,
                    operation="LS command acknowledgment"
                )
                if not self._same_setpoint(requested, value, config):
                    raise _alicat_reply_error(acknowledgement, "LS command acknowledgment",
                        f"Alicat acknowledgement does not match the requested setpoint: "
                        f"sent {value:g} {config.units}, acknowledged request {requested:g} {config.units}")
                if not self._same_setpoint(actual, value, config):
                    raise _alicat_reply_error(acknowledgement, "LS command acknowledgment",
                        f"Alicat limited the setpoint to {actual:g} {config.units}; requested {value:g} {config.units}")
                after, _ = self._read_mfc(config)
                if not self._same_setpoint(after.setpoint, value, config):
                    raise VacuumProtocolError("Alicat readback does not confirm the requested setpoint: "
                        f"requested {value:g} {config.units}, read back {after.setpoint:g} {config.units}")
                if not after.writes_enabled:
                    raise VacuumProtocolError(after.error or "MFC configuration changed during the command")
                with self._lock:
                    self._mfcs[channel_id] = after
                return True, f"MFC setpoint confirmed at {after.setpoint:g} {config.units}"
            except (OSError, ValueError) as exc:
                message = str(exc)
                if attempted:
                    message += "; command outcome is unconfirmed and was not retried"
                self._mfc_failure(config, VacuumProtocolError(message))
                return False, message

    def stop_mfc_flow(self, channel_id: str) -> tuple[bool, str]:
        """Attempt one commissioned zero command even after failed observations.

        A stop does not depend on a pressure sample, fresh MFC telemetry, matching
        current gas, or a positive operating minimum. The explicit zero command
        must be acknowledged and independently read back; failures never queue a
        retry or restore an earlier nonzero demand.
        """
        config = next((item for item in self.config.mfcs if item.channel_id == channel_id), None)
        if config is None:
            return False, f"Unknown MFC: {channel_id}"
        if not config.writes_enabled or not config.expected_gas:
            return False, "Setpoint writes are disabled until this MFC is commissioned"
        with self._mfc_bus.lock:
            with self._lock:
                if not self._started:
                    return False, "MFC provider is stopped; zero command was not queued"
            try:
                actual, requested = parse_alicat_setpoint(
                    self._mfc_exchange(config, f"LS 0 {config.unit_code}"), config,
                    operation="LS zero acknowledgment"
                )
                # Zero must be exact: the ordinary display-quantization tolerance
                # must never turn a small positive demand into a confirmed stop.
                if actual != 0.0 or requested != 0.0:
                    raise VacuumProtocolError("Alicat acknowledgement does not confirm zero setpoint")
                after, _ = self._read_mfc(config)
                if after.setpoint != 0.0:
                    raise VacuumProtocolError("Alicat independent readback does not confirm zero setpoint")
                with self._lock:
                    self._mfcs[channel_id] = after
                return True, f"MFC zero setpoint confirmed in {config.units}"
            except (OSError, ValueError) as exc:
                message = f"{exc}; zero command outcome is unconfirmed and was not retried"
                self._mfc_failure(config, VacuumProtocolError(message))
                return False, message
