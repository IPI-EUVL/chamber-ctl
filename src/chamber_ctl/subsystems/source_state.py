"""Deterministic source sequencing, independent of DDS and hardware drivers.

Readiness is device-reported and phase position is modeled. Neither constitutes
an optical measurement. A beam permit belongs to one fresh source session.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
import time
import uuid


@dataclass(frozen=True)
class SourceAction:
    id: int
    kind: str


class SourceStateMachine:
    def __init__(self, *, clock=time.monotonic, permit_seconds=2.0,
                 stale_seconds=2.0, command_seconds=25.0, startup_seconds=120.0):
        if any(not math.isfinite(value) or value <= 0 for value in
               (permit_seconds, stale_seconds, command_seconds, startup_seconds)):
            raise ValueError("Source timeouts must be positive.")
        self.clock = clock
        self.permit_seconds = permit_seconds
        self.stale_seconds = stale_seconds
        self.command_seconds = command_seconds
        self.startup_seconds = startup_seconds
        self.state = "off"
        self.reason = ""
        self.cleanup_reason = ""
        self.session_id = None
        self.owner_claim = None
        self.run_id = None
        self.permit_until = None
        self.claims_held = False
        self.cleanup_failed = False
        self.fault_latched = False
        self.fault_observation = None
        self.laser = None
        self.target = None
        self.laser_at = self.target_at = float("-inf")
        self.pending = None
        self._actions = []
        self._counter = 0
        self._stage = "idle"
        self._stopping = False
        self._cancel_sent = False
        self._deadline = 0.0
        self._started = 0.0
        self._off_after = 0.0
        self._laser_expected = False
        self._laser_on_seen = False
        self._target_expected = False
        self._target_seen_running = False
        self._target_start_after = float("-inf")
        self._wait_deadline = 0.0
        self._on_after = 0.0
        self._phase_after = 0.0
        self._phase_next = "ready"
        self._closing = False
        self._retired_runs = set()
        self.frequency_hz = None

    def take_actions(self):
        actions, self._actions = self._actions, []
        return actions

    def update_laser(self, value, received_at=None):
        self.laser = dict(value)
        self.laser_at = self.clock() if received_at is None else received_at

    def update_target(self, value, received_at=None):
        self.target = dict(value)
        self.target_at = self.clock() if received_at is None else received_at
        if (self._target_expected and not self._stopping and not self.fault_latched
                and self._fresh(self.target_at) and self.target_at >= self._target_start_after):
            if self._target_ready():
                self._target_seen_running = True
            elif self._target_seen_running or self.target.get("profile_completed") is True:
                startup = self.state in ("starting", "warming")
                if self.target.get("profile_completed") is True:
                    reason = "Target profile completed all configured repetitions"
                else:
                    reason = "Target profile stopped"
                reason += " during source startup." if startup else " while the source was active."
                self.stop(reason, fault=True)

    def _fresh(self, received):
        return 0 <= self.clock() - received <= self.stale_seconds

    def _connected(self):
        return bool(self.laser and self.laser.get("waveform_connected") is True
                    and self.laser.get("chopper_connected") is True)

    def _chopper_ready(self):
        return bool(self.laser and self.laser.get("chopper_on") is True
                    and self.laser.get("chopper_at_target") is True
                    and self.laser.get("chopper_settled") is True
                    and not self.laser.get("chopper_starting_up", True))

    def _target_ready(self):
        return bool(self.target and self.target.get("is_running") is True
                    and not self.target.get("is_homing", False)
                    and not self.target.get("is_jogging", False))

    def _readiness_loss_reason(self):
        if not self._target_ready():
            return "Target motion profile is no longer running (homing and jogging do not qualify)."
        laser = self.laser or {}
        if laser.get("chopper_on") is not True:
            return "Chopper reported OFF while the laser was enabled."
        if laser.get("chopper_at_target") is not True:
            measured = laser.get("chopper_frequency_hz")
            expected = laser.get("expected_output_frequency_hz")
            tolerance = laser.get("output_frequency_tolerance_hz")
            if all(isinstance(value, (int, float)) and not isinstance(value, bool)
                   and math.isfinite(value) for value in (measured, expected, tolerance)):
                return (f"Chopper output frequency {measured:g} Hz is outside "
                        f"{expected:g} +/- {tolerance:g} Hz.")
            return "Chopper output frequency readiness was lost; measured/expected output frequency is unavailable."
        return "Chopper settling readiness was lost while the laser was enabled."

    def _phase_is(self, key):
        if not self.laser:
            return False
        current, target = self.laser.get("current_phase"), self.laser.get(key)
        return (isinstance(current, (int, float)) and isinstance(target, (int, float))
                and math.isfinite(current) and math.isfinite(target)
                and abs(current - target) <= 0.01)

    def start(self, owner_claim, *, frequency_hz=None):
        if self.state not in ("off", "faulted") or self.claims_held or self.pending or self.cleanup_failed:
            raise ValueError("Source is busy or previous cleanup is not confirmed.")
        if not isinstance(owner_claim, uuid.UUID):
            raise ValueError("Source start requires an activity claim UUID.")
        if frequency_hz is not None and (isinstance(frequency_hz, bool)
                or not isinstance(frequency_hz, (int, float)) or not math.isfinite(frequency_hz) or frequency_hz <= 0):
            raise ValueError("Chopper frequency must be finite and positive.")
        if not self._fresh(self.laser_at) or not self._fresh(self.target_at) or not self._connected():
            raise ValueError("Fresh connected laser and target status is required before source startup.")
        if self.target and self.target.get("profile_completed") is True and not self._target_ready():
            raise ValueError("Target profile has completed all configured repetitions; reset or extend it before source startup.")
        self.session_id = uuid.uuid4()
        self.frequency_hz = frequency_hz
        self.owner_claim = owner_claim
        self.run_id = self.permit_until = None
        self.fault_latched = False
        self.fault_observation = None
        self.cleanup_failed = False
        self.reason = ""
        self.cleanup_reason = ""
        self._stopping = False
        self._laser_expected = False
        self._laser_on_seen = False
        self._target_expected = False
        self._target_seen_running = False
        self._target_start_after = float("-inf")
        self._closing = False
        self._retired_runs.clear()
        self.state = "starting"
        self._started = self.clock()
        self._stage = "acquire"
        self._issue("acquire")
        return self.session_id

    def permit(self, session_id, run_id, allowed, owner_claim):
        if session_id != self.session_id or self.session_id is None:
            raise ValueError("Beam permission does not match the current source session.")
        if not isinstance(run_id, uuid.UUID) or not isinstance(allowed, bool):
            raise ValueError("Beam permission requires a run UUID and boolean allowed value.")
        if allowed:
            if owner_claim != self.owner_claim:
                raise ValueError("Only the source activity owner may grant beam permission.")
            if self.state not in ("ready", "opening", "transmitting", "operator_blocked") or self._stopping or self._closing:
                raise ValueError("Source must be ready before granting beam permission.")
            if run_id in self._retired_runs:
                raise ValueError("Beam permission for this run has been retired.")
            if self.run_id is not None and self.run_id != run_id:
                raise ValueError("A source session cannot reuse permission for another run.")
            self.run_id = run_id
            self.permit_until = self.clock() + self.permit_seconds
        else:
            if self.run_id is not None and run_id != self.run_id:
                raise ValueError("Beam withdrawal does not match the current run.")
            self._withdraw_permit()

    def _withdraw_permit(self):
        self.permit_until = None
        if self.run_id is not None:
            if self.state in ("opening", "transmitting", "operator_blocked"):
                self._closing = True
            self._retired_runs.add(self.run_id)
            self.run_id = None

    def stop(self, reason="Source off requested.", *, fault=False):
        already_stopping = self._stopping
        self._withdraw_permit()
        if fault:
            if not self.fault_latched or not self.reason:
                self.reason = reason
                now = self.clock()
                self.fault_observation = dict(
                    laser=None if self.laser is None else dict(self.laser),
                    target=None if self.target is None else dict(self.target),
                    laser_age_seconds=now - self.laser_at if math.isfinite(self.laser_at) else None,
                    target_age_seconds=now - self.target_at if math.isfinite(self.target_at) else None)
            self.fault_latched = True
        elif not self.fault_latched:
            self.reason = reason
        if self.cleanup_failed:
            return
        if self.state == "off" and not self.pending and not self.claims_held:
            return
        self._stopping = True
        self.state = "faulted" if self.fault_latched else "stopping"
        if already_stopping:
            return
        if self.pending is not None:
            if not self._cancel_sent and self.pending.kind != "release":
                self._actions.append(SourceAction(self.pending.id, "cancel"))
                self._cancel_sent = True
            return
        self._stage = "stop_off" if self.claims_held else "idle"
        if not self.claims_held:
            self._finish_stop()

    def recover(self):
        """Retry retained ownership cleanup; the adapter never recovers peers."""
        if self.pending is not None:
            raise ValueError("Source work is still draining.")
        self.permit_until = None
        self._stopping = True
        self.fault_latched = True
        self.state = "faulted"
        self.cleanup_failed = False
        self._stage = "stop_off" if self.claims_held else "idle"
        if not self.claims_held:
            self._finish_stop()

    def reconciled(self):
        """Called only after fresh DDS status proves all old claims drained."""
        self.pending = None
        self.claims_held = False
        self.cleanup_failed = False
        self._finish_stop()

    def _issue(self, kind):
        if kind == "target_start":
            self._target_expected = True
            self._target_start_after = self.clock()
        self._counter += 1
        self.pending = SourceAction(self._counter, kind)
        self._actions.append(self.pending)
        self._cancel_sent = False
        self._deadline = self.clock() + self.command_seconds

    def complete(self, action_id, success, reason="", *, cleanup_safe=True):
        action = self.pending
        if action is None or action.id != action_id:
            return
        self.pending = None
        self._cancel_sent = False
        if action.kind == "acquire":
            self.claims_held = success or not cleanup_safe
            if not success:
                if not self.fault_latched or not self.reason:
                    self.reason = reason or "Source device claims were not acquired."
                self.fault_latched = True
                self.cleanup_failed = not cleanup_safe
                if not cleanup_safe:
                    self.cleanup_reason = reason or "Device claim rollback remains unconfirmed."
                self._finish_stop()
                return
            self._stage = "stop_off" if self._stopping else "initial_off"
            return
        if action.kind == "release":
            if success:
                self.claims_held = False
                self._finish_stop()
            else:
                self._fail_cleanup(reason or "Device ownership cleanup failed.")
            return
        if self._stopping and self._stage not in ("stop_off", "stop_target", "stop_chopper"):
            self._stage = "stop_off"
            return
        if action.kind == "open" and self._closing and not self._stopping:
            self.state, self._stage = "blocking", "close_transition"
            return
        if not success:
            if self._stopping:
                # Each device shuts down independently. A failed OFF command
                # must not prevent the remaining devices from being stopped;
                # resource release still verifies each provider's cleanup.
                was_faulted = self.fault_latched
                self.fault_latched = True
                self.state = "faulted"
                detail = reason or f"Source shutdown command {action.kind} failed."
                if not was_faulted or not self.reason:
                    self.reason = detail
                self.cleanup_reason = detail
                self._stage = {"laser_off": "stop_target", "target_stop": "stop_chopper",
                               "chopper_off": "release"}[action.kind]
            else:
                self.stop(reason or f"Source command {action.kind} failed.", fault=True)
            return
        if action.kind == "laser_off":
            self._laser_expected = False
            self._off_after = self.clock()
            self._deadline = self.clock() + self.command_seconds
            self._stage = "stop_target" if self._stopping else "wait_off"
        elif action.kind == "block":
            if not self._laser_expected:
                # Providers may reset modeled phase while output is OFF;
                # laser ON establishes the configured blocked phase first.
                self._stage = "target_start"
                return
            self._phase_after = self.clock()
            self._deadline = self.clock() + self.command_seconds
            self._phase_next = "ready" if self.state == "blocking" else "target_start"
            self._stage = "wait_block"
        elif action.kind == "target_start":
            self._stage = "wait_target"
            self._wait_deadline = min(self._started + self.startup_seconds,
                                      self.clock() + self.command_seconds)
        elif action.kind == "configure":
            self._stage = "chopper_on"
        elif action.kind == "chopper_on":
            self._stage = "wait_ready"
            remaining = self.laser.get("chopper_settling_remaining") if self.laser else None
            remaining = remaining if (isinstance(remaining, (int, float)) and not isinstance(remaining, bool)
                                       and math.isfinite(remaining) and remaining >= 0) else 0.0
            self._wait_deadline = min(self._started + self.startup_seconds,
                                      self.clock() + remaining + self.command_seconds)
        elif action.kind == "laser_on":
            self._laser_expected = True
            self._laser_on_seen = False
            self._on_after = self.clock()
            self.state = "warming"
            self._stage = "warming"
            # The device's configured warmup may legitimately exceed one
            # command timeout. Bound it by the remaining overall startup budget.
            self._wait_deadline = self._started + self.startup_seconds
        elif action.kind == "open":
            self._phase_after = self.clock()
            self._deadline = self.clock() + self.command_seconds
            self._stage = "wait_open"
        elif action.kind == "target_stop":
            self._stage = "stop_chopper"
        elif action.kind == "chopper_off":
            self._stage = "release"

    def _fail_cleanup(self, reason):
        if not self.fault_latched or not self.reason:
            self.reason = reason
        self.cleanup_failed = self.fault_latched = True
        self.state = "faulted"
        self.cleanup_reason = reason
        self.permit_until = None

    def _finish_stop(self):
        self.state = "faulted" if self.fault_latched else "off"
        if not self.claims_held:
            self.owner_claim = None
        self.permit_until = None
        self._stage = "idle"
        self._stopping = False
        self._target_expected = False

    def tick(self):
        now = self.clock()
        if self.permit_until is not None and now >= self.permit_until:
            self._withdraw_permit()
        if self.state == "opening" and self.permit_until is None and not self._stopping:
            self._closing = True
            if self.pending is not None and self.pending.kind == "open" and not self._cancel_sent:
                self._actions.append(SourceAction(self.pending.id, "cancel"))
                self._cancel_sent = True
            elif self.pending is None:
                self.state, self._stage = "blocking", "close_transition"
        if self.cleanup_failed:
            return
        if self.state not in ("off", "faulted", "stopping") and not self._stopping:
            if now - self._started > self.stale_seconds and (
                    not self._fresh(self.laser_at) or not self._fresh(self.target_at)):
                self.stop("Device status is stale or unavailable.", fault=True)
            elif self.laser is not None and not self._connected():
                self.stop("Laser waveform or chopper connection is unavailable.", fault=True)
            elif self._laser_expected and (not self._target_ready() or not self._chopper_ready()):
                self.stop(self._readiness_loss_reason(), fault=True)
            elif self._laser_expected and self._laser_on_seen and self.laser is not None and not self.laser.get("laser_on"):
                self.stop("Laser output unexpectedly reported OFF.", fault=True)
            elif self.state in ("starting", "warming") and now - self._started >= self.startup_seconds:
                self.stop(self._startup_timeout_reason(), fault=True)
        if self.pending is not None:
            if now >= self._deadline:
                if self.pending.kind == "release":
                    self._fail_cleanup("Device ownership release timed out; cleanup remains unconfirmed.")
                elif not self._cancel_sent:
                    self.stop(f"Source command {self.pending.kind.replace('_', ' ')} timed out; cancelling pending device work.", fault=True)
                    # Repeated OFF requests must not cancel shutdown commands,
                    # but their deadline must still bound cancellation/drain.
                    if not self._cancel_sent:
                        self._actions.append(SourceAction(self.pending.id, "cancel"))
                        self._cancel_sent = True
                    self._deadline = now + self.command_seconds
                else:
                    self._fail_cleanup("Pending device work did not drain; ownership remains held.")
            return
        if self._stopping:
            if self._stage == "stop_off":
                self._issue("laser_off")
            elif self._stage == "stop_target":
                if self._fresh(self.target_at) and self.target and not any(
                        self.target.get(key) for key in ("is_running", "is_homing", "is_jogging", "is_moving_to_start")):
                    self._stage = "stop_chopper"
                else:
                    self._issue("target_stop")
            elif self._stage == "stop_chopper":
                self._issue("chopper_off")
            elif self._stage == "release":
                self._issue("release")
            return
        if self._stage == "initial_off":
            self._issue("laser_off")
        elif self._stage == "wait_off":
            if (self._fresh(self.laser_at) and self.laser_at >= self._off_after and self._connected()
                    and self.laser.get("laser_on") is False):
                self._stage = "block"
            elif now >= self._deadline:
                self.stop("Initial laser OFF could not be confirmed.", fault=True)
        elif self._stage == "block":
            self._issue("block")
        elif self._stage == "wait_block":
            if self._fresh(self.laser_at) and self.laser_at >= self._phase_after and self._phase_is("preinit_phase"):
                self._stage = self._phase_next
                if self._phase_next == "ready":
                    self.state = "ready"
                    self._closing = False
            elif now >= self._deadline:
                self.stop("Blocked phase could not be confirmed.", fault=True)
        elif self._stage == "target_start":
            if self._fresh(self.target_at) and self._target_ready():
                self._target_expected = self._target_seen_running = True
                self._target_start_after = self.target_at
                self._stage = "configure"
            else:
                self._issue("target_start")
        elif self._stage == "wait_target":
            if self._fresh(self.target_at) and self.target and self.target.get("is_moving_to_start") is True:
                # Travel can legitimately outlast a command acknowledgement
                # timeout. Fresh travel reports retain the original overall
                # startup allowance; an idle target still has a bounded wait
                # to confirm that the profile actually began running.
                self._wait_deadline = max(self._wait_deadline, min(
                    self._started + self.startup_seconds, now + self.command_seconds))
            if self._fresh(self.target_at) and self._target_ready() and self._target_seen_running:
                self._stage = "configure"
            elif now >= self._wait_deadline:
                self.stop(self._startup_timeout_reason(), fault=True)
        elif self._stage == "configure":
            if self.frequency_hz is None:
                self._stage = "chopper_on"
            else:
                self._issue("configure")
        elif self._stage == "chopper_on":
            self._issue("chopper_on")
        elif self._stage == "wait_ready":
            # The first post-enable report may arrive after the command ACK.
            # Respect its configured settling duration, while retaining the
            # overall startup cap if the countdown stalls or repeatedly resets.
            remaining = self.laser.get("chopper_settling_remaining") if self.laser else None
            if (self._fresh(self.laser_at) and isinstance(remaining, (int, float))
                    and not isinstance(remaining, bool) and math.isfinite(remaining) and remaining > 0):
                self._wait_deadline = max(self._wait_deadline, min(
                    self._started + self.startup_seconds, now + remaining + self.command_seconds))
            if (self._fresh(self.laser_at) and self._fresh(self.target_at) and self._target_ready()
                    and self._chopper_ready()):
                self._issue("laser_on")
            elif now >= self._wait_deadline:
                self.stop(self._startup_timeout_reason(), fault=True)
        elif self._stage == "warming":
            if self._fresh(self.laser_at) and self.laser_at >= self._on_after and self.laser and self.laser.get("laser_on"):
                self._laser_on_seen = True
            if self._laser_on_seen and not self.laser.get("laser_warming_up", True) and self._phase_is("preinit_phase"):
                self.state, self._stage = "ready", "ready"
            elif now >= self._wait_deadline:
                self.stop(self._startup_timeout_reason(), fault=True)
        elif self._stage == "wait_open":
            if self._fresh(self.laser_at) and self.laser_at >= self._phase_after and self._phase_is("target_phase"):
                self.state = "operator_blocked" if self._phase_is("preinit_phase") else "transmitting"
                self._stage = "ready"
            elif now >= self._deadline:
                self.stop("Opening phase could not be confirmed.", fault=True)
        elif self._stage == "close_transition":
            self._issue("block")
        elif self._stage == "ready":
            if self.permit_until is not None and self.state == "ready":
                self.state = "opening"
                self._issue("open")
            elif self.permit_until is None and self.state in ("transmitting", "operator_blocked"):
                self.state = "blocking"
                self._issue("block")
            elif self.permit_until is not None and self.state in ("transmitting", "operator_blocked"):
                if self._fresh(self.laser_at) and self._phase_is("target_phase"):
                    self.state = "operator_blocked" if self._phase_is("preinit_phase") else "transmitting"

    def can_fire(self):
        """Source policy; device handlers only consume the resulting permission."""
        return (self.claims_held and not self._stopping and not self.fault_latched
                and not self.cleanup_failed and self._fresh(self.laser_at)
                and self._fresh(self.target_at) and self._connected()
                and self._target_ready() and self._chopper_ready())

    def _startup_timeout_reason(self):
        if self._stage == "wait_target":
            detail = "Target did not finish moving to its start position" if self.target and self.target.get(
                "is_moving_to_start") else "Target profile did not report running"
            return detail + " before the source startup deadline."
        if self._stage == "wait_ready":
            return "Chopper did not report stable frequency and completed settling before the source startup deadline."
        if self._stage == "warming":
            if not self._laser_on_seen:
                return "Laser ON was accepted but fresh ON readback did not arrive before the startup deadline."
            if self.laser and self.laser.get("laser_warming_up", True):
                return "Laser warmup did not finish before the source startup deadline."
            return "Laser warmup finished but blocked chopper phase was not confirmed before the startup deadline."
        return "Source startup timed out while " + self._stage.replace("_", " ") + "."

    def startup_detail(self):
        if self.state not in ("starting", "warming"):
            return None
        if self._stage == "warming":
            if not self._laser_on_seen:
                return "Waiting for laser ON confirmation."
            if self.laser and self.laser.get("laser_warming_up", True):
                return "Waiting for the laser to warm up."
            return "Confirming the EUV blocking phase after warmup."
        return {
            "acquire": "Acquiring laser and target control.",
            "initial_off": "Requesting laser OFF before startup.",
            "wait_off": "Waiting for laser OFF confirmation.",
            "block": "Setting the EUV blocking phase.",
            "wait_block": "Waiting for the EUV blocking phase.",
            "target_start": "Starting the target profile.",
            "wait_target": "Waiting for the target to reach its start position and run the profile.",
            "configure": "Applying the chopper frequency.",
            "chopper_on": "Starting the chopper.",
            "wait_ready": "Waiting for the chopper frequency to stabilize and settle.",
        }.get(self._stage, "Preparing the source.")

    def pulses_expected(self):
        return (self.can_fire() and self.permit_until is not None
                and self.clock() < self.permit_until and self.laser.get("laser_on") is True
                and self.laser.get("laser_warming_up") is False
                and self._phase_is("target_phase") and not self._phase_is("preinit_phase"))

    def status(self):
        return {
            "state": self.state, "reason": self.reason,
            "cleanup_reason": self.cleanup_reason,
            "startup_stage": self._stage if self.state in ("starting", "warming") else None,
            "startup_detail": self.startup_detail(),
            "session_id": str(self.session_id) if self.session_id else None,
            "run_id": str(self.run_id) if self.run_id else None,
            "beam_permitted": self.permit_until is not None and self.clock() < self.permit_until,
            "permit_remaining_seconds": max(0.0, self.permit_until - self.clock()) if self.permit_until else 0.0,
            "fault_latched": self.fault_latched, "cleanup_failed": self.cleanup_failed,
            "fault_observation": self.fault_observation,
            "device_claims_held": self.claims_held,
            "laser_status_fresh": self._fresh(self.laser_at), "target_status_fresh": self._fresh(self.target_at),
            "target_running": self._target_ready(), "chopper_ready": self._chopper_ready(),
            "laser_on": None if self.laser is None else self.laser.get("laser_on"),
            "laser_warming_up": None if self.laser is None else self.laser.get("laser_warming_up"),
            "current_phase": None if self.laser is None else self.laser.get("current_phase"),
            "requested_chopper_frequency_hz": self.frequency_hz,
            "chopper_frequency_hz": None if self.laser is None else self.laser.get("chopper_frequency_hz"),
            "phase_at_blocked": self._fresh(self.laser_at) and self._phase_is("preinit_phase"),
            "phase_at_target": self._fresh(self.laser_at) and self._phase_is("configured_target_phase"),
            "phase_at_commanded": self._fresh(self.laser_at) and self._phase_is("target_phase"),
            "phase_evidence": "modeled_not_optical",
            "pressure_monitoring": "not_monitored", "output_evidence": "device_reported_not_optical",
        }
