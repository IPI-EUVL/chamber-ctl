"""Optional pulse/report monitoring for a particular source and capture session.

Acquisition publishes observations. Only the source decides when missing reports
are a reason to stop; blocked operation and laser warmup require no pulse reports.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
import time
import uuid

from euv_acquisition.health import AcquisitionHealth


@dataclass(frozen=True)
class SourceMonitorBinding:
    session_id: uuid.UUID
    run_id: uuid.UUID
    provider_id: uuid.UUID
    capture_session_id: uuid.UUID
    source_kind: str
    source_id: str
    timeout_seconds: float = 0.25
    grace_seconds: float = 5.0
    health_timeout_seconds: float = 1.0
    endpoint: str = "acquisition_health"

    def __post_init__(self):
        for name in ("session_id", "run_id", "provider_id", "capture_session_id"):
            if not isinstance(getattr(self, name), uuid.UUID):
                raise ValueError(f"{name} must be a UUID.")
        for name in ("source_kind", "source_id", "endpoint"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip() or len(value.encode()) > 256:
                raise ValueError(f"{name} must be nonempty bounded text.")
        for name in ("timeout_seconds", "grace_seconds", "health_timeout_seconds"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
                raise ValueError(f"{name} must be finite and positive.")

    @classmethod
    def from_dict(cls, value):
        value = dict(value)
        for key in ("session_id", "run_id", "provider_id", "capture_session_id"):
            value[key] = uuid.UUID(str(value[key]))
        return cls(**value)


class SourcePulseMonitor:
    def __init__(self, binding: SourceMonitorBinding, *, clock=time.monotonic):
        self.binding = binding
        self.clock = clock
        self._health = None
        self._received = None
        self._window_started = None
        self._seen_progress = False
        self._last_sequence = None
        self._last_progress = None

    def observe(self, payload, received_at=None):
        health = AcquisitionHealth.decode(bytes(payload))
        if health.session_id != self.binding.capture_session_id:
            return  # An older capture cannot renew this monitor.
        now = self.clock() if received_at is None else received_at
        if not math.isfinite(now) or now > self.clock():
            raise ValueError("Invalid monitor receive time.")
        if self._received is not None and now < self._received:
            return
        self._health, self._received = health, now
        if health.last_sequence is not None and (self._last_sequence is None or health.last_sequence > self._last_sequence):
            self._last_sequence, self._last_progress = health.last_sequence, now

    def check(self, *, expected):
        now = self.clock()
        if not expected:
            self._window_started = None
            self._seen_progress = False
            return None
        if self._window_started is None:
            self._window_started = now
        health = self._health
        fresh = self._received is not None and 0 <= now - self._received <= self.binding.health_timeout_seconds
        progressing = (health is not None and health.capture_active and health.last_sequence is not None
                       and health.last_pulse_age_seconds is not None and self._last_progress is not None
                       and self._last_progress >= self._window_started
                       and now - self._last_progress <= self.binding.timeout_seconds
                       and health.last_pulse_age_seconds + max(0.0, now - self._received) <= self.binding.timeout_seconds)
        if fresh and progressing:
            self._seen_progress = True
            return None
        if not self._seen_progress and now - self._window_started < self.binding.grace_seconds:
            return None
        if not fresh:
            return "Source pulse monitor stopped publishing fresh health."
        if health is None or not health.capture_active:
            return "Source pulse monitor capture is no longer active."
        return "Expected source pulse reports stopped."

    def status(self):
        return {"provider_id": str(self.binding.provider_id),
                "capture_session_id": str(self.binding.capture_session_id),
                "run_id": str(self.binding.run_id), "source_kind": self.binding.source_kind,
                "source_id": self.binding.source_id, "observation": "capture_report_progress",
                "expected": self._window_started is not None,
                "health_age_seconds": None if self._received is None else max(0.0, self.clock() - self._received)}
