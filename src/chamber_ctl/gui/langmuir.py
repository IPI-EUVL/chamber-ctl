"""Langmuir sweep settings and live progress using the ordinary experiment API."""
from __future__ import annotations

from collections import deque
import json
import math
import os
from queue import Empty, Queue
import threading
import time
import tkinter as tk
from tkinter import ttk
import uuid

from ipi_ecs.core.completion import Completion
from ipi_ecs.db.db_library import Library
from ipi_ecs.dds import client, magics, subsystem, types
from ipi_ecs.gui.experiment_controller_gui import ExperimentInterface

from chamber_ctl import ECS_IP, ECS_PORT
from chamber_ctl.data.langmuir_preview import LangmuirPreview
from chamber_ctl.gui.langmuir_preview import LangmuirPhosphor
from chamber_ctl.gui.acquisition import diagnostic_calibration_options
from chamber_ctl.langmuir import LangmuirSettings
from chamber_ctl.subsystems.uuids import UUID_EUV_ACQUISITION_CONTROLLER, UUID_LANGMUIR_CONTROLLER


FIELD_GROUPS = (
    ("Run", (
        ("name", "Name"), ("operator", "Operator"), ("description", "Description"),
    )),
    ("Bias sweep", (
        ("bias_start_v", "Start (V)"), ("bias_stop_v", "Stop, inclusive (V)"),
        ("bias_step_v", "Step (V)"), ("captures_per_bias", "Acquisitions per bias"),
        ("waveform_mode", "Saved waveforms"),
        ("settle_seconds", "Settling time (s)"), ("smu_resource", "Keithley VISA resource"),
        ("current_limit_a", "Current limit (A; blank keeps existing)"),
    )),
    ("Acquisition source", (
        ("source_kind", "Acquisition source"), ("source_id", "Expected source ID (optional)"),
        ("acquisition_deployment", "Acquisition location"),
        ("acquisition_host", "Acquisition server host"),
        ("acquisition_control_port", "Control port"), ("acquisition_artifact_port", "Waveform port"),
        ("acquisition_visa_resource", "Scope VISA resource (blank keeps service selection)"),
        ("capture_timeout_seconds", "Capture timeout (s)"),
    )),
    ("Probe channels and conversion", (
        ("current_channel", "Current channel"), ("voltage_channel", "Voltage channel (0 disables)"),
        ("current_probe_ratio", "Current probe ratio (metadata)"),
        ("voltage_probe_ratio", "Voltage probe ratio (metadata)"),
        ("current_waveform_scale", "Current waveform voltage scale"),
        ("voltage_waveform_scale", "Voltage waveform voltage scale"),
        ("sense_resistance_ohm", "Sense resistor (ohm)"), ("current_sign", "Current sign (+1 or -1)"),
    )),
    ("Capture timing", (
        ("sample_rate_hz", "Sample rate (Hz)"), ("window_seconds", "Capture window (s)"),
        ("pretrigger_seconds", "Pretrigger (s)"), ("trigger_channel", "Trigger channel / external"),
        ("trigger_level_volts", "Trigger level (V)"), ("trigger_slope", "Trigger slope"),
        ("chopper_frequency_hz", "Chopper frequency (Hz; blank keeps existing)"),
    )),
    ("EUV intensity and pressure", (
        ("intensity_mode", "Record EUV intensity"),
    )),
)
TEST_FIELDS = (("test_bias_v", "Test bias (V)"), ("test_captures", "Test acquisitions"))
WAVEFORM_MODES = {"individual": "Individual waveforms", "average": "Scope average"}
INTENSITY_MODES = {"sweep": "Full sweeps only", "always": "Sweeps and single-point tests", "off": "Off"}
CALIBRATION_FIELDS = ("euv_calibration_profile_id", "euv_calibration_revision", "euv_source_kind", "euv_source_id")
UNCALIBRATED_INTENSITY = "Raw pulse integrals (dose N/A)"


def field_text(key, value):
    choices = {"waveform_mode": WAVEFORM_MODES, "intensity_mode": INTENSITY_MODES}.get(key, {})
    return choices.get(value, str(value))


