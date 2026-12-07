"""Manual source operation, independent acquisition, and a live source schematic."""
from __future__ import annotations

import math
import os
import threading
import time
import tkinter as tk
import traceback
from tkinter import ttk

from ipi_ecs.core.completion import Completion
from chamber_ctl.data.calibration import SourceCalibrationBinding
from chamber_ctl.gui.source_visuals import COLORS, source_display
from chamber_ctl.interfaces.source_controller_interface import SourceControlInterface
from chamber_ctl.interfaces.source_capture_interface import SourceCaptureInterface


CALIBRATION_PROMPT = "Select a dose calibration"
PANEL_COLORS = dict(ink="#243546", muted="#637487", good="#237854", warn="#986010", fault="#ad3434")


def _number(value, suffix="", digits=2):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return "N/A"
    return f"{value:.{digits}f}{suffix}"


def source_dose_rate(snapshot):
    """A calibrated, current reading in mJ/cm2/min; never infer it from beam state."""
    capture = snapshot.get("acquisition") or {}
    value = capture.get("dose_rate_mj_cm2_s")
    if (not snapshot.get("fresh", {}).get("acquisition")
            or capture.get("diagnostic_dose_calibrated") is not True
            or isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value) or value < 0):
        return None
    per_minute = value * 60
    return per_minute if math.isfinite(per_minute) else None


