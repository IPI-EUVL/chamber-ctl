import tkinter as tk
from tkinter import ttk, messagebox, filedialog
import os
import time
import threading
import uuid
import json
import math
from dataclasses import dataclass
from queue import Queue, Empty
import plotly.graph_objects as go

from ipi_ecs.core import daemon
from ipi_ecs.subsystems.experiment_controller import ExperimentReader, RunRecord
from chamber_ctl.subsystems.development_metrics import DevelopmentMetrics
from chamber_ctl.data.dose_analysis import (
    DoseAnalysisRevision,
    analyze_experiment_entry,
    load_capture_source_key,
    load_experiment_dose_series,
    load_experiment_peak_voltage_series,
    write_analysis_revision,
    write_capture_analysis_revision,
)
from chamber_ctl.data.capture_cadence_graph import ensure_capture_cadence_graph
from chamber_ctl.gui.capture_cadence_plot import show_capture_cadence_figure
from ipi_ecs.util.export_experiment import export_experiment_data


@dataclass(frozen=True)
class ExperimentView:
    label: str
    filters: tuple
    columns: tuple
    development_metrics: bool = False


EXPERIMENT_VIEWS = {
    "exposure": ExperimentView("Exposure", (
        ("Min Dose", "dose", "min"), ("Min Target Dose", "target_dose", "min"),
        ("Min Time (s)", "state_time", "min"), ("Max Time (s)", "state_time", "max"),
        ("ZR", "zr_filter", "text"), ("Sample", "sample", "text"),
    ), ("name", "description", "sample", "target_dose", "date", "uuid", "dose", "runtime",
        "effective_dose_rate", "avg_exposed_thickness", "avg_blank_thickness", "percent_development", "status"), True),
    "langmuir": ExperimentView("Langmuir", (
        ("Source kind", "source_kind", "text"), ("Mode", "acquisition_mode", "text"),
        ("Saved waveforms", "waveform_mode", "text"), ("Status", "status", "text"),
        ("Min start bias (V)", "bias_start_v", "min"), ("Max stop bias (V)", "bias_stop_v", "max"),
    ), ("name", "description", "date", "uuid", "source_kind", "acquisition_mode", "bias_range",
        "waveform_mode", "acquisitions", "current_channel", "status")),
}


def _langmuir_details(settings, entry):
    single = settings.get("acquisition_mode") == "single_point"
    bias = (f"{settings.get('test_bias_v', '?')} V" if single else
            f"{settings.get('bias_start_v', '?')} to {settings.get('bias_stop_v', '?')} V; step {settings.get('bias_step_v', '?')} V")
    details = {
        "Requested bias": bias,
        "Acquisition source": f"{settings.get('source_kind', '?')}/{settings.get('source_id') or '(default)'}",
        "Saved waveforms": settings.get("waveform_mode", "individual"),
        "Requested acquisitions / point": settings.get("test_captures" if single else "captures_per_bias", "?"),
        "Current channel": settings.get("current_channel", "?"),
        "Voltage channel": settings.get("voltage_channel", "?"),
        "Sense resistance (ohm)": settings.get("sense_resistance_ohm", "?"),
        "Current sign / waveform scale": f"{settings.get('current_sign', '?')} / {settings.get('current_waveform_scale', '?')}",
    }
    resources = dict(entry.list_resources())
    details["Saved waveform batches"] = sum(kind == "langmuir_waveforms" for kind in resources.values())
    if resources.get("langmuir_result.json") == "langmuir_result":
        with entry.resource("langmuir_result.json", "langmuir_result", "r") as source:
            result = json.load(source)
        details["Capture result"] = result.get("status", "unknown")
        details["Saved waveform records / channel"] = result.get("captured", "?")
        details["Result reason"] = result.get("reason", "")
    details["Pressure / EUV context"] = "Pressure summary is shown in I–V analysis. Per-capture pressure and EUV metadata are retained with the raw data; telemetry is not pulse matched."
    return details


def _fmt_timestamp(ts) -> str:
    if ts is None:
        return ""
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(ts)))
    except (TypeError, ValueError):
        return str(ts)


def _record_run_uuid(record: RunRecord) -> uuid.UUID:
    tagged_uuid = _record_run_uuid_from_tags(record)
    if tagged_uuid is not None:
        return tagged_uuid

    return record.get_state().get_uuid()


def _record_run_uuid_from_tags(record: RunRecord) -> uuid.UUID | None:
    tags = record.get_tags() or {}
    run_uuid = tags.get("run")
    if run_uuid is not None:
        try:
            return uuid.UUID(str(run_uuid))
        except (TypeError, ValueError, AttributeError):
            pass
    return None


class ExperimentReaderThread:
    """Thread-safe wrapper around ExperimentReader via a queue pair."""

    def __init__(self, data_path: str, exp_name: str):
        self.__data_path = data_path
        print(f"ExperimentReaderThread: data_path={data_path}, exp_name={exp_name}")
        self.__exp_name = exp_name
        self.__reader: ExperimentReader = None
        self.__in_queue: Queue = Queue()
        self.__daemon = daemon.Daemon()
        self.__daemon.add(self.__lib_thread)
        self.__daemon.start()

    def __lib_thread(self, stop_flag: daemon.StopFlag):
        error = None
        try:
            self.__reader = ExperimentReader(self.__data_path, self.__exp_name)
        except Exception as exc:
            error = exc
        try:
            while stop_flag.run():
                try:
                    fn, result_queue = self.__in_queue.get(timeout=0.1)
                    try:
                        if error is not None:
                            raise error
                        result_queue.put(("ok", fn()))
                    except Exception as exc:
                        result_queue.put(("err", exc))
                except Empty:
                    pass
        finally:
            if self.__reader is not None:
                self.__reader.close()

    def __enqueue(self, fn) -> Queue:
        rq: Queue = Queue()
        self.__in_queue.put((fn, rq))
        return rq

    def __enqueue_sync(self, fn):
        status, result = self.__enqueue(fn).get()
        if status == "err":
            raise result

    def query_async(self, query: dict) -> Queue:
        q_copy = dict(query)
        q_tags = q_copy.pop("tags", {})
        return self.__enqueue(lambda: self.__reader.list_runs(q_tags=q_tags, q_args=q_copy))

    def list_all_async(self) -> Queue:
        return self.__enqueue(lambda: self.__reader.list_runs())

    def set_name(self, record: RunRecord, name: str):
        self.__enqueue_sync(lambda: record.set_name(name))

    def set_description(self, record: RunRecord, description: str):
        self.__enqueue_sync(lambda: record.set_description(description))

    def add_tag(self, record: RunRecord, key: str, value):
        self.__enqueue_sync(lambda: record.add_tag(key, value))

    def read_deferred_details_async(self, record: RunRecord) -> Queue:
        return self.__enqueue(lambda: self.__read_deferred_details(record))

    @staticmethod
    def __read_deferred_details(record: RunRecord) -> dict:
        details = {}

        try:
            state = record.get_state()
            details["settings"] = ("ok", state.get_settings().get_dict() if state else {})
            if state and state.get_type() == "langmuir":
                try:
                    details["specific"] = ("ok", _langmuir_details(state.get_settings().get_dict(), record.get_record()))
                except Exception as exc:
                    details["specific"] = ("err", exc)
        except Exception as e:
            details["settings"] = ("err", e)

        try:
            meta = record.get_metadata() or {}
            end_meta = record.get_end_metadata()
            meta_items = {"Created": _fmt_timestamp(meta.get("created_at"))}
            if end_meta:
                meta_items["Status"] = end_meta.get("status", "?")
                meta_items["Ended"] = _fmt_timestamp(end_meta.get("end_time"))
                meta_items["Reason"] = end_meta.get("end_reason", "")
            else:
                meta_items["Status"] = "Active"
            meta_items["Version"] = meta.get("version", "?")
            details["metadata"] = ("ok", meta_items)
        except Exception as e:
            details["metadata"] = ("err", e)

        return details

    def ok(self) -> bool:
        return self.__daemon.is_ok()

    def close(self):
        self.__daemon.stop()


