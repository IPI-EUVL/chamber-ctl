"""Offline, interactive Langmuir analysis over reusable saved-data products."""
from __future__ import annotations

import math
from pathlib import Path
from queue import Empty, Queue
import threading
import tkinter as tk
from tkinter import filedialog, ttk

import numpy as np
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg, NavigationToolbar2Tk
from matplotlib.figure import Figure

from chamber_ctl.data.langmuir_analysis import (
    LangmuirAnalysisConfig,
    analyze_langmuir_run,
    export_langmuir_csv,
    load_langmuir_run,
    waveform_for_bias,
    write_langmuir_analysis_revision,
)
from chamber_ctl.data.langmuir_conditions import export_langmuir_conditions_csv


def analysis_config_from_fields(values):
    """UI units are explicit; saved configuration remains in SI units."""
    def optional(name, cast=float):
        value = values[name].strip()
        return None if value in ("", "Saved") else cast(value)

    try:
        return LangmuirAnalysisConfig(
            center_seconds=float(values["center_us"]) * 1e-6,
            width_seconds=float(values["width_ns"]) * 1e-9,
            current_channel=optional("current_channel", int),
            current_sign=optional("current_sign", int),
            sense_resistance_ohm=optional("sense_resistance_ohm"),
            current_waveform_scale=optional("current_waveform_scale"),
        )
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid analysis settings: {exc}") from exc


def run_label(data):
    pressure = data.pressure_summary_mtorr
    pressure_text = "pressure unavailable" if pressure is None else f"{pressure:.6g} mTorr"
    return f"{data.name or data.run_id} · {pressure_text} · {data.status} · {str(data.run_id)[:8]}"


def show_langmuir_analysis(parent, data_path, run_ids):
    window = tk.Toplevel(parent)
    return LangmuirAnalysisGUI(window, data_path, run_ids)


def _load_runs(data_path, run_ids, loader, cancel, messages):
    """Workers own data and queues, never the Tk window or its variables."""
    loaded, errors = [], []
    for identity in run_ids:
        if cancel.is_set():
            return
        try:
            data = loader(data_path, identity, cancel=cancel,
                progress=lambda done, total, filename, identity=identity: messages.put(
                    ("progress", f"Loading {identity[:8]}: {done}/{total} waveform files")))
            loaded.append(data)
        except Exception as exc:
            errors.append(f"{identity[:8]}: {exc}")
    messages.put(("loaded", tuple(loaded), tuple(errors)))


def _analyze_requests(requests, messages, cancel, analyzer):
    while not cancel.is_set():
        try:
            generation, config, datasets = requests.get(timeout=.1)
        except Empty:
            continue
        results, error, superseded = [], None, False
        try:
            for data in datasets:
                if cancel.is_set():
                    return
                if not requests.empty():
                    superseded = True
                    break  # A newer window is queued; do not finish an obsolete comparison.
                results.append(analyzer(data, config))
        except Exception as exc:
            error = str(exc)
        if not superseded:
            messages.put(("analysis", generation, tuple(results), error))


def _save_operation(function, messages):
    try:
        message = function()
    except Exception as exc:
        message = f"Save/export failed: {exc}"
    messages.put(("saved", message))


