"""Vacuum shutdown observations, independent of source startup pressure policy."""
from __future__ import annotations

import json
import math
import time


class SourceVacuum:
    """Stop assertions escalate immediately; only advancing ticks clear them.

    A publisher can assert shutdown after its control worker stalls, without a
    new heartbeat sequence. Such assertions still request OFF. Cached healthy
    packets, disconnects, and a new boot baseline cannot clear an old request.
    """
    def __init__(self, *, clock=time.monotonic, timeout_seconds=3.0):
        if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError("Vacuum freshness timeout must be finite and positive.")
        self.clock, self.timeout_seconds = clock, timeout_seconds
        self.boot_id = self.sequence = self.updated = None
        self._retired_boots = set()
        self.shutdown_requested = False
        self.request_id = self.request_boot = self.request_at = None
        self.reason = ""
        self.error = None

    def disconnect(self):
        self.updated = None
        self.error = "Vacuum connection lost."

    def observe(self, payload, received_at=None):
        now = self.clock() if received_at is None else received_at
        try:
            value = json.loads(payload) if isinstance(payload, (bytes, bytearray, str)) else payload
            if not isinstance(value, dict):
                raise ValueError("Vacuum state must be an object.")
            heartbeat, control = value.get("heartbeat"), value.get("control")
            if not isinstance(control, dict):
                raise ValueError("Vacuum control state is missing.")
            # Malformed heartbeat data never grants health or clears a request,
            # but an explicit shutdown assertion must still reach the source.
            requested = control.get("shutdown_requested") is True
            request_id = control.get("shutdown_request_id")
            if request_id is not None and (not isinstance(request_id, str) or not request_id):
                request_id = None
            if not isinstance(heartbeat, dict):
                if requested:
                    self._request(request_id, None, now, control)
                raise ValueError("Vacuum heartbeat is missing.")
            boot, sequence = heartbeat.get("boot_id"), heartbeat.get("sequence")
            if (not isinstance(boot, str) or not boot or type(sequence) is not int or sequence < 0):
                if requested:
                    self._request(request_id, None, now, control)
                raise ValueError("Vacuum heartbeat is invalid.")
            if boot in self._retired_boots:
                return
            if boot != self.boot_id:
                if self.boot_id is not None:
                    self._retired_boots.add(self.boot_id)
                self.boot_id, self.sequence = boot, sequence
                self.updated = None
                if requested:
                    self._request(request_id, boot, now, control)
                return
            if sequence < self.sequence:
                return
            if requested:
                self._request(request_id, boot, now, control)
            if sequence == self.sequence:
                return
            self.sequence = sequence
            if not 0 <= self.clock() - now <= self.timeout_seconds:
                return  # A delayed queued observation cannot clear a request.
            self.updated, self.error = now, None
            if not requested and control.get("shutdown_requested") is False:
                self.shutdown_requested = False
                self.request_id = self.request_boot = self.request_at = None
                self.reason = ""
        except (ValueError, TypeError, UnicodeError) as exc:
            self.updated = None
            self.error = str(exc)

    def _request(self, request_id, boot, now, control):
        if (not self.shutdown_requested or request_id != self.request_id or boot != self.request_boot):
            self.request_at = now
        self.shutdown_requested = True
        self.request_id, self.request_boot = request_id, boot
        details = control.get("faults") or control.get("alarms") or []
        detail = "; ".join(item for item in details if isinstance(item, str)) if isinstance(details, list) else ""
        self.reason = "Vacuum controller requested source shutdown" + (": " + detail if detail else ".")

    def fresh(self):
        return self.updated is not None and 0 <= self.clock() - self.updated <= self.timeout_seconds

    def acknowledgement(self, safe):
        if safe and self.shutdown_requested and self.request_boot == self.boot_id:
            return self.request_id
        return None

    def status(self):
        return dict(fresh=self.fresh(), boot_id=self.boot_id, sequence=self.sequence,
                    shutdown_requested=self.shutdown_requested, shutdown_request_id=self.request_id,
                    reason=self.reason, error=self.error, startup_pressure_gating=False)