class QueryFrame(ttk.LabelFrame):
    def __init__(self, parent, on_search, on_list_all, exp_name="exposure"):
        super().__init__(parent, text="Query / Filter", padding=8)
        self.__on_search, self.__on_list_all = on_search, on_list_all
        self.__view = EXPERIMENT_VIEWS[exp_name]
        self.__name_var, self.__date_var = tk.StringVar(self), tk.StringVar(self)
        self.__operator_var = tk.StringVar(self)
        self.__filters = []
        self.__build()

    def __build(self):
        ttk.Label(self, text="Name:").grid(row=0, column=0, sticky=tk.W, padx=2, pady=2)
        ttk.Entry(self, textvariable=self.__name_var, width=18).grid(row=0, column=1, sticky=tk.EW, padx=2, pady=2)
        ttk.Label(self, text="Date (YYYY-MM-DD):").grid(row=0, column=2, sticky=tk.W, padx=(10, 2), pady=2)
        ttk.Entry(self, textvariable=self.__date_var, width=12).grid(row=0, column=3, sticky=tk.EW, padx=2, pady=2)
        ttk.Button(self, text="Today", command=lambda: self.__date_var.set(time.strftime("%Y-%m-%d"))).grid(row=0, column=4, padx=2)
        for index, (label, key, kind) in enumerate(self.__view.filters):
            row, column = 1 + index // 2, index % 2 * 2
            variable = tk.StringVar(self)
            self.__filters.append((label, key, kind, variable))
            ttk.Label(self, text=label + ":").grid(row=row, column=column, sticky=tk.W, padx=2, pady=2)
            choices = {"source_kind": ("", "mxo", "siglent", "red_pitaya", "simulated"),
                       "acquisition_mode": ("", "sweep", "single_point"),
                       "waveform_mode": ("", "individual", "average")}.get(key)
            entry = (ttk.Combobox(self, textvariable=variable, values=choices, state="readonly", width=12)
                     if choices else ttk.Entry(self, textvariable=variable, width=12))
            entry.grid(row=row, column=column + 1, sticky=tk.EW, padx=2, pady=2)
        row = 1 + (len(self.__view.filters) + 1) // 2
        ttk.Label(self, text="Operator:").grid(row=row, column=0, sticky=tk.W, padx=2, pady=2)
        ttk.Entry(self, textvariable=self.__operator_var, width=12).grid(row=row, column=1, sticky=tk.EW, padx=2, pady=2)
        buttons = ttk.Frame(self)
        buttons.grid(row=row + 1, column=0, columnspan=5, sticky=tk.W, pady=(6, 2))
        ttk.Button(buttons, text="Search", command=self.__do_search).pack(side=tk.LEFT, padx=2)
        ttk.Button(buttons, text="List All", command=self.__on_list_all).pack(side=tk.LEFT, padx=2)
        ttk.Button(buttons, text="Clear", command=self.__clear_fields).pack(side=tk.LEFT, padx=2)
        self.columnconfigure(1, weight=1)
        self.columnconfigure(3, weight=1)

    def __clear_fields(self):
        for variable in (self.__name_var, self.__date_var, self.__operator_var,
                         *(item[3] for item in self.__filters)):
            variable.set("")

    def __do_search(self):
        query, tags = {}, {}
        if self.__name_var.get().strip():
            query["name"] = self.__name_var.get().strip()
        try:
            date = self.__date_var.get().strip()
            if date:
                from datetime import datetime, timedelta
                start = datetime.strptime(date, "%Y-%m-%d")
                query["created_min"] = start.timestamp()
                query["created_max"] = (start + timedelta(days=1)).timestamp()
            for label, key, kind, variable in self.__filters:
                value = variable.get().strip()
                if not value:
                    continue
                if kind == "text":
                    tags[key] = value
                else:
                    number = float(value)
                    if not math.isfinite(number):
                        raise ValueError(f"{label} must be finite.")
                    tags.setdefault(key, {})[kind] = number
            for key, limits in tags.items():
                if isinstance(limits, dict) and limits.get("min", -math.inf) > limits.get("max", math.inf):
                    raise ValueError(f"Minimum {key} cannot exceed maximum.")
        except ValueError as exc:
            messagebox.showerror("Invalid Input", str(exc))
            return
        if self.__operator_var.get().strip():
            tags["operator"] = self.__operator_var.get().strip()
        if tags:
            query["tags"] = tags
        self.__on_search(query)


class ResultsFrame(ttk.LabelFrame):
    _COLS = (
        "name",
        "description",
        "sample",
        "target_dose",
        "date",
        "uuid",
        "dose",
        "runtime",
        "effective_dose_rate",
        "avg_exposed_thickness",
        "avg_blank_thickness",
        "percent_development",
        "status",
    )

    def __init__(self, parent, on_selection_changed, exp_name="exposure"):
        super().__init__(parent, text="Results", padding=5)
        self.__on_selection_changed = on_selection_changed
        self.__exp_name = exp_name
        self.__columns = EXPERIMENT_VIEWS[exp_name].columns
        self.__records: dict = {}
        self.__build()

    def __build(self):
        tree_frame = ttk.Frame(self)
        tree_frame.pack(fill=tk.BOTH, expand=True)
        tree_frame.rowconfigure(0, weight=1)
        tree_frame.columnconfigure(0, weight=1)

        vsb = ttk.Scrollbar(tree_frame, orient=tk.VERTICAL)
        hsb = ttk.Scrollbar(tree_frame, orient=tk.HORIZONTAL)

        self.__tree = ttk.Treeview(
            tree_frame,
            columns=self._COLS + tuple(column for column in self.__columns if column not in self._COLS),
            displaycolumns=self.__columns,
            show="headings",
            yscrollcommand=vsb.set,
            xscrollcommand=hsb.set,
            selectmode="extended",
        )
        vsb.config(command=self.__tree.yview)
        hsb.config(command=self.__tree.xview)

        self.__tree.heading("name", text="Name")
        self.__tree.heading("description", text="Description")
        self.__tree.heading("sample", text="Sample")
        self.__tree.heading("target_dose", text="Target Dose")
        self.__tree.heading("date", text="Created")
        self.__tree.heading("uuid", text="UUID")
        self.__tree.heading("dose", text="Dose")
        self.__tree.heading("runtime", text="Runtime")
        self.__tree.heading("effective_dose_rate", text="Eff. Dose Rate (per min)")
        self.__tree.heading("avg_exposed_thickness", text="Avg Exposed (nm)")
        self.__tree.heading("avg_blank_thickness", text="Avg Blank (nm)")
        self.__tree.heading("percent_development", text="% Development")
        self.__tree.heading("status", text="Status")

        self.__tree.column("name", width=210, minwidth=70)
        self.__tree.column("description", width=200, minwidth=80)
        self.__tree.column("sample", width=130, minwidth=80)
        self.__tree.column("target_dose", width=110, minwidth=80)
        self.__tree.column("date", width=150, minwidth=100)
        self.__tree.column("uuid", width=80, minwidth=60)
        self.__tree.column("dose", width=110, minwidth=80)
        self.__tree.column("runtime", width=110, minwidth=80)
        self.__tree.column("effective_dose_rate", width=130, minwidth=90)
        self.__tree.column("avg_exposed_thickness", width=130, minwidth=90)
        self.__tree.column("avg_blank_thickness", width=130, minwidth=90)
        self.__tree.column("percent_development", width=120, minwidth=90)
        self.__tree.column("status", width=80, minwidth=60)
        for column, label in (("source_kind", "Acquisition source"), ("acquisition_mode", "Mode"),
                ("bias_range", "Requested bias (V)"), ("waveform_mode", "Saved waveforms"),
                ("acquisitions", "Requested acquisitions / point"), ("current_channel", "Current CH")):
            if column in self.__columns:
                self.__tree.heading(column, text=label)
                self.__tree.column(column, width=160, minwidth=70)

        self.__tree.grid(row=0, column=0, sticky=tk.NSEW)
        vsb.grid(row=0, column=1, sticky=tk.NS)
        hsb.grid(row=1, column=0, sticky=tk.EW)

        self.__tree.bind("<<TreeviewSelect>>", self.__on_select)

        self.__count_label = ttk.Label(self, text="No results.")
        self.__count_label.pack(side=tk.BOTTOM, anchor=tk.W, pady=(4, 0))

    def populate(self, records: list):
        self.__tree.delete(*self.__tree.get_children())
        self.__records.clear()

        for record in records:
            iid = self.__tree.insert(
                "",
                tk.END,
                values=self.row_values(record),
            )
            self.__records[iid] = record

        n = len(records)
        self.__count_label.config(text=f"{n} result{'s' if n != 1 else ''}.")

    def refresh_record(self, record: RunRecord):
        for iid, rec in self.__records.items():
            if rec is record:
                self.__tree.item(
                    iid,
                    values=self.row_values(record),
                )
                break

    def row_values(self, record):
        values = self.__row_values(record)
        if self.__exp_name == "langmuir":
            tags = record.get_tags() or {}
            single = tags.get("acquisition_mode") == "single_point"
            bias = (str(tags.get("test_bias_v", "")) if single else
                    f"{tags.get('bias_start_v', '?')} to {tags.get('bias_stop_v', '?')}")
            extra = dict(source_kind=tags.get("source_kind", ""), acquisition_mode=tags.get("acquisition_mode", ""),
                bias_range=bias, waveform_mode=tags.get("waveform_mode", "individual"),
                acquisitions=tags.get("test_captures" if single else "captures_per_bias", ""),
                current_channel=tags.get("current_channel", ""))
            values += tuple(extra[column] for column in self.__columns if column not in self._COLS)
        return values

    @staticmethod
    def __row_values(record: RunRecord) -> tuple:
        """Build a result row from database-backed fields and tags only.

        Avoid record.get_state(), record.get_metadata(), and record.get_end_metadata()
        here; those load deferred per-experiment files and should only happen when an
        experiment is selected into the detail pane.
        """
        name = record.get_name() or ""
        desc = record.get_description() or ""
        if len(desc) > 60:
            desc = desc[:57] + "..."

        tags = record.get_tags() or {}
        date_str = ResultsFrame.__entry_date_display(record)
        uuid_str = ResultsFrame.__uuid_display_from_tags(tags)
        status = str(tags.get("status", "Active"))

        return (
            name,
            desc,
            ResultsFrame.__sample_display_from_tags(tags),
            ResultsFrame.__target_dose_display_from_tags(tags),
            date_str,
            uuid_str,
            ResultsFrame.__dose_display_from_tags(tags),
            ResultsFrame.__runtime_display_from_tags(tags),
            ResultsFrame.__effective_dose_rate_display_from_tags(tags),
            ResultsFrame.__format_numeric_tag(tags.get("avg_exposed_area_thickness_nm")),
            ResultsFrame.__format_numeric_tag(tags.get("avg_blank_area_thickness_nm")),
            ResultsFrame.__percent_development_display_from_tags(tags),
            status,
        )

    @staticmethod
    def __entry_date_display(record: RunRecord) -> str:
        try:
            entry = record.get_record()
            return _fmt_timestamp(entry.get_timestamp()) if entry is not None else ""
        except Exception:
            return ""

    @staticmethod
    def __uuid_display_from_tags(tags: dict) -> str:
        run_uuid = tags.get("run")
        return str(run_uuid)[-8:] if run_uuid is not None else ""

    @staticmethod
    def __dose_display(record: RunRecord) -> str:
        return ResultsFrame.__dose_display_from_tags(record.get_tags() or {})

    @staticmethod
    def __dose_display_from_tags(tags: dict) -> str:
        dose = tags.get("dose")
        if dose is None:
            return "None"
        try:
            return f"{float(dose):.6g}"
        except (TypeError, ValueError):
            return str(dose)

    @staticmethod
    def __runtime_display(record: RunRecord) -> str:
        return ResultsFrame.__runtime_display_from_tags(record.get_tags() or {})

    @staticmethod
    def __runtime_display_from_tags(tags: dict) -> str:
        runtime = tags.get("runtime")
        if runtime is None:
            return "None"
        try:
            return f"{float(runtime):.6g}"
        except (TypeError, ValueError):
            return str(runtime)

    @staticmethod
    def __sample_display(record: RunRecord) -> str:
        return ResultsFrame.__sample_display_from_tags(record.get_tags() or {})

    @staticmethod
    def __sample_display_from_tags(tags: dict) -> str:
        sample = tags.get("sample")
        if sample is None:
            return "None"
        return str(sample)

    @staticmethod
    def __target_dose_display(record: RunRecord) -> str:
        return ResultsFrame.__target_dose_display_from_tags(record.get_tags() or {})

    @staticmethod
    def __target_dose_display_from_tags(tags: dict) -> str:
        target_dose = tags.get("target_dose")
        if target_dose is None:
            return "None"
        try:
            return f"{float(target_dose):.6g}"
        except (TypeError, ValueError):
            return str(target_dose)

    @staticmethod
    def __effective_dose_rate_display(record: RunRecord) -> str:
        return ResultsFrame.__effective_dose_rate_display_from_tags(record.get_tags() or {})

    @staticmethod
    def __effective_dose_rate_display_from_tags(tags: dict) -> str:
        dose = tags.get("dose")
        runtime = tags.get("runtime")
        if dose is None or runtime is None:
            return "None"
        try:
            runtime_f = float(runtime)
            if runtime_f == 0.0:
                return "None"
            return f"{(float(dose) / runtime_f) * 60.0:.6g}"
        except (TypeError, ValueError):
            return "None"

    @staticmethod
    def __avg_exposed_thickness_display(record: RunRecord) -> str:
        tags = record.get_tags() or {}
        return ResultsFrame.__format_numeric_tag(tags.get("avg_exposed_area_thickness_nm"))

    @staticmethod
    def __avg_blank_thickness_display(record: RunRecord) -> str:
        tags = record.get_tags() or {}
        return ResultsFrame.__format_numeric_tag(tags.get("avg_blank_area_thickness_nm"))

    @staticmethod
    def __percent_development_display_from_tags(tags: dict) -> str:
        exposed = tags.get("avg_exposed_area_thickness_nm")
        blank = tags.get("avg_blank_area_thickness_nm")
        if exposed is None or blank is None:
            return "None"
        try:
            blank_f = float(blank)
            if blank_f == 0.0:
                return "None"
            return f"{(1.0 - (float(exposed) / blank_f)) * 100.0:.6g}%"
        except (TypeError, ValueError):
            return "None"

    @staticmethod
    def __format_numeric_tag(value) -> str:
        if value is None:
            return "None"
        try:
            return f"{float(value):.6g}"
        except (TypeError, ValueError):
            return str(value)

    def get_records(self) -> list:
        records = []
        for iid in self.__tree.get_children():
            rec = self.__records.get(iid)
            if rec is not None:
                records.append(rec)
        return records

    def get_selected_record(self):
        sel = self.__tree.selection()
        if not sel:
            return None
        return self.__records.get(sel[0])

    def get_selected_records(self) -> list:
        selected = []
        for iid in self.__tree.selection():
            rec = self.__records.get(iid)
            if rec is not None:
                selected.append(rec)
        return selected

    def __on_select(self, _event):
        sel = self.__tree.selection()
        record = self.__records.get(sel[0]) if sel else None
        self.__on_selection_changed(record)


