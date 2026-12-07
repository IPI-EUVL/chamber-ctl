"""Deterministic chamber and MFC plant for manual and pressure-feedback testing."""

import math
import threading
import time

from chamber_ctl.subsystems.vacuum_provider import (
    GaugeConfig, GaugeStatus, MFCConfig, MFCStatus, VacuumConfig, VacuumProvider, VacuumStatus,
    convert_flow_units,
)


BASE_PRESSURE_MBAR = 1e-5
REFERENCE_FLOW_SCCM = 35.0
REFERENCE_PRESSURE_MBAR = 1000.0 / 750.061683  # 1.000 Torr, using the controller's conversion.


def simulation_config() -> VacuumConfig:
    return VacuumConfig(
        gauges=(GaugeConfig("chamber", "Simulated chamber gauge", 13),),
        mfcs=(MFCConfig("gas_1", "Simulated MFC", "A", 20.0, "SLPM",
                        unit_code=7, writes_enabled=True, expected_gas="H2",
                        measurement_units="SLPM", frame_setpoint_units="SLPM"),),
    )


def simulation_pressure_settings():
    """Demonstration tuning for this synthetic plant, never physical defaults."""
    from chamber_ctl.subsystems.vacuum_control import PressureControlSettings
    return PressureControlSettings(gauge_id="chamber", mfc_id="gas_1", setpoint_mtorr=1000.0,
        pressure_min_mtorr=800.0, pressure_max_mtorr=1200.0,
        flow_min_sccm=0.0, flow_max_sccm=70.0, pressure_alarm_margin_mtorr=50.0,
        flow_alarm_margin_sccm=5.0, kp=0.01575, ki=0.42, kd=0.007875)


class SimulatedVacuumProvider(VacuumProvider):
    def __init__(self, config: VacuumConfig | None = None, *, clock=time.monotonic, wall_clock=time.time):
        self.config = simulation_config() if config is None else config
        self._clock = clock
        self._wall_clock = wall_clock
        self._lock = threading.RLock()
        self._running = False
        self._last_update = self._clock()
        self._flows = {item.channel_id: 0.0 for item in self.config.mfcs}
        self._targets = dict(self._flows)
        self._pressure = BASE_PRESSURE_MBAR
        self._status = self._snapshot()

    def _snapshot(self):
        stamp = self._wall_clock() if self._running else None
        error = None if self._running else "Simulator stopped"
        return VacuumStatus(
            "simulation",
            tuple(GaugeStatus(item.channel_id, item.name, item.address,
                              self._pressure * (1.0 + 0.05 * index) if self._running else None,
                              self._running, stamp, error)
                  for index, item in enumerate(self.config.gauges)),
            tuple(MFCStatus(item.channel_id, item.name, item.address, item.units, item.full_scale,
                            self._flows[item.channel_id] if self._running else None,
                            self._targets[item.channel_id] if self._running else None,
                            self._running, stamp, error, item.expected_gas,
                            item.writes_enabled and self._running,
                            item.writes_enabled and self._running)
                  for item in self.config.mfcs),
            error,
        )

    def start(self):
        with self._lock:
            self._running = True
            self._last_update = self._clock()
            self._status = self._snapshot()

    def stop(self):
        with self._lock:
            self._running = False
            self._status = self._snapshot()

    def refresh_hardware_status(self):
        with self._lock:
            now = self._clock()
            elapsed = max(0.0, now - self._last_update)
            self._last_update = now
            if self._running:
                for item in self.config.mfcs:
                    current = self._flows[item.channel_id]
                    target = self._targets[item.channel_id]
                    self._flows[item.channel_id] = target + (current - target) * math.exp(-elapsed)
                # Approximate the chamber operating point: total 35 sccm gives
                # 1 Torr. Use standard flow, independent of each MFC's capacity
                # or whether its native readout is in SCCM or SLPM.
                total_flow_sccm = sum(convert_flow_units(
                    self._flows[item.channel_id], item.units, "SCCM") for item in self.config.mfcs)
                target_pressure = BASE_PRESSURE_MBAR + (
                    REFERENCE_PRESSURE_MBAR - BASE_PRESSURE_MBAR) * total_flow_sccm / REFERENCE_FLOW_SCCM
                self._pressure = target_pressure + (self._pressure - target_pressure) * math.exp(-elapsed / 2.0)
            self._status = self._snapshot()
            return self._status

    def get_hardware_status(self):
        with self._lock:
            return self._status

    def set_mfc_setpoint(self, channel_id, value):
        with self._lock:
            channel = next((item for item in self.config.mfcs if item.channel_id == channel_id), None)
            if channel is None:
                return False, f"Unknown MFC channel {channel_id}"
            if not self._running:
                return False, "Simulator is stopped"
            if not channel.writes_enabled:
                return False, "MFC writes are disabled in configuration"
            if (isinstance(value, bool) or not isinstance(value, (int, float)) or
                    not math.isfinite(value) or not 0 <= value <= channel.full_scale):
                return False, f"Setpoint must be between 0 and {channel.full_scale:g} {channel.units}"
            self.refresh_hardware_status()
            self._targets[channel_id] = float(value)
            self._status = self._snapshot()
            return True, f"Setpoint confirmed at {value:g} {channel.units} (simulation)"
