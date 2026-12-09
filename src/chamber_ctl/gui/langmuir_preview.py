"""A held phosphor view of the most recently completed Langmuir bias point."""
from __future__ import annotations

import time
import tkinter as tk
from tkinter import ttk

import numpy as np

from chamber_ctl.interfaces.scope_interface import PhosphorScopeTk


def preview_signals(preview):
    """Use the captured configuration, never the currently edited GUI settings."""
    kind = "average" if preview.metadata.get("waveform_mode", "individual") == "average" else "raw"
    signals = {f"CH{channel} {kind} (V)": (values, "Voltage (V)")
               for channel, values in sorted(preview.channels.items())}
    config = preview.metadata["probe_configuration"]
    current = preview.channels.get(config["current_channel"])
    if current is not None:
        scale = config["current_waveform_scale"] * config["current_sign"] * 1000 / config["sense_resistance_ohm"]
        signals["Probe current (mA)"] = (current * scale, "Current (mA)")
    voltage = preview.channels.get(config["voltage_channel"])
    if voltage is not None:
        signals["Probe voltage (V)"] = (voltage * config["voltage_waveform_scale"], "Voltage (V)")
    return signals


class LangmuirPhosphor(ttk.Frame):
    def __init__(self, master):
        super().__init__(master)
        self._latest = None
        self._displayed = None
        self._seen_runs = set()
        self._received = 0.0
        self._displayed_received = 0.0
        self._paused = False
        self._closed = False
        self._error = None
        self._signal_detail = ""
        self._signal_warning = ""
        self._selection = tk.StringVar(self, "Probe current (mA)")
        self._automatic = tk.BooleanVar(self, True)
        self._minimum = tk.StringVar(self, "-1")
        self._maximum = tk.StringVar(self, "1")
        controls = ttk.Frame(self)
        controls.pack(fill=tk.X, pady=(4, 3))
        self._selector = ttk.Combobox(controls, textvariable=self._selection, state="readonly", width=23)
        self._selector.pack(side=tk.LEFT)
        self._selector.bind("<<ComboboxSelected>>", lambda _event: self._redraw())
        self._pause_button = ttk.Button(controls, text="Pause updates", command=self.toggle_pause)
        self._pause_button.pack(side=tk.LEFT, padx=6)
        ttk.Button(controls, text="Clear", command=self.clear).pack(side=tk.LEFT)
        ranges = ttk.Frame(self)
        ranges.pack(fill=tk.X)
        ttk.Checkbutton(ranges, text="Auto range", variable=self._automatic, command=self._redraw).pack(side=tk.LEFT)
        ttk.Label(ranges, text="Vertical limits:").pack(side=tk.LEFT, padx=(8, 3))
        ttk.Entry(ranges, textvariable=self._minimum, width=10).pack(side=tk.LEFT)
        ttk.Label(ranges, text="to").pack(side=tk.LEFT, padx=4)
        ttk.Entry(ranges, textvariable=self._maximum, width=10).pack(side=tk.LEFT)
        ttk.Button(ranges, text="Apply range", command=self._manual_range).pack(side=tk.LEFT, padx=6)
        self._point_label = ttk.Label(self, text="Waiting for the first completed bias point.", wraplength=900)
        self._point_label.pack(fill=tk.X, pady=(4, 0))
        self._detail_label = ttk.Label(self, text="The previous point stays visible while the next point is acquired.", wraplength=900)
        self._detail_label.pack(fill=tk.X, pady=(0, 4))
        plot = ttk.Frame(self)
        plot.pack(fill=tk.BOTH, expand=True)
        self.scope = PhosphorScopeTk(plot, grid_shape=(300, 800))
        # A point is a completed acquisition, so retain it without fading while waiting.
        self.scope.paused = True
        self.scope.ax.set_title("Langmuir — last completed bias point", color="white")
        self.scope.fig.subplots_adjust(left=.10, right=.98, bottom=.20, top=.84)
        self.bind("<Configure>", lambda event: [label.configure(wraplength=max(200, event.width - 12))
                  for label in (self._point_label, self._detail_label)])

    def accept(self, preview, received_at=None):
        if self._closed:
            return
        meta = preview.metadata
        if self._latest is not None:
            old = self._latest.metadata
            if meta["capture_id"] == old["capture_id"]:
                return
            if meta["run_id"] == old["run_id"] and meta["bias_index"] <= old["bias_index"]:
                return
            if meta["run_id"] != old["run_id"] and meta["run_id"] in self._seen_runs:
                return
        self._latest = preview
        self._seen_runs.add(meta["run_id"])
        self._received = time.monotonic() if received_at is None else received_at
        if not self._paused:
            self._displayed = preview
            self._displayed_received = self._received
            self._redraw()
        self.refresh()

    def _redraw(self):
        if self._closed or self._displayed is None:
            return
        try:
            signals = preview_signals(self._displayed)
            self._selector.configure(values=tuple(signals))
            if self._selection.get() not in signals:
                self._selection.set(next(iter(signals)))
            values, ylabel = signals[self._selection.get()]
            finite = values[np.isfinite(values)]
            if not finite.size:
                raise ValueError("This channel has no finite samples to display.")
            minimum, maximum = float(finite.min()), float(finite.max())
            config = self._displayed.metadata["probe_configuration"]
            selected = self._selection.get()
            if selected == "Probe current (mA)":
                signal = f"Probe current from CH{config['current_channel']}"
            elif selected == "Probe voltage (V)":
                signal = f"Probe voltage from CH{config['voltage_channel']}"
            else:
                signal = selected
            unit = "mA" if ylabel == "Current (mA)" else "V"
            self._signal_detail = (f"{signal}: displayed min {minimum:.6g}, max {maximum:.6g}, "
                                   f"peak-to-peak {maximum - minimum:.6g} {unit}.")
            self._signal_warning = ("The displayed samples are constant. Check channel selection and scope range "
                                    "if a pulse is expected." if minimum == maximum else "")
            if self._automatic.get():
                low, high = minimum, maximum
                margin = max((high - low) * .08, abs(high) * .01, 1e-6)
                low, high = low - margin, high + margin
                self._minimum.set(f"{low:.6g}")
                self._maximum.set(f"{high:.6g}")
            else:
                low, high = float(self._minimum.get()), float(self._maximum.get())
            self.scope.set_voltage_limits((low, high))
            times = self._displayed.time_seconds
            self.scope.set_time_limits((times[0], times[-1] if len(times) > 1 else times[0] + 1e-9))
            self.scope.ax.set_ylabel(ylabel, color="white")
            meta = self._displayed.metadata
            title = "Langmuir — last completed bias point"
            if selected in ("Probe current (mA)", "Probe voltage (V)"):
                title += f" — {signal}"
            if meta.get("waveform_mode", "individual") == "average":
                count = meta.get("averaging_count_confirmed")
                title += (f" — average of {count} acquisitions (confirmed)" if count
                          else " — average (count unconfirmed)")
            self.scope.ax.set_title(title, color="white")
            self.scope.clear()
            pulses = np.empty((*values.shape, 2))
            pulses[:, :, 0] = times
            pulses[:, :, 1] = values
            # Do not hand NaN/Inf to the integer rasterizer.
            for pulse in pulses:
                self.scope.push(pulse[np.isfinite(pulse).all(axis=1)])
            self.scope.im.set_data(np.sqrt(self.scope.buf))
            self.scope.canvas.draw_idle()
            self._error = None
            self.refresh()
        except (TypeError, ValueError, KeyError) as exc:
            self._error = f"Cannot display waveforms: {exc}"
            self.refresh()

    def _manual_range(self):
        self._automatic.set(False)
        self._redraw()

    def refresh(self):
        if self._closed or self._displayed is None:
            return
        meta = self._displayed.metadata
        self._point_label.configure(text=(f"Last completed point: {meta['bias_v']:g} V  |  "
            f"Point {meta['bias_index'] + 1}  |  Run {meta['run_id']}"))
        age = max(0, time.monotonic() - self._displayed_received)
        prefix = "Updates paused. " if self._paused else ""
        average = meta.get("waveform_mode", "individual") == "average"
        label = "averaged waveforms" if average else "waveforms"
        detail = (f"{prefix}Preview: {meta['included_count']} of {meta['total_count']} {label}, "
            f"sample stride {meta['sample_stride']}. Last preview received {age:.1f} s ago. ")
        if average:
            confirmed = meta.get("averaging_count_confirmed")
            requested = meta.get("averaging_count_requested")
            detail += (f"Average of {confirmed} acquisitions confirmed" if confirmed
                       else "Averaging count unconfirmed")
            if requested:
                detail += f" ({requested} requested)"
            detail += ". Full averaged waveforms are saved; individual acquisitions are not saved. "
        else:
            detail += "All full waveforms are saved. "
        detail += "The display holds this point until the next completes."
        detail = "\n".join(part for part in (self._error, self._signal_detail, self._signal_warning, detail) if part)
        self._detail_label.configure(text=detail,
                                     foreground="#a32929" if self._error else "#8b5a00" if self._signal_warning else "")

    def toggle_pause(self):
        self._paused = not self._paused
        self._pause_button.configure(text="Resume updates" if self._paused else "Pause updates")
        if not self._paused and self._latest is not None:
            self._displayed = self._latest
            self._displayed_received = self._received
            self._redraw()
        self.refresh()

    def clear(self):
        self.scope.clear()
        self._displayed = None
        self._error = None
        self._signal_detail = self._signal_warning = ""
        self._point_label.configure(text="Display cleared; waiting for the next completed bias point.")
        self._detail_label.configure(text="Clearing this display does not change the saved waveforms.", foreground="")

    def close(self):
        self._closed = True
        self.scope.close()