def settings_from_fields(values: dict[str, str]) -> LangmuirSettings:
    settings = LangmuirSettings()
    for key, value in values.items():
        try:
            choices = {"waveform_mode": WAVEFORM_MODES, "intensity_mode": INTENSITY_MODES}.get(key, {})
            value = {label: mode for mode, label in choices.items()}.get(value, value)
            settings.set_attr(key, value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{key.replace('_', ' ').capitalize()}: {exc}") from exc
    return settings


def langmuir_status_text(snapshot: dict) -> str:
    if not snapshot.get("connected", True):
        return "Langmuir controller unavailable or status stale"
    state = str(snapshot.get("state", "Connecting")).replace("_", " ").capitalize()
    bias = snapshot.get("bias_v")
    parts = [state]
    if bias is not None:
        parts.append(f"Bias {bias:g} V")
    if snapshot.get("bias_total"):
        parts.append(f"Bias point {snapshot.get('bias_index', 0)} / {snapshot['bias_total']}")
    average = snapshot.get("waveform_mode", "individual") == "average"
    if snapshot.get("requested"):
        label = "Averaged waveforms" if average else "Waveforms"
        parts.append(f"{label} {snapshot.get('captured', 0)} / {snapshot['requested']}")
    if average:
        requested = snapshot.get("averaging_count_requested")
        confirmed = snapshot.get("averaging_count_confirmed")
        if confirmed:
            parts.append(f"Last average: {confirmed} acquisitions confirmed"
                         + (f" ({requested} requested)" if requested and requested != confirmed else ""))
        elif requested:
            parts.append(f"Average: {requested} acquisitions requested; count awaiting confirmation")
    if snapshot.get("recovery_required"):
        parts.append("Recovery required; review the reason before clearing")
    elif snapshot.get("output_off_confirmed"):
        parts.append("Bias output OFF confirmed")
    intensity = snapshot.get("intensity")
    if isinstance(intensity, dict):
        summary = "EUV recording: " + str(intensity.get("state", "unknown")).replace("_", " ")
        if isinstance(intensity.get("report_count"), int):
            summary += f", {intensity['report_count']} reports"
        if "calibrated" in intensity:
            summary += ", calibrated" if intensity["calibrated"] else ", raw integrals (dose N/A)"
        parts.append(summary)
    pressure = snapshot.get("pressure")
    if isinstance(pressure, dict):
        gauges = (pressure.get("state") or {}).get("gauges", [])
        valid = [(gauge, gauge.get("pressure_mbar")) for gauge in gauges if isinstance(gauge, dict)
                 and pressure.get("fresh") and gauge.get("fresh")]
        readings = [f"{gauge.get('label') or gauge.get('channel_id')}: {value * 750.061683:.6g} mTorr"
                    for gauge, value in valid if isinstance(value, (int, float)) and math.isfinite(value)]
        parts.append("Pressure " + (", ".join(readings) if readings else "N/A (unavailable or stale)"))
    return "  |  ".join(parts)


def langmuir_intensity_metric(snapshot: dict) -> tuple[str, str]:
    """Display the current run's photodiode rate independently of held LP traces."""
    if not snapshot.get("connected"):
        return "N/A", "Langmuir controller unavailable or status stale"
    if snapshot.get("state") not in ("preparing", "prepared", "settling", "capturing"):
        return "N/A", "No active Langmuir acquisition"
    live, intensity = snapshot.get("intensity_live"), snapshot.get("intensity")
    if not isinstance(live, dict) or not live.get("connected"):
        return "N/A", "EUV acquisition status unavailable or stale"
    if (not snapshot.get("run_id") or live.get("run_id") != snapshot["run_id"]
            or not isinstance(intensity, dict) or not intensity.get("session_id")
            or live.get("session_id") != intensity["session_id"]):
        return "N/A", "Waiting for this run's EUV acquisition session"
    if live.get("state") != "diagnostic_running":
        return "N/A", "EUV recording is not running"
    if live.get("diagnostic_dose_calibrated") is not True:
        return "N/A", "Uncalibrated photodiode recording; raw integrals are saved"

    def number(value):
        return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)

    age, pulse_age = live.get("status_age_seconds"), live.get("last_pulse_age_seconds")
    window = live.get("dose_rate_window_seconds", .5)
    if (not number(age) or age < 0 or age >= 5 or not number(pulse_age) or pulse_age < 0
            or not number(window) or window <= 0 or age + pulse_age > window):
        return "N/A", "Waiting for fresh photodiode pulses"
    rate = live.get("dose_rate_mj_cm2_s")
    if not number(rate) or rate < 0 or not math.isfinite(rate * 60):
        return "N/A", "Waiting for a valid calibrated dose rate"
    return (f"{rate * 60:.3f} mJ/cm²/min",
            f"{rate:.5g} mJ/cm²/s · {window * 1000:g} ms rolling · live photodiode rate")


def waveform_storage_text(settings: LangmuirSettings) -> str:
    config = settings.capture_config()
    captures = len(settings.bias_voltages()) * settings.waveforms_per_point
    if captures < 1:
        raise ValueError("Capture count must be positive.")
    values = captures * config.sample_count * len(config.channels)
    average = settings.data["waveform_mode"] == "average"
    label = "averaged waveform" if average else "waveform"
    if captures != 1:
        label += "s"
    detail = (f"One average per channel per bias point from {settings.captures_per_point:,} acquisitions. "
              "MXO or simulation only. Individual acquisitions are not saved in this mode."
              if average else "Every waveform is retained.")
    return (f"{captures:,} {label} per channel; estimated raw samples "
            f"{values * 4 / 1e9:.2f}–{values * 8 / 1e9:.2f} GB for 32/64-bit values, "
            f"plus timing and metadata. {detail}")


