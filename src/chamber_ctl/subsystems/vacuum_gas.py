"""Explicit gas permission and verified zero-demand reconciliation.

Permission is process-local and starts disabled. An operator may inhibit new
positive writes from a DDS callback without waiting for serial I/O. The serial
worker owns zero commands and reconciles an explicit OFF request on every inlet.
"""

import math
import secrets
import threading
import time

from chamber_ctl.subsystems.vacuum_provider import VacuumProvider, status_to_dict


class GasFlowGate:
    def __init__(self, *, clock=time.time, initial_generation=None):
        if initial_generation is not None and (
                isinstance(initial_generation, bool) or not isinstance(initial_generation, int) or initial_generation < 0):
            raise ValueError("Gas permission generation must be a nonnegative integer")
        self._lock = threading.Lock()
        self._clock = clock
        self._enabled = False
        # A new process must not accept an enable or command captured during a
        # previous controller incarnation, even if its small counter matched.
        self._generation = secrets.randbits(48) if initial_generation is None else initial_generation
        self._stop_requested = False
        self._stop_confirmed = False
        self._zero_confirmed = set()
        self._failures = {}

    @property
    def enabled(self):
        with self._lock:
            return self._enabled

    @property
    def generation(self):
        with self._lock:
            return self._generation

    def enable(self, expected_generation=None):
        """Grant permission without opening a valve or restoring an old demand."""
        if expected_generation is not None and (
                isinstance(expected_generation, bool) or not isinstance(expected_generation, int) or expected_generation < 0):
            raise ValueError("Gas permission generation must be a nonnegative integer")
        with self._lock:
            if expected_generation is not None and expected_generation != self._generation:
                raise ValueError("Gas permission changed; enable was not replayed")
            if self._stop_requested and not self._stop_confirmed:
                raise ValueError("Cannot enable gas until zero demand is confirmed for every MFC")
            if not self._enabled:
                self._generation += 1
            self._enabled = True
            self._stop_requested = False
            self._stop_confirmed = False
            self._zero_confirmed.clear()
            self._failures.clear()
            return self._generation

    def inhibit(self):
        """Immediately revoke permission; the serial worker subsequently zeros."""
        with self._lock:
            self._enabled = False
            self._generation += 1
            self._stop_requested = True
            self._stop_confirmed = False
            self._zero_confirmed.clear()
            self._failures.clear()
            return self._generation

    def allows_positive(self, expected_generation=None):
        if expected_generation is not None and (
                isinstance(expected_generation, bool) or not isinstance(expected_generation, int) or expected_generation < 0):
            return False
        with self._lock:
            return self._enabled and (
                expected_generation is None or expected_generation == self._generation)

    def state(self):
        """Report command permission and zero-setpoint verification separately.

        A confirmed zero demand is not a claim that gas already in the chamber
        has vanished. Measured flow and pressure remain separate observations.
        """
        with self._lock:
            return dict(gas_flow_enabled=self._enabled, gas_generation=self._generation,
                        gas_stop_pending=self._stop_requested and not self._stop_confirmed,
                        gas_stop_confirmed=self._stop_requested and self._stop_confirmed,
                        gas_faults=[self._failures[key] for key in sorted(self._failures)])

    def reconcile_zero(self, provider, snapshot=None, *, force=False):
        """Worker-only: attempt zero on every inlet covered by an explicit OFF.

        Each call makes at most one zero attempt per inlet. A later worker cycle
        may retry an unconfirmed zero or a newly observed nonzero demand while
        OFF remains in force. No positive command is queued or replayed.
        """
        with self._lock:
            if self._enabled or not self._stop_requested:
                return True, "No gas-off reconciliation requested"
            generation = self._generation
            confirmed = set() if force else set(self._zero_confirmed)
        try:
            if snapshot is None:
                snapshot = provider.get_hardware_status()
            observed = status_to_dict(snapshot, now=self._clock(), stale_after_s=provider.config.stale_after_s)
            readings = {item["channel_id"]: item for item in observed["mfcs"]}
        except Exception:
            # Failed observations cannot prevent an explicitly requested stop.
            readings = {}
        failures = {}
        current_ids = {item.channel_id for item in provider.config.mfcs}
        confirmed.intersection_update(current_ids)
        for channel in provider.config.mfcs:
            identifier = channel.channel_id
            reading = readings.get(identifier, {})
            if identifier in confirmed and reading.get("connected") is True and reading.get("setpoint") == 0:
                continue
            try:
                ok, message = provider.stop_mfc_flow(identifier)
            except Exception as exc:
                ok, message = False, str(exc)
            if ok:
                confirmed.add(identifier)
            else:
                confirmed.discard(identifier)
                failures[identifier] = f"Cannot confirm gas OFF for {identifier}: {message}"
        with self._lock:
            if generation != self._generation or self._enabled:
                return False, "Gas permission changed during zero verification"
            self._zero_confirmed = confirmed
            self._failures = failures
            self._stop_confirmed = confirmed == current_ids
            if self._stop_confirmed:
                return True, "Zero demand confirmed for every configured MFC"
            return False, "; ".join(failures.values()) or "Gas OFF is not yet confirmed"


class GatedVacuumProvider(VacuumProvider):
    """Apply the same gas permission to manual and automatic positive writes."""

    def __init__(self, provider, gate):
        self.provider = provider
        self.gate = gate
        self.config = provider.config

    def start(self):
        return self.provider.start()

    def stop(self):
        return self.provider.stop()

    def refresh_hardware_status(self):
        return self.provider.refresh_hardware_status()

    def get_hardware_status(self):
        return self.provider.get_hardware_status()

    def stop_mfc_flow(self, channel_id):
        return self.provider.stop_mfc_flow(channel_id)

    def _superseded(self, channel_id):
        try:
            ok, message = self.provider.stop_mfc_flow(channel_id)
        except Exception as exc:
            ok, message = False, str(exc)
        detail = "zero demand confirmed" if ok else f"zero demand unconfirmed: {message}"
        return False, f"Gas permission changed during the command; {detail}"

    def set_mfc_setpoint(self, channel_id, value, *, expected_generation=None):
        try:
            valid = isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
        except OverflowError:
            valid = False
        if not valid:
            return False, "MFC setpoint must be a finite number"
        if value <= 0:
            return self.provider.set_mfc_setpoint(channel_id, value)
        generation = self.gate.generation if expected_generation is None else expected_generation
        if not self.gate.allows_positive(generation):
            return False, "Gas flow is disabled or permission changed; enable gas before requesting positive flow"
        try:
            result = self.provider.set_mfc_setpoint(channel_id, value)
        except Exception:
            if not self.gate.allows_positive(generation):
                return self._superseded(channel_id)
            raise
        # An operation already inside a serial exchange cannot be unsent. OFF
        # remains prompt because the permission lock never spans I/O, and this
        # inlet is zeroed before reporting a superseded positive demand.
        if not self.gate.allows_positive(generation):
            return self._superseded(channel_id)
        return result
