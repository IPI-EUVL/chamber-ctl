"""Pressure monitoring and manual mass-flow controls for the vacuum subsystem."""
from __future__ import annotations

import json
import math
import queue
import threading
import time
import tkinter as tk
import uuid
from dataclasses import dataclass
from tkinter import ttk

from ipi_ecs.dds import client, magics, subsystem, types
from ipi_ecs.dds.resource_session import ResourceSession

from chamber_ctl import ECS_IP
from chamber_ctl.subsystems import uuids


SETPOINT_EVENT = b"set_mfc_setpoint"
PRESSURE_CONTROL_EVENT = b"pressure_control"
STATE_TIMEOUT_SECONDS = 10.0
COMMAND_TIMEOUT_SECONDS = 10.0
MBAR_TO_MTORR = 750.061683

PRESSURE_SETTING_FIELDS = (
    ("gauge_id", "Pressure gauge channel", ""),
    ("mfc_id", "Flow controller channel", ""),
    ("setpoint_mtorr", "Pressure setpoint", "mTorr"),
    ("pressure_min_mtorr", "Minimum pressure", "mTorr"),
    ("pressure_max_mtorr", "Maximum pressure", "mTorr"),
    ("pressure_alarm_margin_mtorr", "Pressure alarm margin", "mTorr"),
    ("flow_min_sccm", "Minimum flow", "SCCM"),
    ("flow_max_sccm", "Maximum flow", "SCCM"),
    ("flow_alarm_margin_sccm", "Flow alarm margin", "SCCM"),
    ("kp", "P gain", "SCCM / mTorr"),
    ("ki", "I gain", "SCCM / (mTorr · min)"),
    ("kd", "D gain", "SCCM · s / mTorr"),
    ("derivative_filter_s", "Derivative filter time", "s"),
    ("sample_timeout_s", "Reading timeout", "s"),
)


def pressure_owns_mfc(state: dict | None, channel_id: str) -> bool:
    control = state.get("control", {}) if state else {}
    settings = control.get("settings") or {}
    return control.get("owns_output") is True and settings.get("mfc_id") == channel_id


def manual_flow_block_reason(state: dict | None, channel_id: str) -> str | None:
    control = state.get("control", {}) if state else {}
    if control.get("mode") == "pressure_trip":
        return "Pressure trip active; manual commands are blocked for all MFCs."
    if pressure_owns_mfc(state, channel_id):
        return "Pressure control owns this MFC. Use the pressure controls to change its output."
    return None


def gas_generation(state: dict | None) -> int | None:
    value = (state.get("control") or {}).get("gas_generation") if state else None
    return value if type(value) is int and value >= 0 else None


def gas_flow_enabled(state: dict | None) -> bool:
    return bool(state and (state.get("control") or {}).get("gas_flow_enabled") is True
                and gas_generation(state) is not None)


def format_pressure_startup(control: dict) -> str | None:
    if control.get("low_pressure_bypass") is True:
        return "Building pressure — low-pressure warning temporarily bypassed until the low-pressure boundary is reached"
    return None


def parse_pressure_settings(values: dict[str, str]) -> dict:
    # Share the controller's validation and engineering units rather than invent
    # a second UI-only interpretation of safe limits.
    from chamber_ctl.subsystems.vacuum_control import PressureControlSettings
    settings = {}
    for key, label, _unit in PRESSURE_SETTING_FIELDS:
        text = values.get(key, "").strip()
        if not text:
            raise ValueError(f"Enter {label.lower()}.")
        if key in {"gauge_id", "mfc_id"}:
            settings[key] = text
        else:
            try:
                settings[key] = float(text)
            except ValueError as exc:
                raise ValueError(f"Enter a number for {label.lower()}.") from exc
    return PressureControlSettings.from_dict(settings).to_dict()


def decode_vacuum_state(payload) -> dict:
    raw = bytes(payload) if isinstance(payload, (bytes, bytearray, list)) else None
    if raw is None:
        raise ValueError("Vacuum state must be bytes.")
    state = json.loads(raw.decode("utf-8"))
    if not isinstance(state, dict) or state.get("backend") not in {"hardware", "simulation"}:
        raise ValueError("Vacuum state must identify its hardware or simulation backend.")
    for collection in ("gauges", "mfcs"):
        channels = state.get(collection)
        if not isinstance(channels, list):
            raise ValueError(f"Vacuum state must contain a {collection} list.")
        identifiers = set()
        for channel in channels:
            if not isinstance(channel, dict):
                raise ValueError("Vacuum channels must be objects.")
            identifier = channel.get("channel_id")
            if not isinstance(identifier, str) or not identifier or identifier in identifiers:
                raise ValueError("Vacuum channel IDs must be nonempty and unique.")
            identifiers.add(identifier)
    return state


def _finite_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def vacuum_state_is_fresh(received_at: float | None, now: float) -> bool:
    return received_at is not None and 0 <= now - received_at <= STATE_TIMEOUT_SECONDS


def _sccm_per_native_unit(channel: dict) -> float:
    units = channel.get("units")
    if isinstance(units, str) and units.upper() in {"SCCM", "SLPM"}:
        return 1000.0 if units.upper() == "SLPM" else 1.0
    raise ValueError("Controller flow units must be verified SCCM or SLPM before entering a SCCM setpoint.")


def flow_value_sccm(channel: dict, key: str) -> float | None:
    """Convert published native flow values for display without changing telemetry."""
    value = channel.get(key)
    if not _finite_number(value):
        return None
    try:
        value *= _sccm_per_native_unit(channel)
    except ValueError:
        return None
    return value if math.isfinite(value) else None


def format_flow_range(channel: dict) -> str:
    full_scale = flow_value_sccm(channel, "full_scale")
    return f"0–{full_scale:g} SCCM" if full_scale is not None and full_scale > 0 else "N/A SCCM"