class LangmuirAnalysisGUI:
    """Load once, then reduce full-resolution means without blocking Tk.

    Worker results are generation-tagged. Edits supersede older reductions and
    never let an outdated plot be saved as the currently selected window.
    """
    def __init__(self, root, data_path, run_ids, *, loader=load_langmuir_run,
                 analyzer=analyze_langmuir_run, waveform=waveform_for_bias,
                 writer=write_langmuir_analysis_revision, exporter=export_langmuir_csv,
                 conditions_exporter=export_langmuir_conditions_csv,
                 own_window=True):
        self.root, self.data_path = root, data_path
        self._loader, self._analyzer, self._waveform = loader, analyzer, waveform
        self._writer, self._exporter = writer, exporter
        self._conditions_exporter = conditions_exporter
        self._closed = False
        self._cancel = threading.Event()
        self._messages = Queue()
        self._requests = Queue(maxsize=1)
        self._generation = 0
        self._display_generation = -1
        self._debounce = self._poll_id = None
        self._loading = True
        self._saving = False
        self._data, self._results, self._load_errors = (), (), ()
        self._run_index = 0
        self._bias_index = None
        self._line_points = {}
        self._conditions_data_key = self._conditions_selection_key = None
        self._conditions_spans = []
        self._iv_status = self._iv_details = ""
        self._conditions_status = self._conditions_details = ""
        self._build()
        root.bind("<Destroy>", self._destroyed, add="+")
        if own_window:
            root.title("Langmuir I–V analysis")
            root.geometry("1280x850")
            root.minsize(850, 600)
            root.protocol("WM_DELETE_WINDOW", self.close)
        self._analysis_worker = threading.Thread(target=_analyze_requests,
            args=(self._requests, self._messages, self._cancel, self._analyzer), name="LP analysis", daemon=True)
        self._analysis_worker.start()
        self._load_worker = threading.Thread(target=_load_runs,
            args=(self.data_path, tuple(dict.fromkeys(map(str, run_ids))), self._loader, self._cancel, self._messages),
            name="LP analysis loading", daemon=True)
        self._load_worker.start()
        self._poll()

    def _build(self):
        outer = self._outer = ttk.Frame(self.root, padding=10)
        outer.pack(fill=tk.BOTH, expand=True)
        # Reserve footer height before the expanding plot; otherwise Tk packs
        # the action/status rows offscreen at the normal window size.
        footer = ttk.Frame(outer)
        footer.pack(side=tk.BOTTOM, fill=tk.X)
        ttk.Label(outer, text="Langmuir I–V analysis", font=("Segoe UI", 17, "bold")).pack(anchor=tk.W)
        ttk.Label(outer, text="Offline analysis of saved waveforms. Editing the window updates every selected run; raw data stays unchanged.").pack(anchor=tk.W)
        controls = self._time_controls = ttk.LabelFrame(outer, text="Time window", padding=6)
        controls.pack(fill=tk.X, pady=(8, 4))
        self._fields = {}
        for column, (key, label, default, unit) in enumerate((
            ("center_us", "Center", "2.1", "µs after trigger"),
            ("width_ns", "Total width", "10", "ns"),
        )):
            group = ttk.Frame(controls)
            group.grid(row=0, column=column, sticky=tk.W, padx=(0, 18))
            ttk.Label(group, text=label).pack(side=tk.LEFT)
            value = self._fields[key] = tk.StringVar(self.root, default)
            ttk.Entry(group, textvariable=value, width=12).pack(side=tk.LEFT, padx=5)
            ttk.Label(group, text=unit).pack(side=tk.LEFT)
        ttk.Label(controls, text="Click the waveform to move the window center. No interpolation or nearest-sample substitution.").grid(
            row=1, column=0, columnspan=2, sticky=tk.W, pady=(5, 0))
        conversion = self._conversion_controls = ttk.LabelFrame(outer,
            text="Current conversion — Saved uses each capture's recorded configuration", padding=6)
        conversion.pack(fill=tk.X, pady=4)
        for column, (key, label, choices) in enumerate((
            ("current_channel", "Channel", ("Saved", "1", "2", "3", "4")),
            ("current_sign", "Sign", ("Saved", "-1", "1")),
            ("sense_resistance_ohm", "Sense resistance (Ω)", None),
            ("current_waveform_scale", "Waveform scale", None),
        )):
            ttk.Label(conversion, text=label).grid(row=0, column=column * 2, sticky=tk.W, padx=(6, 3))
            value = self._fields[key] = tk.StringVar(self.root, "Saved" if choices else "")
            widget = (ttk.Combobox(conversion, textvariable=value, values=choices, state="readonly", width=7)
                      if choices else ttk.Entry(conversion, textvariable=value, width=11))
            widget.grid(row=0, column=column * 2 + 1, sticky=tk.W)
        ttk.Label(conversion, text="Blank resistance/scale uses saved values. Scope-applied probe attenuation is not applied a second time.").grid(
            row=1, column=0, columnspan=8, sticky=tk.W, pady=(5, 0))
        selected = self._selectors = ttk.Frame(outer)
        selected.pack(fill=tk.X, pady=4)
        ttk.Label(selected, text="Selected run:").pack(side=tk.LEFT)
        self._run_choice = ttk.Combobox(selected, state="readonly", width=52)
        self._run_choice.pack(side=tk.LEFT, padx=(5, 12), fill=tk.X, expand=True)
        self._run_choice.bind("<<ComboboxSelected>>", self._select_run)
        ttk.Label(selected, text="Bias point:").pack(side=tk.LEFT)
        self._bias_choice = ttk.Combobox(selected, state="readonly", width=22)
        self._bias_choice.pack(side=tk.LEFT, padx=5)
        self._bias_choice.bind("<<ComboboxSelected>>", self._select_bias)
        self._plots = ttk.Notebook(outer)
        self._plots.pack(fill=tk.BOTH, expand=True, pady=5)
        self._iv_tab, self._conditions_tab = ttk.Frame(self._plots), ttk.Frame(self._plots)
        self._plots.add(self._iv_tab, text="Waveforms / I–V")
        self._plots.add(self._conditions_tab, text="Pressure / EUV")
        self.figure = Figure(figsize=(11, 5), dpi=100, constrained_layout=True)
        self.waveform_axes, self.iv_axes = self.figure.subplots(1, 2)
        self.canvas = FigureCanvasTkAgg(self.figure, master=self._iv_tab)
        self.canvas.get_tk_widget().pack(fill=tk.BOTH, expand=True)
        self.conditions_figure = Figure(figsize=(11, 5), dpi=100, constrained_layout=True)
        self.pressure_axes, self.intensity_axes = self.conditions_figure.subplots(2, 1, sharex=True)
        self.conditions_canvas = FigureCanvasTkAgg(self.conditions_figure, master=self._conditions_tab)
        self.conditions_canvas.get_tk_widget().pack(fill=tk.BOTH, expand=True)
        toolbar_frame = ttk.Frame(footer)
        toolbar_frame.pack(fill=tk.X)
        self.toolbar = NavigationToolbar2Tk(self.canvas, toolbar_frame, pack_toolbar=False)
        self.toolbar.pack(fill=tk.X)
        self.conditions_toolbar = NavigationToolbar2Tk(self.conditions_canvas, toolbar_frame, pack_toolbar=False)
        self.canvas.mpl_connect("button_press_event", self._plot_click)
        self.canvas.mpl_connect("pick_event", self._pick_point)
        actions = ttk.Frame(footer)
        actions.pack(fill=tk.X, pady=4)
        self._save_button = ttk.Button(actions, text="Save I–V analysis revisions", command=self._save)
        self._csv_button = ttk.Button(actions, text="Export I–V CSV…", command=self._export_csv)
        self._conditions_csv_button = ttk.Button(actions, text="Export conditions CSV…", command=self._export_conditions_csv)
        self._png_button = ttk.Button(actions, text="Export active plot PNG…", command=self._export_png)
        for button in (self._save_button, self._csv_button, self._conditions_csv_button, self._png_button):
            button.pack(side=tk.LEFT, padx=(0, 6))
        self._status = ttk.Label(footer, text="Loading saved LP waveforms…", wraplength=1150, justify=tk.LEFT)
        self._status.pack(fill=tk.X, pady=(4, 0))
        self._details = ttk.Label(footer, text="", wraplength=1150, justify=tk.LEFT)
        self._details.pack(fill=tk.X)
        outer.bind("<Configure>", lambda event: [label.configure(wraplength=max(300, event.width - 20))
                   for label in (self._status, self._details)])
        self._traces = [(variable, variable.trace_add("write", self._edited)) for variable in self._fields.values()]
        self._plots.bind("<<NotebookTabChanged>>", self._tab_changed)
        self._set_actions(False)
        self._draw_empty()
        self._label_conditions_axes()

    def _draw_empty(self):
        self.waveform_axes.set(title="Selected bias waveform", xlabel="Time after trigger (µs)", ylabel="Probe current (mA)")
        self.iv_axes.set(title="Window-averaged I–V curves", xlabel="Commanded bias (V)", ylabel="Probe current (mA)")
        for axes in (self.waveform_axes, self.iv_axes):
            axes.grid(True, alpha=.25)
        self.canvas.draw_idle()

    def _set_actions(self, enabled):
        state = tk.NORMAL if enabled and not self._saving else tk.DISABLED
        for button in (self._save_button, self._csv_button):
            button.configure(state=state)
        conditions_enabled = bool(self._data) and not self._saving
        has_conditions = any(data.conditions is not None and
            (len(data.conditions.pressure.values) or len(data.conditions.intensity.values)) for data in self._data)
        self._conditions_csv_button.configure(state=tk.NORMAL if conditions_enabled and has_conditions else tk.DISABLED)
        self._png_button.configure(state=(tk.NORMAL if conditions_enabled else tk.DISABLED)
            if self._conditions_selected() else state)

    def _conditions_selected(self):
        return self._plots.select() == str(self._conditions_tab)

    def _tab_changed(self, _event=None):
        if self._closed:
            return
        conditions = self._conditions_selected()
        if conditions:
            self._time_controls.pack_forget()
            self._conversion_controls.pack_forget()
        else:
            self._time_controls.pack(before=self._selectors, fill=tk.X, pady=(8, 4))
            self._conversion_controls.pack(before=self._selectors, fill=tk.X, pady=4)
        self.toolbar.pack_forget()
        self.conditions_toolbar.pack_forget()
        (self.conditions_toolbar if conditions else self.toolbar).pack(fill=tk.X)
        self._set_actions(bool(self._results) and self._display_generation == self._generation)
        self._show_plot_status()

    def _show_plot_status(self):
        if self._loading:
            return
        if self._conditions_selected():
            self._status.configure(text=self._conditions_status)
            self._details.configure(text=self._conditions_details)
        elif self._iv_status:
            self._status.configure(text=self._iv_status)
            self._details.configure(text=self._iv_details)

    def _edited(self, *_args):
        if self._closed:
            return
        self._generation += 1
        self._set_actions(False)
        if not self._loading and not self._conditions_selected():
            self._status.configure(text="Updating analysis; the previous result remains visible until ready.")
        if self._debounce is not None:
            self.root.after_cancel(self._debounce)
        self._debounce = self.root.after(180, self._schedule_analysis)

    def _schedule_analysis(self):
        self._debounce = None
        if self._closed or self._loading:
            return
        try:
            config = analysis_config_from_fields({key: value.get() for key, value in self._fields.items()})
        except ValueError as exc:
            self._iv_status = str(exc)
            self._show_plot_status()
            return
        if not self._data:
            return
        if not self._conditions_selected():
            self._status.configure(text="Updating I–V curves…")
        try:
            self._requests.get_nowait()
        except Empty:
            pass
        self._requests.put_nowait((self._generation, config, self._data))

    def _poll(self):
        if self._closed:
            return
        while True:
            try:
                message = self._messages.get_nowait()
            except Empty:
                break
            kind = message[0]
            if kind == "progress" and self._loading:
                self._status.configure(text=message[1])
            elif kind == "loaded":
                self._loading = False
                self._data, self._load_errors = message[1:]
                self._run_choice.configure(values=tuple(run_label(data) for data in self._data))
                self._redraw_conditions()
                if self._data:
                    self._run_choice.current(0)
                    self._edited()
                else:
                    self._status.configure(text="No LP waveforms could be loaded. " + "; ".join(self._load_errors))
            elif kind == "analysis" and message[1] == self._generation:
                if message[3]:
                    self._iv_status = "Analysis failed: " + message[3]
                    self._show_plot_status()
                    self._set_actions(False)
                else:
                    self._display_generation, self._results = message[1], message[2]
                    self._refresh_choices()
                    self._redraw()
                    self._set_actions(True)
            elif kind == "saved":
                self._saving = False
                self._set_actions(self._display_generation == self._generation)
                self._status.configure(text=message[1])
        self._poll_id = self.root.after(40, self._poll)

    def _refresh_choices(self):
        points = self._results[self._run_index].points
        self._bias_choice.configure(values=tuple(f"{point.bias_v:g} V · point {point.bias_index}" for point in points))
        index = next((i for i, point in enumerate(points) if point.bias_index == self._bias_index), 0)
        if points:
            self._bias_choice.current(index)
            self._bias_index = points[index].bias_index
        else:
            self._bias_choice.set("")
            self._bias_index = None

    def _select_run(self, _event=None):
        index = self._run_choice.current()
        if 0 <= index < len(self._results):
            self._run_index = index
            self._refresh_choices()
            self._redraw()

    def _select_bias(self, _event=None):
        index = self._bias_choice.current()
        if self._results and 0 <= index < len(self._results[self._run_index].points):
            self._bias_index = self._results[self._run_index].points[index].bias_index
            self._redraw()

    def _redraw(self):
        self.waveform_axes.clear()
        self.iv_axes.clear()
        self._line_points.clear()
        warnings = list(self._load_errors)
        valid, total = 0, 0
        for index, (data, result) in enumerate(zip(self._data, self._results)):
            points = sorted(result.points, key=lambda point: (point.bias_v, point.bias_index))
            line, = self.iv_axes.plot([point.bias_v for point in points],
                [np.nan if point.current_a is None else point.current_a * 1000 for point in points],
                ".-", color=f"C{index % 10}", label=run_label(data), picker=5)
            self._line_points[line] = (index, points)
            valid += sum(point.current_a is not None for point in points)
            total += len(points)
            warnings.extend(f"{data.name}: {warning}" for warning in result.warnings)
        self.iv_axes.legend(fontsize=8, loc="best")
        result, data = self._results[self._run_index], self._data[self._run_index]
        config = result.config
        center, halfwidth = config.center_seconds * 1e6, config.width_seconds * 1e6 / 2
        self.waveform_axes.axvspan(center - halfwidth, center + halfwidth, color="#e7a32e", alpha=.35)
        self.waveform_axes.axvline(center, color="#b47b12", linewidth=1, linestyle="--")
        point = next((point for point in result.points if point.bias_index == self._bias_index), None)
        details = ""
        if point is not None:
            try:
                traces = self._waveform(data, point.bias_index, config)
                for trace in traces:
                    self.waveform_axes.plot(trace.time_seconds * 1e6, trace.current_a * 1000, label=trace.label)
                if len(traces) > 1:
                    self.waveform_axes.legend(fontsize=7)
            except Exception as exc:
                warnings.append(f"Selected waveform: {exc}")
            spacing = point.sample_spacing_seconds
            resolution = "unavailable" if spacing is None else f"{spacing * 1e9:g} ns"
            samples = (str(point.min_sample_count) if point.min_sample_count == point.max_sample_count else
                       f"{point.min_sample_count}–{point.max_sample_count}")
            details = (f"Selected point: {point.bias_v:g} V; {samples} samples in window; "
                       f"sample spacing {resolution}; {point.record_count} saved records / "
                       f"{point.contributor_count} contributing acquisitions. "
                       + ("Complete point." if point.complete else "Partial point — review coverage."))
            warnings.extend(point.warnings)
            if point.current_a is not None:
                self.iv_axes.scatter([point.bias_v], [point.current_a * 1000], s=85, facecolors="none", edgecolors="black")
            capture = next((capture for capture in data.captures if capture.bias_index == point.bias_index), None)
            if capture is not None:
                saved = capture.probe_configuration if isinstance(capture.probe_configuration, dict) else {}
                effective = {key: getattr(config, key) if getattr(config, key) is not None else saved.get(key)
                    for key in ("current_channel", "current_sign", "sense_resistance_ohm", "current_waveform_scale")}
                def format_value(value, signed=False):
                    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                        return "unknown"
                    return format(value, "+g" if signed else "g")
                details += (f" CH{format_value(effective['current_channel'])}, "
                    f"sign {format_value(effective['current_sign'], True)}, "
                    f"R={format_value(effective['sense_resistance_ohm'])} Ω, "
                    f"scale={format_value(effective['current_waveform_scale'])}.")
        unsupported = total - valid
        message = f"{len(self._results)} run(s), {valid}/{total} points plotted. Window {center:g} µs ± {halfwidth * 1000:g} ns."
        if unsupported:
            message += f" {unsupported} unsupported point(s) shown as gaps; widen or move the window."
        warnings = list(dict.fromkeys(warnings))
        if warnings:
            message += " " + "; ".join(warnings[:5])
            if len(warnings) > 5:
                message += f"; {len(warnings) - 5} additional warnings in analysis output."
        if self._display_generation != self._generation:
            message = "Previous analysis shown while settings update. " + message
        self._iv_status = message
        self._iv_details = details + " Pressure labels summarize recorded context, not exact pulse-matched conditions."
        self._draw_empty()
        self._redraw_conditions()
        self._show_plot_status()

    def _label_conditions_axes(self):
        self.pressure_axes.set(title="Recorded chamber pressure", ylabel="Pressure (mTorr)")
        self.intensity_axes.set(title="Recorded EUV intensity", ylabel="EUV intensity (mJ/cm²/min)",
            xlabel="Elapsed host time from each run origin (s)")
        for axes in (self.pressure_axes, self.intensity_axes):
            axes.grid(True, alpha=.25)

    def _redraw_conditions(self):
        # Telemetry does not depend on the I–V time window. Keep its full traces
        # and pan/zoom intact while only moving the selected capture highlight.
        data_key = tuple(id(data) for data in self._data)
        selection_key = (self._run_index, self._bias_index)
        data_changed = data_key != self._conditions_data_key
        if not data_changed and selection_key == self._conditions_selection_key:
            return
        if data_changed:
            self._conditions_spans.clear()
            self.pressure_axes.clear()
            self.intensity_axes.clear()
            warnings, timing_notes, counts = list(self._load_errors), [], [0, 0]
            for index, data in enumerate(self._data):
                conditions = data.conditions
                if conditions is None:
                    warnings.append(f"{data.name}: no saved pressure/EUV telemetry.")
                    continue
                warnings.extend(f"{data.name}: {warning}" for warning in conditions.warnings)
                timing_notes.append(conditions.timing_note)
                for channel, (axes, series) in enumerate(((self.pressure_axes, conditions.pressure),
                                                         (self.intensity_axes, conditions.intensity))):
                    if not len(series.values):
                        continue
                    counts[channel] += int(np.isfinite(series.values).sum())
                    axes.plot(series.elapsed_seconds, series.values, color=f"C{index % 10}",
                        label=run_label(data), linewidth=1)
            for channel, axes in enumerate((self.pressure_axes, self.intensity_axes)):
                if counts[channel] == 0:
                    name = "pressure" if channel == 0 else "EUV intensity"
                    axes.text(.5, .5, f"No valid saved {name} telemetry", transform=axes.transAxes,
                        ha="center", va="center", color="#666666")
                if axes.lines:
                    axes.legend(fontsize=7, loc="best")
            self._label_conditions_axes()
            self._conditions_timing = " ".join(dict.fromkeys(timing_notes))
            message = (f"Saved conditions: {counts[0]} valid pressure observations; "
                       f"{counts[1]} valid EUV intensity reports. Invalid/stale records remain gaps.")
            warnings = list(dict.fromkeys(warnings))
            if warnings:
                message += " " + "; ".join(warnings[:4])
                if len(warnings) > 4:
                    message += f"; {len(warnings) - 4} additional warnings in conditions CSV."
            self._conditions_status = message
            self._conditions_data_key = data_key
        for span in self._conditions_spans:
            span.remove()
        self._conditions_spans.clear()
        details = "Select a bias point to highlight its host capture interval."
        if self._data and self._bias_index is not None:
            data = self._data[self._run_index]
            conditions = data.conditions
            intervals = () if conditions is None else tuple(interval for interval in conditions.capture_intervals
                if interval.bias_index == self._bias_index)
            if intervals:
                color = f"C{self._run_index % 10}"
                for interval in intervals:
                    for axes in (self.pressure_axes, self.intensity_axes):
                        # Do not let selection highlighting alter an operator's zoom.
                        limits = axes.get_xlim()
                        span = axes.axvspan(interval.start_seconds, interval.end_seconds, color=color, alpha=.18)
                        axes.set_xlim(limits)
                        self._conditions_spans.append(span)
                ranges = ", ".join(f"{interval.start_seconds:.6g}–{interval.end_seconds:.6g} s" for interval in intervals)
                details = (f"Highlighted {data.name}, {intervals[0].bias_v:g} V (point {self._bias_index}): "
                           f"host capture request interval {ranges}.")
            else:
                details = f"{data.name}, point {self._bias_index}: no saved host capture interval."
        self._conditions_details = details + " " + self._conditions_timing
        self._conditions_selection_key = selection_key
        self.conditions_canvas.draw_idle()

    def _plot_click(self, event):
        if (event.inaxes is self.waveform_axes and event.xdata is not None
                and not self.toolbar.mode and math.isfinite(event.xdata)):
            self._fields["center_us"].set(f"{event.xdata:.9g}")

    def _pick_point(self, event):
        selection = self._line_points.get(event.artist)
        if selection is None or len(event.ind) == 0:
            return
        index, points = selection
        point = points[int(event.ind[0])]
        self._run_index, self._bias_index = index, point.bias_index
        self._run_choice.current(index)
        self._refresh_choices()
        self._redraw()

    def _current_results(self):
        if self._display_generation != self._generation or not self._results:
            raise ValueError("Wait for the current analysis to finish before saving or exporting.")
        return self._results

    def _background_save(self, function):
        self._saving = True
        self._set_actions(False)
        threading.Thread(target=_save_operation, args=(function, self._messages),
                         name="LP analysis export", daemon=True).start()

    def _save(self):
        try:
            results = tuple(self._current_results())
        except ValueError as exc:
            self._status.configure(text=str(exc))
            return
        writer, data_path = self._writer, self.data_path
        def write():
            names, errors = [], []
            for result in results:
                try:
                    names.append(writer(data_path, result))
                except Exception as exc:
                    errors.append(f"{result.name}: {exc}")
            return ("Saved analysis revisions: " + (", ".join(names) or "none")
                    + (". Failed: " + "; ".join(errors) if errors else ""))
        self._background_save(write)

    def _export_csv(self):
        try:
            results = tuple(self._current_results())
        except ValueError as exc:
            self._status.configure(text=str(exc))
            return
        path = filedialog.asksaveasfilename(parent=self.root, title="Export I–V comparison data", defaultextension=".csv",
            initialfile="langmuir_iv_comparison.csv", filetypes=[("CSV", "*.csv")])
        if path:
            exporter = self._exporter
            def export():
                exporter(path, results)
                return "Exported I–V data: " + str(path)
            self._background_save(export)

    def _export_png(self):
        conditions = self._conditions_selected()
        if conditions:
            if not self._data:
                return
        else:
            try:
                self._current_results()
            except ValueError as exc:
                self._status.configure(text=str(exc))
                return
        figure = self.conditions_figure if conditions else self.figure
        path = filedialog.asksaveasfilename(parent=self.root, title="Export active Langmuir plot", defaultextension=".png",
            initialfile="langmuir_conditions.png" if conditions else "langmuir_iv_comparison.png", filetypes=[("PNG", "*.png")])
        if path:
            try:
                figure.savefig(Path(path), dpi=180)
                self._status.configure(text="Exported figure: " + str(path))
            except Exception as exc:
                self._status.configure(text=f"Figure export failed: {exc}")

    def _export_conditions_csv(self):
        if not self._data:
            return
        path = filedialog.asksaveasfilename(parent=self.root, title="Export recorded pressure and EUV intensity",
            defaultextension=".csv", initialfile="langmuir_conditions.csv", filetypes=[("CSV", "*.csv")])
        if path:
            exporter, datasets = self._conditions_exporter, self._data
            def export():
                exporter(path, datasets)
                return "Exported recorded conditions: " + str(path)
            self._background_save(export)

    def _destroyed(self, event):
        if event.widget is self.root:
            self._cleanup()

    def _cleanup(self):
        if self._closed:
            return
        self._closed = True
        self._cancel.set()
        for callback in (self._debounce, self._poll_id):
            if callback is not None:
                try:
                    self.root.after_cancel(callback)
                except tk.TclError:
                    pass  # Parent destruction may already have removed the callback.
        self._debounce = self._poll_id = None
        for variable, name in self._traces:
            try:
                variable.trace_remove("write", name)
            except tk.TclError:
                pass
        self._traces.clear()
        self._fields.clear()

    def close(self):
        if self._closed:
            return
        self._cleanup()
        self.figure.clear()
        self.conditions_figure.clear()
        self.root.destroy()
