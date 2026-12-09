"""Shared vacuum configuration and provider contract.

Hardware and simulation publish the same immutable observations. Configuration
describes engineering units explicitly; it never selects a simulation backend.
"""

import abc
import json
import math
import os
import re
import time
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path


def _number(value, name, *, positive=False):
    try:
        finite = math.isfinite(value)
    except (TypeError, OverflowError):
        finite = False
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not finite:
        raise ValueError(f"{name} must be a finite number")
    if positive and value <= 0:
        raise ValueError(f"{name} must be greater than zero")


def _integer(value, name, low, high):
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ValueError(f"{name} must be an integer from {low} to {high}")


def _label(value, name):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a nonempty string")


def convert_flow_units(value: float, source: str, target: str) -> float:
    """Convert explicitly commissioned standard-flow units, never infer units."""
    if source.casefold() == target.casefold():
        return value
    sccm_per_unit = {"sccm": 1.0, "slpm": 1000.0}
    try:
        return value * sccm_per_unit[source.casefold()] / sccm_per_unit[target.casefold()]
    except KeyError as exc:
        raise ValueError(f"Cannot convert commissioned flow units {source} to {target}") from exc


@dataclass(frozen=True)
class SerialBusConfig:
    port: str | None = None
    baudrate: int = 9600
    timeout_s: float = 0.25

    def __post_init__(self):
        if self.port is not None:
            _label(self.port, "bus port")
        _integer(self.baudrate, "baudrate", 300, 1000000)
        _number(self.timeout_s, "timeout_s", positive=True)
        if self.timeout_s > 5:
            raise ValueError("timeout_s must not exceed 5 seconds")


@dataclass(frozen=True)
class GaugeConfig:
    channel_id: str
    name: str
    address: int = 13

    def __post_init__(self):
        _label(self.channel_id, "gauge channel_id")
        _label(self.name, "gauge name")
        _integer(self.address, "gauge address", 1, 255)


@dataclass(frozen=True)
class MFCConfig:
    channel_id: str
    name: str
    address: str
    full_scale: float
    units: str
    protocol_mode: str = "ls"
    mass_flow_index: int = 4
    setpoint_index: int = 5
    expected_fields: int = 7
    unit_code: int | None = None
    writes_enabled: bool = False
    expected_gas: str | None = None
    gas_index: int = 6
    # Verified independently from LR/LS, for example using the read-only ??D* table.
    # Missing metadata preserves existing manual profiles but disables physical PID.
    measurement_units: str | None = None
    frame_setpoint_units: str | None = None

    def __post_init__(self):
        _label(self.channel_id, "MFC channel_id")
        _label(self.name, "MFC name")
        if not isinstance(self.address, str) or re.fullmatch(r"[A-Z]", self.address) is None:
            raise ValueError("MFC address must be one uppercase letter A-Z")
        _number(self.full_scale, "MFC full_scale", positive=True)
        _label(self.units, "MFC units")
        if self.protocol_mode != "ls":
            raise ValueError("MFC protocol_mode must be 'ls'; legacy S writes are not supported")
        _integer(self.unit_code, "MFC unit_code", 1, 65535)
        _integer(self.expected_fields, "MFC expected_fields", 4, 64)
        for name in ("mass_flow_index", "setpoint_index", "gas_index"):
            _integer(getattr(self, name), f"MFC {name}", 1, self.expected_fields - 1)
        if len({self.mass_flow_index, self.setpoint_index, self.gas_index}) != 3:
            raise ValueError("MFC flow, setpoint and gas field indices must be distinct")
        if not isinstance(self.writes_enabled, bool):
            raise ValueError("MFC writes_enabled must be true or false")
        if self.expected_gas is not None:
            _label(self.expected_gas, "MFC expected_gas")
        if self.writes_enabled and self.expected_gas is None:
            raise ValueError("MFC expected_gas is required before writes_enabled can be true")
        for name in ("measurement_units", "frame_setpoint_units"):
            units = getattr(self, name)
            if units is not None:
                _label(units, f"MFC {name}")
                convert_flow_units(1.0, units, self.units)


@dataclass(frozen=True)
class VacuumConfig:
    gauge_bus: SerialBusConfig = field(default_factory=SerialBusConfig)
    mfc_bus: SerialBusConfig = field(default_factory=lambda: SerialBusConfig(baudrate=19200))
    gauges: tuple[GaugeConfig, ...] = ()
    mfcs: tuple[MFCConfig, ...] = ()
    poll_interval_s: float = 0.2
    stale_after_s: float = 3.0

    def __post_init__(self):
        if not isinstance(self.gauge_bus, SerialBusConfig) or not isinstance(self.mfc_bus, SerialBusConfig):
            raise ValueError("gauge_bus and mfc_bus must be SerialBusConfig objects")
        object.__setattr__(self, "gauges", tuple(self.gauges))
        object.__setattr__(self, "mfcs", tuple(self.mfcs))
        if len(self.gauges) > 2 or len(self.mfcs) > 6:
            raise ValueError("Vacuum supports at most two gauges and six MFCs")
        if any(not isinstance(item, GaugeConfig) for item in self.gauges):
            raise ValueError("gauges must contain GaugeConfig objects")
        if any(not isinstance(item, MFCConfig) for item in self.mfcs):
            raise ValueError("mfcs must contain MFCConfig objects")
        ids = [item.channel_id for item in (*self.gauges, *self.mfcs)]
        if len(ids) != len(set(ids)):
            raise ValueError("Vacuum channel_id values must be unique")
        for name, channels in (("gauge", self.gauges), ("MFC", self.mfcs)):
            if len({item.address for item in channels}) != len(channels):
                raise ValueError(f"{name} addresses must be unique on their bus")
        if (self.gauge_bus.port and self.mfc_bus.port and
                self.gauge_bus.port.casefold() == self.mfc_bus.port.casefold()):
            raise ValueError("Gauge and MFC buses require separate serial ports")
        _number(self.poll_interval_s, "poll_interval_s", positive=True)
        _number(self.stale_after_s, "stale_after_s", positive=True)
        if self.stale_after_s < self.poll_interval_s:
            raise ValueError("stale_after_s must be at least poll_interval_s")