def draw_source(canvas, snapshot, width, height, animation_time=0.0):
    """Draw device observations. Animation indicates activity, not pulse frequency."""
    canvas.delete("all")
    view = source_display(snapshot)
    scale = min(max(1, width) / 940, max(1, height) / 440)
    xoff, yoff = (width - 940 * scale) / 2, (height - 440 * scale) / 2

    def points(coords):
        return tuple((xoff if i % 2 == 0 else yoff) + v * scale for i, v in enumerate(coords))

    def shape(kind, *coords, **options):
        if "width" in options and kind != "text":
            options["width"] *= scale
        return getattr(canvas, "create_" + kind)(*points(coords), **options)

    def label(x, y, text, size=11, **options):
        return shape("text", x, y, text=text, fill=options.pop("fill", COLORS["ink"]),
                     font=("Segoe UI", max(8, round(size * scale)), options.pop("weight", "normal")), **options)

    def stripes(apex_x, apex_y, left, right, bottom, active, tag):
        if not active:
            return
        offset = (animation_time * 25) % 18
        for step in range(1, 20):
            y = apex_y + step * 18 + offset
            if y >= bottom:
                break
            other_y = max(apex_y + 3, y - 9)
            x1 = apex_x + (left - apex_x) * (y - apex_y) / (bottom - apex_y)
            x2 = apex_x + (right - apex_x) * (other_y - apex_y) / (bottom - apex_y)
            shape("line", x1, y, x2, other_y, fill=COLORS["euv"], width=2.5, tags=tag)

    firing = view["firing"] is True
    downstream = view["downstream"] is True
    flash = COLORS["euv"] if int(animation_time * 2) % 2 else COLORS["laser"]
    laser_color = flash if firing else COLORS["line"]
    moving_color = COLORS["good"] if view["moving"] is True else COLORS["fault"] if view["moving"] is False else COLORS["line"]
    phase_color = COLORS["good"] if downstream else COLORS["fault"] if view["downstream"] is False else COLORS["warn"]
    shape("rectangle", 70, 38, 665, 395, fill=COLORS["chamber"], outline=COLORS["line"], width=1.5)
    label(90, 57, "VACUUM CHAMBER", 10, anchor="w", fill=COLORS["muted"])

    # A single upstream cone makes ablation visible even when both exits are shut.
    shape("polygon", 350, 132, 178, 230, 556, 230,
          fill="#302812" if firing else "#101821", outline=COLORS["euv"] if firing else COLORS["line"], width=1)
    stripes(350, 132, 178, 556, 230, firing, "upstream_stripe")
    for x in (232, 502):
        shape("polygon", x, 238, x - 25, 322, x + 25, 322,
              fill="#302812" if downstream else "#0c131b", outline="")
        stripes(x, 238, x - 25, x + 25, 322, downstream, "downstream_stripe")

    # Motion stripes are clipped inside the cylinder, with explicit profile status.
    shape("line", 110, 107, 264, 107, fill=COLORS["line"], width=8)
    shape("rectangle", 264, 91, 430, 123, fill=COLORS["target"], outline=moving_color, width=3, tags="target_border")
    offset = (animation_time * 24) % 22 if view["moving"] is True else 0
    for i in range(9):
        x = 249 + i * 22 + offset
        x1, x2 = max(267, x), min(428, x + 18)
        if x1 < x2:
            y1 = 120 - (x1 - x) * 26 / 18
            y2 = 120 - (x2 - x) * 26 / 18
            shape("line", x1, y1, x2, y2, fill=moving_color if view["moving"] is True else COLORS["line"],
                  width=2, tags="target_stripe")
    shape("oval", 419, 91, 441, 123, fill=COLORS["target"], outline=moving_color, width=3)
    shape("line", 270, 78, 430, 78, fill=moving_color, arrow=tk.BOTH, width=2)
    # The old floating circle was intended to show rotation. An arrow around the
    # cylinder end now makes that meaning explicit.
    shape("line", 449, 92, 460, 100, 460, 115, 449, 123, smooth=True,
          fill=moving_color, arrow=tk.LAST, width=2, tags="rotation_arrow")
    label(490, 95, "TIN TARGET", 12, anchor="w", weight="bold")
    label(490, 116, view["target"], 10, anchor="w", fill=moving_color)
    shape("oval", 337, 120, 363, 146, fill=flash if firing else COLORS["line"],
          outline=laser_color, width=2, tags="plasma")
    label(376, 148, "ABLATING" if firing else "Ablation point", 10, anchor="w", fill=flash if firing else COLORS["muted"])

    shape("rectangle", 178, 226, 556, 238, fill=phase_color, outline=phase_color, width=2, tags="chopper")
    for x in (232, 502):
        shape("rectangle", x - 13, 226, x + 13, 238,
              fill=COLORS["chamber"] if view["phase"] == "open" else phase_color,
              outline=phase_color, width=2)
        shape("rectangle", x - 26, 259, x + 26, 267, fill="#597e8c", outline="#91c9db", tags="filter")
    label(90, 198, "CHOPPER", 11, anchor="w", weight="bold")
    label(90, 216, view["phase_text"], 10, anchor="w", fill=phase_color)
    label(577, 262, "Zr filters", 10, anchor="w", fill=COLORS["muted"])
    shape("line", 573, 263, 530, 263, fill=COLORS["muted"])
    # Draw on top of the filters so the downstream beam is never hidden by them.
    for x in (232, 502):
        shape("line", x, 242, x, 321, fill=COLORS["euv"] if downstream else COLORS["line"],
              width=6 if downstream else 2, dash=() if downstream else (4, 4),
              arrow=tk.LAST, arrowshape=(12 * scale, 14 * scale, 5 * scale), tags="euv_arrow")

    rate = source_dose_rate(snapshot)
    shape("rectangle", 141, 327, 307, 379, fill=COLORS["panel"],
          outline=COLORS["euv"] if rate is not None else COLORS["line"], width=2, tags="photodiode")
    label(224, 338, "PHOTODIODE", 9, fill=COLORS["muted"], weight="bold")
    label(224, 355, _number(rate), 17, weight="bold", tags="pd_rate")
    label(224, 371, "mJ/cm²/min", 9, fill=COLORS["muted"])
    shape("rectangle", 460, 330, 544, 340, fill="#3e5269", outline=COLORS["ink"], width=2)
    shape("line", 459, 352, 545, 352, fill=COLORS["muted"], width=2, arrow=tk.BOTH)
    label(502, 372, "Sample: linear / rotary", 11)

    shape("line", 773, 390, 350, 390, 350, 146, fill=laser_color,
          width=4, arrow=tk.LAST, tags="laser_beam")
    shape("line", 337, 402, 363, 378, fill=COLORS["ink"], width=5)
    shape("oval", 329, 291, 371, 299, fill="#365c69", outline="#91c9db")
    label(380, 295, "Lens", 10, anchor="w", fill=COLORS["muted"])
    shape("rectangle", 730, 348, 925, 416, fill="#2b1714" if firing else COLORS["panel"],
          outline=laser_color, width=3, tags="laser_box")
    label(827, 366, "Nd:YAG LASER", 13, weight="bold")
    label(827, 395, view["laser"].upper(), 16, weight="bold", fill=laser_color)

    if downstream:
        beam_text, beam_color = "EUV TRANSMITTING", COLORS["good"]
    elif view["phase"] == "blocked" and view["chopper_running"] is True:
        beam_text, beam_color = "EUV BLOCKED", COLORS["fault"]
    elif view["downstream"] is False:
        beam_text, beam_color = "NO EUV OUTPUT", COLORS["muted"]
    else:
        beam_text, beam_color = "EUV UNCONFIRMED", COLORS["warn"]
    shape("rectangle", 694, 40, 925, 117, fill=COLORS["panel"], outline=beam_color, width=3)
    label(809, 64, beam_text, 14, fill=beam_color, weight="bold", tags="beam_indicator")
    label(809, 93, view["phase_text"], 11, fill=beam_color)
    label(809, 159, "LASER " + view["laser"].upper(), 12,
          fill=flash if firing else COLORS["muted"], weight="bold")
    label(809, 194, "Ablation continues\nwhile EUV is blocked." if firing else "Laser activity is independent\nof the chopper phase.",
          11, width=210 * scale, fill=COLORS["muted"])
    label(470, 431, "Device / phase inference; no beam sensor. Animation shows activity, not pulse timing.",
          9, fill=COLORS["muted"])
    return view


