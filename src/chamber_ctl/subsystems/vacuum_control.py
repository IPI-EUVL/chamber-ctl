"""Deterministic pressure regulation, independent of DDS and instrument I/O.

The caller supplies monotonic sample times and fresh, validated source state.
Unknown source state requires maintaining the requested pressure setpoint after
the operator arms the controller. Overpressure and loss of pressure measurement take priority and
command zero. They recover automatically when a valid safe sample returns.
"""

import math
from dataclasses import asdict, dataclass, fields


def _finite_number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        result = float(value)
    except (OverflowError, ValueError):
        return None
    return result if math.isfinite(result) else None


@dataclass(frozen=True)
class PressureControlSettings:
    gauge_id: str
    mfc_id: str
    setpoint_mtorr: float
    pressure_min_mtorr: float
    pressure_max_mtorr: float
    flow_min_sccm: float
    flow_max_sccm: float
    pressure_alarm_margin_mtorr: float
    flow_alarm_margin_sccm: float
    kp: float
    ki: float
    kd: float
    derivative_filter_s: float = 1.0
    sample_timeout_s: float = 3.0

    def __post_init__(self):
        for name in ("gauge_id", "mfc_id"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip() or value != value.strip():
                raise ValueError(f"{name} must be a nonempty identifier without surrounding whitespace")
        for field in fields(self):
            if field.name in ("gauge_id", "mfc_id"):
                continue
            value = _finite_number(getattr(self, field.name))
            if value is None:
                raise ValueError(f"{field.name} must be a finite number")
            object.__setattr__(self, field.name, value)
        if not 0 <= self.pressure_min_mtorr < self.pressure_max_mtorr:
            raise ValueError("Pressure limits must satisfy 0 <= minimum < maximum")
        if not 0 < self.setpoint_mtorr or not self.pressure_min_mtorr <= self.setpoint_mtorr <= self.pressure_max_mtorr:
            raise ValueError("setpoint_mtorr must be positive and within the pressure limits")
        if not 0 <= self.flow_min_sccm < self.flow_max_sccm:
            raise ValueError("Flow limits must satisfy 0 <= minimum < maximum")
        for name in ("kp", "ki", "kd", "derivative_filter_s"):
            if getattr(self, name) < 0:
                raise ValueError(f"{name} must be nonnegative")
        if self.sample_timeout_s <= 0:
            raise ValueError("sample_timeout_s must be positive")
        for name, span in (
            ("pressure_alarm_margin_mtorr", self.pressure_max_mtorr - self.pressure_min_mtorr),
            ("flow_alarm_margin_sccm", self.flow_max_sccm - self.flow_min_sccm),
        ):
            margin = getattr(self, name)
            if margin < 0 or margin >= span / 2:
                raise ValueError(f"{name} must be nonnegative and less than half the limit range")

    @classmethod
    def from_dict(cls, data):
        if not isinstance(data, dict):
            raise ValueError("Pressure control settings must be an object")
        # Older saved profiles and clients supplied a second pressure target.
        # Retire it without changing the operator's main target or tuning.
        data = {name: value for name, value in data.items() if name != "safety_pressure_mtorr"}
        unknown = set(data) - {field.name for field in fields(cls)}
        if unknown:
            raise ValueError(f"Unknown pressure control settings: {', '.join(sorted(map(str, unknown)))}")
        try:
            return cls(**data)
        except TypeError as exc:
            raise ValueError(f"Incomplete pressure control settings: {exc}") from exc

    def to_dict(self):
        return asdict(self)


@dataclass(frozen=True)
class ControlDecision:
    mode: str
    command_sccm: float | None
    effective_setpoint_mtorr: float | None
    faults: tuple[str, ...]
    alarms: tuple[str, ...]
    shutdown_requested: bool
    pressure_mtorr: float | None
    flow_sccm: float | None
    p_term_sccm: float = 0.0
    i_term_sccm: float = 0.0
    d_term_sccm: float = 0.0
    low_pressure_bypass: bool = False

    @property
    def alarm_active(self):
        return bool(self.faults or self.alarms)

    def to_dict(self):
        data = asdict(self)
        data["alarm_active"] = self.alarm_active
        return data


class PressureRegulator:
    """PID with measured-pressure derivative and conditional anti-windup.

    Kp is SCCM/mTorr, Ki is SCCM/(mTorr*minute), and Kd is
    SCCM/(mTorr/second). Only distinct samples advance the integral/derivative.
    Integral-enabled starts track the confirmed actuator command; pure P/PD
    operation has no hidden bias. Settings never arm the controller.

    ``armed`` records output ownership, including protective regulation after
    disable. It deliberately remains true until the caller replaces this object
    after a confirmed safe stop and successful zero command.
    """

    def __init__(self, settings: PressureControlSettings):
        if not isinstance(settings, PressureControlSettings):
            raise TypeError("settings must be PressureControlSettings")
        self.settings = settings
        self._enabled = False
        self._armed = False
        self._last_now = None
        self._startup_active = False
        self.reset_history()

    @property
    def enabled(self):
        return self._enabled

    @property
    def armed(self):
        return self._armed

    @property
    def owns_output(self):
        return self._armed

    def enable(self):
        """Arm regulation, with a low-pressure bypass only on the first enable.

        Startup has no timeout; a fresh sample above the low alarm band ends it.
        Re-enabling an already armed controller never restarts startup.
        """
        if not self._armed:
            self._startup_active = True
        if not self._enabled:
            self.reset_history()
        self._enabled = True
        self._armed = True

    def disable(self):
        # Pending source shutdown still regulates to the same target, so retain
        # PID history rather than introducing a change in the flow demand.
        self._enabled = False
        # A stop request restores ordinary low-pressure monitoring immediately,
        # including when protective regulation must continue for a running source.
        self._startup_active = False

    def reconfigure(self, settings: PressureControlSettings):
        """Apply settings without granting another startup bypass or losing ownership."""
        if not isinstance(settings, PressureControlSettings):
            raise TypeError("settings must be PressureControlSettings")
        self.settings = settings
        self.reset_history()

    def reset_history(self):
        """Discard PID history after uncertain writes, without changing ownership."""
        self._sample_time = None
        self._pressure = None
        self._integral = 0.0
        self._derivative = 0.0

    def step(self, *, pressure_mtorr, flow_sccm, confirmed_command_sccm,
             now, sample_time=None, source_running=None, safe_to_stop=False,
             pressure_pending=False, flow_pending=False):
        """Evaluate a sample without performing I/O or acknowledging shutdown.

        ``safe_to_stop`` must be a fresh explicit source acknowledgement checked
        by the caller. False running state alone is insufficient permission to
        stop. Missing/stale source state is represented by ``None``.

        Pending communication holds the actuator while the caller retries reads
        within the last observation's freshness window. It never advances PID
        history or masks a measured pressure limit or an expired pressure sample.
        """
        settings = self.settings
        faults = []
        alarms = []
        clock = _finite_number(now)
        stamp = clock if sample_time is None else _finite_number(sample_time)
        pressure = _finite_number(pressure_mtorr)
        flow = _finite_number(flow_sccm)
        confirmed = _finite_number(confirmed_command_sccm)
        if confirmed is not None and confirmed < 0:
            confirmed = None
        safe_stopped = source_running is False and safe_to_stop is True
        target = None if not self._enabled and self._armed and safe_stopped else settings.setpoint_mtorr

        timing_valid = clock is not None and (self._last_now is None or clock >= self._last_now)
        if timing_valid:
            self._last_now = clock
        if (not timing_valid or stamp is None or stamp > clock or
                clock - stamp > settings.sample_timeout_s or
                (self._sample_time is not None and stamp < self._sample_time) or
                pressure is None or pressure <= 0):
            pressure = None
            faults.append("pressure_unavailable")
        low_alarm_limit = settings.pressure_min_mtorr + settings.pressure_alarm_margin_mtorr
        if self._startup_active and pressure is not None and pressure > low_alarm_limit:
            self._startup_active = False
        # A missing measurement is always a pressure trip. Do not describe that
        # state as bypassed. A later valid sample can finish the initial startup.
        low_pressure_bypass = self._startup_active and pressure is not None
        if pressure is not None and pressure < settings.pressure_min_mtorr and not low_pressure_bypass:
            faults.append("pressure_low")
        elif pressure is not None and pressure > settings.pressure_max_mtorr:
            faults.append("pressure_high")
        if flow is None and not flow_pending:
            faults.append("flow_unavailable")
        elif flow is not None and flow < settings.flow_min_sccm:
            faults.append("flow_low")
        elif flow is not None and flow > settings.flow_max_sccm:
            faults.append("flow_high")
        if pressure is not None:
            if pressure <= low_alarm_limit and not low_pressure_bypass:
                alarms.append("pressure_near_low")
            if pressure >= settings.pressure_max_mtorr - settings.pressure_alarm_margin_mtorr:
                alarms.append("pressure_near_high")
        if flow is not None:
            if flow <= settings.flow_min_sccm + settings.flow_alarm_margin_sccm:
                alarms.append("flow_near_low")
            if flow >= settings.flow_max_sccm - settings.flow_alarm_margin_sccm:
                alarms.append("flow_near_high")

        def decision(mode, command, p=0.0, i=0.0, d=0.0):
            return ControlDecision(
                mode=mode, command_sccm=command, effective_setpoint_mtorr=target,
                faults=tuple(faults), alarms=tuple(alarms),
                shutdown_requested=self._armed and not safe_stopped and
                (bool(faults) or not self._enabled),
                pressure_mtorr=pressure, flow_sccm=flow,
                p_term_sccm=p, i_term_sccm=i, d_term_sccm=d,
                low_pressure_bypass=low_pressure_bypass)

        if not self._armed:
            return decision("monitor", None)
        if pressure is None or pressure > settings.pressure_max_mtorr:
            self.reset_history()
            return decision("pressure_trip", 0.0)
        if not self._enabled and safe_stopped:
            self.reset_history()
            return decision("stopped", 0.0)
        if pressure_pending or flow_pending:
            return decision("communication_hold", None, i=self._integral,
                            d=-settings.kd * self._derivative)
        if confirmed is None:
            faults.append("command_unavailable")
        if flow is None or confirmed is None:
            self.reset_history()
            hold = None if confirmed is None else min(confirmed, settings.flow_max_sccm)
            return decision("fault_hold", hold)

        def clamp(value):
            return max(settings.flow_min_sccm, min(value, settings.flow_max_sccm))

        error = target - pressure
        p_term = settings.kp * error
        dt = None if self._sample_time is None else stamp - self._sample_time
        first = dt is None or dt > settings.sample_timeout_s
        if first:
            derivative = 0.0
            integral = clamp(confirmed) - p_term if settings.ki > 0 else 0.0
        else:
            derivative = self._derivative
            integral = self._integral
            if dt > 0:
                slope = (pressure - self._pressure) / dt
                alpha = dt / (settings.derivative_filter_s + dt)
                derivative += alpha * (slope - derivative)
        d_term = -settings.kd * derivative
        if not first and dt > 0 and settings.ki > 0:
            candidate = integral + settings.ki * error * (dt / 60.0)
            candidate_output = p_term + candidate + d_term
            # Integrate up to a limit, but never farther into saturation. If
            # P/D already saturate the output, retain I until it can unwind.
            current_output = p_term + integral + d_term
            if not math.isfinite(candidate) or not math.isfinite(candidate_output):
                integral = candidate_output  # Report numeric failure below.
            elif candidate_output > settings.flow_max_sccm and error > 0:
                if current_output < settings.flow_max_sccm:
                    integral = settings.flow_max_sccm - p_term - d_term
            elif candidate_output < settings.flow_min_sccm and error < 0:
                if current_output > settings.flow_min_sccm:
                    integral = settings.flow_min_sccm - p_term - d_term
            else:
                integral = candidate
        output = p_term + integral + d_term
        if not all(math.isfinite(value) for value in (p_term, integral, d_term, output)):
            faults.append("pid_nonfinite")
            self.reset_history()
            return decision("fault_hold", min(confirmed, settings.flow_max_sccm))
        if first or dt > 0:
            self._sample_time = stamp
            self._pressure = pressure
            self._integral = integral
            self._derivative = derivative
        mode = "protecting" if not self._enabled or (faults and not safe_stopped) else "regulating"
        return decision(mode, clamp(output), p_term, integral, d_term)