def validate_mfc_setpoint(text: str, channel: dict) -> float:
    """Validate the operator's SCCM value; keep it in SCCM until DDS dispatch."""
    try:
        value = float(text)
    except (TypeError, ValueError) as exc:
        raise ValueError("Enter a numeric flow setpoint.") from exc
    _sccm_per_native_unit(channel)
    full_scale = flow_value_sccm(channel, "full_scale")
    if not _finite_number(full_scale) or full_scale <= 0:
        raise ValueError("The controller's flow range is unavailable. Check its configuration.")
    if not math.isfinite(value) or not 0 <= value <= full_scale:
        raise ValueError(f"Enter a finite setpoint between 0 and {full_scale:g} SCCM.")
    return value


def mfc_write_available(channel: dict, *, fresh: bool) -> bool:
    full_scale = flow_value_sccm(channel, "full_scale")
    return (
        fresh and channel.get("connected") is True and channel.get("writes_enabled") is True
        and full_scale is not None and full_scale > 0
    )


def format_pressure(channel: dict, *, fresh: bool) -> str:
    value = channel.get("pressure_mbar")
    if not fresh or channel.get("connected") is not True or not _finite_number(value) or value < 0:
        return "N/A mTorr"
    pressure_mtorr = value * MBAR_TO_MTORR
    return f"{pressure_mtorr:.6g} mTorr" if math.isfinite(pressure_mtorr) else "N/A mTorr"


def format_flow(channel: dict, key: str, *, fresh: bool) -> str:
    value = flow_value_sccm(channel, key)
    if not fresh or channel.get("connected") is not True or value is None:
        return "N/A SCCM"
    return f"{value:g} SCCM"


def format_channel_status(channel: dict, *, fresh: bool, now: float) -> str:
    if not fresh:
        return "Status unavailable; waiting for fresh readings."
    timestamp = channel.get("last_sample_time")
    age = f"{max(0.0, now - timestamp):.1f} s ago" if _finite_number(timestamp) else "no sample yet"
    error = channel.get("error")
    communication_error = channel.get("communication_error")
    if communication_error and channel.get("connected") is True:
        return f"Last good reading · {age} · communication retry: {communication_error}"
    if channel.get("connected") is not True:
        return f"Offline · {error or 'no device response'} · {age}"
    return f"{error} · {age}" if error else f"Live · {age}"


def format_gauge_health(channel: dict, *, fresh: bool, now: float) -> str:
    """Keep the slower diagnostic query distinct from the pressure sample."""
    if not fresh or "health_code" not in channel:
        return ""
    timestamp = channel.get("health_sample_time")
    age = now - timestamp if _finite_number(timestamp) else None
    code = channel.get("health_code")
    error = channel.get("health_error")
    if code is None and error is None:
        return ""
    if error or age is None or not 0 <= age <= 15:
        detail = f"last {code}: {channel.get('health_message')}" if code else "no health reply yet"
        return f"Gauge health unavailable ({detail})" + (f" · {error}" if error else "")
    return f"Gauge health: {code} · {channel.get('health_message') or 'Unknown status'} · {age:.1f} s ago"


def format_poll_timing(timing: dict) -> str:
    rate, interval = timing.get("actual_rate_hz"), timing.get("configured_interval_s")
    if not _finite_number(rate) or not _finite_number(interval) or interval <= 0:
        return ""
    return f"Polling: {rate:.1f} Hz actual / {1 / interval:g} Hz requested" + \
        (" · serial cycle exceeds requested interval" if timing.get("overrun") else "")


def coalesce_vacuum_ui_updates(updates: list[tuple[str, object]]) -> tuple[tuple[str, object], ...]:
    # Keep connection and command-result ordering, while only rendering the last
    # reading in each group. A disconnection must never revive an older reading.
    result = []
    latest = None
    for update in updates:
        if update[0] == "state":
            latest = update
        else:
            if latest is not None:
                result.append(latest)
                latest = None
            result.append(update)
    if latest is not None:
        result.append(latest)
    return tuple(result)


def follow_setpoint_readback(entry, displayed_text: str, setpoint: float | None) -> str:
    """Follow device readback without erasing focused or unsent user edits."""
    try:
        if entry.focus_get() is entry or entry.get().strip() != displayed_text:
            return displayed_text
    except (KeyError, tk.TclError):
        return displayed_text
    text = f"{setpoint:g}" if _finite_number(setpoint) else ""
    if entry.get() != text:
        entry.delete(0, tk.END)
        entry.insert(0, text)
    return text


def decode_setpoint_result(payload) -> tuple[bool, str]:
    if payload is None:
        return False, "No confirmation was returned. Read back the setpoint before retrying."
    raw = bytes(payload) if isinstance(payload, (bytes, bytearray, list)) else str(payload).encode()
    if raw.startswith(magics.OP_OK):
        raw = raw[len(magics.OP_OK):]
    try:
        response = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return False, raw.decode("utf-8", errors="replace").strip() or "No device confirmation was returned."
    if not isinstance(response, dict) or not isinstance(response.get("ok"), bool):
        return False, "The controller returned an invalid confirmation. Check its status before retrying."
    return response["ok"], str(response.get("message") or ("Setpoint confirmed." if response["ok"] else "Setpoint rejected."))


@dataclass
class _PendingSetpoint:
    channel_id: str
    value: float
    submitted_text: str
    handle: object
    deadline: float
    kind: str = "setpoint"


@dataclass
class _MFCRow:
    widgets: tuple
    name: object
    gas: object
    flow: object
    setpoint: object
    entry: object
    range_label: object
    button: object
    status: object
    displayed_text: str = ""


