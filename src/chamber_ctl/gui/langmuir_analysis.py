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
                 own_window=True):
        self.root, self.data_path = root, data_path
        self._loader, self._analyzer, self._waveform = loader, analyzer, waveform
        self._writer, self._exporter = writer, exporter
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
        controls = ttk.LabelFrame(outer, text="Time window", padding=6)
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
        conversion = ttk.LabelFrame(outer, text="Current conversion — Saved uses each capture's recorded configuration", padding=6)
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
        selected = ttk.Frame(outer)
        selected.pack(fill=tk.X, pady=4)
        ttk.Label(selected, text="Waveform run:").pack(side=tk.LEFT)
        self._run_choice = ttk.Combobox(selected, state="readonly", width=52)
        self._run_choice.pack(side=tk.LEFT, padx=(5, 12), fill=tk.X, expand=True)
        self._run_choice.bind("<<ComboboxSelected>>", self._select_run)
        ttk.Label(selected, text="Bias point:").pack(side=tk.LEFT)
        self._bias_choice = ttk.Combobox(selected, state="readonly", width=22)
        self._bias_choice.pack(side=tk.LEFT, padx=5)
        self._bias_choice.bind("<<ComboboxSelected>>", self._select_bias)
        self.figure = Figure(figsize=(11, 5), dpi=100, constrained_layout=True)
        self.waveform_axes, self.iv_axes = self.figure.subplots(1, 2)
        self.canvas = FigureCanvasTkAgg(self.figure, master=outer)
        self.canvas.get_tk_widget().pack(fill=tk.BOTH, expand=True, pady=5)
        self.toolbar = NavigationToolbar2Tk(self.canvas, footer, pack_toolbar=False)
        self.toolbar.pack(fill=tk.X)
        self.canvas.mpl_connect("button_press_event", self._plot_click)
        self.canvas.mpl_connect("pick_event", self._pick_point)
        actions = ttk.Frame(footer)
        actions.pack(fill=tk.X, pady=4)
        self._save_button = ttk.Button(actions, text="Save analysis revisions", command=self._save)
        self._csv_button = ttk.Button(actions, text="Export I–V comparison CSV…", command=self._export_csv)
        self._png_button = ttk.Button(actions, text="Export figure PNG…", command=self._export_png)
        for button in (self._save_button, self._csv_button, self._png_button):
            button.pack(side=tk.LEFT, padx=(0, 6))
        self._status = ttk.Label(footer, text="Loading saved LP waveforms…", wraplength=1150, justify=tk.LEFT)
        self._status.pack(fill=tk.X, pady=(4, 0))
        self._details = ttk.Label(footer, text="", wraplength=1150, justify=tk.LEFT)
        self._details.pack(fill=tk.X)
        outer.bind("<Configure>", lambda event: [label.configure(wraplength=max(300, event.width - 20))
                   for label in (self._status, self._details)])
        self._traces = [(variable, variable.trace_add("write", self._edited)) for variable in self._fields.values()]
        self._set_actions(False)
        self._draw_empty()

    def _draw_empty(self):
        self.waveform_axes.set(title="Selected bias waveform", xlabel="Time after trigger (µs)", ylabel="Probe current (mA)")
        self.iv_axes.set(title="Window-averaged I–V curves", xlabel="Commanded bias (V)", ylabel="Probe current (mA)")
        for axes in (self.waveform_axes, self.iv_axes):
            axes.grid(True, alpha=.25)
        self.canvas.draw_idle()

    def _set_actions(self, enabled):
        state = tk.NORMAL if enabled and not self._saving else tk.DISABLED
        for button in (self._save_button, self._csv_button, self._png_button):
            button.configure(state=state)

    def _edited(self, *_args):
        if self._closed:
            return
        self._generation += 1
        self._set_actions(False)
        if not self._loading:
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
            self._status.configure(text=str(exc))
            return
        if not self._data:
            return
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
                if self._data:
                    self._run_choice.current(0)
                    self._edited()
                else:
                    self._status.configure(text="No LP waveforms could be loaded. " + "; ".join(self._load_errors))
            elif kind == "analysis" and message[1] == self._generation:
                if message[3]:
                    self._status.configure(text="Analysis failed: " + message[3])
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
                ".-", label=run_label(data), picker=5)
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
        self._status.configure(text=message)
        self._details.configure(text=details + " Pressure labels summarize recorded context, not exact pulse-matched conditions.")
        self._draw_empty()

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
        try:
            self._current_results()
        except ValueError as exc:
            self._status.configure(text=str(exc))
            return
        path = filedialog.asksaveasfilename(parent=self.root, title="Export I–V comparison figure", defaultextension=".png",
            initialfile="langmuir_iv_comparison.png", filetypes=[("PNG", "*.png")])
        if path:
            try:
                self.figure.savefig(Path(path), dpi=180)
                self._status.configure(text="Exported figure: " + str(path))
            except Exception as exc:
                self._status.configure(text=f"Figure export failed: {exc}")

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
        self.root.destroy()