class DetailFrame(ttk.LabelFrame):
    def __init__(self, parent, reader: ExperimentReaderThread, on_saved, on_read_metrics, on_save_metrics, on_read_details, exp_name="exposure"):
        super().__init__(parent, text="Experiment Detail", padding=8)
        self.__reader = reader
        self.__on_saved = on_saved
        self.__on_read_metrics = on_read_metrics
        self.__on_save_metrics = on_save_metrics
        self.__on_read_details = on_read_details
        self.__record: RunRecord = None
        self.__build()
        self.set_experiment_type(exp_name, reader)

    def set_experiment_type(self, exp_name, reader):
        self.__reader = reader
        self.__exp_name = exp_name
        if EXPERIMENT_VIEWS[exp_name].development_metrics:
            self.__specific_lf.pack_forget()
            self.__metrics_lf.pack(fill=tk.X, padx=2, pady=4)
        else:
            self.__metrics_lf.pack_forget()
            self.__specific_lf.pack(fill=tk.X, padx=2, pady=4, before=self.__settings_lf)
        self.load_record(None)

    def __build(self):
        edit_frame = ttk.Frame(self)
        edit_frame.pack(fill=tk.X, pady=(0, 4))
        edit_frame.columnconfigure(1, weight=1)

        ttk.Label(edit_frame, text="Name:").grid(row=0, column=0, sticky=tk.W, padx=2, pady=2)
        self.__name_var = tk.StringVar()
        self.__name_entry = ttk.Entry(edit_frame, textvariable=self.__name_var, state=tk.DISABLED)
        self.__name_entry.grid(row=0, column=1, sticky=tk.EW, padx=2, pady=2)

        ttk.Label(edit_frame, text="Description:").grid(row=1, column=0, sticky=tk.W, padx=2, pady=2)
        self.__desc_var = tk.StringVar()
        self.__desc_entry = ttk.Entry(edit_frame, textvariable=self.__desc_var, state=tk.DISABLED)
        self.__desc_entry.grid(row=1, column=1, sticky=tk.EW, padx=2, pady=2)

        btn_frame = ttk.Frame(edit_frame)
        btn_frame.grid(row=2, column=0, columnspan=2, pady=5)
        self.__save_btn = ttk.Button(btn_frame, text="Save", command=self.__do_save, state=tk.DISABLED)
        self.__save_btn.pack(side=tk.LEFT, padx=3)
        self.__copy_id_btn = ttk.Button(
            btn_frame,
            text="Copy Experiment ID",
            command=self.__copy_experiment_id,
            state=tk.DISABLED,
        )
        self.__copy_id_btn.pack(side=tk.LEFT, padx=3)

        ttk.Separator(self, orient=tk.HORIZONTAL).pack(fill=tk.X, pady=(0, 4))

        container = ttk.Frame(self)
        container.pack(fill=tk.BOTH, expand=True)

        canvas = tk.Canvas(container, borderwidth=0, highlightthickness=0)
        vsb = ttk.Scrollbar(container, orient=tk.VERTICAL, command=canvas.yview)
        canvas.configure(yscrollcommand=vsb.set)
        vsb.pack(side=tk.RIGHT, fill=tk.Y)
        canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        self.__scroll_frame = ttk.Frame(canvas)
        frame_id = canvas.create_window((0, 0), window=self.__scroll_frame, anchor=tk.NW)

        self.__scroll_frame.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>", lambda e: canvas.itemconfig(frame_id, width=e.width))

        self.__settings_lf = ttk.LabelFrame(self.__scroll_frame, text="Settings", padding=5)
        self.__settings_lf.pack(fill=tk.X, padx=2, pady=4)
        self.__settings_lf.columnconfigure(0, minsize=120)
        self.__settings_lf.columnconfigure(1, weight=1)
        self.__specific_lf = ttk.LabelFrame(self.__scroll_frame, text="Langmuir capture", padding=5)
        self.__specific_lf.columnconfigure(1, weight=1)

        self.__tags_lf = ttk.LabelFrame(self.__scroll_frame, text="Tags", padding=5)
        self.__tags_lf.pack(fill=tk.X, padx=2, pady=4)
        self.__tags_lf.columnconfigure(0, minsize=120)
        self.__tags_lf.columnconfigure(1, weight=1)

        self.__tags_tree = ttk.Treeview(
            self.__tags_lf,
            columns=("key", "value"),
            show="headings",
            height=8,
            selectmode="browse",
        )
        self.__tags_tree.heading("key", text="Key")
        self.__tags_tree.heading("value", text="Value")
        self.__tags_tree.column("key", width=140, minwidth=80)
        self.__tags_tree.column("value", width=200, minwidth=80)
        self.__tags_tree.grid(row=0, column=0, columnspan=2, sticky=tk.NSEW, padx=2, pady=(0, 4))
        self.__tags_lf.rowconfigure(0, weight=1)

        self.__tag_buttons = ttk.Frame(self.__tags_lf)
        self.__tag_buttons.grid(row=1, column=0, columnspan=2, sticky=tk.W, pady=(0, 2))
        ttk.Button(self.__tag_buttons, text="Add Tag", command=self.__add_tag_dialog).pack(side=tk.LEFT, padx=2)
        ttk.Button(self.__tag_buttons, text="Edit Selected", command=self.__edit_selected_tag).pack(side=tk.LEFT, padx=2)
        self.__tags_tree.bind("<Double-1>", lambda _e: self.__edit_selected_tag())

        self.__meta_lf = ttk.LabelFrame(self.__scroll_frame, text="Metadata", padding=5)
        self.__meta_lf.pack(fill=tk.X, padx=2, pady=4)
        self.__meta_lf.columnconfigure(0, minsize=120)
        self.__meta_lf.columnconfigure(1, weight=1)

        self.__metrics_lf = ttk.LabelFrame(self.__scroll_frame, text="Development Metrics", padding=5)
        self.__metrics_lf.pack(fill=tk.X, padx=2, pady=4)
        self.__metrics_lf.columnconfigure(1, weight=1)

        ttk.Label(self.__metrics_lf, text="Exposed Thickness (nm):").grid(row=0, column=0, sticky=tk.W, padx=2, pady=2)
        self.__exposed_var = tk.StringVar()
        self.__exposed_entry = ttk.Entry(self.__metrics_lf, textvariable=self.__exposed_var)
        self.__exposed_entry.grid(row=0, column=1, sticky=tk.EW, padx=2, pady=2)

        ttk.Label(self.__metrics_lf, text="Blank Thickness (nm):").grid(row=1, column=0, sticky=tk.W, padx=2, pady=2)
        self.__blank_var = tk.StringVar()
        self.__blank_entry = ttk.Entry(self.__metrics_lf, textvariable=self.__blank_var)
        self.__blank_entry.grid(row=1, column=1, sticky=tk.EW, padx=2, pady=2)

        ttk.Label(self.__metrics_lf, text="Goodness Of Fit:").grid(row=2, column=0, sticky=tk.W, padx=2, pady=2)
        self.__gof_var = tk.StringVar()
        self.__gof_entry = ttk.Entry(self.__metrics_lf, textvariable=self.__gof_var)
        self.__gof_entry.grid(row=2, column=1, sticky=tk.EW, padx=2, pady=2)

        ttk.Label(self.__metrics_lf, text="Comma-separated floats.", foreground="gray").grid(
            row=3, column=0, columnspan=2, sticky=tk.W, padx=2, pady=(0, 4)
        )

        self.__metrics_btn_frame = ttk.Frame(self.__metrics_lf)
        self.__metrics_btn_frame.grid(row=4, column=0, columnspan=2, sticky=tk.W, pady=(2, 0))
        self.__read_metrics_btn = ttk.Button(
            self.__metrics_btn_frame,
            text="Read Metrics",
            command=self.__read_metrics,
            state=tk.DISABLED,
        )
        self.__read_metrics_btn.pack(side=tk.LEFT, padx=2)
        self.__save_metrics_btn = ttk.Button(
            self.__metrics_btn_frame,
            text="Save Metrics",
            command=self.__save_metrics,
            state=tk.DISABLED,
        )
        self.__save_metrics_btn.pack(side=tk.LEFT, padx=2)

        self.__placeholder = ttk.Label(
            self, text="Select an experiment to view details.",
            font=("Arial", 11), foreground="gray"
        )
        self.__placeholder.place(relx=0.5, rely=0.5, anchor=tk.CENTER)

    @staticmethod
    def __clear_frame(frame: ttk.Frame):
        binding = getattr(frame, "_kv_wrap_binding", None)
        if binding is not None:
            frame.unbind("<Configure>", binding)
            frame._kv_wrap_binding = None
        for child in frame.winfo_children():
            child.destroy()

    @staticmethod
    def __populate_kv_frame(frame: ttk.Frame, items: dict, empty_text="(none)"):
        DetailFrame.__clear_frame(frame)
        if not items:
            ttk.Label(frame, text=empty_text, foreground="gray").grid(row=0, column=0, sticky=tk.W)
            return
        rows = []
        frame.columnconfigure(0, minsize=0)
        for i, (k, v) in enumerate(items.items()):
            key = ttk.Label(frame, text=f"{k}:", font=("TkDefaultFont", 9, "bold"), justify=tk.LEFT, wraplength=140)
            key.grid(row=i, column=0, sticky=tk.NW, padx=2, pady=1)
            value = ttk.Label(frame, text=str(v), justify=tk.LEFT, wraplength=220)
            value.grid(row=i, column=1, sticky=tk.NW, padx=2, pady=1)
            rows.append((key, value))

        def resize(_event=None):
            available = max(80, frame.winfo_width() - 24)
            key_width = min(180, round(available * 0.4))
            for key, value in rows:
                key.configure(wraplength=key_width)
                value.configure(wraplength=available - key_width)

        frame._kv_wrap_binding = frame.bind("<Configure>", resize, add="+")
        if frame.winfo_width() > 1:
            resize()

    @staticmethod
    def __populate_read_error_frame(frame: ttk.Frame, err: Exception, on_retry):
        DetailFrame.__clear_frame(frame)
        msg = (
            "Failed to read deferred experiment data. It may still be downloading "
            "or may be stored in an older format."
        )
        ttk.Label(frame, text=msg, foreground="orange red", wraplength=420, justify=tk.LEFT).grid(
            row=0, column=0, columnspan=2, sticky=tk.W, padx=2, pady=(0, 4)
        )
        ttk.Label(frame, text=f"{type(err).__name__}: {err}", wraplength=420, justify=tk.LEFT).grid(
            row=1, column=0, columnspan=2, sticky=tk.W, padx=2, pady=(0, 4)
        )
        ttk.Button(frame, text="Retry", command=on_retry).grid(row=2, column=0, sticky=tk.W, padx=2, pady=(2, 0))

    @staticmethod
    def __populate_reading_frame(frame: ttk.Frame):
        DetailFrame.__clear_frame(frame)
        ttk.Label(frame, text="Reading data...", foreground="gray", wraplength=420, justify=tk.LEFT).grid(
            row=0, column=0, columnspan=2, sticky=tk.W, padx=2, pady=(0, 4)
        )
        progress = ttk.Progressbar(frame, mode="indeterminate")
        progress.grid(row=1, column=0, columnspan=2, sticky=tk.EW, padx=2, pady=(0, 4))
        progress.start(10)

    def load_record(self, record: RunRecord):
        self.__record = record

        if record is None:
            self.__placeholder.place(relx=0.5, rely=0.5, anchor=tk.CENTER)
            self.__name_entry.config(state=tk.DISABLED)
            self.__desc_entry.config(state=tk.DISABLED)
            self.__save_btn.config(state=tk.DISABLED)
            self.__copy_id_btn.config(state=tk.DISABLED)
            self.__set_metrics_state(False)
            self.__clear_metrics_fields()
            self.__clear_frame(self.__settings_lf)
            self.__clear_frame(self.__specific_lf)
            self.__tags_tree.delete(*self.__tags_tree.get_children())
            self.__clear_frame(self.__meta_lf)
            return

        self.__placeholder.place_forget()
        self.__name_entry.config(state=tk.NORMAL)
        self.__desc_entry.config(state=tk.NORMAL)
        self.__save_btn.config(state=tk.NORMAL)
        self.__copy_id_btn.config(state=tk.NORMAL)
        self.__set_metrics_state(True)

        self.__name_var.set(record.get_name() or "")
        self.__desc_var.set(record.get_description() or "")

        self.__tags_tree.delete(*self.__tags_tree.get_children())
        tags = record.get_tags() or {}
        for k, v in tags.items():
            self.__tags_tree.insert("", tk.END, values=(str(k), str(v)))

        self.__populate_reading_frame(self.__settings_lf)
        if self.__exp_name == "langmuir":
            self.__populate_reading_frame(self.__specific_lf)
        self.__populate_reading_frame(self.__meta_lf)
        self.__on_read_details(record)

    def set_deferred_details(self, record: RunRecord, details: dict):
        if self.__record is not record:
            return

        def _retry(record=record):
            if self.__record is record:
                self.__populate_reading_frame(self.__settings_lf)
                self.__populate_reading_frame(self.__meta_lf)
                self.__on_read_details(record)

        settings_status, settings_data = details.get("settings", ("ok", {}))
        specific_status, specific_data = details.get("specific", ("ok", {}))
        if specific_status == "ok":
            self.__populate_kv_frame(self.__specific_lf, specific_data)
        else:
            self.__populate_read_error_frame(self.__specific_lf, specific_data, _retry)
        if settings_status == "ok":
            self.__populate_kv_frame(self.__settings_lf, settings_data)
        else:
            self.__populate_read_error_frame(self.__settings_lf, settings_data, _retry)

        metadata_status, metadata_data = details.get("metadata", ("ok", {}))
        if metadata_status == "ok":
            self.__populate_kv_frame(self.__meta_lf, metadata_data)
        else:
            self.__populate_read_error_frame(self.__meta_lf, metadata_data, _retry)

    def set_deferred_details_error(self, record: RunRecord, err: Exception):
        if self.__record is not record:
            return

        def _retry(record=record):
            if self.__record is record:
                self.__populate_reading_frame(self.__settings_lf)
                self.__populate_reading_frame(self.__meta_lf)
                self.__on_read_details(record)

        self.__populate_read_error_frame(self.__settings_lf, err, _retry)
        self.__populate_read_error_frame(self.__specific_lf, err, _retry)
        self.__populate_read_error_frame(self.__meta_lf, err, _retry)

    def set_metrics_values(self, data: dict):
        exposed = data.get("exposed_area_thickness_nm", [])
        blank = data.get("blank_area_thickness_nm", [])
        gof = data.get("goodness_of_fit", [])

        self.__exposed_var.set(self.__format_float_list(exposed))
        self.__blank_var.set(self.__format_float_list(blank))
        self.__gof_var.set(self.__format_float_list(gof))

    def __clear_metrics_fields(self):
        self.__exposed_var.set("")
        self.__blank_var.set("")
        self.__gof_var.set("")

    def __set_metrics_state(self, enabled: bool):
        state = tk.NORMAL if enabled and EXPERIMENT_VIEWS[self.__exp_name].development_metrics else tk.DISABLED
        self.__exposed_entry.config(state=state)
        self.__blank_entry.config(state=state)
        self.__gof_entry.config(state=state)
        self.__read_metrics_btn.config(state=state)
        self.__save_metrics_btn.config(state=state)

    @staticmethod
    def __format_float_list(values) -> str:
        out = []
        for value in values or []:
            try:
                out.append(f"{float(value):.10g}")
            except (TypeError, ValueError):
                out.append(str(value))
        return ", ".join(out)

    @staticmethod
    def __parse_float_list(text: str, field_name: str) -> list[float]:
        stripped = text.strip()
        if not stripped:
            return []

        values = []
        for raw in stripped.split(","):
            token = raw.strip()
            if not token:
                continue
            try:
                values.append(float(token))
            except ValueError:
                raise ValueError(f"Invalid float in {field_name}: '{token}'")
        return values

    def __read_metrics(self):
        if self.__record is None:
            return
        self.__on_read_metrics(self.__record)

    def __save_metrics(self):
        if self.__record is None:
            return

        try:
            exposed = self.__parse_float_list(self.__exposed_var.get(), "Exposed Thickness")
            blank = self.__parse_float_list(self.__blank_var.get(), "Blank Thickness")
            gof = self.__parse_float_list(self.__gof_var.get(), "Goodness Of Fit")
        except ValueError as e:
            messagebox.showerror("Invalid Metrics Input", str(e))
            return

        expected_gof_count = len(exposed) + len(blank)
        if len(gof) != expected_gof_count:
            messagebox.showerror(
                "Invalid Metrics Input",
                (
                    "Goodness-of-fit list must contain exposed values first, followed by blank values. "
                    f"Expected {expected_gof_count} total GoF values "
                    f"({len(exposed)} exposed + {len(blank)} blank), got {len(gof)}."
                ),
            )
            return

        self.__on_save_metrics(self.__record, exposed, blank, gof)

    def is_showing_record(self, record: RunRecord) -> bool:
        return self.__record is record

    def __do_save(self):
        if self.__record is None:
            return
        name = self.__name_var.get().strip()
        desc = self.__desc_var.get().strip()
        try:
            self.__reader.set_name(self.__record, name)
            self.__reader.set_description(self.__record, desc)
            self.__on_saved(self.__record)
        except Exception as e:
            messagebox.showerror("Save Failed", str(e))

    def __copy_experiment_id(self):
        if self.__record is None:
            return
        run_uuid = _record_run_uuid(self.__record)
        uuid_text = str(run_uuid)
        self.clipboard_clear()
        self.clipboard_append(uuid_text)
        self.update_idletasks()

    def __add_tag_dialog(self):
        self.__tag_dialog(title="Add Or Update Tag")

    def __edit_selected_tag(self):
        if self.__record is None:
            return
        sel = self.__tags_tree.selection()
        if not sel:
            messagebox.showinfo("Edit Tag", "Select a tag to edit first.")
            return
        key, value = self.__tags_tree.item(sel[0], "values")
        self.__tag_dialog(title="Edit Tag", key=key, value=value)

    def __tag_dialog(self, title: str, key: str = "", value: str = ""):
        if self.__record is None:
            return

        dialog = tk.Toplevel(self)
        dialog.title(title)
        dialog.resizable(False, False)
        dialog.grab_set()

        frame = ttk.Frame(dialog, padding=12)
        frame.pack(fill=tk.BOTH, expand=True)

        ttk.Label(frame, text="Key:").grid(row=0, column=0, sticky=tk.W, padx=2, pady=4)
        key_entry = ttk.Entry(frame, width=22)
        key_entry.grid(row=0, column=1, padx=2, pady=4)
        key_entry.insert(0, key)

        ttk.Label(frame, text="Value:").grid(row=1, column=0, sticky=tk.W, padx=2, pady=4)
        value_entry = ttk.Entry(frame, width=22)
        value_entry.grid(row=1, column=1, padx=2, pady=4)
        value_entry.insert(0, value)

        def _on_ok():
            key = key_entry.get().strip()
            value_str = value_entry.get().strip()
            if not key:
                messagebox.showerror("Invalid Input", "Key cannot be empty.", parent=dialog)
                return
            try:
                val = int(value_str)
            except ValueError:
                try:
                    val = float(value_str)
                except ValueError:
                    val = value_str
            try:
                self.__reader.add_tag(self.__record, key, val)
            except Exception as e:
                messagebox.showerror("Error", str(e), parent=dialog)
                return
            dialog.destroy()
            self.load_record(self.__record)
            self.__on_saved(self.__record)

        btn_frame = ttk.Frame(frame)
        btn_frame.grid(row=2, column=0, columnspan=2, pady=(8, 0))
        ttk.Button(btn_frame, text="OK", command=_on_ok).pack(side=tk.LEFT, padx=5)
        ttk.Button(btn_frame, text="Cancel", command=dialog.destroy).pack(side=tk.LEFT, padx=5)

        key_entry.focus_set()
        dialog.bind("<Return>", lambda e: _on_ok())


