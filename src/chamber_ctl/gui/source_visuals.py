"""Pure, observation-based state for the source schematic.

Workflow state and device observations remain separate. Beam animation is an
inference from reported output, chopper motion and phase, not an optical sensor.
"""
from __future__ import annotations

import math


COLORS = {
    "ink": "#edf4fa", "muted": "#a4b2c1", "line": "#526171",
    "good": "#42df91", "warn": "#ffda45", "fault": "#ff615d",
    "laser": "#ff4c4c", "euv": "#ffe04b", "background": "#000000",
    "panel": "#101820", "chamber": "#080e15", "target": "#263744",
}


def source_display(snapshot):
    """Return display fields without treating requested actions as observations.

    ``firing``, ``moving`` (profile running), ``chopper_running`` and
    ``downstream`` are tri-state: True, False or None for unavailable evidence.
    ``phase`` is blocked/open/moving/unknown; open means the accepted nonblocked
    phase, including an operator correction. Warmup affects readiness but never
    conceals reported ON output at an open, rotating chopper.
    """
    def boolean(value):
        return value if isinstance(value, bool) else None

    def finite(value):
        return (not isinstance(value, bool) and isinstance(value, (int, float))
                and math.isfinite(value))

    fresh = snapshot.get("fresh") or {}
    source = snapshot.get("source") or {}
    source_fresh = fresh.get("source") is True
    laser = snapshot.get("laser") if fresh.get("laser") is True else None
    target = snapshot.get("target") if fresh.get("target") is True else None
    waveform_connected = laser is not None and getattr(laser, "waveform_connected", None) is True
    chopper_connected = laser is not None and getattr(laser, "chopper_connected", None) is True

    firing = warming = None
    if laser is not None:
        if waveform_connected:
            firing = boolean(getattr(laser, "laser_on", None))
            warming = boolean(getattr(laser, "laser_warming_up", None))
    elif source_fresh and source.get("laser_status_fresh") is True:
        firing = boolean(source.get("laser_on"))
        warming = boolean(source.get("laser_warming_up"))
    laser_ready = firing is True and warming is False
    laser_text = ("Unknown" if firing is None else "Off" if firing is False else
                  "Warming up" if warming is True else "Firing" if warming is False else
                  "On - warmup unknown")

    moving = None
    target_text = "Unknown"
    if target is not None:
        moving = boolean(getattr(target, "is_running", None))
        for flag, label in (("is_homing", "Homing"), ("is_jogging", "Jogging"),
                            ("is_moving_to_start", "Moving to start")):
            if getattr(target, flag, None) is True:
                moving, target_text = False, label
                break
        else:
            target_text = "Unknown" if moving is None else "Profile running" if moving else "Profile stopped"
    elif source_fresh and source.get("target_status_fresh") is True:
        moving = boolean(source.get("target_running"))
        target_text = "Unknown" if moving is None else "Profile running" if moving else "Profile stopped"

    chopper_running = None
    chopper_ready = False
    chopper_text, frequency = "Unknown", "N/A"
    if chopper_connected:
        enabled = boolean(getattr(laser, "chopper_on", None))
        chopper_running = boolean(getattr(laser, "chopper_spinning", None))
        starting = boolean(getattr(laser, "chopper_starting_up", None))
        chopper_ready = (enabled is True and chopper_running is True and starting is False
                         and getattr(laser, "chopper_at_target", None) is True
                         and getattr(laser, "chopper_settled", None) is True)
        if chopper_ready:
            chopper_text = "Settled"
        elif chopper_running is True:
            chopper_text = "Coasting" if enabled is False else "Starting" if starting else "Spinning"
        elif chopper_running is False:
            chopper_text = "Off" if enabled is False else "Stopped"
        elif enabled is True:
            chopper_text = "Enabled - motion unknown"
        elif enabled is False:
            chopper_text = "Off - motion unknown"
        measured = getattr(laser, "chopper_frequency_hz", None)
        if finite(measured) and measured >= 0:
            frequency = f"{measured:.1f} Hz"

    phase = "unknown"
    if waveform_connected and chopper_connected:
        current = getattr(laser, "current_phase", None)
        blocked = getattr(laser, "preinit_phase", None)
        commanded = getattr(laser, "target_phase", None)
        if finite(current) and finite(blocked):
            if abs(current - blocked) <= 0.01:
                phase = "blocked"
            elif finite(commanded):
                phase = "open" if abs(current - commanded) <= 0.01 else "moving"

    downstream = None
    if firing is False:
        downstream = False
    elif chopper_running is True and phase == "blocked":
        downstream = False
    elif firing is True and chopper_running is True and phase == "open":
        downstream = True

    state = source.get("state", "unknown") if source_fresh else "unknown"
    if not isinstance(state, str) or not state:
        state = "unknown"
    titles = {
        "off": "Source off", "starting": "Starting source", "warming": "Laser warming up",
        "ready": "Ready - " + {"blocked": "EUV blocked", "open": "open phase",
            "moving": "phase moving", "unknown": "phase unknown"}[phase],
        "opening": "Opening EUV path", "transmitting": "Transmitting",
        "operator_blocked": "Blocked by operator", "blocking": "Blocking EUV path",
        "stopping": "Stopping source", "faulted": "Source fault", "unknown": "Source unavailable",
    }
    color = COLORS["muted"]
    if state == "faulted":
        color = COLORS["fault"]
    elif state == "ready":
        color = COLORS["good"] if phase == "blocked" and laser_ready and chopper_ready and moving is True else COLORS["warn"]
    elif state == "transmitting":
        color = COLORS["good"] if downstream is True else COLORS["warn"]
    elif state in ("warming", "opening", "blocking", "stopping"):
        color = COLORS["warn"]
    return dict(
        state=state, title=titles.get(state, state.replace("_", " ").title()), color=color,
        firing=firing, moving=moving, phase=phase, downstream=downstream,
        source_fresh=source_fresh, laser_ready=laser_ready,
        chopper_running=chopper_running, chopper_ready=chopper_ready,
        laser=laser_text, target=target_text, chopper=chopper_text, frequency=frequency,
        phase_text={"unknown": "Unknown", "blocked": "EUV blocked", "open": "Open phase",
                    "moving": "Phase moving"}[phase],
        reason=source.get("reason", "") if source_fresh else "Waiting for fresh source status.",
    )
