"""Vacuum alarm liveness and nonblocking Windows audio, independent of Tk/DDS."""
from __future__ import annotations

import copy
import io
import math
import os
import struct
import tempfile
import threading
import time
import wave
from dataclasses import dataclass
from typing import Callable


@dataclass(frozen=True)
class AlarmSnapshot:
    armed: bool
    healthy: bool
    alarm_active: bool
    reason: str
    state: dict | None
    regulation_enabled: bool | None = None


def alarm_audio_mode(snapshot: AlarmSnapshot, *, control: dict | None = None, test: bool = False) -> str:
    """Select sound independently of visual diagnostics.

    Remote viewers use the last enabled state proven by controller progress.
    The local controller may supply its authoritative current control state,
    including an explicit disable before the next heartbeat is published.
    Unknown state retains watchdog alarms; silence requires a known disable.
    """
    if test:
        return "alarm"
    if not snapshot.armed:
        return "off"
    enabled = snapshot.regulation_enabled
    if control is not None and type(control.get("enabled")) is bool:
        enabled = control["enabled"]
    if enabled is False:
        return "off"
    observed = control if control is not None else (snapshot.state or {}).get("control", {})
    if snapshot.alarm_active or observed.get("alarm_active") or observed.get("alarms") or observed.get("faults"):
        return "alarm"
    if snapshot.healthy and enabled is True and observed.get("low_pressure_bypass") is True:
        return "startup"
    return "off"


class AlarmMonitor:
    """Require controller progress, rather than repeated DDS cached publications.

    The first heartbeat after startup, reconnect or a controller restart is only
    a baseline. A second, advancing sequence proves that the controller is alive.
    All timeouts use this computer's monotonic clock, never remote wall clocks.
    Call this object from one owner thread, or provide external synchronization.
    """

    def __init__(self, timeout_s: float = 5.0, *, clock: Callable[[], float] = time.monotonic):
        if not math.isfinite(timeout_s) or timeout_s <= 0:
            raise ValueError("The watchdog timeout must be finite and positive.")
        self.timeout_s = timeout_s
        self._clock = clock
        self._armed = False
        self._started = 0.0
        self._last_progress: float | None = None
        self._boot: str | None = None
        self._sequence: int | None = None
        self._proven = False
        self._problem: str | None = None
        self._state: dict | None = None
        self._regulation_enabled: bool | None = None

    def start(self) -> None:
        self._armed = True
        self._started = self._clock()
        self._last_progress = None
        self._boot = self._sequence = None
        self._proven = False
        self._problem = None
        self._state = None
        self._regulation_enabled = None

    def stop(self) -> None:
        self._armed = False
        self._state = None
        self._proven = False
        self._regulation_enabled = None

    def disconnect(self, reason: str = "DDS disconnected") -> None:
        """Invalidate a connection without silently disarming its watchdog."""
        self._boot = self._sequence = None
        self._proven = False
        self._state = None
        self._problem = reason

    def invalidate(self, reason: str) -> None:
        self._proven = False
        self._problem = reason
        self._state = None

    def observe(self, state: dict) -> None:
        if not self._armed:
            return
        try:
            heartbeat = state["heartbeat"]
            boot, sequence = heartbeat["boot_id"], heartbeat["sequence"]
            control = state["control"]
            if not isinstance(boot, str) or not boot.strip():
                raise ValueError("missing controller boot identity")
            if type(sequence) is not int or sequence < 0:
                raise ValueError("invalid controller heartbeat sequence")
            if not isinstance(control, dict) or type(control.get("alarm_active")) is not bool:
                raise ValueError("missing controller alarm status")
            if "enabled" in control and type(control["enabled"]) is not bool:
                raise ValueError("invalid controller regulation-enabled state")
            for name in ("alarms", "faults"):
                if not isinstance(control.get(name), list) or not all(isinstance(item, str) for item in control[name]):
                    raise ValueError(f"invalid controller {name}")
        except (KeyError, TypeError, ValueError) as exc:
            self.invalidate(f"Invalid vacuum status: {exc}")
            return
        if boot != self._boot:
            self._boot, self._sequence = boot, sequence
            self._state = copy.deepcopy(state)
            self._proven = False
        elif sequence > self._sequence:
            self._sequence = sequence
            self._last_progress = self._clock()
            self._state = copy.deepcopy(state)
            self._proven = True
            self._problem = None
            # Cached, duplicate, reordered and new-boot baseline packets cannot
            # mute an active controller's watchdog. Missing legacy metadata is
            # unknown rather than an inferred disabled state.
            self._regulation_enabled = control.get("enabled")
        elif sequence == self._sequence and self._state is not None:
            # The publisher can discover a fault while the control worker is
            # stalled. Accept escalation without treating publication as proof
            # of progress or replacing the last control tick's measurements.
            previous = self._state["control"]
            previous["alarm_active"] = previous["alarm_active"] or control["alarm_active"]
            for name in ("alarms", "faults"):
                previous[name] = list(dict.fromkeys(previous[name] + control[name]))
            if control.get("readings_valid") is False:
                # Sample freshness may expire before the control heartbeat.
                # Invalidate displayed data immediately; only an advancing
                # controller update can supply measurements again.
                previous["readings_valid"] = False
                for name in ("pressure_mtorr", "flow_sccm", "command_sccm"):
                    previous[name] = None
        # Repeated or reordered publications cannot keep a frozen worker alive,
        # replace a newer alarm with an older clear state, or clear an error.

    def snapshot(self) -> AlarmSnapshot:
        if not self._armed:
            return AlarmSnapshot(False, False, False, "Monitoring stopped", None)
        anchor = self._last_progress if self._last_progress is not None else self._started
        timed_out = self._clock() - anchor >= self.timeout_s
        healthy = self._proven and not timed_out and self._problem is None
        control = self._state.get("control", {}) if self._state is not None else {}
        reported = bool(control.get("alarm_active") or control.get("alarms") or control.get("faults"))
        if self._problem:
            reason = self._problem
        elif timed_out:
            reason = "Controller heartbeat lost: no advancing control updates"
        elif not healthy:
            reason = "Waiting for an advancing controller heartbeat"
        elif reported:
            reason = "; ".join(dict.fromkeys(control.get("faults", []) + control.get("alarms", []))) or "Controller alarm"
        else:
            reason = "Controller heartbeat healthy"
        return AlarmSnapshot(True, healthy, reported or timed_out or bool(self._problem), reason,
                             copy.deepcopy(self._state) if healthy else None, self._regulation_enabled)