class ExperimentsGUI:
    def __init__(self, root, data_path: str, exp_name: str, own_window: bool = True):
        if exp_name not in EXPERIMENT_VIEWS:
            raise ValueError(f"Unsupported experiment type {exp_name!r}.")
        self.root = root
        self.__closed, self.__after_id = False, None
        self.__own_window = own_window
        if self.__own_window and hasattr(root, "title"):
            root.title("Experiments Browser")
        if self.__own_window and hasattr(root, "geometry"):
            root.geometry("1200x700")
        if self.__own_window and hasattr(root, "minsize"):
            root.minsize(800, 500)

        self.__data_path = data_path
        self.__exp_name = exp_name
        self.__reader = ExperimentReaderThread(data_path, exp_name)
        self.__dev_metrics = DevelopmentMetrics(self.__data_path) if EXPERIMENT_VIEWS[exp_name].development_metrics else None
        self.__pending_query: Queue = None
        self.__dose_recalc_queue: Queue = Queue()
        self.__dose_recalc_cancel = threading.Event()
        self.__dose_recalc_worker = None

        self.__metrics_queue: Queue = Queue()
        self.__metrics_read_worker = None
        self.__metrics_save_worker = None

        self.__detail_queue: Queue = None
        self.__detail_record: RunRecord = None

        self.__dose_dialog = None
        self.__dose_progressbar = None
        self.__dose_progress_var = tk.DoubleVar(value=0.0)
        self.__dose_status_var = tk.StringVar(value="")
        self.__dose_info_var = tk.StringVar(value="")
        self.__dose_cancel_btn = None

        self.__export_queue: Queue = Queue()
        self.__export_worker = None

        self.__plot_queue: Queue = Queue()
        self.__plot_worker = None

        self.__volts_plot_queue: Queue = Queue()
        self.__volts_plot_worker = None

        self.__cadence_plot_queue: Queue = Queue()
        self.__cadence_plot_worker = None

        self.__loading_dialog = None
        self.__loading_progressbar = None
        self.__loading_progress_var = tk.DoubleVar(value=0.0)

        self.__status_var = tk.StringVar(value="Ready.")
        ttk.Label(root, textvariable=self.__status_var, anchor=tk.W, relief=tk.SUNKEN, padding=(4, 2)).pack(
            side=tk.BOTTOM, fill=tk.X)

        paned = self.__paned = ttk.PanedWindow(root, orient=tk.HORIZONTAL)
        self.__initial_sash_binding = paned.bind("<Configure>", self.__set_initial_sash)
        paned.pack(fill=tk.BOTH, expand=True, padx=5, pady=5)

        left = ttk.Frame(paned)
        paned.add(left, weight=3)

        self.__left = left
        picker = ttk.Frame(left)
        picker.pack(fill=tk.X, padx=2, pady=(2, 4))
        ttk.Label(picker, text="Experiment type:").pack(side=tk.LEFT, padx=(0, 6))
        self.__type_var = tk.StringVar(root, value=EXPERIMENT_VIEWS[exp_name].label)
        self.__type_choice = ttk.Combobox(picker, textvariable=self.__type_var,
            values=tuple(view.label for view in EXPERIMENT_VIEWS.values()), state="readonly", width=18)
        self.__type_choice.pack(side=tk.LEFT)
        self.__type_choice.bind("<<ComboboxSelected>>", self.__change_type)
        self.__query_frame = QueryFrame(left, on_search=self.__on_search, on_list_all=self.__on_list_all, exp_name=exp_name)
        self.__query_frame.pack(fill=tk.X, padx=2, pady=(2, 4))

        self.__actions_frame = ttk.Frame(left)
        self.__actions_frame.pack(fill=tk.X, padx=2, pady=(0, 4))
        self.__build_actions()

        self.__results_frame = ResultsFrame(left, on_selection_changed=self.__on_selection_changed, exp_name=exp_name)
        self.__results_frame.pack(fill=tk.BOTH, expand=True, padx=2, pady=2)

        right = ttk.Frame(paned)
        paned.add(right, weight=2)

        self.__detail_frame = DetailFrame(
            right,
            reader=self.__reader,
            on_saved=self.__on_record_saved,
            on_read_metrics=self.__on_read_metrics,
            on_save_metrics=self.__on_save_metrics,
            on_read_details=self.__on_read_details,
            exp_name=exp_name,
        )
        self.__detail_frame.pack(fill=tk.BOTH, expand=True, padx=2, pady=2)

        if self.__own_window and hasattr(root, "protocol"):
            root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.__updater()
        self.list_all()

    def __set_initial_sash(self, event):
        if event.width <= 1:
            return
        # Tree columns request a wide pane; reserve visible space for details on
        # the first layout, then leave the sash position under operator control.
        self.__paned.sashpos(0, round(event.width * 0.6))
        self.__paned.unbind("<Configure>", self.__initial_sash_binding)
        self.__initial_sash_binding = None

    def list_all(self):
        """Refresh the currently selected experiment type."""
        self.__on_list_all()

    def __build_actions(self):
        for child in self.__actions_frame.winfo_children():
            child.destroy()
        actions = [("Export Experiments To...", self.__on_export_selected_experiments)]
        if self.__exp_name == "langmuir":
            actions.append(("Langmuir I–V / waveforms (Selected)", self.__on_langmuir_analysis))
        elif self.__exp_name == "exposure":
            actions.extend((
                ("Recalculate Selected Dose", self.__on_recalculate_selected_dose),
                ("Recalculate Doses (Listed)", self.__on_recalculate_listed_doses),
                ("Combined Dose/Runtime (Selected)", self.__on_combined_selected_dose_runtime),
                ("Plot Dose Graph (Selected)", self.__on_plot_selected_dose_graph),
                ("Plot Volts Graph (Selected)", self.__on_plot_selected_volts_graph),
                ("Capture Integrity (Selected)", self.__on_plot_selected_capture_cadence),
            ))
        for index, (label, callback) in enumerate(actions):
            ttk.Button(self.__actions_frame, text=label, command=callback).grid(
                row=index // 2, column=index % 2, sticky=tk.EW, padx=2, pady=2)
        for column in range(2):
            self.__actions_frame.columnconfigure(column, weight=1)

    def __background_busy(self):
        workers = (self.__dose_recalc_worker, self.__export_worker, self.__plot_worker,
                   self.__volts_plot_worker, self.__cadence_plot_worker,
                   self.__metrics_read_worker, self.__metrics_save_worker)
        queues = (self.__dose_recalc_queue, self.__export_queue, self.__plot_queue,
                  self.__volts_plot_queue, self.__cadence_plot_queue, self.__metrics_queue)
        return any(worker is not None and worker.is_alive() for worker in workers) or any(not q.empty() for q in queues)

    def __change_type(self, _event=None):
        selected = next((key for key, view in EXPERIMENT_VIEWS.items() if view.label == self.__type_var.get()), None)
        if selected is None or selected == self.__exp_name:
            return
        if self.__background_busy():
            self.__type_var.set(EXPERIMENT_VIEWS[self.__exp_name].label)
            messagebox.showinfo("Experiment type", "Wait for the current export or analysis to finish before changing experiment type.")
            return
        self.__pending_query = self.__detail_queue = self.__detail_record = None
        self.__hide_loading_dialog()
        self.__reader.close()
        self.__exp_name = selected
        self.__reader = ExperimentReaderThread(self.__data_path, selected)
        if EXPERIMENT_VIEWS[selected].development_metrics and self.__dev_metrics is None:
            self.__dev_metrics = DevelopmentMetrics(self.__data_path)
        self.__query_frame.destroy()
        self.__query_frame = QueryFrame(self.__left, self.__on_search, self.__on_list_all, exp_name=selected)
        self.__query_frame.pack(fill=tk.X, padx=2, pady=(2, 4), before=self.__actions_frame)
        self.__results_frame.destroy()
        self.__results_frame = ResultsFrame(self.__left, self.__on_selection_changed, exp_name=selected)
        self.__results_frame.pack(fill=tk.BOTH, expand=True, padx=2, pady=2)
        self.__detail_frame.set_experiment_type(selected, self.__reader)
        self.__build_actions()
        self.list_all()

    def __on_langmuir_analysis(self):
        records = self.__results_frame.get_selected_records()
        if not records:
            messagebox.showinfo("Langmuir analysis", "Select one or more Langmuir runs to compare their waveforms and I–V curves.")
            return
        from chamber_ctl.gui.langmuir_analysis import show_langmuir_analysis
        show_langmuir_analysis(self.root, self.__data_path, [_record_run_uuid(record) for record in records])

    def __on_search(self, query: dict):
        self.__pending_query = self.__reader.query_async(query)
        self.__show_loading_dialog("Searching experiments...")
        self.__status_var.set("Searching...")

    def __on_list_all(self):
        self.__pending_query = self.__reader.list_all_async()
        self.__show_loading_dialog("Loading all experiments...")
        self.__status_var.set("Loading all experiments...")

    def __show_loading_dialog(self, message: str, determinate: bool = False, maximum: int = 1):
        if self.__loading_dialog is not None and self.__loading_dialog.winfo_exists():
            self.__hide_loading_dialog()

        dialog = tk.Toplevel(self.root)
        dialog.title("Please Wait")
        dialog.geometry("320x90")
        dialog.resizable(False, False)
        dialog.transient(self.root)
        dialog.grab_set()

        frame = ttk.Frame(dialog, padding=12)
        frame.pack(fill=tk.BOTH, expand=True)

        ttk.Label(frame, text=message).pack(anchor=tk.W, pady=(0, 6))
        mode = "determinate" if determinate else "indeterminate"
        self.__loading_progress_var.set(0.0)
        self.__loading_progressbar = ttk.Progressbar(
            frame,
            mode=mode,
            variable=self.__loading_progress_var,
            maximum=max(maximum, 1),
        )
        self.__loading_progressbar.pack(fill=tk.X)
        if not determinate:
            self.__loading_progressbar.start(10)

        dialog.protocol("WM_DELETE_WINDOW", lambda: None)
        self.__loading_dialog = dialog

    def __hide_loading_dialog(self):
        if self.__loading_progressbar is not None:
            self.__loading_progressbar.stop()
        if self.__loading_dialog is not None and self.__loading_dialog.winfo_exists():
            self.__loading_dialog.grab_release()
            self.__loading_dialog.destroy()
        self.__loading_dialog = None
        self.__loading_progressbar = None
        self.__loading_progress_var.set(0.0)

    def __on_selection_changed(self, record: RunRecord):
        self.__detail_frame.load_record(record)
        if record is None:
            self.__detail_queue = None
            self.__detail_record = None
            return

        if not EXPERIMENT_VIEWS[self.__exp_name].development_metrics:
            return
        # Clear stale values immediately, then try loading metrics for the new selection.
        self.__detail_frame.set_metrics_values({})
        self.__on_read_metrics(record, notify_if_busy=False)

    def __on_record_saved(self, record: RunRecord):
        self.__results_frame.refresh_record(record)

    def __on_read_details(self, record: RunRecord):
        self.__detail_record = record
        self.__detail_queue = self.__reader.read_deferred_details_async(record)

    def __on_read_metrics(self, record: RunRecord, notify_if_busy: bool = True):
        if self.__metrics_read_worker is not None and self.__metrics_read_worker.is_alive():
            if notify_if_busy:
                messagebox.showinfo("Read Metrics", "A metrics read operation is already in progress.")
            return

        run_uuid = _record_run_uuid_from_tags(record)
        if run_uuid is None:
            self.__status_var.set("Cannot read development metrics: selected run has no run UUID tag.")
            if notify_if_busy:
                messagebox.showerror("Read Metrics Failed", "Selected run has no run UUID tag.")
            return

        self.__status_var.set(f"Reading development metrics ...{str(run_uuid)[-8:]}")

        self.__metrics_read_worker = threading.Thread(
            target=self.__read_metrics_thread,
            args=(record, run_uuid),
            daemon=True,
        )
        self.__metrics_read_worker.start()

    def __read_metrics_thread(self, record: RunRecord, run_uuid: uuid.UUID):
        try:
            data = self.__dev_metrics.read_ellipsometry_data(run_uuid)
            self.__metrics_queue.put(("read_ok", record, run_uuid, data))
        except Exception as e:
            self.__metrics_queue.put(("read_err", record, run_uuid, e))

    @staticmethod
    def __is_missing_metrics_file_error(err: Exception) -> bool:
        if isinstance(err, FileNotFoundError):
            return True

        msg = str(err).lower()
        has_missing_hint = ("no such file" in msg) or ("not found" in msg) or ("does not exist" in msg)
        mentions_metrics_file = "ellipsometry.json" in msg
        return has_missing_hint and mentions_metrics_file

    def __on_save_metrics(self, record: RunRecord, exposed: list[float], blank: list[float], gof: list[float]):
        if self.__metrics_save_worker is not None and self.__metrics_save_worker.is_alive():
            messagebox.showinfo("Save Metrics", "A metrics save operation is already in progress.")
            return

        run_uuid = _record_run_uuid_from_tags(record)
        if run_uuid is None:
            self.__status_var.set("Cannot save development metrics: selected run has no run UUID tag.")
            messagebox.showerror("Save Metrics Failed", "Selected run has no run UUID tag.")
            return

        self.__status_var.set(f"Saving development metrics ...{str(run_uuid)[-8:]}")

        self.__metrics_save_worker = threading.Thread(
            target=self.__save_metrics_thread,
            args=(record, run_uuid, exposed, blank, gof),
            daemon=True,
        )
        self.__metrics_save_worker.start()

    def __save_metrics_thread(
        self,
        record: RunRecord,
        run_uuid: uuid.UUID,
        exposed: list[float],
        blank: list[float],
        gof: list[float],
    ):
        try:
            self.__dev_metrics.save_ellipsometry_data(run_uuid, exposed, blank, gof)
            self.__metrics_queue.put(("save_ok", record, run_uuid))
        except Exception as e:
            self.__metrics_queue.put(("save_err", record, run_uuid, str(e)))

    def __on_export_selected_experiments(self):
        records = self.__results_frame.get_selected_records()
        if not records:
            messagebox.showinfo("Export Experiments", "Select one or more experiments from the list first.")
            return

        if self.__export_worker is not None and self.__export_worker.is_alive():
            messagebox.showinfo("Export Experiments", "An export is already in progress.")
            return

        target_dir = filedialog.askdirectory(title="Export Experiments To")
        if not target_dir:
            return

        overwrite = messagebox.askyesno(
            "Overwrite Existing?",
            "Overwrite existing experiment folders if they already exist?",
        )

        run_ids = [_record_run_uuid(record) for record in records]
        self.__show_loading_dialog(
            f"Exporting {len(run_ids)} experiment(s)...",
            determinate=True,
            maximum=len(run_ids),
        )
        self.__status_var.set(f"Exporting {len(run_ids)} experiment(s)...")

        self.__export_worker = threading.Thread(
            target=self.__export_selected_thread,
            args=(run_ids, target_dir, overwrite),
            daemon=True,
        )
        self.__export_worker.start()

    def __export_selected_thread(self, run_ids: list, target_dir: str, overwrite: bool):
        reader = ExperimentReader(self.__data_path, self.__exp_name)
        errors = []
        total = len(run_ids)

        for idx, run_uuid in enumerate(run_ids, start=1):
            try:
                export_experiment_data(run_uuid, target_dir, reader, overwrite)
                self.__export_queue.put(("progress", idx, total, run_uuid))
            except Exception as e:
                errors.append((run_uuid, str(e)))
                self.__export_queue.put(("error", idx, total, run_uuid, str(e)))

        self.__export_queue.put(("done", total, errors))

    def __on_recalculate_listed_doses(self):
        records = self.__results_frame.get_records()
        if not records:
            messagebox.showinfo("Recalculate Doses", "No listed experiments to recalculate.")
            return

        self.__start_dose_recalc(records)

    def __on_recalculate_selected_dose(self):
        record = self.__results_frame.get_selected_record()
        if record is None:
            messagebox.showinfo("Recalculate Dose", "Select an experiment from the list first.")
            return

        self.__start_dose_recalc([record])

    def __on_combined_selected_dose_runtime(self):
        records = self.__results_frame.get_selected_records()
        if not records:
            messagebox.showinfo("Combined Dose/Runtime", "Select one or more experiments from the list first.")
            return

        dose_total = 0.0
        runtime_total = 0.0
        dose_count = 0
        runtime_count = 0
        invalid_dose = 0
        invalid_runtime = 0

        for record in records:
            tags = record.get_tags() or {}

            dose_val = tags.get("dose")
            if dose_val is not None:
                try:
                    dose_total += float(dose_val)
                    dose_count += 1
                except (TypeError, ValueError):
                    invalid_dose += 1

            runtime_val = tags.get("runtime")
            if runtime_val is not None:
                try:
                    runtime_total += float(runtime_val)
                    runtime_count += 1
                except (TypeError, ValueError):
                    invalid_runtime += 1

        selected_count = len(records)
        self.__status_var.set(
            f"Combined selected ({selected_count}): dose={dose_total:.6g} mJ/cm2, runtime={runtime_total:.6g} s"
        )

        message = (
            f"Selected experiments: {selected_count}\n"
            f"\n"
            f"Total dose: {dose_total:.6g} mJ/cm2 (from {dose_count} tag(s))\n"
            f"Total runtime: {runtime_total:.6g} s (from {runtime_count} tag(s))"
        )
        if invalid_dose or invalid_runtime:
            message += (
                f"\n\nIgnored invalid values — dose: {invalid_dose}, runtime: {invalid_runtime}."
            )

        messagebox.showinfo("Combined Dose/Runtime", message)

    def __start_dose_recalc(self, records: list[RunRecord]):

        if self.__dose_recalc_worker is not None and self.__dose_recalc_worker.is_alive():
            messagebox.showinfo("Recalculate Doses", "Dose recalculation is already running.")
            return

        self.__open_dose_progress_dialog(len(records))

        self.__dose_recalc_cancel.clear()
        self.__dose_recalc_worker = threading.Thread(
            target=self.__dose_recalc_thread,
            args=(records,),
            daemon=True,
        )
        self.__dose_recalc_worker.start()

    def __on_plot_selected_dose_graph(self):
        records = self.__results_frame.get_selected_records()
        if not records:
            messagebox.showinfo("Plot Dose Graph", "Select one or more experiments from the list first.")
            return

        if self.__plot_worker is not None and self.__plot_worker.is_alive():
            messagebox.showinfo("Plot Dose Graph", "A graph is already being prepared.")
            return

        run_ids = [_record_run_uuid(record) for record in records]
        self.__show_loading_dialog(
            f"Preparing dose graph for {len(run_ids)} experiment(s)...",
            determinate=True,
            maximum=len(run_ids),
        )
        self.__status_var.set(f"Preparing dose graph for {len(run_ids)} experiment(s)...")

        self.__plot_worker = threading.Thread(
            target=self.__plot_selected_thread,
            args=(run_ids,),
            daemon=True,
        )
        self.__plot_worker.start()

    def __on_plot_selected_volts_graph(self):
        records = self.__results_frame.get_selected_records()
        if not records:
            messagebox.showinfo("Plot Volts Graph", "Select one or more experiments from the list first.")
            return

        if self.__volts_plot_worker is not None and self.__volts_plot_worker.is_alive():
            messagebox.showinfo("Plot Volts Graph", "A graph is already being prepared.")
            return

        run_ids = [_record_run_uuid(record) for record in records]
        self.__show_loading_dialog(
            f"Preparing volts graph for {len(run_ids)} experiment(s)...",
            determinate=True,
            maximum=len(run_ids),
        )
        self.__status_var.set(f"Preparing volts graph for {len(run_ids)} experiment(s)...")

        self.__volts_plot_worker = threading.Thread(
            target=self.__plot_volts_selected_thread,
            args=(run_ids,),
            daemon=True,
        )
        self.__volts_plot_worker.start()

    def __on_plot_selected_capture_cadence(self):
        records = self.__results_frame.get_selected_records()
        if len(records) != 1:
            messagebox.showinfo(
                "Capture Integrity",
                "Select exactly one experiment from the list first.",
            )
            return
        if self.__cadence_plot_worker is not None and self.__cadence_plot_worker.is_alive():
            messagebox.showinfo("Capture Integrity", "A capture integrity graph is already being prepared.")
            return

        run_id = _record_run_uuid(records[0])
        self.__show_loading_dialog("Preparing capture integrity graph...", determinate=True, maximum=1)
        self.__status_var.set(f"Preparing capture integrity graph (...{str(run_id)[-8:]})")
        self.__cadence_plot_worker = threading.Thread(
            target=self.__plot_capture_cadence_thread,
            args=(run_id,),
            daemon=True,
        )
        self.__cadence_plot_worker.start()

    def __plot_selected_thread(self, run_ids: list):
        exp_reader = ExperimentReader(self.__data_path, self.__exp_name)
        traces = []
        errors = []
        total = len(run_ids)

        try:
            for idx, run_uuid in enumerate(run_ids, start=1):
                try:
                    run = exp_reader.locate_run_by_uuid(run_uuid)
                    name = f"{run.get_name()}:{run.get_description()}"
                    series = load_experiment_dose_series(run_uuid, run.get_record())

                    traces.append((name, series.cumulative_runtime_seconds, series.cumulative_dose_mj_cm2))
                    self.__plot_queue.put(("progress", idx, total, run_uuid))
                except Exception as e:
                    errors.append((run_uuid, str(e)))
                    self.__plot_queue.put(("error", idx, total, run_uuid, str(e)))
        finally:
            exp_reader.close()

        self.__plot_queue.put(("done", traces, errors, total))

    def __plot_volts_selected_thread(self, run_ids: list):
        exp_reader = ExperimentReader(self.__data_path, self.__exp_name)
        traces = []
        errors = []
        total = len(run_ids)

        try:
            for idx, run_uuid in enumerate(run_ids, start=1):
                try:
                    run = exp_reader.locate_run_by_uuid(run_uuid)
                    name = f"{run.get_name()}:{run.get_description()}"
                    series = load_experiment_peak_voltage_series(run.get_record())

                    traces.append((name, series.time_seconds, series.peak_volts))
                    self.__volts_plot_queue.put(("progress", idx, total, run_uuid))
                except Exception as e:
                    errors.append((run_uuid, str(e)))
                    self.__volts_plot_queue.put(("error", idx, total, run_uuid, str(e)))
        finally:
            exp_reader.close()

        self.__volts_plot_queue.put(("done", traces, errors, total))

    def __plot_capture_cadence_thread(self, run_id: uuid.UUID):
        experiment_reader = ExperimentReader(self.__data_path, self.__exp_name)
        try:
            run = experiment_reader.locate_run_by_uuid(run_id)
            if run is None:
                raise FileNotFoundError(f"Exposure {run_id} was not found.")
            result = ensure_capture_cadence_graph(run_id, run.get_record(), self.__data_path)
            if result.graph is None:
                raise RuntimeError(f"Capture cadence is {result.status.replace('_', ' ')}.")
            name = f"{run.get_name()}:{run.get_description()}"
        except Exception as exc:
            self.__cadence_plot_queue.put(("error", run_id, str(exc)))
        else:
            self.__cadence_plot_queue.put(("done", run_id, name, result.graph))
        finally:
            experiment_reader.close()

    def __open_dose_progress_dialog(self, total_count: int):
        if self.__dose_dialog is not None and self.__dose_dialog.winfo_exists():
            self.__dose_dialog.destroy()

        dialog = tk.Toplevel(self.root)
        dialog.title("Recalculate Doses")
        dialog.geometry("520x170")
        dialog.resizable(False, False)
        dialog.transient(self.root)

        frame = ttk.Frame(dialog, padding=12)
        frame.pack(fill=tk.BOTH, expand=True)

        self.__dose_progress_var.set(0.0)
        self.__dose_status_var.set(f"Calculated: 0 | Remaining: {total_count}")
        self.__dose_info_var.set("Starting...")

        ttk.Label(frame, textvariable=self.__dose_status_var).pack(anchor=tk.W, pady=(0, 6))
        self.__dose_progressbar = ttk.Progressbar(
            frame,
            mode="determinate",
            maximum=max(total_count, 1),
            variable=self.__dose_progress_var,
        )
        self.__dose_progressbar.pack(fill=tk.X)
        ttk.Label(frame, textvariable=self.__dose_info_var).pack(anchor=tk.W, pady=(8, 0))

        btn_frame = ttk.Frame(frame)
        btn_frame.pack(fill=tk.X, pady=(10, 0))
        self.__dose_cancel_btn = ttk.Button(btn_frame, text="Cancel", command=self.__cancel_dose_recalc)
        self.__dose_cancel_btn.pack(side=tk.RIGHT)

        dialog.protocol("WM_DELETE_WINDOW", self.__cancel_dose_recalc)
        self.__dose_dialog = dialog

    def __cancel_dose_recalc(self):
        self.__dose_recalc_cancel.set()
        self.__dose_status_var.set("Cancel requested...")
        if self.__dose_cancel_btn is not None and self.__dose_cancel_btn.winfo_exists():
            self.__dose_cancel_btn.config(state=tk.DISABLED)

    def __dose_recalc_thread(self, records: list[RunRecord]):
        total = len(records)
        processed = 0
        errors = 0

        # Keep database access thread-affine: instantiate readers in this worker thread.
        experiment_reader = ExperimentReader(self.__data_path, self.__exp_name)

        for i, record in enumerate(records, start=1):
            if self.__dose_recalc_cancel.is_set():
                break

            run_uuid = _record_run_uuid(record)
            try:
                worker_record = experiment_reader.get_run(run_uuid)
                result = analyze_experiment_entry(run_uuid, worker_record.get_record())
                entry = worker_record.get_record()
                revision = DoseAnalysisRevision(uuid.uuid4(), time.time(), result)
                source_key = load_capture_source_key(entry)
                if source_key is None:
                    write_analysis_revision(entry, revision, promote=True)
                else:
                    write_capture_analysis_revision(entry, revision, source_key)
                tags = entry.get_tags()
                dose = float(tags.get("dose", result.total_dose_mj_cm2))
                runtime = float(tags.get("runtime", result.runtime_seconds))
                processed += 1
                self.__dose_recalc_queue.put(("progress", i, total, record, run_uuid, float(dose), float(runtime)))
            except Exception as e:
                errors += 1
                self.__dose_recalc_queue.put(("error", i, total, record, run_uuid, str(e)))

        canceled = self.__dose_recalc_cancel.is_set()
        experiment_reader.close()
        self.__dose_recalc_queue.put(("done", processed, total, errors, canceled))

    def __updater(self):
        if self.__closed:
            return
        if self.__pending_query is not None:
            try:
                status, result = self.__pending_query.get_nowait()
                self.__pending_query = None
                self.__hide_loading_dialog()
                if status == "ok":
                    self.__results_frame.populate(result)
                    n = len(result)
                    self.__status_var.set(f"Found {n} result{'s' if n != 1 else ''}.")
                else:
                    self.__status_var.set(f"Error: {result}")
                    messagebox.showerror("Query Error", str(result))
            except Empty:
                pass

        if self.__detail_queue is not None:
            try:
                status, result = self.__detail_queue.get_nowait()
                record = self.__detail_record
                self.__detail_queue = None
                self.__detail_record = None

                if status == "ok":
                    self.__detail_frame.set_deferred_details(record, result)
                else:
                    self.__detail_frame.set_deferred_details_error(record, result)
            except Empty:
                pass

        try:
            while True:
                msg = self.__dose_recalc_queue.get_nowait()
                m_type = msg[0]

                if m_type == "progress":
                    _t, done, total, record, run_uuid, dose, runtime = msg
                    self.__dose_progress_var.set(done)
                    self.__dose_status_var.set(f"Calculated: {done} | Remaining: {max(total - done, 0)}")
                    self.__dose_info_var.set(
                        f"...{str(run_uuid)[-8:]}  dose={dose:.6g} mJ/cm2  runtime={runtime:.6g} s"
                    )
                    self.__results_frame.refresh_record(record)
                    if self.__detail_frame.is_showing_record(record):
                        self.__detail_frame.load_record(record)

                elif m_type == "error":
                    _t, done, total, record, run_uuid, err = msg
                    self.__dose_progress_var.set(done)
                    self.__dose_status_var.set(f"Calculated: {done} | Remaining: {max(total - done, 0)}")
                    self.__dose_info_var.set(f"Failed ...{str(run_uuid)[-8:]}: {err}")

                elif m_type == "done":
                    _t, processed, total, errors, canceled = msg
                    remaining = max(total - processed, 0)
                    if canceled:
                        self.__status_var.set(
                            f"Dose recalculation canceled. Completed {processed}, remaining {remaining}, errors {errors}."
                        )
                        self.__dose_status_var.set(
                            f"Canceled. Calculated: {processed} | Remaining: {remaining} | Errors: {errors}"
                        )
                    else:
                        self.__status_var.set(f"Dose recalculation done. Calculated {processed}/{total}, errors {errors}.")
                        self.__dose_status_var.set(
                            f"Done. Calculated: {processed} | Remaining: {remaining} | Errors: {errors}"
                        )

                    if self.__dose_cancel_btn is not None and self.__dose_cancel_btn.winfo_exists():
                        self.__dose_cancel_btn.config(text="Close", state=tk.NORMAL)
                        self.__dose_cancel_btn.configure(command=self.__close_dose_dialog)
        except Empty:
            pass

        try:
            while True:
                msg = self.__cadence_plot_queue.get_nowait()
                m_type = msg[0]
                self.__hide_loading_dialog()
                if m_type == "done":
                    _t, run_id, name, graph = msg
                    try:
                        show_capture_cadence_figure(
                            graph,
                            title=f"Capture Integrity - {name}",
                        )
                    except Exception as exc:
                        self.__status_var.set(f"Could not open capture integrity graph: {exc}")
                        messagebox.showerror("Capture Integrity", str(exc))
                    else:
                        self.__status_var.set(f"Capture integrity graph ready (...{str(run_id)[-8:]})")
                elif m_type == "error":
                    _t, run_id, error = msg
                    self.__status_var.set(f"Capture integrity failed (...{str(run_id)[-8:]})")
                    messagebox.showerror("Capture Integrity", error)
        except Empty:
            pass

        try:
            while True:
                msg = self.__export_queue.get_nowait()
                m_type = msg[0]

                if m_type == "progress":
                    _t, done, total, run_uuid = msg
                    self.__loading_progress_var.set(done)
                    self.__status_var.set(f"Exported {done}/{total} experiments...")

                elif m_type == "error":
                    _t, done, total, run_uuid, err = msg
                    self.__loading_progress_var.set(done)
                    self.__status_var.set(f"Export {done}/{total}: failed ...{str(run_uuid)[-8:]} ({err})")

                elif m_type == "done":
                    _t, total, errors = msg
                    self.__hide_loading_dialog()
                    if errors:
                        self.__status_var.set(f"Export complete with errors: {total - len(errors)}/{total} succeeded.")
                        first_uuid, first_err = errors[0]
                        messagebox.showwarning(
                            "Export Complete",
                            f"Exported {total - len(errors)}/{total} experiments. "
                            f"First error (...{str(first_uuid)[-8:]}): {first_err}",
                        )
                    else:
                        self.__status_var.set(f"Export complete: {total}/{total} succeeded.")
                        messagebox.showinfo("Export Complete", f"Exported {total} experiment(s).")
        except Empty:
            pass

        try:
            while True:
                msg = self.__plot_queue.get_nowait()
                m_type = msg[0]

                if m_type == "progress":
                    _t, done, total, run_uuid = msg
                    self.__loading_progress_var.set(done)
                    self.__status_var.set(f"Preparing graph {done}/{total} (...{str(run_uuid)[-8:]})")

                elif m_type == "error":
                    _t, done, total, run_uuid, err = msg
                    self.__loading_progress_var.set(done)
                    self.__status_var.set(f"Graph {done}/{total}: failed ...{str(run_uuid)[-8:]} ({err})")

                elif m_type == "done":
                    _t, traces, errors, total = msg
                    self.__hide_loading_dialog()

                    if traces:
                        fig = go.Figure()
                        for name, times, doses in traces:
                            fig.add_trace(go.Scatter(x=times, y=doses, mode="lines", name=name))
                        fig.update_layout(
                            title="Dose vs Time",
                            xaxis_title="Time (s)",
                            yaxis_title="Dose (mJ/cm2)",
                        )
                        fig.show()

                    if errors:
                        success = len(traces)
                        self.__status_var.set(
                            f"Graph ready with errors: {success}/{total} experiments plotted."
                        )
                        first_uuid, first_err = errors[0]
                        messagebox.showwarning(
                            "Plot Dose Graph",
                            f"Plotted {success}/{total} experiment(s). "
                            f"First error (...{str(first_uuid)[-8:]}): {first_err}",
                        )
                    else:
                        self.__status_var.set(f"Graph ready: {len(traces)}/{total} experiments plotted.")

        except Empty:
            pass

        try:
            while True:
                msg = self.__volts_plot_queue.get_nowait()
                m_type = msg[0]

                if m_type == "progress":
                    _t, done, total, run_uuid = msg
                    self.__loading_progress_var.set(done)
                    self.__status_var.set(f"Preparing volts graph {done}/{total} (...{str(run_uuid)[-8:]})")

                elif m_type == "error":
                    _t, done, total, run_uuid, err = msg
                    self.__loading_progress_var.set(done)
                    self.__status_var.set(f"Volts graph {done}/{total}: failed ...{str(run_uuid)[-8:]} ({err})")

                elif m_type == "done":
                    _t, traces, errors, total = msg
                    self.__hide_loading_dialog()

                    if traces:
                        fig = go.Figure()
                        for name, times, volts in traces:
                            fig.add_trace(go.Scatter(x=times, y=volts, mode="lines", name=name))
                        fig.update_layout(
                            title="Peak Voltages vs Time",
                            xaxis_title="Time (s)",
                            yaxis_title="Voltage (V)",
                        )
                        fig.show()

                    if errors:
                        success = len(traces)
                        self.__status_var.set(
                            f"Volts graph ready with errors: {success}/{total} experiments plotted."
                        )
                        first_uuid, first_err = errors[0]
                        messagebox.showwarning(
                            "Plot Volts Graph",
                            f"Plotted {success}/{total} experiment(s). "
                            f"First error (...{str(first_uuid)[-8:]}): {first_err}",
                        )
                    else:
                        self.__status_var.set(f"Volts graph ready: {len(traces)}/{total} experiments plotted.")

        except Empty:
            pass

        try:
            while True:
                msg = self.__metrics_queue.get_nowait()
                m_type = msg[0]

                if m_type == "read_ok":
                    _t, record, run_uuid, data = msg
                    if self.__detail_frame.is_showing_record(record):
                        self.__detail_frame.set_metrics_values(data)
                    self.__status_var.set(f"Development metrics loaded for ...{str(run_uuid)[-8:]}")

                elif m_type == "read_err":
                    _t, record, run_uuid, err = msg
                    if self.__is_missing_metrics_file_error(err):
                        if self.__detail_frame.is_showing_record(record):
                            self.__detail_frame.set_metrics_values({})
                        self.__status_var.set(f"No development metrics for ...{str(run_uuid)[-8:]}")
                    else:
                        self.__status_var.set(f"Read metrics failed for ...{str(run_uuid)[-8:]}")
                        messagebox.showerror("Read Metrics Failed", str(err))

                elif m_type == "save_ok":
                    _t, record, run_uuid = msg
                    self.__status_var.set(f"Development metrics saved for ...{str(run_uuid)[-8:]}")
                    if self.__detail_frame.is_showing_record(record):
                        self.__detail_frame.load_record(record)
                    self.__results_frame.refresh_record(record)
                    messagebox.showinfo("Save Metrics", "Development metrics saved.")

                elif m_type == "save_err":
                    _t, record, run_uuid, err = msg
                    self.__status_var.set(f"Save metrics failed for ...{str(run_uuid)[-8:]}")
                    messagebox.showerror("Save Metrics Failed", err)

        except Empty:
            pass

        self.__after_id = self.root.after(200, self.__updater)

    def __close_dose_dialog(self):
        if self.__dose_dialog is not None and self.__dose_dialog.winfo_exists():
            self.__dose_dialog.destroy()
        self.__dose_dialog = None

    def on_close(self):
        if self.__closed:
            return
        self.__closed = True
        if self.__after_id is not None:
            self.root.after_cancel(self.__after_id)
            self.__after_id = None
        self.__hide_loading_dialog()
        self.__reader.close()
        if self.__dev_metrics is not None:
            self.__dev_metrics.close()
        if self.__own_window and hasattr(self.root, "destroy"):
            self.root.destroy()


if __name__ == "__main__":
    _DATA_PATH = os.path.join(os.environ["EUVL_PATH"], "datasets")
    root = tk.Tk()
    app = ExperimentsGUI(root, _DATA_PATH, "exposure")
    root.mainloop()