class LangmuirStatusInterface:
    def __init__(self):
        self._lock = threading.Lock()
        self._snapshot = {}
        self._received = 0.0
        self._intensity_source, self._intensity_received = None, 0.0
        self._intensity_live = None
        self._previews = deque(maxlen=1)
        self._preview_latest = None
        self._preview_runs = set()
        self._recovery = None
        self._discovery_providers = {}
        self._registered = False
        self._client = client.DDSClient(uuid.uuid4(), ip=ECS_IP)
        self._client.when_ready().then(self._ready)

    def _ready(self, *_args, **_kwargs):
        if self._registered:
            return
        self._registered = True
        identity = uuid.uuid4()
        handle = self._client.register_subsystem(f"__langmuir_gui_{identity}", identity, temporary=True)
        self._status = handle.add_remote_kv(UUID_LANGMUIR_CONTROLLER, subsystem.KVDescriptor(
            types.ByteTypeSpecifier(), b"langmuir_status", True, True, False))
        self._status.on_new_data_received(self._receive)
        initial = self._status.try_get()
        if initial is not None:
            initial.then(self._receive).catch(lambda *_args, **_kwargs: None)
        self._preview = handle.add_remote_kv(UUID_LANGMUIR_CONTROLLER, subsystem.KVDescriptor(
            types.ByteTypeSpecifier(), b"langmuir_preview", True, True, False))
        self._preview.on_new_data_received(self._receive_preview)
        initial_preview = self._preview.try_get()
        if initial_preview is not None:
            initial_preview.then(self._receive_preview).catch(lambda *_args, **_kwargs: None)
        self._acquisition_status = handle.add_remote_kv(UUID_EUV_ACQUISITION_CONTROLLER, subsystem.KVDescriptor(
            types.ByteTypeSpecifier(), b"acquisition_status", True, True, False))
        self._acquisition_status.on_new_data_received(self._receive_acquisition)
        initial_acquisition = self._acquisition_status.try_get()
        if initial_acquisition is not None:
            initial_acquisition.then(self._receive_acquisition).catch(lambda *_args, **_kwargs: None)
        self._recovery = handle.add_event_provider(b"recover_langmuir")
        self._discovery_providers = {
            "smu": handle.add_event_provider(b"discover_langmuir_instruments"),
            "scope": handle.add_event_provider(b"discover_waveform_instruments"),
        }

    def _receive(self, value):
        try:
            snapshot = json.loads(value)
            if not isinstance(snapshot, dict):
                return
        except (TypeError, ValueError):
            return
        with self._lock:
            self._snapshot = snapshot
            self._received = time.monotonic()

    def snapshot(self):
        with self._lock:
            now = time.monotonic()
            ready = getattr(getattr(self, "_client", None), "is_ready", lambda: True)()
            age = now - getattr(self, "_intensity_received", 0.0)
            live = getattr(self, "_intensity_live", None)
            return {**self._snapshot, "connected": ready and bool(self._received)
                    and now - self._received < 5.0,
                    "intensity_source": getattr(self, "_intensity_source", None)
                    if ready and age < 5.0 else None,
                    "intensity_live": None if live is None else dict(live,
                        status_age_seconds=age, connected=ready and 0 <= age < 5.0)}

    def _receive_acquisition(self, value):
        try:
            status = json.loads(bytes(value) if isinstance(value, list) else value)
            kind, identity = status.get("configured_source_kind"), status.get("configured_source_id")
            source = dict(source_kind=kind, source_id=identity) if (
                isinstance(kind, str) and kind.strip() and isinstance(identity, str) and identity.strip()) else None
        except (TypeError, ValueError, AttributeError):
            source = status = None
        with self._lock:
            self._intensity_source, self._intensity_received = source, time.monotonic()
            self._intensity_live = status

    def _receive_preview(self, value):
        try:
            preview = LangmuirPreview.decode(value)
        except (TypeError, ValueError):
            return
        with self._lock:
            previous = self._preview_latest
            if previous is not None:
                old, new = previous.metadata, preview.metadata
                if (new["capture_id"] == old["capture_id"]
                        or (new["run_id"] == old["run_id"] and new["bias_index"] <= old["bias_index"])
                        or (new["run_id"] != old["run_id"] and new["run_id"] in self._preview_runs)):
                    return
            self._preview_latest = preview
            self._preview_runs.add(preview.metadata["run_id"])
            self._previews.append((preview, time.monotonic()))

    def drain_previews(self):
        with self._lock:
            previews = list(self._previews)
            self._previews.clear()
        return previews

    def recover(self):
        return None if self._recovery is None else self._recovery.call(b"", [UUID_LANGMUIR_CONTROLLER])

    def discover_instruments(self, kind, settings):
        if kind not in ("smu", "scope"):
            raise ValueError("Select Keithley or scope discovery.")
        provider = self._discovery_providers.get(kind)
        if provider is None:
            return None
        value = settings.data
        payload = {} if kind == "smu" else dict(host=value["acquisition_host"],
            control_port=value["acquisition_control_port"], artifact_port=value["acquisition_artifact_port"],
            source_kind=value["source_kind"], source_id=value["source_id"],
            deployment=value["acquisition_deployment"])
        target = UUID_LANGMUIR_CONTROLLER if kind == "smu" else UUID_EUV_ACQUISITION_CONTROLLER
        return provider.call(json.dumps(payload).encode(), [target])

    def close(self):
        self._client.close()


class LangmuirPresets:
    """One complete settings resource per library record; no external JSON file."""

    def __init__(self, data_path):
        self._data_path = data_path

    def _library(self):
        if not self._data_path:
            raise ValueError("EUVL_PATH is not configured for this GUI.")
        os.makedirs(self._data_path, exist_ok=True)
        return Library(self._data_path)

    def list(self):
        library = self._library()
        try:
            return [(str(record.get_uuid()), record.get_name()) for record in
                    library.query({"tags": {"langmuir_preset": None}})]
        finally:
            library.close()

    def save(self, settings):
        library = self._library()
        try:
            record = library.create_entry(settings.data["name"] or "Langmuir preset",
                                          "Langmuir sweep configuration")
            with record.resource("settings.json", "Langmuir Settings", "w") as resource:
                json.dump(settings.data, resource, indent=2)
            record.add_tag("langmuir_preset")
            return str(record.get_uuid())
        finally:
            library.close()

    def load(self, record_id):
        library = self._library()
        try:
            record = library.read_entry(uuid.UUID(record_id))
            with record.resource("settings.json", "Langmuir Settings", "r") as resource:
                return LangmuirSettings.decode(resource.read())
        finally:
            library.close()