class VacuumControlGUI:
    UI_UPDATE_MS = 100

    def __init__(self, root, own_window: bool = True, dds_ip: str = ECS_IP) -> None:
        self.__root = root
        self.__own_window = own_window
        self.__dds_ip = dds_ip
        self.__run = True
        self.__stop_event = threading.Event()
        self.__work_queue: queue.Queue = queue.Queue()
        self.__ui_queue: queue.Queue = queue.Queue()
        self.__client = None
        self.__subsystem = None
        self.__state_kv = None
        self.__setpoint_event = None
        self.__pressure_event = None
        self.__pressure_pending = False
        self.__gas_pending: set[str] = set()
        self.__settings_dialog = None
        self.__operator_session = None
        self.__remove_connection_listener = None
        self.__state: dict | None = None
        self.__received_at: float | None = None
        self.__dds_connected = False
        self.__generation = 0
        self.__pending_channels: set[str] = set()
        self.__gauge_rows: dict[str, tuple] = {}
        self.__mfc_rows: dict[str, _MFCRow] = {}
        self.__ui_job = None
        self.__connection_text = tk.StringVar(master=root, value="DDS: connecting")
        self.__backend_text = tk.StringVar(master=root, value="Waiting for the vacuum controller")
        self.__detail_text = tk.StringVar(master=root, value="Start the vacuum subsystem in Lifecycle to receive readings.")
        self.__result_text = tk.StringVar(master=root, value="No flow command requested.")
        self.__pressure_text = tk.StringVar(master=root, value="Pressure regulation has not been configured.")
        self.__pressure_detail = tk.StringVar(master=root, value="")
        self.__gas_text = tk.StringVar(master=root, value="Gas flow status unavailable")
        self.__build_ui()
        self.__worker = threading.Thread(target=self.__worker_loop, name="vacuum-gui-worker", daemon=True)
        self.__worker.start()
        self.__ui_job = root.after(self.UI_UPDATE_MS, self.__ui_tick)

    def __build_ui(self) -> None:
        if self.__own_window:
            self.__root.title("Vacuum Control")
            self.__root.geometry("1100x900")
            self.__root.protocol("WM_DELETE_WINDOW", self.__close_window)
        outer = ttk.Frame(self.__root, padding=12)
        outer.pack(fill=tk.BOTH, expand=True)
        outer.columnconfigure(0, weight=1)
        ttk.Label(outer, text="Vacuum", font=("Arial", 16, "bold")).grid(row=0, column=0, sticky="w")
        ttk.Label(outer, textvariable=self.__connection_text).grid(row=0, column=1, sticky="e")
        ttk.Label(outer, textvariable=self.__backend_text, font=("Arial", 11, "bold")).grid(
            row=1, column=0, columnspan=2, sticky="w", pady=(6, 2))
        ttk.Label(outer, text="Chamber pressure regulation and mass-flow control.").grid(
            row=2, column=0, columnspan=2, sticky="w")
        ttk.Label(outer, textvariable=self.__detail_text, wraplength=900).grid(
            row=3, column=0, columnspan=2, sticky="w", pady=(4, 12))
        self.__gauges_frame = ttk.LabelFrame(outer, text="Chamber pressure", padding=10)
        self.__gauges_frame.grid(row=4, column=0, columnspan=2, sticky="ew")
        self.__no_gauges = ttk.Label(self.__gauges_frame, text="Waiting for configured gauges.")
        self.__no_gauges.grid(row=0, column=0, sticky="w")
        gas = ttk.LabelFrame(outer, text="Gas flow permission", padding=10)
        gas.grid(row=5, column=0, columnspan=2, sticky="ew", pady=(12, 0))
        gas.columnconfigure(0, weight=1)
        ttk.Label(gas, textvariable=self.__gas_text, font=("Arial", 12, "bold")).grid(
            row=0, column=0, sticky="w")
        self.__gas_enable_button = ttk.Button(gas, text="Enable gas flow", command=lambda: self.__queue_gas("gas_enable"))
        self.__gas_enable_button.grid(row=0, column=1, padx=8)
        self.__gas_off_button = ttk.Button(gas, text="Gas OFF", command=lambda: self.__queue_gas("gas_disable"))
        self.__gas_off_button.grid(row=0, column=2)
        self.__gas_enable_button.configure(state=tk.DISABLED)
        self.__gas_off_button.configure(state=tk.DISABLED)
        ttk.Label(gas, text="Enable permits flow commands; it does not start flow. Gas OFF stops regulation and commands zero to every MFC.",
                  wraplength=1000).grid(row=1, column=0, columnspan=3, sticky="w", pady=(6, 0))
        self.__mfcs_frame = ttk.LabelFrame(outer, text="Mass-flow controllers", padding=10)
        self.__mfcs_frame.grid(row=6, column=0, columnspan=2, sticky="ew", pady=(12, 0))
        for column, label in enumerate(("Controller", "Gas", "Measured flow", "Setpoint", "Requested (SCCM)", "Range", "", "Status")):
            ttk.Label(self.__mfcs_frame, text=label).grid(row=0, column=column, sticky="w", padx=(0, 10), pady=(0, 6))
        self.__mfcs_frame.columnconfigure(0, weight=1)
        self.__mfcs_frame.columnconfigure(7, weight=2)
        self.__no_mfcs = ttk.Label(self.__mfcs_frame, text="Waiting for configured mass-flow controllers.")
        self.__no_mfcs.grid(row=1, column=0, columnspan=8, sticky="w")
        ttk.Label(outer, textvariable=self.__result_text, wraplength=1000).grid(
            row=7, column=0, columnspan=2, sticky="w", pady=(12, 0))
        control = ttk.LabelFrame(outer, text="Pressure regulation", padding=10)
        control.grid(row=8, column=0, columnspan=2, sticky="ew", pady=(12, 0))
        control.columnconfigure(0, weight=1)
        ttk.Label(control, textvariable=self.__pressure_text, font=("Arial", 12, "bold"), wraplength=1000).grid(
            row=0, column=0, columnspan=3, sticky="w")
        ttk.Label(control, textvariable=self.__pressure_detail, wraplength=1000).grid(
            row=1, column=0, columnspan=3, sticky="w", pady=(6, 8))
        buttons = ttk.Frame(control)
        buttons.grid(row=2, column=0, columnspan=3, sticky="w")
        self.__settings_button = ttk.Button(buttons, text="Settings…", command=self.__open_pressure_settings)
        self.__settings_button.pack(side=tk.LEFT)
        self.__start_button = ttk.Button(buttons, text="Start regulation", command=lambda: self.__queue_pressure({"action": "enable"}))
        self.__start_button.pack(side=tk.LEFT, padx=8)
        self.__stop_button = ttk.Button(buttons, text="Stop / protect", command=lambda: self.__queue_pressure({"action": "disable"}))
        self.__stop_button.pack(side=tk.LEFT)
        self.__clear_fault_button = ttk.Button(buttons, text="Clear controller fault",
            command=lambda: self.__queue_pressure({"action": "clear_fault"}))
        self.__clear_fault_button.pack(side=tk.LEFT, padx=8)
        for button in (self.__settings_button, self.__start_button, self.__stop_button, self.__clear_fault_button):
            button.configure(state=tk.DISABLED)
        ttk.Label(control, text="Stop / protect maintains the pressure setpoint while awaiting source shutdown if the source is running or its state is unknown. "
                  "Overpressure or an invalid/stale pressure reading commands zero flow.", wraplength=1000).grid(
            row=3, column=0, columnspan=3, sticky="w", pady=(8, 0))

    def __connect(self) -> None:
        identifier = uuid.uuid4()
        self.__client = client.DDSClient(identifier, ip=self.__dds_ip)
        self.__remove_connection_listener = self.__client.add_connection_epoch_listener(
            lambda epoch: self.__work_queue.put(("connection", epoch.ready)))

    def __subscribe(self) -> None:
        # DDS only retains subscriptions created while ready. Creating this
        # remote property during socket startup silently drops its subscription.
        # Reconnects refresh the subscription retained from the first ready epoch.
        identifier = uuid.uuid4()
        self.__subsystem = self.__client.register_subsystem(f"__vacuum_gui_{identifier}", uuid.uuid4(), temporary=True)
        self.__state_kv = self.__subsystem.add_remote_kv(
            uuids.UUID_VACUUM_CONTROLLER,
            subsystem.KVDescriptor(types.ByteTypeSpecifier(), b"state", True, True, False),
        )
        self.__state_kv.on_new_data_received(self.__on_state)
        self.__setpoint_event = self.__subsystem.add_event_provider(SETPOINT_EVENT)
        self.__pressure_event = self.__subsystem.add_event_provider(PRESSURE_CONTROL_EVENT)

    def __on_state(self, payload) -> None:
        if self.__stop_event.is_set():
            return
        try:
            state = decode_vacuum_state(payload)
        except (TypeError, ValueError, UnicodeDecodeError) as exc:
            self.__work_queue.put(("state_error", f"Cannot read vacuum status: {exc}"))
        else:
            self.__work_queue.put(("state", (state, time.monotonic())))

    def __worker_loop(self) -> None:
        pending: list[_PendingSetpoint] = []
        state = None
        received_at = None
        generation = 0
        connected = False
        try:
            try:
                self.__connect()
            except Exception as exc:
                self.__ui_queue.put(("connection_error", f"Cannot connect to DDS at {self.__dds_ip}: {exc}. Reopen this view after starting DDS."))
                return
            while not self.__stop_event.is_set():
                try:
                    kind, payload = self.__work_queue.get(timeout=0.05)
                except queue.Empty:
                    kind, payload = None, None
                if kind == "connection":
                    connected = payload and self.__client.is_ready()
                    generation += 1
                    state, received_at = None, None
                    if connected and self.__subsystem is None:
                        self.__subscribe()
                    self.__ui_queue.put(("connection", (connected, generation)))
                    if self.__operator_session is not None:
                        self.__operator_session.close()
                        self.__operator_session = None
                    for operation in pending[:]:
                        self.__cancel_operation(operation, "DDS connection changed. Check the device readback before retrying.")
                        pending.remove(operation)
                elif kind == "state":
                    state, received_at = payload
                    if connected:
                        self.__ui_queue.put(("state", payload))
                elif kind == "state_error":
                    state, received_at = None, None
                    self.__ui_queue.put((kind, payload))
                elif kind == "pressure":
                    request, requested_generation = payload
                    action = request.get("action")
                    gas_command = action in {"gas_enable", "gas_disable"}
                    try:
                        if requested_generation != generation or not connected or not self.__client.is_ready():
                            raise RuntimeError("DDS connection changed. Wait for fresh readings before changing pressure control.")
                        if action != "gas_disable" and not vacuum_state_is_fresh(received_at, time.monotonic()):
                            raise RuntimeError("Vacuum status is stale. Wait for fresh controller readings.")
                        if not gas_command and any(operation.kind == "pressure" for operation in pending):
                            raise RuntimeError("A pressure-control request is already pending.")
                        if action == "enable" and not gas_flow_enabled(state):
                            raise RuntimeError("Enable gas flow before starting pressure regulation.")
                        if action in {"enable", "gas_enable"} and (
                                gas_generation(state) is None or request.get("gas_generation") != gas_generation(state)):
                            raise RuntimeError("Gas permission changed. Review its current state before enabling.")
                        if gas_command and any(operation.kind == "gas" and operation.submitted_text == action for operation in pending):
                            raise RuntimeError("This gas command is already pending.")
                        if self.__operator_session is None or self.__operator_session.get_state() not in {"new", "acquiring", "active"}:
                            if self.__operator_session is not None:
                                self.__operator_session.close()
                            self.__operator_session = ResourceSession(
                                self.__subsystem, [(uuids.UUID_VACUUM_CONTROLLER, b"control")],
                                mode=b"operator", purpose="Vacuum GUI pressure controls")
                        handle = self.__operator_session.call(
                            self.__pressure_event, json.dumps(request, allow_nan=False).encode(),
                            target=[uuids.UUID_VACUUM_CONTROLLER])
                        if handle is None:
                            raise RuntimeError("The pressure-control request could not be sent.")
                        pending.append(_PendingSetpoint("", 0.0, action if gas_command else "", handle,
                                                       time.monotonic() + COMMAND_TIMEOUT_SECONDS, "gas" if gas_command else "pressure"))
                    except Exception as exc:
                        self.__ui_queue.put(("gas_result", (action, False, str(exc))) if gas_command
                                            else ("pressure_result", (False, str(exc))))
                elif kind == "setpoint":
                    channel_id, value, submitted_text, requested_generation, requested_gas_generation = payload
                    try:
                        if requested_generation != generation or not connected or not self.__client.is_ready():
                            raise RuntimeError("DDS connection changed. Wait for fresh readings and apply the setpoint again.")
                        channels = state.get("mfcs", []) if state is not None else []
                        channel = next((item for item in channels if item["channel_id"] == channel_id), {})
                        if not mfc_write_available(channel, fresh=vacuum_state_is_fresh(received_at, time.monotonic())):
                            raise RuntimeError("Controller unavailable or writes disabled. Check its status and configuration.")
                        blocked = manual_flow_block_reason(state, channel_id)
                        if blocked:
                            raise RuntimeError(blocked)
                        validate_mfc_setpoint(str(value), channel)
                        if value > 0 and not gas_flow_enabled(state):
                            raise RuntimeError("Enable gas flow before applying a positive setpoint.")
                        if value > 0 and requested_gas_generation != gas_generation(state):
                            raise RuntimeError("Gas permission changed. Apply the setpoint again after reviewing its current state.")
                        if any(operation.channel_id == channel_id for operation in pending):
                            raise RuntimeError("A setpoint command is already pending for this controller.")
                        if self.__operator_session is None or self.__operator_session.get_state() not in {"new", "acquiring", "active"}:
                            if self.__operator_session is not None:
                                self.__operator_session.close()
                            self.__operator_session = ResourceSession(
                                self.__subsystem, [(uuids.UUID_VACUUM_CONTROLLER, b"control")],
                                mode=b"operator", purpose="Vacuum GUI manual flow controls",
                            )
                        wire_request = {
                            "channel_id": channel_id,
                            # The provider's command contract remains in its
                            # configured native units; convert exactly once.
                            "value": value / _sccm_per_native_unit(channel),
                        }
                        if requested_gas_generation is not None:
                            wire_request["gas_generation"] = requested_gas_generation
                        handle = self.__operator_session.call(
                            self.__setpoint_event, json.dumps(wire_request, allow_nan=False).encode(),
                            target=[uuids.UUID_VACUUM_CONTROLLER],
                        )
                        if handle is None:
                            raise RuntimeError("The setpoint request could not be sent.")
                        pending.append(_PendingSetpoint(channel_id, value, submitted_text, handle, time.monotonic() + COMMAND_TIMEOUT_SECONDS))
                    except Exception as exc:
                        self.__ui_queue.put(("result", (channel_id, submitted_text, False, str(exc))))
                self.__poll_commands(pending)
        except Exception as exc:
            self.__ui_queue.put(("connection_error", f"Vacuum communication stopped: {exc}. Reopen this view to reconnect."))
        finally:
            for operation in pending:
                self.__cancel_operation(operation, "Vacuum view closed. Check the device readback before retrying.")
            self.__close_connection()

    def __poll_commands(self, pending: list[_PendingSetpoint]) -> None:
        for operation in pending[:]:
            try:
                if operation.handle.is_in_progress():
                    if time.monotonic() < operation.deadline:
                        continue
                    self.__cancel_operation(operation, "Setpoint command timed out. Check the device readback before retrying.")
                else:
                    succeeded, message = decode_setpoint_result(operation.handle.get_result(uuids.UUID_VACUUM_CONTROLLER))
                    succeeded = succeeded and operation.handle.get_state(uuids.UUID_VACUUM_CONTROLLER) == client.EVENT_OK
                    if operation.kind == "pressure":
                        self.__ui_queue.put(("pressure_result", (succeeded, message)))
                    elif operation.kind == "gas":
                        self.__ui_queue.put(("gas_result", (operation.submitted_text, succeeded, message)))
                    else:
                        if succeeded:
                            message = f"Setpoint request confirmed: {operation.value:g} SCCM."
                        self.__ui_queue.put(("result", (operation.channel_id, operation.submitted_text, succeeded, message)))
            except Exception as exc:
                self.__cancel_operation(operation, f"Setpoint confirmation failed: {exc}. Check the device readback before retrying.")
            pending.remove(operation)

    def __cancel_operation(self, operation: _PendingSetpoint, message: str) -> None:
        try:
            operation.handle.cancel(message.encode())
        except Exception:
            pass
        if operation.kind == "pressure":
            self.__ui_queue.put(("pressure_result", (False, message)))
        elif operation.kind == "gas":
            self.__ui_queue.put(("gas_result", (operation.submitted_text, False, message)))
        else:
            self.__ui_queue.put(("result", (operation.channel_id, operation.submitted_text, False, message)))

    def __close_connection(self) -> None:
        # DDS owns the remote subscription. Detach callbacks before closing it,
        # and perform its potentially blocking shutdown on this worker.
        if self.__remove_connection_listener is not None:
            self.__remove_connection_listener()
            self.__remove_connection_listener = None
        if self.__state_kv is not None:
            self.__state_kv.on_new_data_received(None)
        if self.__operator_session is not None:
            self.__operator_session.close()
            self.__operator_session = None
        if self.__client is not None:
            self.__client.close()

    def __ui_tick(self) -> None:
        if not self.__run:
            return
        updates = []
        while True:
            try:
                updates.append(self.__ui_queue.get_nowait())
            except queue.Empty:
                break
        for kind, payload in coalesce_vacuum_ui_updates(updates):
            if kind == "connection":
                self.__dds_connected, self.__generation = payload
                self.__received_at = None
                self.__connection_text.set("DDS: connected" if self.__dds_connected else "DDS: disconnected — waiting to reconnect")
            elif kind == "state":
                self.__state, self.__received_at = payload
            elif kind in {"state_error", "connection_error"}:
                self.__received_at = None
                self.__detail_text.set(payload)
                if kind == "connection_error":
                    self.__dds_connected = False
                    self.__connection_text.set("DDS: unavailable")
            elif kind == "result":
                self.__apply_result(*payload)
            elif kind == "pressure_result":
                self.__pressure_pending = False
                succeeded, message = payload
                self.__result_text.set(f"Pressure control: {'Confirmed' if succeeded else 'Failed'} — {message}")
            elif kind == "gas_result":
                action, succeeded, message = payload
                self.__gas_pending.discard(action)
                self.__result_text.set(f"Gas flow: {'Confirmed' if succeeded else 'Failed'} — {message}")
        self.__render_state()
        self.__ui_job = self.__root.after(self.UI_UPDATE_MS, self.__ui_tick)

    def __apply_result(self, channel_id: str, submitted_text: str, succeeded: bool, message: str) -> None:
        self.__pending_channels.discard(channel_id)
        row = self.__mfc_rows.get(channel_id)
        if succeeded and row is not None and row.entry.get().strip() == submitted_text:
            # A new edit made while the request was pending belongs to the user.
            row.displayed_text = submitted_text
        self.__result_text.set(f"{channel_id}: {'Confirmed' if succeeded else 'Failed'} — {message}")

    def __render_state(self) -> None:
        fresh = self.__dds_connected and vacuum_state_is_fresh(self.__received_at, time.monotonic())
        self.__render_gas_control(fresh)
        if self.__state is None:
            return
        backend = self.__state["backend"]
        self.__backend_text.set(
            "SIMULATION · simulated pressure and flow" if backend == "simulation"
            else "HARDWARE · device pressure and flow"
        )
        if fresh:
            detail = self.__state.get("error") or "Readings update automatically. Flow commands apply to the selected controller."
            timing = format_poll_timing(self.__state.get("polling", {}))
            self.__detail_text.set(detail + ("\n" + timing if timing else ""))
        elif self.__received_at is not None:
            self.__detail_text.set("Vacuum readings are stale. Check the vacuum subsystem in Lifecycle and its device connections.")
        self.__render_gauges(self.__state["gauges"], fresh)
        self.__render_mfcs(self.__state["mfcs"], fresh)
        self.__render_pressure_control(fresh)

    def __render_gauges(self, channels: list[dict], fresh: bool) -> None:
        identifiers = {channel["channel_id"] for channel in channels}
        for channel_id in self.__gauge_rows.keys() - identifiers:
            self.__gauge_rows.pop(channel_id)[0].destroy()
        if channels:
            self.__no_gauges.grid_remove()
        else:
            self.__no_gauges.configure(text="No gauges configured. Configure vacuum-settings.json in the system data folder, then restart Vacuum Controller.")
            self.__no_gauges.grid()
        for column, channel in enumerate(channels):
            channel_id = channel["channel_id"]
            if channel_id not in self.__gauge_rows:
                frame = ttk.Frame(self.__gauges_frame, padding=(0, 0, 16, 0))
                name, pressure, status = ttk.Label(frame), ttk.Label(frame, font=("Arial", 22, "bold")), ttk.Label(frame, wraplength=460)
                name.pack(anchor="w")
                pressure.pack(anchor="w", pady=4)
                status.pack(anchor="w")
                self.__gauge_rows[channel_id] = frame, name, pressure, status
            frame, name, pressure, status = self.__gauge_rows[channel_id]
            frame.grid(row=0, column=column, sticky="ew")
            self.__gauges_frame.columnconfigure(column, weight=1)
            name.configure(text=str(channel.get("name") or channel_id))
            pressure.configure(text=format_pressure(channel, fresh=fresh))
            now = time.time()
            details = [format_channel_status(channel, fresh=fresh, now=now),
                       format_gauge_health(channel, fresh=fresh, now=now)]
            status.configure(text="\n".join(detail for detail in details if detail))

    def __render_mfcs(self, channels: list[dict], fresh: bool) -> None:
        identifiers = {channel["channel_id"] for channel in channels}
        for channel_id in self.__mfc_rows.keys() - identifiers:
            for widget in self.__mfc_rows.pop(channel_id).widgets:
                widget.destroy()
        if channels:
            self.__no_mfcs.grid_remove()
        else:
            self.__no_mfcs.configure(text="No mass-flow controllers configured. Configure vacuum-settings.json in the system data folder, then restart Vacuum Controller.")
            self.__no_mfcs.grid()
        for index, channel in enumerate(channels, start=1):
            channel_id = channel["channel_id"]
            if channel_id not in self.__mfc_rows:
                frame = self.__mfcs_frame
                name, gas, flow, setpoint = (ttk.Label(frame) for _ in range(4))
                entry, range_label = ttk.Entry(frame, width=10), ttk.Label(frame)
                button = ttk.Button(frame, text="Apply", command=lambda key=channel_id: self.__queue_setpoint(key))
                status = ttk.Label(frame, wraplength=220)
                widgets = name, gas, flow, setpoint, entry, range_label, button, status
                self.__mfc_rows[channel_id] = _MFCRow(widgets, name, gas, flow, setpoint, entry, range_label, button, status)
            row = self.__mfc_rows[channel_id]
            for column, widget in enumerate(row.widgets):
                widget.grid(row=index, column=column, sticky="w", padx=(0, 10), pady=5)
            row.name.configure(text=str(channel.get("name") or channel_id))
            row.gas.configure(text=str(channel.get("reported_gas") or "N/A"))
            row.flow.configure(text=format_flow(channel, "measured_flow", fresh=fresh))
            row.setpoint.configure(text=format_flow(channel, "setpoint", fresh=fresh))
            row.range_label.configure(text=format_flow_range(channel))
            confirmed = flow_value_sccm(channel, "setpoint") if fresh and channel.get("connected") is True else None
            row.displayed_text = follow_setpoint_readback(row.entry, row.displayed_text, confirmed)
            pending = channel_id in self.__pending_channels
            blocked = manual_flow_block_reason(self.__state, channel_id)
            enabled = mfc_write_available(channel, fresh=fresh) and not pending and not blocked
            try:
                requests_zero = float(row.entry.get()) == 0
            except ValueError:
                requests_zero = False
            enabled = enabled and ((gas_flow_enabled(self.__state) and "gas_disable" not in self.__gas_pending) or requests_zero)
            row.button.configure(state=tk.NORMAL if enabled else tk.DISABLED, text="Applying…" if pending else "Apply")
            status = format_channel_status(channel, fresh=fresh, now=time.time())
            if channel.get("writes_enabled") is not True:
                # This is effective availability, including failed readbacks;
                # any configuration-specific reason comes from channel.error.
                status += " · writes unavailable"
            if flow_value_sccm(channel, "full_scale") is None:
                status += " · SCCM conversion unavailable; verify flow units and range"
            if blocked:
                status += f" · {blocked}"
            row.status.configure(text=status)

    def __queue_setpoint(self, channel_id: str) -> None:
        channels = self.__state.get("mfcs", []) if self.__state is not None else []
        channel = next((item for item in channels if item["channel_id"] == channel_id), {})
        fresh = self.__dds_connected and vacuum_state_is_fresh(self.__received_at, time.monotonic())
        if not mfc_write_available(channel, fresh=fresh) or channel_id in self.__pending_channels:
            self.__result_text.set(f"{channel_id}: unavailable, writes disabled, or a command is already pending.")
            return
        blocked = manual_flow_block_reason(self.__state, channel_id)
        if blocked:
            self.__result_text.set(f"{channel_id}: {blocked}")
            return
        text = self.__mfc_rows[channel_id].entry.get().strip()
        try:
            value = validate_mfc_setpoint(text, channel)
        except ValueError as exc:
            self.__result_text.set(f"{channel_id}: {exc}")
            return
        if value > 0 and (not gas_flow_enabled(self.__state) or "gas_disable" in self.__gas_pending):
            self.__result_text.set("Enable gas flow before applying a positive setpoint.")
            return
        self.__pending_channels.add(channel_id)
        self.__result_text.set(f"{channel_id}: requesting {value:g} SCCM…")
        self.__work_queue.put(("setpoint", (channel_id, value, text, self.__generation, gas_generation(self.__state))))
        self.__render_state()

    def __render_gas_control(self, fresh: bool) -> None:
        control = self.__state.get("control", {}) if self.__state else {}
        enabled = gas_flow_enabled(self.__state)
        confirmed = control.get("gas_stop_confirmed") is True
        if not fresh:
            text = "Gas flow status unavailable — zero setpoints are not confirmed"
        elif "gas_disable" in self.__gas_pending and (enabled or not confirmed):
            text = "Gas OFF requested — waiting for zero setpoint confirmation"
        elif enabled:
            text = "Gas flow ENABLED"
        elif confirmed:
            text = "Gas flow DISABLED — zero setpoints confirmed"
        else:
            text = "Gas flow DISABLED — zero setpoints NOT confirmed"
        faults = control.get("gas_faults", [])
        if fresh and faults:
            text += " · " + "; ".join(str(item) for item in faults)
        self.__gas_text.set(text)
        self.__gas_enable_button.configure(state=tk.NORMAL if fresh and confirmed and not enabled
            and gas_generation(self.__state) is not None and not self.__gas_pending else tk.DISABLED)
        # An outstanding settings save, Start request or MFC command must never
        # prevent the operator from sending an explicit all-inlet stop.
        self.__gas_off_button.configure(state=tk.NORMAL if self.__dds_connected else tk.DISABLED,
            text="Gas OFF (waiting…)" if "gas_disable" in self.__gas_pending else "Gas OFF")

    def __queue_gas(self, action: str) -> bool:
        fresh = self.__dds_connected and vacuum_state_is_fresh(self.__received_at, time.monotonic())
        if not self.__dds_connected or action not in {"gas_enable", "gas_disable"}:
            self.__result_text.set("Gas control unavailable; wait for the DDS connection.")
            return False
        if action != "gas_disable" and not fresh:
            self.__result_text.set("Enabling gas requires fresh controller status.")
            return False
        if action in self.__gas_pending:
            return False
        request = {"action": action}
        if action == "gas_enable":
            control = self.__state.get("control", {}) if self.__state else {}
            if control.get("gas_stop_confirmed") is not True or gas_generation(self.__state) is None:
                self.__result_text.set("Gas flow cannot be enabled until zero setpoints are confirmed.")
                return False
            request["gas_generation"] = gas_generation(self.__state)
        self.__gas_pending.add(action)
        self.__result_text.set("Gas flow: waiting for controller confirmation…")
        self.__work_queue.put(("pressure", (request, self.__generation)))
        self.__render_state()
        return True

    def __render_pressure_control(self, fresh: bool) -> None:
        control = self.__state.get("control", {}) if self.__state else {}
        configured = control.get("configured") is True
        pending = self.__pressure_pending
        self.__settings_button.configure(state=tk.NORMAL if fresh and not pending else tk.DISABLED)
        self.__start_button.configure(state=tk.NORMAL if fresh and configured and not pending
                                      and gas_flow_enabled(self.__state) and "gas_disable" not in self.__gas_pending
                                      and control.get("enabled") is not True else tk.DISABLED)
        self.__stop_button.configure(state=tk.NORMAL if fresh and configured and not pending
                                     and (control.get("enabled") or control.get("owns_output")) else tk.DISABLED)
        self.__clear_fault_button.configure(state=tk.NORMAL if fresh and not pending
                                            and control.get("controller_fault_latched") is True else tk.DISABLED)
        if not fresh:
            self.__pressure_text.set("Pressure: N/A mTorr · target: N/A mTorr · controller status stale")
            self.__pressure_detail.set("Wait for fresh controller status before changing pressure controls.")
            return
        if not configured:
            self.__pressure_text.set("Pressure regulation has not been configured.")
            detail = "Open Settings to select the gauge/MFC, pressure and flow ranges, alarm margins, and PID gains."
            if control.get("controller_fault_latched"):
                detail += "\nController fault remains latched: " + str(control.get("controller_fault", "unknown fault"))
            self.__pressure_detail.set(detail)
            return
        def value(key, unit):
            reading = control.get(key)
            return f"{reading:.6g} {unit}" if _finite_number(reading) else f"N/A {unit}"
        self.__pressure_text.set(
            f"Pressure: {value('pressure_mtorr', 'mTorr')} · target: {value('setpoint_mtorr', 'mTorr')} "
            f"· {control.get('mode', 'unknown')}")
        details = (
            f"Measured flow: {value('flow_sccm', 'SCCM')} "
            f"· command: {value('command_sccm', 'SCCM')} · source: {control.get('source_state', 'unknown')}"
        )
        messages = list(dict.fromkeys(control.get("faults", []) + control.get("alarms", [])
                                     + control.get("communication_errors", [])))
        if control.get("mode") == "communication_hold":
            messages.insert(0, "Holding flow while waiting for fresh instrument readback")
        if control.get("shutdown_requested"):
            messages.insert(0, "Safe source shutdown requested")
        if control.get("controller_fault_latched"):
            messages.insert(0, "Controller fault is latched; clear explicitly after the active fault is resolved")
        startup = format_pressure_startup(control)
        if startup:
            messages.insert(0, startup)
        self.__pressure_detail.set(details + ("\n" + "; ".join(messages) if messages else ""))

    def __queue_pressure(self, request: dict) -> bool:
        fresh = self.__dds_connected and vacuum_state_is_fresh(self.__received_at, time.monotonic())
        if not fresh or self.__pressure_pending:
            self.__result_text.set("Pressure control unavailable: wait for fresh readings and any pending command.")
            return False
        control = self.__state.get("control", {}) if self.__state else {}
        if request.get("action") not in {"configure", "clear_fault"} and control.get("configured") is not True:
            self.__result_text.set("Configure pressure control before starting or stopping regulation.")
            return False
        if request.get("action") == "enable":
            if not gas_flow_enabled(self.__state) or "gas_disable" in self.__gas_pending:
                self.__result_text.set("Enable gas flow before starting pressure regulation.")
                return False
            request = {**request, "gas_generation": gas_generation(self.__state)}
        self.__pressure_pending = True
        self.__result_text.set("Pressure control: waiting for controller confirmation…")
        self.__work_queue.put(("pressure", (request, self.__generation)))
        self.__render_state()
        return True

    def __open_pressure_settings(self) -> None:
        if self.__settings_dialog is not None and self.__settings_dialog.winfo_exists():
            self.__settings_dialog.lift()
            return
        state = self.__state or {}
        settings = (state.get("control") or {}).get("settings") or {}
        dialog = tk.Toplevel(self.__root)
        self.__settings_dialog = dialog
        dialog.title("Vacuum pressure settings")
        dialog.transient(self.__root.winfo_toplevel())
        outer = ttk.Frame(dialog, padding=16)
        outer.pack(fill=tk.BOTH, expand=True)
        ttk.Label(outer, text="Pressure controller settings", font=("Arial", 15, "bold")).grid(
            row=0, column=0, columnspan=6, sticky="w", pady=(0, 6))
        ttk.Label(outer, text="Values use mTorr and SCCM. Alarm margins warn inside both ends of each allowed range. "
                  "Settings are saved on the process computer; applying them does not start regulation.", wraplength=940).grid(
            row=1, column=0, columnspan=6, sticky="w", pady=(0, 14))
        entries = {}
        for index, (key, label, unit) in enumerate(PRESSURE_SETTING_FIELDS):
            row, column = index % 8 + 2, (index // 8) * 3
            ttk.Label(outer, text=label).grid(row=row, column=column, sticky="w", padx=(0, 8), pady=6)
            if key in {"gauge_id", "mfc_id"}:
                channels = state.get("gauges" if key == "gauge_id" else "mfcs", [])
                choices = [channel["channel_id"] for channel in channels]
                entry = ttk.Combobox(outer, values=choices, width=16, state="readonly")
                entry.set(str(settings.get(key, choices[0] if len(choices) == 1 else "")))
            else:
                entry = ttk.Entry(outer, width=14)
                entry.insert(0, str(settings.get(key, "")))
            entry.grid(row=row, column=column + 1, sticky="ew", pady=6)
            ttk.Label(outer, text=unit).grid(row=row, column=column + 2, sticky="w", padx=(6, 20))
            entries[key] = entry
        error = tk.StringVar(master=dialog, value="")
        ttk.Label(outer, textvariable=error, foreground="#b00020", wraplength=940).grid(
            row=10, column=0, columnspan=6, sticky="w", pady=(8, 0))
        def apply():
            try:
                values = parse_pressure_settings({key: entry.get() for key, entry in entries.items()})
            except ValueError as exc:
                error.set(str(exc))
                return
            if self.__queue_pressure({"action": "configure", "settings": values}):
                dialog.destroy()
            else:
                error.set("Wait for live controller status and any pending command, then apply again.")
        buttons = ttk.Frame(outer)
        buttons.grid(row=11, column=0, columnspan=6, sticky="e", pady=(12, 0))
        ttk.Button(buttons, text="Apply settings", command=apply).pack(side=tk.LEFT, padx=8)
        ttk.Button(buttons, text="Cancel", command=dialog.destroy).pack(side=tk.LEFT)

    def __close_window(self) -> None:
        self.close()
        self.__root.destroy()

    def close(self) -> None:
        if not self.__run:
            return
        self.__run = False
        if self.__ui_job is not None:
            try:
                self.__root.after_cancel(self.__ui_job)
            except tk.TclError:
                pass
            self.__ui_job = None
        self.__stop_event.set()
        self.__worker.join(timeout=2.0)


def main() -> None:
    root = tk.Tk()
    application = VacuumControlGUI(root)
    try:
        root.mainloop()
    finally:
        application.close()


if __name__ == "__main__":
    main()