class SourceControlGUI:
    def __init__(self, root, own_window=True, *, interface=None, capture_interface=None,
                 data_path=None, on_open_acquisition=None, on_open_laser=None, on_open_vacuum=None):
        self._root = root
        self._own_window = own_window
        self._interface = interface if interface is not None else SourceControlInterface()
        if data_path is None and os.environ.get("EUVL_PATH"):
            data_path = os.path.join(os.environ["EUVL_PATH"], "datasets")
        self._capture = capture_interface if capture_interface is not None else SourceCaptureInterface(data_path)
        self._closed = False
        self._close_result = None
        self._job = None
        self._snapshot = {}
        self._capture_state = {}
        self._calibration_source = None
        self._calibration_options = {}
        self._calibration_choice = tk.StringVar(root, value=CALIBRATION_PROMPT)
        self._build(root, on_open_acquisition, on_open_laser, on_open_vacuum)
        self._capture.refresh_calibrations()
        if own_window:
            root.title("EUV Source Control")
            root.geometry("1150x930")
            root.minsize(900, 800)
            root.protocol("WM_DELETE_WINDOW", self.close)
        self._tick()

    def _build(self, root, open_acquisition, open_laser, open_vacuum):
        def frame(parent, **kwargs):
            return ttk.Frame(parent, **kwargs)

        def label(parent, **kwargs):
            return ttk.Label(parent, **kwargs)

        def button(parent, text, command):
            return ttk.Button(parent, text=text, command=command)

        outer = frame(root, padding=16)
        outer.pack(fill=tk.BOTH, expand=True)
        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(4, weight=1)
        heading = frame(outer)
        heading.grid(row=0, column=0, sticky="ew")
        label(heading, text="EUV source", font=("Segoe UI", 23, "bold")).pack(side=tk.LEFT)
        self._state_label = label(heading, text="Source unavailable", font=("Segoe UI", 14, "bold"))
        self._state_label.pack(side=tk.RIGHT)
        self._ownership = label(outer, text="Connecting...", foreground=PANEL_COLORS["muted"])
        self._ownership.grid(row=1, column=0, sticky="w", pady=(5, 12))
        controls = frame(outer)
        controls.grid(row=2, column=0, sticky="ew")
        self._buttons = {}
        for column, (key, text) in enumerate((
                ("start", "Source ON - warm / block"), ("allow_transmission", "Transmit EUV"),
                ("block", "Block EUV"), ("stop", "Source OFF / cancel"))):
            controls.columnconfigure(column, weight=1)
            control = button(controls, text, lambda key=key: self._command(key))
            control.grid(row=0, column=column, sticky="ew", padx=(0, 7 if column < 3 else 0), ipady=3)
            self._buttons[key] = control
        self._feedback = label(outer, text="Connecting to source control...", wraplength=960, justify=tk.LEFT)
        self._feedback.grid(row=3, column=0, sticky="ew", pady=(8, 0))
        outer.bind("<Configure>", lambda event: self._feedback.configure(wraplength=max(240, event.width - 32)))
        self.canvas = tk.Canvas(outer, width=940, height=440, background=COLORS["background"],
                                highlightbackground=COLORS["line"], highlightthickness=1)
        self.canvas.grid(row=4, column=0, sticky="nsew", pady=(8, 8))
        self.canvas.bind("<Configure>", lambda _event: self._redraw())
        readiness = frame(outer)
        readiness.grid(row=5, column=0, sticky="ew", pady=(0, 10))
        self._readiness = {}
        for column, (key, title) in enumerate((("target", "TARGET"), ("chopper", "CHOPPER MOTOR"),
                                              ("laser", "LASER"), ("phase", "EUV PATH"))):
            readiness.columnconfigure(column, weight=1)
            card = frame(readiness, padding=(10, 6))
            card.grid(row=0, column=column, sticky="ew")
            label(card, text=title, foreground=PANEL_COLORS["muted"], font=("Segoe UI", 9)).pack(anchor="w")
            self._readiness[key] = label(card, text="Unknown", font=("Segoe UI", 12, "bold"))
            self._readiness[key].pack(anchor="w", pady=(3, 0))
        lower = frame(outer)
        lower.grid(row=6, column=0, sticky="ew")
        lower.columnconfigure(0, weight=3)
        lower.columnconfigure(1, weight=2)
        measured = ttk.LabelFrame(lower, text="Source reading", padding=10)
        measured.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
        self._rate = label(measured, text="N/A", font=("Segoe UI", 20, "bold"))
        self._rate.pack(anchor="w")
        self._measurement = label(measured, text="Connecting to acquisition", wraplength=570)
        self._measurement.pack(anchor="w", pady=(3, 6))
        choose = frame(measured)
        choose.pack(fill=tk.X)
        self._calibration_combo = ttk.Combobox(choose, textvariable=self._calibration_choice,
            values=(CALIBRATION_PROMPT,), state="readonly", width=44)
        self._calibration_combo.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self._calibration_combo.bind("<<ComboboxSelected>>", self._select_calibration)
        self._refresh_button = button(choose, "Refresh", self._capture.refresh_calibrations)
        self._refresh_button.pack(side=tk.LEFT, padx=(6, 0))
        capture_controls = frame(measured)
        capture_controls.pack(anchor="w", pady=(6, 0))
        self._capture_start = button(capture_controls, "Start reading", self._start_capture)
        self._capture_start.pack(side=tk.LEFT, padx=(0, 6))
        self._capture_stop = button(capture_controls, "Stop capture", self._capture.stop)
        self._capture_stop.pack(side=tk.LEFT, padx=(0, 6))
        if open_acquisition is not None:
            button(capture_controls, "View waveforms", open_acquisition).pack(side=tk.LEFT)
        self._capture_feedback = label(measured, text="", foreground=PANEL_COLORS["muted"], wraplength=570)
        self._capture_feedback.pack(anchor="w", pady=(6, 0))
        label(measured, text="Live calibrated reading; diagnostic previews are temporary.",
              foreground=PANEL_COLORS["muted"], wraplength=570).pack(anchor="w", pady=(4, 0))
        vacuum = ttk.LabelFrame(lower, text="Vacuum readback", padding=10)
        vacuum.grid(row=0, column=1, sticky="nsew")
        self._pressure = label(vacuum, text="N/A", font=("Segoe UI", 20, "bold"))
        self._pressure.pack(anchor="w")
        self._vacuum_state = label(vacuum, text="Waiting for controller status", wraplength=350)
        self._vacuum_state.pack(anchor="w", pady=(3, 6))
        links = frame(vacuum)
        links.pack(anchor="w")
        if open_vacuum is not None:
            button(links, "Vacuum controls", open_vacuum).pack(side=tk.LEFT, padx=(0, 6))
        if open_laser is not None:
            button(links, "Laser / phase settings", open_laser).pack(side=tk.LEFT)
        label(vacuum, text="Vacuum shutdown requests stop the source. Pressure startup gating is not enabled.",
              wraplength=350, foreground=PANEL_COLORS["muted"]).pack(anchor="w", pady=(6, 0))
        label(outer, text="Manual transmission applies to both photodiode and sample. Position the sample before transmitting.",
              foreground=PANEL_COLORS["muted"], wraplength=960).grid(row=7, column=0, sticky="w")

    def _command(self, name):
        if not self._closed:
            try:
                getattr(self._interface, name)()
                self._render(self._interface.snapshot())
            except Exception as exc:
                self._show_update_error(exc)

    def _select_calibration(self, _event=None):
        self._calibration_source = self._capture_state.get("source_key")

    def _start_capture(self):
        state = self._capture.snapshot()
        selected = self._calibration_options.get(self._calibration_choice.get())
        source = state.get("source_key")
        if selected is None or source is None or source != self._calibration_source:
            self._capture_feedback.configure(text="Select a calibration for the current acquisition source.", foreground=PANEL_COLORS["warn"])
            return
        self._capture.start(SourceCalibrationBinding(source.source_kind, source.source_id, selected[0], selected[1]))

    def _render_capture(self, state):
        self._capture_state = state
        options = state.get("calibration_options") or {}
        source = state.get("source_key")
        if options != self._calibration_options:
            selected = self._calibration_options.get(self._calibration_choice.get())
            self._calibration_options = options
            self._calibration_combo.configure(values=(CALIBRATION_PROMPT, *options))
            self._calibration_choice.set(next((label for label, value in options.items() if selected == value), CALIBRATION_PROMPT))
        if source != self._calibration_source:
            self._calibration_choice.set(CALIBRATION_PROMPT)
            self._calibration_source = source
        owned, busy = bool(state.get("owned")), bool(state.get("busy"))
        fresh = state.get("connected") and state.get("fresh")
        status = state.get("acquisition") or {}
        available = status.get("state") == "idle" and fresh and not owned and not busy
        selected = self._calibration_choice.get() in options
        self._capture_start.configure(state=tk.NORMAL if available and selected else tk.DISABLED)
        self._capture_stop.configure(state=tk.NORMAL if owned else tk.DISABLED)
        self._calibration_combo.configure(state="disabled" if owned or busy else "readonly")
        self._refresh_button.configure(state=tk.DISABLED if state.get("calibrations_loading") else tk.NORMAL)
        error = state.get("error") or state.get("calibration_error")
        detail = error or state.get("status") or "Waiting for acquisition"
        if state.get("calibrations_loading"):
            detail = "Loading calibration profiles..."
        elif state.get("running") and not error:
            detail = "Reading live calibrated dose rate."
        elif not owned and fresh and status.get("state") != "idle":
            detail = "Acquisition is in use by another activity. Its capture remains separate."
        elif not owned and not selected and not error:
            detail = "Select a calibration, then Start reading."
        self._capture_feedback.configure(text=detail, foreground=PANEL_COLORS["fault"] if error else PANEL_COLORS["muted"])

    def _tick(self):
        if self._closed:
            return
        try:
            self._render_capture(self._capture.snapshot())
            self._render(self._interface.snapshot())
            # Renew transmission permission only after the controls have been
            # rendered successfully; a broken display must not keep it alive.
            self._interface.tick()
        except Exception as exc:
            self._show_update_error(exc)
        finally:
            if not self._closed:
                self._job = self._root.after(100, self._tick)

    def _show_update_error(self, exc):
        # A display/dispatch failure must not leave enabled controls frozen on
        # their last rendered state or silently end the recurring UI update.
        traceback.print_exception(type(exc), exc, exc.__traceback__)
        for name, control in self._buttons.items():
            control.configure(state=tk.NORMAL if name == "stop" else tk.DISABLED)
        self._state_label.configure(text="Source control update failed", foreground=PANEL_COLORS["fault"])
        self._feedback.configure(text=f"Source control update failed: {exc}. OFF / cancel remains available; retrying status updates.",
                                 foreground=PANEL_COLORS["fault"])

    def _redraw(self):
        if not self._closed:
            draw_source(self.canvas, self._snapshot, self.canvas.winfo_width(), self.canvas.winfo_height(), time.monotonic())

    def _render(self, snapshot):
        capture = getattr(self, "_capture_state", {})
        if capture:
            snapshot = {**snapshot, "acquisition": capture.get("measurement") or {},
                        "fresh": {**snapshot.get("fresh", {}), "acquisition": bool(capture.get("fresh") and capture.get("measurement"))}}
        self._snapshot = snapshot
        view = source_display(snapshot)
        source = snapshot.get("source") or {}
        vacuum_shutdown = (source.get("vacuum") or {}) if view["source_fresh"] else {}
        panel_color = next((PANEL_COLORS[key] for key in PANEL_COLORS if COLORS[key] == view["color"]), PANEL_COLORS["ink"])
        self._state_label.configure(text=view["title"], foreground=panel_color)
        owned = bool(snapshot.get("owned"))
        self._ownership.configure(text="Manual source session owned by this window" if owned else
            "Another activity owns the source - Block and OFF remain available" if source.get("device_claims_held") and view["source_fresh"] else
            "Source control available" if view["source_fresh"] else "Waiting for fresh source status")
        busy = bool(snapshot.get("busy"))
        ready = view["source_fresh"] and snapshot.get("connected")
        enabled = {"start": ready and not busy and not owned and view["state"] in ("off", "faulted")
                   and not source.get("cleanup_failed") and not source.get("device_claims_held")
                   and not vacuum_shutdown.get("shutdown_requested"),
                   "allow_transmission": ready and owned and not busy and view["state"] == "ready"
                   and source.get("phase_at_blocked"),
                   "block": ready and bool(source.get("session_id") and source.get("run_id"))
                   and (source.get("beam_permitted") or view["phase"] == "open"),
                   "stop": bool(snapshot.get("connected"))}
        for name, control in self._buttons.items():
            control.configure(state=tk.NORMAL if enabled[name] else tk.DISABLED)
        for key in ("target", "laser"):
            active = view["moving"] if key == "target" else view["firing"]
            color = PANEL_COLORS["good"] if active is True else PANEL_COLORS["fault"] if active is False else PANEL_COLORS["muted"]
            self._readiness[key].configure(text=view[key], foreground=color)
        self._readiness["chopper"].configure(text=f"{view['chopper']} / {view['frequency']}",
            foreground=PANEL_COLORS["good"] if view["chopper_ready"] else PANEL_COLORS["warn"])
        self._readiness["phase"].configure(text=view["phase_text"], foreground=
            PANEL_COLORS["good"] if view["phase"] == "open" else PANEL_COLORS["fault"] if view["phase"] == "blocked" else PANEL_COLORS["warn"])
        self._rate.configure(text=_number(source_dose_rate(snapshot), " mJ/cm²/min"))
        acquisition = (capture.get("acquisition") or {}) if capture else (snapshot.get("acquisition") or {})
        if (capture and not capture.get("fresh")) or (not capture and not snapshot.get("fresh", {}).get("acquisition")):
            acquisition = {}
        capture_state = acquisition.get("state", "unavailable").replace("_", " ")
        capture_source = "/".join(str(acquisition[key]) for key in ("source_kind", "source_id") if acquisition.get(key))
        self._measurement.configure(text=f"Capture: {capture_state}" + (f"\n{capture_source}" if capture_source else ""))
        vacuum = snapshot.get("vacuum") or {}
        control = vacuum.get("control") or {}
        if snapshot.get("fresh", {}).get("vacuum"):
            valid = control.get("readings_valid") is True
            self._pressure.configure(text=_number(control.get("pressure_mtorr"), " mTorr", 3) if valid else "N/A")
            self._vacuum_state.configure(text=f"{str(control.get('mode', 'unavailable')).replace('_', ' ').title()} - "
                + (f"flow {_number(control.get('flow_sccm'), ' sccm')}\n" if valid else "readings unavailable\n")
                + ("Source shutdown requested" if control.get("shutdown_requested") else
                   f"Pressure target {_number(control.get('effective_setpoint_mtorr'), ' mTorr')}"))
        else:
            self._pressure.configure(text="N/A")
            self._vacuum_state.configure(text="Vacuum status unavailable or stale")
        error = snapshot.get("error")
        vacuum_feedback = vacuum_shutdown.get("shutdown_error") or (
            vacuum_shutdown.get("reason") if vacuum_shutdown.get("shutdown_requested") else None)
        progress = source.get("startup_detail") if view["state"] in ("starting", "warming") else None
        feedback = error or vacuum_feedback or progress or snapshot.get("status") or view["reason"]
        if view["reason"] and view["state"] == "faulted":
            detail = error or vacuum_shutdown.get("shutdown_error")
            feedback = "Source fault: " + view["reason"] + (" | " + str(detail) if detail else "")
            cleanup = source.get("cleanup_reason")
            if cleanup and cleanup not in feedback:
                feedback += " | Cleanup: " + str(cleanup)
        self._feedback.configure(text=str(feedback or ""), foreground=PANEL_COLORS["fault"]
            if error or vacuum_feedback or view["state"] == "faulted" else PANEL_COLORS["ink"])
        self._redraw()

    def close(self):
        if self._close_result is not None:
            return self._close_result
        self._closed = True
        for control in self._buttons.values():
            control.configure(state=tk.DISABLED)
        self._feedback.configure(text="Closing source controls; waiting for owned work to stop and release.",
                                 foreground=PANEL_COLORS["muted"])
        if self._job is not None:
            self._root.after_cancel(self._job)
        result = self._close_result = Completion()
        lock, remaining, errors = threading.Lock(), [2], []

        def finished(error=None):
            with lock:
                if error is not None:
                    errors.append(error)
                remaining[0] -= 1
                if remaining[0]:
                    return
            if errors:
                result.throw(reason=str(errors[0]).encode())
            else:
                result.call(None)

        for interface in (self._interface, self._capture):
            try:
                interface.close().then(lambda *args, **kwargs: finished()).catch(
                    lambda *args, **kwargs: finished(kwargs.get("reason", args[-1] if args else "Cleanup failed")))
            except Exception as exc:
                finished(str(exc))
        if self._own_window:
            def finish():
                if remaining[0] == 0:
                    self._root.destroy()
                else:
                    self._root.after(100, finish)
            finish()
        return result


def main():
    root = tk.Tk()
    SourceControlGUI(root)
    root.mainloop()


if __name__ == "__main__":
    main()
