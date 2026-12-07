"""Read-only DDS vacuum alarm display for a separate operator computer."""
from __future__ import annotations

import argparse
import json
import math
import queue
import threading
import time
import tkinter as tk
import uuid
from tkinter import ttk

from ipi_ecs.dds import client, subsystem, types

from chamber_ctl import ECS_PORT
from chamber_ctl.subsystems import uuids
from chamber_ctl.vacuum_alarm import AlarmMonitor, AlarmTone, alarm_audio_mode


class AlarmSubscription:
    """DDS lifecycle isolated from Tk; only emits data and connection messages."""

    def __init__(self, host: str, port: int, emit):
        self._host, self._port, self._emit = host, port, emit
        self._stop = threading.Event()
        self._queue: queue.Queue = queue.Queue()
        self._worker = threading.Thread(target=self._run, name="vacuum-alarm-dds", daemon=True)
        self._worker.start()

    def close(self) -> None:
        self._stop.set()

    def _on_state(self, payload) -> None:
        if self._stop.is_set():
            return
        try:
            state = json.loads(bytes(payload).decode("utf-8"))
            if not isinstance(state, dict) or state.get("backend") not in {"hardware", "simulation"}:
                raise ValueError("missing vacuum backend")
        except (TypeError, ValueError, UnicodeDecodeError) as exc:
            self._queue.put(("error", f"Cannot read vacuum status: {exc}"))
        else:
            self._queue.put(("state", state))

    def _run(self) -> None:
        dds = remote = remove_listener = None
        registered = None
        ready = False
        try:
            dds = client.DDSClient(uuid.uuid4(), ip=self._host, port=self._port)
            remove_listener = dds.add_connection_epoch_listener(
                lambda epoch: self._queue.put(("connection", epoch.ready)))
            while not self._stop.is_set():
                try:
                    kind, payload = self._queue.get(timeout=0.05)
                except queue.Empty:
                    continue
                if kind == "connection":
                    ready = bool(payload and dds.is_ready())
                    if ready and registered is None:
                        # DDS drops active subscriptions created before readiness.
                        # Its retained remote property handles later reconnects.
                        registered = dds.register_subsystem(f"__vacuum_alarm_{uuid.uuid4()}", uuid.uuid4(), temporary=True)
                        remote = registered.add_remote_kv(
                            uuids.UUID_VACUUM_CONTROLLER,
                            subsystem.KVDescriptor(types.ByteTypeSpecifier(), b"state", True, True, False))
                        remote.on_new_data_received(self._on_state)
                    self._emit("connection", ready)
                elif kind != "state" or ready:
                    self._emit(kind, payload)
        except Exception as exc:
            self._emit("error", f"Vacuum DDS connection failed: {exc}")
        finally:
            if remove_listener is not None:
                remove_listener()
            if remote is not None:
                remote.on_new_data_received(None)
            if dds is not None:
                dds.close()


def format_measurement(value, unit: str) -> str:
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value):
        return f"N/A {unit}"
    return f"{value:.6g} {unit}"