def _config_object(cls, value, name):
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be a JSON object")
    unexpected = set(value) - {item.name for item in fields(cls)}
    if unexpected:
        raise ValueError(f"Unknown {name} settings: {', '.join(sorted(unexpected))}")
    return cls(**value)


def load_config(path: str | Path | None = None) -> VacuumConfig:
    """Load physical configuration; missing settings mean unconfigured hardware."""
    if path is None:
        root = os.environ.get("EUVL_PATH")
        if not root:
            return VacuumConfig()
        path = Path(root) / "vacuum-settings.json"
    path = Path(path)
    try:
        with path.open(encoding="utf-8-sig") as stream:
            data = json.load(stream, parse_constant=lambda token: (_ for _ in ()).throw(
                ValueError(f"Nonfinite JSON number {token}")))
    except FileNotFoundError:
        return VacuumConfig()
    except (OSError, ValueError) as exc:
        raise ValueError(f"Cannot load vacuum configuration {path}: {exc}") from exc
    try:
        if not isinstance(data, dict):
            raise ValueError("settings must be a JSON object")
        data = dict(data)
        if "gauge_bus" in data:
            data["gauge_bus"] = _config_object(SerialBusConfig, data["gauge_bus"], "gauge_bus")
        if "mfc_bus" in data:
            if not isinstance(data["mfc_bus"], dict):
                raise ValueError("mfc_bus must be a JSON object")
            data["mfc_bus"] = _config_object(SerialBusConfig, {"baudrate": 19200, **data["mfc_bus"]}, "mfc_bus")
        for key, cls in (("gauges", GaugeConfig), ("mfcs", MFCConfig)):
            values = data.get(key, [])
            if not isinstance(values, list):
                raise ValueError(f"{key} must be a JSON array")
            data[key] = tuple(_config_object(cls, value, key) for value in values)
        return _config_object(VacuumConfig, data, "vacuum")
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid vacuum configuration {path}: {exc}") from exc


@dataclass(frozen=True)
class GaugeStatus:
    channel_id: str
    name: str
    address: int
    pressure_mbar: float | None = None
    connected: bool = False
    last_sample_time: float | None = None
    error: str | None = None
    communication_error: str | None = None
    pressure_raw: str | None = None
    health_code: str | None = None
    health_severity: str | None = None
    health_message: str | None = None
    health_sample_time: float | None = None
    health_error: str | None = None


@dataclass(frozen=True)
class MFCStatus:
    channel_id: str
    name: str
    address: str
    units: str
    full_scale: float
    measured_flow: float | None = None
    setpoint: float | None = None
    connected: bool = False
    last_sample_time: float | None = None
    error: str | None = None
    reported_gas: str | None = None
    writes_enabled: bool = False
    pid_ready: bool = False
    communication_error: str | None = None


@dataclass(frozen=True)
class VacuumStatus:
    backend: str
    gauges: tuple[GaugeStatus, ...]
    mfcs: tuple[MFCStatus, ...]
    error: str | None = None

    def __post_init__(self):
        object.__setattr__(self, "gauges", tuple(self.gauges))
        object.__setattr__(self, "mfcs", tuple(self.mfcs))


def status_to_dict(status: VacuumStatus, *, now=None, stale_after_s=3.0) -> dict:
    """Hide stale observations, including when the I/O worker stops responding."""
    now = time.time() if now is None else now
    result = asdict(status)
    for collection, readings in (("gauges", ("pressure_mbar",)), ("mfcs", ("measured_flow", "setpoint"))):
        result[collection] = list(result[collection])
        for item in result[collection]:
            stamp = item["last_sample_time"]
            bad_time = stamp is None or not math.isfinite(stamp) or now - stamp > stale_after_s or stamp > now + 1
            invalid = any(item[key] is not None and not math.isfinite(item[key]) for key in readings)
            if not item["connected"] or bad_time or invalid:
                item["connected"] = False
                item["error"] = item["error"] or ("Invalid reading" if invalid else "Reading unavailable or stale")
                for key in readings:
                    item[key] = None
                if collection == "mfcs":
                    item["writes_enabled"] = False
                    item["pid_ready"] = False
            if stamp is not None and not math.isfinite(stamp):
                item["last_sample_time"] = None
    return result


def status_to_bytes(status: VacuumStatus, **kwargs) -> bytes:
    return json.dumps(status_to_dict(status, **kwargs), allow_nan=False).encode("utf-8")


class VacuumProvider(abc.ABC):
    @abc.abstractmethod
    def start(self):
        pass

    @abc.abstractmethod
    def stop(self):
        pass

    @abc.abstractmethod
    def refresh_hardware_status(self) -> VacuumStatus:
        pass

    @abc.abstractmethod
    def get_hardware_status(self) -> VacuumStatus:
        pass

    @abc.abstractmethod
    def set_mfc_setpoint(self, channel_id: str, value: float) -> tuple[bool, str]:
        pass

    def stop_mfc_flow(self, channel_id: str) -> tuple[bool, str]:
        """Request zero without applying a controller's positive operating minimum.

        Hardware providers may attempt the commissioned zero command even when a
        preceding observation failed. Callers must surface an unconfirmed outcome.
        """
        return self.set_mfc_setpoint(channel_id, 0.0)