def alarm_wave_bytes(*, frequency_hz: float = 1500.0, period_s: float = 2.0,
                     duty_cycle: float = 0.5, sample_rate: int = 24000) -> bytes:
    """One repeating PCM cycle: by default a 1 s sine tone and 1 s silence."""
    if not all(math.isfinite(value) for value in (frequency_hz, period_s, duty_cycle)):
        raise ValueError("Alarm tone settings must be finite.")
    if not 0 < frequency_hz < sample_rate / 2 or not 0 < period_s <= 60 or not 0 < duty_cycle <= 1:
        raise ValueError("Invalid alarm tone frequency, period or duty cycle.")
    count = round(sample_rate * period_s)
    tone_count = round(count * duty_cycle)
    fade = max(1, min(round(sample_rate * 0.005), tone_count // 2))
    samples = bytearray(count * 2)
    for index in range(tone_count):
        envelope = min(1.0, index / fade, (tone_count - 1 - index) / fade)
        amplitude = round(0.35 * 32767 * envelope * math.sin(2 * math.pi * frequency_hz * index / sample_rate))
        struct.pack_into("<h", samples, index * 2, amplitude)
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(sample_rate)
        output.writeframes(samples)
    return buffer.getvalue()


def _windows_player(path: str | None) -> None:
    import winsound
    flags = winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_LOOP | winsound.SND_NODEFAULT
    winsound.PlaySound(path, flags if path is not None else 0)


class AlarmTone:
    """One tone owner per process; file creation and playback run off the caller.

    Windows PlaySound is process-wide. The owning GUI/service should therefore
    share this object with its views, rather than create competing tone players.
    A desktop audio device/session is required; inspect ``error`` for failures.
    """

    def __init__(self, *, player: Callable[[str | None], None] | None = None):
        self._player = player or _windows_player
        self._condition = threading.Condition()
        self._desired = "off"
        self._closed = False
        self._revision = 0
        self._error: str | None = None
        self._worker = threading.Thread(target=self._run, name="vacuum-alarm-audio", daemon=True)
        self._worker.start()

    @property
    def error(self) -> str | None:
        with self._condition:
            return self._error

    def set_active(self, active: bool) -> None:
        """Compatibility interface for callers that only use the alarm tone."""
        self.set_mode("alarm" if active else "off")

    def set_mode(self, mode: str) -> None:
        if mode not in {"off", "startup", "alarm"}:
            raise ValueError("Audio mode must be off, startup or alarm.")
        with self._condition:
            if self._closed or mode == self._desired:
                return
            self._desired = mode
            self._revision += 1
            self._condition.notify()

    def close(self) -> None:
        # Nonblocking for Tk; the owner may join _worker outside the UI if needed.
        with self._condition:
            self._closed = True
            self._condition.notify()

    def _run(self) -> None:
        paths = {}
        revision = 0
        playing = False
        try:
            while True:
                with self._condition:
                    self._condition.wait_for(lambda: self._closed or revision != self._revision)
                    if self._closed:
                        break
                    desired, revision = self._desired, self._revision
                try:
                    if desired != "off":
                        if desired not in paths:
                            with tempfile.NamedTemporaryFile(prefix="chamber-vacuum-alarm-", suffix=".wav", delete=False) as output:
                                paths[desired] = output.name
                                output.write(alarm_wave_bytes(frequency_hz=1000, period_s=1, duty_cycle=0.15)
                                             if desired == "startup" else alarm_wave_bytes())
                        self._player(paths[desired])
                        playing = True
                    elif playing:
                        self._player(None)
                        playing = False
                    with self._condition:
                        self._error = None
                except Exception as exc:
                    with self._condition:
                        self._error = f"Alarm audio unavailable: {exc}"
        finally:
            if playing:
                try:
                    self._player(None)
                except Exception as exc:
                    with self._condition:
                        self._error = f"Cannot stop alarm audio: {exc}"
            for path in paths.values():
                try:
                    os.unlink(path)
                except OSError:
                    pass