class VacuumAlarmGUI:
    UI_UPDATE_MS = 100

    def __init__(self, root, *, host: str = "", port: int = ECS_PORT, timeout_s: float = 5.0):
        self._root = root
        self._queue: queue.Queue = queue.Queue()
        self._generation = 0
        self._subscription = None
        self._connected = False
        self._monitor = AlarmMonitor(timeout_s)
        self._tone = AlarmTone()
        self._test_until = 0.0
        self._closed = False
        self._host = tk.StringVar(master=root, value=host)
        self._port = tk.StringVar(master=root, value=str(port))
        self._connection = tk.StringVar(master=root, value="Monitoring stopped")
        self._status = tk.StringVar(master=root, value="Enter the process computer address and connect.")
        self._backend = tk.StringVar(master=root, value="No live vacuum data")
        self._mode = tk.StringVar(master=root, value="N/A")
        self._pressure = tk.StringVar(master=root, value="N/A mTorr")
        self._setpoint = tk.StringVar(master=root, value="N/A mTorr")
        self._flow = tk.StringVar(master=root, value="N/A SCCM")
        self._command = tk.StringVar(master=root, value="N/A SCCM")
        self._details = tk.StringVar(master=root, value="")
        self._audio_status = tk.StringVar(master=root, value="Audio quiet")
        self._build_ui()
        self._job = self._root.after(self.UI_UPDATE_MS, self._tick)

    def _build_ui(self) -> None:
        self._root.title("Vacuum Alarm Monitor")
        self._root.geometry("800x560")
        self._root.minsize(700, 500)
        self._root.protocol("WM_DELETE_WINDOW", self.close)
        outer = ttk.Frame(self._root, padding=16)
        outer.pack(fill=tk.BOTH, expand=True)
        outer.columnconfigure(1, weight=1)
        ttk.Label(outer, text="Vacuum alarm monitor", font=("Arial", 18, "bold")).grid(
            row=0, column=0, columnspan=5, sticky="w", pady=(0, 12))
        ttk.Label(outer, text="Process computer").grid(row=1, column=0, sticky="w", padx=(0, 8))
        ttk.Entry(outer, textvariable=self._host).grid(row=1, column=1, sticky="ew")
        ttk.Label(outer, text="DDS port").grid(row=1, column=2, padx=(12, 4))
        ttk.Entry(outer, textvariable=self._port, width=7).grid(row=1, column=3)
        buttons = ttk.Frame(outer)
        buttons.grid(row=2, column=0, columnspan=5, sticky="w", pady=10)
        ttk.Button(buttons, text="Connect", command=self.connect).pack(side=tk.LEFT)
        ttk.Button(buttons, text="Disconnect", command=self.disconnect).pack(side=tk.LEFT, padx=8)
        ttk.Button(buttons, text="Test tone (2 s)", command=self.test_tone).pack(side=tk.LEFT)
        ttk.Label(outer, textvariable=self._connection).grid(row=3, column=0, columnspan=5, sticky="w")
        self._status_label = ttk.Label(outer, textvariable=self._status, font=("Arial", 12, "bold"), wraplength=740)
        self._status_label.grid(row=4, column=0, columnspan=5, sticky="w", pady=(8, 4))
        ttk.Label(outer, textvariable=self._backend, font=("Arial", 11, "bold")).grid(
            row=5, column=0, columnspan=5, sticky="w")
        readings = ttk.LabelFrame(outer, text="Live controller readings", padding=12)
        readings.grid(row=6, column=0, columnspan=5, sticky="ew", pady=12)
        readings.columnconfigure(1, weight=1)
        for row, (label, variable) in enumerate((
            ("Chamber pressure", self._pressure), ("Pressure setpoint", self._setpoint),
            ("Measured flow", self._flow),
            ("Commanded flow", self._command), ("Control mode", self._mode),
        )):
            ttk.Label(readings, text=label).grid(row=row, column=0, sticky="w", padx=(0, 24), pady=3)
            ttk.Label(readings, textvariable=variable, font=("Arial", 12, "bold")).grid(row=row, column=1, sticky="e")
        ttk.Label(outer, textvariable=self._details, wraplength=740).grid(row=7, column=0, columnspan=5, sticky="w")
        ttk.Label(outer, textvariable=self._audio_status, wraplength=740).grid(
            row=8, column=0, columnspan=5, sticky="w", pady=(8, 0))
        ttk.Label(outer, text="Read-only display. Disconnect stops monitoring on this computer.").grid(
            row=9, column=0, columnspan=5, sticky="w", pady=(12, 0))

    def connect(self) -> None:
        host = self._host.get().strip()
        try:
            port = int(self._port.get())
            if not host or not 1 <= port <= 65535:
                raise ValueError
        except ValueError:
            self._status.set("Enter a process computer address and a DDS port from 1 to 65535.")
            return
        self.disconnect()
        self._monitor.start()
        self._connection.set(f"Connecting to {host}:{port}; watchdog armed")
        generation = self._generation
        self._subscription = AlarmSubscription(host, port, lambda kind, data: self._queue.put((generation, kind, data)))
        self._render()

    def disconnect(self) -> None:
        self._generation += 1
        if self._subscription is not None:
            self._subscription.close()
            self._subscription = None
        self._connected = False
        self._monitor.stop()
        self._test_until = 0.0
        self._tone.set_mode("off")
        self._connection.set("Monitoring stopped — watchdog disarmed")
        self._render()

    def test_tone(self) -> None:
        self._test_until = time.monotonic() + 2.0
        self._render()

    def _tick(self) -> None:
        if self._closed:
            return
        while True:
            try:
                generation, kind, payload = self._queue.get_nowait()
            except queue.Empty:
                break
            if generation != self._generation:
                continue
            if kind == "connection":
                was_connected, self._connected = self._connected, bool(payload)
                self._connection.set("DDS connected; monitoring control heartbeat" if payload else "DDS disconnected; watchdog armed")
                if not payload and was_connected:
                    self._monitor.disconnect()
            elif kind == "state" and self._connected:
                self._monitor.observe(payload)
            elif kind == "error":
                self._monitor.invalidate(str(payload))
        self._render()
        self._job = self._root.after(self.UI_UPDATE_MS, self._tick)

    def _render(self) -> None:
        snapshot = self._monitor.snapshot()
        self._status.set(snapshot.reason)
        self._status_label.configure(foreground="#b00020" if snapshot.alarm_active else "")
        state = snapshot.state or {}
        control = state.get("control", {})
        self._backend.set(
            "SIMULATION · simulated pressure and flow" if state.get("backend") == "simulation"
            else "HARDWARE · device pressure and flow" if state else "No live vacuum data")
        self._pressure.set(format_measurement(control.get("pressure_mtorr"), "mTorr"))
        self._setpoint.set(format_measurement(control.get("setpoint_mtorr"), "mTorr"))
        self._flow.set(format_measurement(control.get("flow_sccm"), "SCCM"))
        self._command.set(format_measurement(control.get("command_sccm"), "SCCM"))
        self._mode.set(str(control.get("mode", "N/A")))
        details = list(dict.fromkeys(control.get("faults", []) + control.get("alarms", [])))
        if control.get("shutdown_requested"):
            details.insert(0, "Safe source shutdown requested")
        if control.get("low_pressure_bypass") is True:
            details.insert(0, "Building pressure — low-pressure warning temporarily bypassed until the low-pressure boundary is reached")
        self._details.set("\n".join(details))
        testing = time.monotonic() < self._test_until
        audio_mode = alarm_audio_mode(snapshot, test=testing)
        self._tone.set_mode(audio_mode)
        self._audio_status.set(self._tone.error or (
            "Audio test active" if testing else "ALARM AUDIO ACTIVE" if audio_mode == "alarm"
            else "PRESSURE BUILD-UP BEEP" if audio_mode == "startup"
            else "Audio quiet — pressure regulation disabled" if snapshot.regulation_enabled is False
            else "Audio quiet"))

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._root.after_cancel(self._job)
        self.disconnect()
        self._tone.close()
        self._root.destroy()


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="", help="Process computer IP/name; press Connect to start monitoring")
    parser.add_argument("--port", type=int, default=ECS_PORT, help="DDS server port (default 11750)")
    parser.add_argument("--timeout", type=float, default=5.0, help="Controller heartbeat timeout in seconds")
    args = parser.parse_args(argv)
    root = tk.Tk()
    VacuumAlarmGUI(root, host=args.host, port=args.port, timeout_s=args.timeout)
    root.mainloop()


if __name__ == "__main__":
    main()
