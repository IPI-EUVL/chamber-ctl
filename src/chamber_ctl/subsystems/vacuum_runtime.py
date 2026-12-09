"""Serial-worker integration for pressure regulation; no GUI or DDS operations."""

import math
import threading
import time
import uuid
from dataclasses import asdict

from chamber_ctl.subsystems.vacuum_control import PressureControlSettings, PressureRegulator
from chamber_ctl.subsystems.vacuum_provider import status_to_dict


MBAR_TO_MTORR = 750.061683


def sccm_factor(units):
    if units.upper() == "SCCM":
        return 1.0
    if units.upper() == "SLPM":
        return 1000.0
    raise ValueError("Pressure control requires verified SCCM or SLPM units")


def _communication_pending(item, now, timeout):
    """A missed exchange gets only the remaining lifetime of its last good read."""
    stamp = item.get("last_sample_time")
    return bool(item.get("communication_error") and isinstance(stamp, (int, float))
                and not isinstance(stamp, bool) and math.isfinite(stamp)
                and 0 <= now - stamp <= timeout)


class SourceInterlock:
    """Fresh advancing source reports; old safe-stop confirmations cannot release gas."""

    def __init__(self, timeout_s=3.0):
        self.timeout_s = timeout_s
        self.boot_id = None
        self.sequence = None
        self.updated = None
        self.report = None
        self._retired_boots = set()
        self._lock = threading.RLock()
        self._connected = True

    def invalidate(self, *, connected=None):
        """Discard permission across DDS loss; cached sequence cannot restore it."""
        with self._lock:
            if connected is not None:
                self._connected = bool(connected)
            self.updated = self.report = None

    def observe(self, report, now):
        with self._lock:
            self._observe(report, now)

    def _observe(self, report, now):
        if not self._connected:
            return
        required = {"boot_id", "sequence", "running", "safe_to_stop_flow", "shutdown_request_id"}
        if not isinstance(report, dict) or set(report) != required:
            raise ValueError("Invalid vacuum source interlock report")
        if not isinstance(report["boot_id"], str) or not report["boot_id"]:
            raise ValueError("Source boot_id must be nonempty")
        seq = report["sequence"]
        if isinstance(seq, bool) or not isinstance(seq, int) or seq < 0:
            raise ValueError("Source sequence must be a nonnegative integer")
        if not isinstance(report["running"], bool) or not isinstance(report["safe_to_stop_flow"], bool):
            raise ValueError("Source running and safe_to_stop_flow must be booleans")
        if report["running"] and report["safe_to_stop_flow"]:
            raise ValueError("A running source cannot confirm safe gas shutdown")
        if report["shutdown_request_id"] is not None and (
                not isinstance(report["shutdown_request_id"], str) or not report["shutdown_request_id"]):
            raise ValueError("Invalid shutdown request acknowledgement")
        if isinstance(now, bool) or not isinstance(now, (int, float)) or not math.isfinite(now):
            raise ValueError("Invalid source receipt time")
        if report["boot_id"] in self._retired_boots:
            return
        if self.boot_id != report["boot_id"]:
            if self.boot_id is not None:
                self._retired_boots.add(self.boot_id)
            self.boot_id, self.sequence = report["boot_id"], seq
            self.updated = self.report = None
            return
        if seq <= self.sequence:
            # A cached unsafe report may remove permission, never grant it or
            # refresh the worker heartbeat that makes a safe ACK authoritative.
            if report["running"] or not report["safe_to_stop_flow"]:
                self.updated = self.report = None
            return
        self.sequence, self.updated, self.report = seq, now, dict(report)

    def state(self, now, request_id):
        with self._lock:
            if not self._connected or self.updated is None or not 0 <= now - self.updated <= self.timeout_s:
                return None, False
            report = self.report
            safe = (not report["running"] and report["safe_to_stop_flow"] and
                    report["shutdown_request_id"] == request_id)
            running = report["running"] if report["running"] or report["safe_to_stop_flow"] else None
            return running, safe