class LangmuirControllerGUI:
    def __init__(self, root, own_window=True, *, interface=None, status_interface=None,
                 data_path=None, settings=None):
        self._root = root
        self._own_window = own_window
        self._interface = interface if interface is not None else ExperimentInterface(
            "langmuir", UUID_LANGMUIR_CONTROLLER, exp_settings_type=LangmuirSettings,
            dds_ip=ECS_IP, dds_port=ECS_PORT)
        self._status_interface = status_interface if status_interface is not None else LangmuirStatusInterface()
        self._closed = False
        self._close_result = None
        self._job = None
        self._snapshot = {}
        self._form_edited = settings is not None
        self._backend_initialized = False
        self._values = {}
        self._entries = []
        self._field_entries = {}
        self._visa_choices = {}
        self._discovery_buttons = {}
        self._discovery = None
        self._apply_queue = deque()
        self._setting_handle = None
        self._setting_key = None
        self._setting_started = 0.0
        self._start_after_apply = False
        self._events = []
        self._feedback_text = "Select a source, review the bias sweep and conversion, then start."
        self._preset_result = Queue()
        self._preset_busy = False
        self._preset_options = {}
        self._calibration_options = {}
        self._calibration_binding = {key: (settings or LangmuirSettings()).data[key] for key in CALIBRATION_FIELDS}
        if data_path is None and os.environ.get("EUVL_PATH"):
            data_path = os.path.join(os.environ["EUVL_PATH"], "datasets")
        self._presets = LangmuirPresets(data_path)
        self._data_path = data_path
        self._build(settings or LangmuirSettings())
        if own_window:
            root.title("Langmuir Probe")
            root.geometry("1000x760")
            root.minsize(650, 420)
            root.protocol("WM_DELETE_WINDOW", self.close)
        self._tick()

    def _build(self, settings):
        outer = ttk.Frame(self._root, padding=12)
        outer.pack(fill=tk.BOTH, expand=True)
        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(3, weight=1)
        self._status_label = ttk.Label(outer, text="Connecting...", font=("Segoe UI", 14, "bold"), wraplength=900)
        self._status_label.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        controls = ttk.Frame(outer)
        controls.grid(row=1, column=0, sticky="ew", pady=(0, 8))
        self._start_button = ttk.Button(controls, text="Apply settings / start sweep", command=self._start)
        self._start_button.pack(side=tk.LEFT)
        self._stop_button = ttk.Button(controls, text="Stop / cancel run", command=self._stop)
        self._stop_button.pack(side=tk.LEFT, padx=8)
        self._recovery_button = ttk.Button(controls, text="Retry shutdown / clear recovery", command=self._recover)
        self._recovery_button.pack(side=tk.LEFT)
        test = ttk.Frame(outer)
        test.grid(row=2, column=0, sticky="ew", pady=(0, 8))
        for key, label in TEST_FIELDS:
            ttk.Label(test, text=label).pack(side=tk.LEFT, padx=(0, 5))
            variable = self._values[key] = tk.StringVar(self._root, value=str(settings.data[key]))
            variable.trace_add("write", lambda *_args, key=key: self._edited(key))
            entry = ttk.Entry(test, textvariable=variable, width=9)
            entry.pack(side=tk.LEFT, padx=(0, 12))
            self._entries.append((entry, False))
            self._field_entries[key] = entry
        self._single_button = ttk.Button(test, text="Single point test", command=lambda: self._start("single_point"))
        self._single_button.pack(side=tk.LEFT)
        self._notebook = ttk.Notebook(outer)
        self._notebook.grid(row=3, column=0, sticky="nsew")
        scroll = ttk.Frame(self._notebook)
        self._notebook.add(scroll, text="Settings")
        self._live = LangmuirPhosphor(self._notebook)
        self._notebook.add(self._live, text="Live waveforms")
        intensity = ttk.LabelFrame(self._live, text="Live EUV intensity", padding=(8, 4))
        intensity.pack(fill=tk.X, pady=(4, 3), before=self._live.winfo_children()[0])
        self._intensity_rate_label = ttk.Label(intensity, text="N/A", font=("Segoe UI", 16, "bold"))
        self._intensity_rate_label.pack(anchor=tk.W)
        self._intensity_rate_detail = ttk.Label(intensity, text="Waiting for EUV acquisition")
        self._intensity_rate_detail.pack(anchor=tk.W)
        scroll.columnconfigure(0, weight=1)
        scroll.rowconfigure(0, weight=1)
        background = ttk.Style(self._root).lookup("TFrame", "background") or "#f0f0f0"
        self._canvas = tk.Canvas(scroll, highlightthickness=0, background=background)
        bar = ttk.Scrollbar(scroll, orient=tk.VERTICAL, command=self._canvas.yview)
        self._canvas.configure(yscrollcommand=bar.set)
        self._canvas.grid(row=0, column=0, sticky="nsew")
        bar.grid(row=0, column=1, sticky="ns")
        body = ttk.Frame(self._canvas)
        body.columnconfigure(0, weight=1)
        window = self._canvas.create_window((0, 0), window=body, anchor="nw")
        body.bind("<Configure>", lambda _event: self._canvas.configure(scrollregion=self._canvas.bbox("all")))
        self._canvas.bind("<Configure>", lambda event: self._canvas.itemconfigure(window, width=event.width))
        self._canvas.bind("<MouseWheel>", self._wheel)
        for group_row, (title, fields) in enumerate(FIELD_GROUPS):
            group = ttk.LabelFrame(body, text=title, padding=10)
            group.grid(row=group_row, column=0, sticky="ew", pady=(0, 8))
            group.columnconfigure(1, weight=1)
            for row, (key, label) in enumerate(fields):
                ttk.Label(group, text=label, wraplength=300).grid(row=row, column=0, sticky="w", padx=(0, 12), pady=3)
                variable = self._values[key] = tk.StringVar(self._root, value=field_text(key, settings.data[key]))
                choices = {
                    "waveform_mode": tuple(WAVEFORM_MODES.values()),
                    "intensity_mode": tuple(INTENSITY_MODES.values()),
                    "source_kind": ("mxo", "siglent", "red_pitaya", "simulated"),
                    "acquisition_deployment": ("local", "remote"),
                    "trigger_slope": ("positive", "negative"), "current_sign": ("-1", "1"),
                    "trigger_channel": ("1", "2", "3", "4", "external"),
                }.get(key)
                discovery_kind = {"smu_resource": "smu", "acquisition_visa_resource": "scope"}.get(key)
                if discovery_kind:
                    entry = ttk.Combobox(group, textvariable=variable, values=(), state=tk.NORMAL)
                    self._visa_choices[discovery_kind] = entry
                    button = ttk.Button(group, text="Discover", command=lambda kind=discovery_kind: self._discover(kind))
                    button.grid(row=row, column=2, padx=(8, 0), pady=3)
                    self._discovery_buttons[discovery_kind] = button
                else:
                    entry = (ttk.Combobox(group, textvariable=variable, values=choices, state="readonly")
                             if choices else ttk.Entry(group, textvariable=variable))
                entry.grid(row=row, column=1, sticky="ew", pady=3)
                entry.bind("<MouseWheel>", self._wheel)
                entry.bind("<FocusIn>", self._focus_field)
                variable.trace_add("write", lambda *_args, key=key: self._edited(key))
                self._entries.append((entry, choices is not None))
                self._field_entries[key] = entry
            if title == "Probe channels and conversion":
                ttk.Label(group, text=("All instrument voltage waveforms are saved unchanged. Probe ratios describe the wiring. "
                    "Use waveform scale 1 when the scope already applies the probe ratio; otherwise enter the missing voltage factor. "
                    "Derived current = saved voltage × scale × sign / resistance. Verify the sign against your wiring."),
                    wraplength=780, justify=tk.LEFT).grid(row=len(fields), column=0, columnspan=2, sticky="ew", pady=(8, 0))
            if title == "Bias sweep":
                self._estimate_label = ttk.Label(group, text=waveform_storage_text(settings), wraplength=780)
                self._estimate_label.grid(row=len(fields), column=0, columnspan=2, sticky="ew", pady=(8, 0))
            if title == "Acquisition source":
                self._acquisition_note = ttk.Label(group, wraplength=780)
                self._acquisition_note.grid(row=len(fields), column=0, columnspan=2, sticky="ew", pady=(8, 0))
            if title == "EUV intensity and pressure":
                ttk.Label(group, text="Intensity calibration").grid(row=1, column=0, sticky="w", padx=(0, 12))
                self._calibration_choice = ttk.Combobox(group, state="readonly")
                self._calibration_choice.grid(row=1, column=1, sticky="ew", pady=3)
                self._calibration_choice.bind("<<ComboboxSelected>>", self._select_calibration)
                self._calibration_button = ttk.Button(group, text="Refresh", command=self._refresh_calibrations)
                self._calibration_button.grid(row=1, column=2, padx=(8, 0))
                self._entries.append((self._calibration_choice, True))
                self._intensity_note = ttk.Label(group, wraplength=780, justify=tk.LEFT)
                self._intensity_note.grid(row=2, column=0, columnspan=3, sticky="ew", pady=(8, 0))
                self._sync_calibration_choice()
        presets = ttk.LabelFrame(body, text="Library presets", padding=10)
        presets.grid(row=len(FIELD_GROUPS), column=0, sticky="ew")
        presets.columnconfigure(0, weight=1)
        self._preset_choice = ttk.Combobox(presets, state="readonly")
        self._preset_choice.grid(row=0, column=0, sticky="ew", padx=(0, 8))
        self._preset_buttons = []
        for column, (label, callback) in enumerate((
            ("Refresh", self._refresh_presets), ("Load", self._load_preset), ("Save new", self._save_preset)), 1):
            button = ttk.Button(presets, text=label, command=callback)
            button.grid(row=0, column=column, padx=3)
            self._preset_buttons.append(button)
        self._feedback = ttk.Label(outer, text=self._feedback_text, wraplength=900, justify=tk.LEFT)
        self._feedback.grid(row=4, column=0, sticky="ew", pady=(10, 0))
        self._run_label = ttk.Label(outer, text="Captured waveforms and confirmed averaging counts are retained in the experiment library.", wraplength=900)
        self._run_label.grid(row=5, column=0, sticky="ew", pady=(4, 0))
        outer.bind("<Configure>", lambda event: [label.configure(wraplength=max(300, event.width - 24))
                   for label in (self._status_label, self._feedback, self._run_label)])

    def _edited(self, key=None):
        self._form_edited = True
        if key in ("source_kind", "acquisition_deployment") and self._values["source_kind"].get() == "red_pitaya":
            deployment = self._values.get("acquisition_deployment")
            if deployment is not None and deployment.get() != "remote":
                deployment.set("remote")
        if key in ("source_kind", "source_id", "acquisition_deployment", "acquisition_host",
                   "acquisition_control_port", "acquisition_artifact_port"):
            choice = self._visa_choices.get("scope")
            if choice is not None:
                choice.configure(values=())
        self._update_acquisition_fields()
        if hasattr(self, "_estimate_label"):
            try:
                text = waveform_storage_text(self._settings())
            except (TypeError, ValueError):
                text = "Complete the sweep and capture settings to estimate waveform storage."
            self._estimate_label.configure(text=text)

    def _update_acquisition_fields(self, *, busy=False):
        deployment = self._values.get("acquisition_deployment")
        if deployment is None:
            return
        local = deployment.get() == "local"
        for key in ("acquisition_host", "acquisition_control_port", "acquisition_artifact_port"):
            entry = self._field_entries.get(key)
            if entry is not None:
                entry.configure(state=tk.DISABLED if busy or local else tk.NORMAL)
        if hasattr(self, "_acquisition_note"):
            text = ("Local acquisition runs on the acquisition subsystem's computer. Its scope worker starts automatically; "
                    "no separate service launch is needed. Discover lists instruments on that computer."
                    if local else "Remote acquisition connects to an existing service at the host and ports above. "
                    "Use this for Red Pitaya or a scope already owned by another acquisition service. "
                    "Discover lists instruments on that server.")
            self._acquisition_note.configure(text=text + " Select a scope before starting, or leave its resource blank to keep the saved selection.")

    def _wheel(self, event):
        if event.delta:
            self._canvas.yview_scroll(-1 if event.delta > 0 else 1, "units")
        return "break"

    def _focus_field(self, event):
        canvas = self._canvas
        canvas.update_idletasks()
        top = event.widget.winfo_rooty() - canvas.winfo_rooty()
        if top < 0 or top + event.widget.winfo_height() > canvas.winfo_height():
            extent = canvas.bbox("all")
            if extent and extent[3] > 0:
                canvas.yview_moveto(max(0, (canvas.canvasy(0) + top - 30) / extent[3]))

    def _settings(self):
        return settings_from_fields({**{key: value.get() for key, value in self._values.items()},
                                     **self._calibration_binding})

    def _sync_calibration_choice(self):
        selected = (self._calibration_binding["euv_calibration_profile_id"],
                    self._calibration_binding["euv_calibration_revision"])
        label = UNCALIBRATED_INTENSITY
        options = [UNCALIBRATED_INTENSITY, *self._calibration_options]
        if selected[0]:
            label = next((name for name, value in self._calibration_options.items()
                          if (str(value[0]), value[1]) == selected),
                         f"Saved calibration r{selected[1]} ({selected[0][:8]}; refresh library)")
            if label not in options:
                options.append(label)
        self._calibration_choice.configure(values=tuple(options))
        self._calibration_choice.set(label)

    def _select_calibration(self, _event=None):
        label = self._calibration_choice.get()
        try:
            if label == UNCALIBRATED_INTENSITY:
                self._calibration_binding = {key: LangmuirSettings().data[key] for key in CALIBRATION_FIELDS}
            else:
                profile = self._calibration_options.get(label)
                source = self._snapshot.get("intensity_source")
                if profile is None or not source:
                    raise ValueError("Refresh calibration profiles and wait for the EUV acquisition source, then select its calibration.")
                self._calibration_binding = dict(euv_calibration_profile_id=str(profile[0]),
                    euv_calibration_revision=profile[1], euv_source_kind=source["source_kind"], euv_source_id=source["source_id"])
            self._form_edited = True
        except (ValueError, KeyError) as exc:
            self._show_error(str(exc))
            self._sync_calibration_choice()

    def _refresh_calibrations(self):
        def load():
            if not self._data_path:
                raise ValueError("EUVL_PATH is not configured for this GUI.")
            return diagnostic_calibration_options(self._data_path)
        self._preset_job("Calibrations", load)

    def _update_intensity_note(self):
        source = self._snapshot.get("intensity_source")
        label = f"{source['source_kind']}/{source['source_id']}" if source else "unavailable or stale"
        note = f"EUV photodiode source: {label}. "
        binding = self._calibration_binding
        if binding["euv_calibration_profile_id"]:
            note += f"Calibration is bound to {binding['euv_source_kind']}/{binding['euv_source_id']}. "
            if not source or (source["source_kind"], source["source_id"]) != (binding["euv_source_kind"], binding["euv_source_id"]):
                note += "Source changed or is unavailable; reselect the matching calibration before recording. "
        else:
            note += "Raw photodiode waveforms and pulse integrals are saved; calibrated dose is N/A. "
        note += "Pressure observations are saved for every run; missing or stale readings remain N/A."
        self._intensity_note.configure(text=note)

    def _show_error(self, message):
        self._feedback_text = str(message)
        self._feedback.configure(text=self._feedback_text, foreground="#a32929")

    def _show_message(self, message):
        self._feedback_text = str(message)
        self._feedback.configure(text=self._feedback_text, foreground="")

    def _start(self, mode="sweep"):
        try:
            if self._apply_queue or self._setting_handle is not None or self._events or self._preset_busy or self._discovery:
                raise ValueError("A request is already in progress.")
            if not self._snapshot.get("connected"):
                raise ValueError("Langmuir controller status is unavailable or stale.")
            if self._interface.get_experiment_uuid() is not None:
                raise ValueError("A Langmuir run is already active.")
            if self._snapshot.get("recovery_required"):
                raise ValueError("Complete shutdown recovery before starting another run.")
            if self._interface.get_automation_owner() is not None:
                raise ValueError("Langmuir control is owned by another activity.")
            settings = self._settings()
            settings.set_attr("acquisition_mode", mode)
            if mode == "single_point":
                settings.set_attr("name", f"{settings.data['name']} — single point {settings.data['test_bias_v']:g} V")
            settings.validate(simulated=self._snapshot.get("backend") == "simulation")
            if settings.record_intensity and settings.data["euv_calibration_profile_id"]:
                source = self._snapshot.get("intensity_source")
                if not source or (source["source_kind"], source["source_id"]) != (
                        settings.data["euv_source_kind"], settings.data["euv_source_id"]):
                    raise ValueError("EUV source changed or is unavailable; reselect its calibration before recording.")
            self._apply_queue = deque((key, str(value)) for key, value in settings.data.items())
            self._start_after_apply = True
            self._notebook.select(self._live)
            self._show_message(
                "Applying single-point instrument test settings. EUV source operation is unchanged. "
                "Bias output turns OFF when the test ends; captured waveforms are saved."
                if mode == "single_point" else
                "Applying sweep settings. This run starts the EUV source; completion or cancellation turns source and bias output OFF.")
        except Exception as exc:
            self._show_error(f"Cannot start: {exc}")

    def _event(self, name, operation):
        try:
            handle = operation()
            if handle is None:
                raise ValueError("Controller is not connected; request was not sent.")
            self._events.append((name, handle, time.monotonic()))
            self._show_message(f"{name} requested...")
        except Exception as exc:
            self._show_error(f"{name} failed: {exc}")

    def _stop(self):
        self._apply_queue.clear()
        self._start_after_apply = False
        self._event("Stop", lambda: self._interface.stop_experiment("Langmuir run stopped by operator."))

    def _recover(self):
        self._event("Recovery", self._status_interface.recover)

    def _discovery_context(self, kind):
        keys = ("smu_resource",) if kind == "smu" else (
            "source_kind", "source_id", "acquisition_deployment", "acquisition_host", "acquisition_control_port", "acquisition_artifact_port",
            "acquisition_visa_resource")
        return tuple(self._values[key].get() for key in keys)

    def _discover(self, kind):
        try:
            if self._closed:
                return
            if (self._discovery or self._apply_queue or self._setting_handle is not None or self._events
                    or self._preset_busy or self._interface.get_experiment_uuid() is not None):
                raise ValueError("Finish the current request or run before discovering instruments.")
            if not self._snapshot.get("connected"):
                raise ValueError("Langmuir controller is unavailable or stale.")
            if self._snapshot.get("backend") != "hardware":
                raise ValueError("VISA discovery is available in hardware mode.")
            if self._snapshot.get("recovery_required") or self._interface.get_automation_owner() is not None:
                raise ValueError("Finish recovery or release automation before discovering instruments.")
            if kind not in ("smu", "scope"):
                raise ValueError("Select Keithley or scope discovery.")
            if kind == "scope" and self._values["source_kind"].get() not in ("mxo", "siglent"):
                raise ValueError("VISA scope discovery is available for MXO and Siglent.")
            keys = () if kind == "smu" else (
                "source_kind", "source_id", "acquisition_deployment", "acquisition_host", "acquisition_control_port", "acquisition_artifact_port")
            settings = settings_from_fields({key: self._values[key].get() for key in keys})
            handle = self._status_interface.discover_instruments(kind, settings)
            if handle is None:
                raise ValueError("Controller is not connected; discovery was not sent.")
            target = UUID_LANGMUIR_CONTROLLER if kind == "smu" else UUID_EUV_ACQUISITION_CONTROLLER
            self._discovery = (kind, handle, target, time.monotonic(), self._discovery_context(kind))
            location = ("the Langmuir controller" if kind == "smu" else
                        "the acquisition subsystem's computer" if settings.data["acquisition_deployment"] == "local"
                        else settings.data["acquisition_host"])
            self._show_message(f"Discovering VISA instruments on {location}...")
        except Exception as exc:
            self._show_error(f"VISA discovery failed: {exc}")

    def _cancel_discovery(self):
        request, self._discovery = self._discovery, None
        if request is not None:
            try:
                request[1].cancel(b"VISA discovery cancelled.")
            except Exception:
                pass

    def _poll_discovery(self):
        if self._closed or self._discovery is None:
            return
        kind, handle, target, started, context = self._discovery
        if context != self._discovery_context(kind):
            self._cancel_discovery()
            self._show_message("Discovery selection changed; discover again for the current settings.")
            return
        if time.monotonic() - started >= 25:
            self._cancel_discovery()
            self._show_error("VISA discovery timed out. Check the controller/service connection and VISA installation, then retry.")
            return
        if handle.is_in_progress():
            return
        self._discovery = None
        try:
            value = handle.get_result(target)
            if handle.get_state(target) != magics.EVENT_OK:
                reason = value.decode(errors="replace") if isinstance(value, bytes) else str(value or "No discovery response.")
                raise ValueError(reason)
            result = json.loads(bytes(value) if isinstance(value, list) else value)
            resources = result.get("resources")
            selected, host = result.get("selected_resource"), result.get("host")
            if (not isinstance(resources, list) or any(not isinstance(item, str) or not item for item in resources)
                    or (selected is not None and not isinstance(selected, str)) or not isinstance(host, str)
                    or not isinstance(result.get("selection_supported"), bool)):
                raise ValueError("Controller returned an invalid VISA discovery response.")
            options = list(dict.fromkeys(resources + ([selected] if selected else [])))
            self._visa_choices[kind].configure(values=tuple(options))
            text = (f"Found {len(resources)} VISA instruments on {host}. Select the intended instrument from the list."
                    if resources else f"No VISA instruments discovered on {host}. Check the connection and VISA backend; manual entry remains available.")
            if selected:
                text += f" Service instrument: {selected}."
            if kind == "scope" and not result["selection_supported"]:
                text += " This service uses its configured scope; select that resource or leave the field blank."
            self._show_message(text)
        except (TypeError, ValueError, AttributeError) as exc:
            self._show_error(f"VISA discovery failed: {exc}")

    def _poll_requests(self):
        if self._setting_handle is not None:
            handle = self._setting_handle
            state = handle.get_state()
            if state == client.TRANSOP_STATE_PENDING and time.monotonic() - self._setting_started < 15:
                return
            self._setting_handle = None
            if state != client.TRANSOP_STATE_OK:
                reason = handle.get_reason() or "Settings request did not complete."
                if isinstance(reason, bytes):
                    reason = reason.decode("utf-8", errors="replace")
                self._apply_queue.clear()
                self._start_after_apply = False
                self._show_error(f"Cannot apply {self._setting_key}: {reason}")
                return
        if self._apply_queue:
            key, value = self._apply_queue.popleft()
            try:
                handle = self._interface.set_kw(key, value, client.KVP_RET_HANDLE)
                if handle is None:
                    raise ValueError("Settings connection unavailable.")
                self._setting_handle, self._setting_key = handle, key
                self._setting_started = time.monotonic()
            except Exception as exc:
                self._apply_queue.clear()
                self._start_after_apply = False
                self._show_error(f"Cannot apply {key}: {exc}")
            return
        if self._start_after_apply:
            self._start_after_apply = False
            self._event("Start", self._interface.start_experiment)
        pending = []
        failures = []
        accepted = []
        for name, handle, started in self._events:
            if handle.is_in_progress() and time.monotonic() - started < 240:
                pending.append((name, handle, started))
                continue
            state = handle.get_state(UUID_LANGMUIR_CONTROLLER)
            result = handle.get_result(UUID_LANGMUIR_CONTROLLER)
            if state != magics.EVENT_OK:
                reason = result.decode("utf-8", errors="replace") if isinstance(result, bytes) else str(result or "No response from controller.")
                failures.append(f"{name} failed: {reason}")
            else:
                accepted.append(f"{name} accepted.")
        self._events = pending
        if failures:
            self._show_error("\n".join(failures))
        elif accepted:
            self._show_message(" ".join(accepted))

    def _preset_job(self, name, operation):
        if self._preset_busy or self._discovery:
            return
        self._preset_busy = True
        def run():
            try:
                self._preset_result.put((name, operation(), None))
            except Exception as exc:
                self._preset_result.put((name, None, str(exc)))
        threading.Thread(target=run, name="langmuir-preset", daemon=True).start()

    def _refresh_presets(self):
        self._preset_job("Refresh", self._presets.list)

    def _save_preset(self):
        try:
            settings = self._settings()
        except Exception as exc:
            self._show_error(exc)
            return
        self._preset_job("Save", lambda: self._presets.save(settings))

    def _load_preset(self):
        record_id = self._preset_options.get(self._preset_choice.get())
        if record_id is None:
            self._show_error("Refresh and select a library preset first.")
            return
        self._preset_job("Load", lambda: self._presets.load(record_id))

    def _poll_presets(self):
        try:
            name, result, error = self._preset_result.get_nowait()
        except Empty:
            return
        self._preset_busy = False
        if error:
            self._show_error(f"{name} failed: {error}")
        elif name == "Calibrations":
            self._calibration_options = result
            self._sync_calibration_choice()
            self._show_message(f"{len(result)} EUV calibration profiles available. Select the profile for the photodiode source.")
        elif name == "Refresh":
            self._preset_options = {f"{label} ({identity[:8]})": identity for identity, label in result}
            self._preset_choice.configure(values=tuple(self._preset_options))
            self._show_message(f"{len(result)} Langmuir presets available.")
        elif name == "Load":
            self._calibration_binding = {key: result.data[key] for key in CALIBRATION_FIELDS}
            for key, value in result.data.items():
                if key in self._values:
                    self._values[key].set(field_text(key, value))
            self._sync_calibration_choice()
            self._show_message("Preset loaded into this form. Review it before starting.")
        else:
            self._show_message(f"Preset saved in the experiment library: {result}")

    def _tick(self):
        if self._closed:
            return
        try:
            self._snapshot = self._status_interface.snapshot()
            if not self._backend_initialized and self._snapshot.get("backend"):
                self._backend_initialized = True
                if not self._form_edited and self._snapshot["backend"] == "simulation":
                    self._values["source_kind"].set("simulated")
            self._poll_requests()
            self._poll_discovery()
            self._poll_presets()
            for preview, received in self._status_interface.drain_previews():
                self._live.accept(preview, received)
            self._live.refresh()
            stopped = self._interface.get_stopped_run()
            if stopped is not None:
                run_id, code, reason = stopped
                self._show_message(f"Run {run_id}: {code} — {reason}")
            self._status_label.configure(text=langmuir_status_text(self._snapshot))
            rate, detail = langmuir_intensity_metric(self._snapshot)
            self._intensity_rate_label.configure(text=rate)
            self._intensity_rate_detail.configure(text=detail)
            self._update_intensity_note()
            reason = self._snapshot.get("reason")
            run_id = self._snapshot.get("run_id")
            self._run_label.configure(text=(f"Run: {run_id or 'None'}" + (f"\n{reason}" if reason else "")))
            active = self._interface.get_experiment_uuid() is not None
            busy = bool(self._apply_queue or self._setting_handle is not None or self._events or active or self._discovery)
            available = self._snapshot.get("connected", False)
            owner = self._interface.get_automation_owner()
            if owner:
                self._status_label.configure(text=langmuir_status_text(self._snapshot) + f"\nAutomation: {owner}")
            blocked = busy or self._preset_busy or self._snapshot.get("recovery_required") or owner is not None
            self._start_button.configure(state=tk.NORMAL if available and not blocked else tk.DISABLED)
            self._single_button.configure(state=tk.NORMAL if available and not blocked else tk.DISABLED)
            self._recovery_button.configure(state=tk.NORMAL if available and self._snapshot.get("recovery_required") and not busy else tk.DISABLED)
            for entry, readonly in self._entries:
                entry.configure(state=tk.DISABLED if busy else "readonly" if readonly else tk.NORMAL)
            self._update_acquisition_fields(busy=busy)
            for button in self._preset_buttons:
                button.configure(state=tk.DISABLED if busy or self._preset_busy else tk.NORMAL)
            self._calibration_button.configure(state=tk.DISABLED if busy or self._preset_busy else tk.NORMAL)
            self._calibration_choice.configure(state=tk.DISABLED if busy or self._preset_busy else "readonly")
            for kind, button in self._discovery_buttons.items():
                supported = self._snapshot.get("backend") == "hardware" and (
                    kind == "smu" or self._values["source_kind"].get() in ("mxo", "siglent"))
                button.configure(state=tk.NORMAL if available and supported and not blocked else tk.DISABLED)
        except Exception as exc:
            self._show_error(f"Langmuir display update failed: {exc}")
        finally:
            if not self._closed:
                self._job = self._root.after(100, self._tick)

    def close(self):
        if self._close_result is not None:
            return self._close_result
        self._closed = True
        self._live.close()
        self._cancel_discovery()
        if self._job is not None:
            self._root.after_cancel(self._job)
        result = self._close_result = Completion()
        finished = threading.Event()
        def disconnect():
            errors = []
            for interface in (self._interface, self._status_interface):
                try:
                    interface.close()
                except Exception as exc:
                    errors.append(str(exc))
            if errors:
                result.throw(reason="; ".join(errors).encode())
            else:
                result.call(None)
            finished.set()
        threading.Thread(target=disconnect, name="langmuir-gui-close", daemon=True).start()
        if self._own_window:
            def finish():
                if finished.is_set():
                    self._root.destroy()
                else:
                    self._root.after(100, finish)
            finish()
        return result