class PressureRuntime:
    """One synchronous control step per fresh polling cycle, with bounded output ownership."""

    def __init__(self, provider, *, settings=None, save_settings=None,
                 clock=time.monotonic, wall_clock=time.time):
        self.provider = provider
        self.clock, self.wall_clock = clock, wall_clock
        self.save_settings = save_settings
        self.settings = None
        self.regulator = None
        self.source = SourceInterlock()
        self.shutdown_request_id = None
        self._shutdown_lock = threading.RLock()
        self._controller_fault = False
        self.error = None
        self.emergency = False
        self._last_trip = False
        self._zero_confirmed = set()
        self._decision = None
        self._sample_stamp = None
        self._sample_monotonic = None
        self._gas_shutdown_requested = False
        self.state = self._empty_state()
        if settings is not None:
            try:
                self.configure(settings, persist=False)
            except (TypeError, ValueError) as exc:
                self.error = f"Saved pressure settings invalid: {exc}"
                self.state.update(faults=[self.error], alarm_active=True)

    def _empty_state(self):
        return dict(configured=False, enabled=False, owns_output=False, mode="unconfigured",
                    settings=None, pressure_mtorr=None, setpoint_mtorr=None,
                    effective_setpoint_mtorr=None, flow_sccm=None, command_sccm=None,
                    alarm_active=False, alarms=[], faults=[], shutdown_requested=False,
                    shutdown_request_id=None, source_state="unknown", low_pressure_bypass=False,
                    communication_errors=[])

    @property
    def owns_output(self):
        return self.regulator is not None and self.regulator.armed

    def blocks_manual(self, channel_id):
        return self.owns_output and (self.emergency or channel_id == self.settings.mfc_id)

    def request_shutdown(self):
        """Reserve an identity without claiming that the control worker advanced."""
        with self._shutdown_lock:
            if self.shutdown_request_id is None:
                self.shutdown_request_id = str(uuid.uuid4())
            return self.shutdown_request_id

    def set_controller_fault(self, active):
        with self._shutdown_lock:
            self._controller_fault = bool(active)
            if active:
                self.request_shutdown()

    def _shutdown_state(self, requested):
        with self._shutdown_lock:
            requested = bool(requested or self._controller_fault)
            if requested:
                self.request_shutdown()
            else:
                self.shutdown_request_id = None
            return requested, self.shutdown_request_id

    def _validate_channels(self, settings):
        config = self.provider.config
        if settings.gauge_id not in {item.channel_id for item in config.gauges}:
            raise ValueError("Select a configured chamber gauge")
        mfc = next((item for item in config.mfcs if item.channel_id == settings.mfc_id), None)
        if mfc is None:
            raise ValueError("Select a configured MFC")
        if settings.flow_max_sccm > mfc.full_scale * sccm_factor(mfc.units):
            raise ValueError("Maximum control flow exceeds the commissioned MFC full scale")
        return mfc

    def configure(self, settings, *, persist=True):
        if isinstance(settings, dict):
            settings = PressureControlSettings.from_dict(settings)
        if not isinstance(settings, PressureControlSettings):
            raise ValueError("Invalid pressure settings")
        self._validate_channels(settings)
        active = self.owns_output
        if active and settings.kp == settings.ki == settings.kd == 0:
            raise ValueError("At least one PID gain must be positive while pressure control owns the output")
        if active and (settings.gauge_id != self.settings.gauge_id or settings.mfc_id != self.settings.mfc_id):
            raise ValueError("Stop regulation with a confirmed safe source before changing controlled devices")
        if persist and self.save_settings is not None:
            self.save_settings(settings)
        was_enabled = self.regulator.enabled if active else False
        if active:
            self.regulator.reconfigure(settings)
        else:
            self.regulator = PressureRegulator(settings)
        self.settings = settings
        self.error = None
        self.state = {**self.state, "settings": asdict(settings), "configured": True,
                      "setpoint_mtorr": settings.setpoint_mtorr,
                      "effective_setpoint_mtorr": settings.setpoint_mtorr,
                      "enabled": was_enabled, "owns_output": active}

    def enable(self, snapshot):
        if self.regulator is None:
            raise ValueError("Save pressure settings before starting regulation")
        self._validate_channels(self.settings)
        state = status_to_dict(snapshot, now=self.wall_clock(), stale_after_s=self.provider.config.stale_after_s)
        mfc = next(item for item in state["mfcs"] if item["channel_id"] == self.settings.mfc_id)
        gauge = next(item for item in state["gauges"] if item["channel_id"] == self.settings.gauge_id)
        if not gauge["connected"] or gauge["pressure_mbar"] is None or gauge.get("communication_error"):
            raise ValueError("A fresh chamber pressure is required to start regulation")
        if (not mfc["connected"] or not mfc["writes_enabled"] or not mfc.get("pid_ready")
                or mfc.get("communication_error")):
            raise ValueError("Verify MFC measurement units, setpoint units, gas and full scale before pressure control")
        if self.settings.kp == self.settings.ki == self.settings.kd == 0:
            raise ValueError("At least one PID gain must be positive")
        self.regulator.enable()

    def disable(self):
        if self.regulator is None:
            raise ValueError("Pressure control is not configured")
        if self.owns_output:
            self.request_shutdown()
        self.regulator.disable()

    def stop_for_gas_off(self):
        """An explicit gas override removes PID ownership, even while source runs.

        The caller inhibits positive writes and verifies all inlet zero commands.
        This method only resets control intent; a later gas enable cannot replay it.
        """
        if self.owns_output:
            self._gas_shutdown_requested = True
            self.request_shutdown()
            self.regulator = PressureRegulator(self.settings)
        self.emergency = False
        self._last_trip = False
        self._zero_confirmed.clear()
        self.state = {**self.state, "enabled": False, "owns_output": False,
                      "low_pressure_bypass": False}

    def tick(self, snapshot):
        if self.regulator is None:
            requested, identity = self._shutdown_state(False)
            self.state = {**self.state, "shutdown_requested": requested, "shutdown_request_id": identity}
            return self.state
        now, wall = self.clock(), self.wall_clock()
        settings = self.settings
        timeout = min(self.provider.config.stale_after_s, settings.sample_timeout_s)
        state = status_to_dict(snapshot, now=wall, stale_after_s=timeout)
        gauge = next((item for item in state["gauges"] if item["channel_id"] == settings.gauge_id), {})
        mfc = next((item for item in state["mfcs"] if item["channel_id"] == settings.mfc_id), {})
        pressure_pending = _communication_pending(gauge, wall, timeout)
        flow_pending = _communication_pending(mfc, wall, timeout)
        communication_errors = [f"{item.get('name', item.get('channel_id'))}: {item['communication_error']}"
            for item, pending in ((gauge, pressure_pending), (mfc, flow_pending)) if pending]
        pressure = gauge.get("pressure_mbar")
        pressure = pressure * MBAR_TO_MTORR if pressure is not None and pressure >= 0 else None
        factor = sccm_factor(mfc.get("units", "SCCM"))
        measured = mfc.get("measured_flow")
        flow = measured * factor if measured is not None and mfc.get("pid_ready") else None
        confirmed = mfc.get("setpoint")
        confirmed = confirmed * factor if confirmed is not None else None
        sample = gauge.get("last_sample_time")
        if sample is not None and sample != self._sample_stamp:
            self._sample_stamp = sample
            self._sample_monotonic = now - max(0.0, wall - sample)
        sample = self._sample_monotonic if sample is not None else None
        running, safe = self.source.state(now, self.shutdown_request_id)
        if safe:
            self._gas_shutdown_requested = False
        decision = self.regulator.step(pressure_mtorr=pressure, flow_sccm=flow,
            confirmed_command_sccm=confirmed, now=now, sample_time=sample,
            source_running=running, safe_to_stop=safe,
            pressure_pending=pressure_pending, flow_pending=flow_pending)
        self._decision = decision
        faults, alarms = list(decision.faults), list(decision.alarms)
        self.emergency = self.owns_output and decision.mode == "pressure_trip"
        output = decision.command_sccm
        mode = decision.mode
        self.error = None
        if self.emergency:
            if not self._last_trip:
                self._zero_confirmed.clear()
            # A pressure trip covers every configured gas inlet, including MFCs
            # whose setpoints were entered manually rather than by this PID.
            for item in state["mfcs"]:
                channel_id = item["channel_id"]
                if channel_id in self._zero_confirmed and item.get("setpoint") == 0 and item["connected"]:
                    continue
                try:
                    ok, message = self.provider.stop_mfc_flow(channel_id)
                except Exception as exc:
                    ok, message = False, str(exc)
                if ok:
                    self._zero_confirmed.add(channel_id)
                else:
                    self._zero_confirmed.discard(channel_id)
                    faults.append(f"Cannot confirm zero flow for {channel_id}: {message}")
        elif output is not None:
            self._zero_confirmed.clear()
            if output == 0 and decision.mode == "stopped":
                try:
                    ok, message = self.provider.stop_mfc_flow(settings.mfc_id)
                except Exception as exc:
                    ok, message = False, str(exc)
                if ok:
                    self.regulator = PressureRegulator(settings)
                else:
                    faults.append(f"Cannot confirm stopped flow: {message}")
            elif not mfc.get("pid_ready") or not mfc.get("writes_enabled") or not mfc.get("connected"):
                faults.append("MFC control unavailable; commanded flow is unconfirmed")
                self.regulator.reset_history()
            elif confirmed is None or not math.isclose(output, confirmed, abs_tol=1e-5, rel_tol=1e-5):
                try:
                    ok, message = self.provider.set_mfc_setpoint(settings.mfc_id, output / factor)
                except Exception as exc:
                    ok, message = False, str(exc)
                if not ok:
                    observed = self.provider.get_hardware_status()
                    failed = next((asdict(item) for item in observed.mfcs
                                   if item.channel_id == settings.mfc_id), {})
                    if _communication_pending(failed, self.wall_clock(), timeout):
                        # The write may have reached the MFC. Leave its outcome
                        # unknown and let the next ordinary read reconcile it;
                        # do not replay the command or replace it with zero.
                        communication_errors.append(f"Flow command awaiting readback: {message}")
                        mode = "communication_hold"
                    else:
                        faults.append(f"Flow command failed: {message}")
                        self.regulator.reset_history()
        self._last_trip = self.emergency
        request = self._gas_shutdown_requested or (self.owns_output and (
            bool(faults) or decision.shutdown_requested or (not self.regulator.enabled and not safe)))
        request, request_id = self._shutdown_state(request)
        # Publish observed setpoint separately: a failed write must never look confirmed.
        observed = self.provider.get_hardware_status()
        actual = next((item for item in observed.mfcs if item.channel_id == settings.mfc_id), None)
        actual_command = actual.setpoint * factor if actual and actual.connected and actual.setpoint is not None else None
        self.state = dict(configured=True, enabled=self.regulator.enabled, owns_output=self.owns_output,
            settings=asdict(settings), mode=mode, pressure_mtorr=decision.pressure_mtorr,
            setpoint_mtorr=settings.setpoint_mtorr, effective_setpoint_mtorr=decision.effective_setpoint_mtorr,
            flow_sccm=decision.flow_sccm, command_sccm=actual_command, requested_flow_sccm=output,
            p_term_sccm=decision.p_term_sccm, i_term_sccm=decision.i_term_sccm, d_term_sccm=decision.d_term_sccm,
            alarms=alarms, faults=faults, alarm_active=bool(faults or alarms), shutdown_requested=request,
            low_pressure_bypass=decision.low_pressure_bypass,
            shutdown_request_id=request_id,
            communication_errors=communication_errors,
            source_state="unknown" if running is None else "running" if running else "stopped")
        return self.state
