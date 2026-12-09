"""Run explicit simulation backends without changing Windows services."""
from __future__ import annotations

import argparse
import contextlib
import json
import multiprocessing
import os
from pathlib import Path
import pickle
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid


PORTS = (11750, 11751, 11760, 11761)


def check_ports_available(ports=PORTS):
    """Refuse to attach simulation clients to somebody else's local services."""
    with contextlib.ExitStack() as stack:
        for port in ports:
            listener = stack.enter_context(socket.socket(socket.AF_INET, socket.SOCK_STREAM))
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            try:
                listener.bind(("127.0.0.1", port))
            except OSError as exc:
                raise RuntimeError(f"Cannot reserve local port {port}: {exc}. Simulation requires free local ports and permission to bind them.") from exc


def configure_environment(data_root):
    root = Path(data_root).resolve()
    os.environ.update({
        "EUVL_PATH": str(root), "ECS_HOST": "127.0.0.1", "ECS_PORT": "11750",
        "ECS_LOG_PORT": "11751", "IPI_ECS_LOG_DIR": str(root / "logs" / "journal"),
        "ECS_LOG_DIR": str(root / "logs" / "journal"),
        "EUV_ACQUISITION_HOST": "127.0.0.1",
        "EUV_ACQUISITION_CONTROL_PORT": "11760", "EUV_ACQUISITION_ARTIFACT_PORT": "11761",
    })
    # Only the shared stage client module is imported; the separately packaged
    # physical stage service pins Python 3.13 and is never started here.
    stage_source = Path(__file__).resolve().parents[2] / "sample-stage-ctl" / "src"
    if stage_source.is_dir() and str(stage_source) not in sys.path:
        sys.path.insert(0, str(stage_source))


def verify_simulation_configuration():
    """Validate explicit lifecycle wiring without constructing device providers."""
    from chamber_ctl.backends import Backend
    from chamber_ctl.subsystems.lifecycle_manager import get_subsystem_targets

    targets = get_subsystem_targets(backend=Backend.SIMULATION)
    if not targets:
        raise RuntimeError("Simulation lifecycle has no subsystem targets.")
    for subsystem_uuid, target in targets.items():
        if not isinstance(subsystem_uuid, uuid.UUID) or not callable(target):
            raise RuntimeError("Simulation lifecycle contains an invalid subsystem target.")
        # Windows multiprocessing uses spawn. Validate the same callables the
        # lifecycle will launch, while leaving their constructors unexecuted.
        pickle.dumps(target)


def verify_existing_services():
    """Negotiate resources and refuse to collide with a live chamber session."""
    from ipi_ecs.dds.client import DDSClient
    from ipi_ecs.dds.subsystem import SubsystemStatus
    from chamber_ctl.subsystems import uuids

    with socket.create_connection(("127.0.0.1", 11751), timeout=3):
        pass
    client = DDSClient(uuid.uuid4(), ip="127.0.0.1")
    ready = threading.Event()
    registered = threading.Event()
    failures = []
    try:
        client.when_ready().then(ready.set)
        if not ready.wait(8):
            raise RuntimeError("Local DDS service did not become ready. Start the registered DDS service first.")
        handle = client.register_subsystem("__simulation_preflight", uuid.uuid4(), temporary=True)
        handle.register_resources().then(lambda *_args: registered.set()).catch(
            lambda **error: (failures.append(error), registered.set()))
        if not registered.wait(8) or failures:
            raise RuntimeError(f"DDS resource protocol is unavailable; restart DDS with the updated ipi-ecs code. {failures}")
        # The directory is periodically published independently of registration.
        time.sleep(1)
        known = {value for name, value in vars(uuids).items() if name.startswith("UUID_")}
        collisions = [remote.get_info().get_name() for remote, state in handle.get_all()
                      if remote.get_info().get_uuid() in known and state.get_status() == SubsystemStatus.STATE_ALIVE]
        if collisions:
            raise RuntimeError("Chamber subsystems are already running: " + ", ".join(collisions))
    finally:
        client.close()


class _StopFlag:
    def __init__(self, event): self.event = event
    def run(self): return not self.event.is_set()


def _run_capture(stop, root):
    from euv_acquisition.simulator_dds import DdsLaserTimingAdapter
    from chamber_ctl.subsystems.uuids import UUID_LASER_CONTROLLER

    adapter = DdsLaserTimingAdapter(UUID_LASER_CONTROLLER, host="127.0.0.1")
    adapter.start()
    try:
        _serve_capture(stop, root, adapter)
    finally:
        adapter.close()


def _serve_capture(stop, root, adapter):
    from euv_acquisition.service import AcquisitionServer, ServiceConfig
    from euv_acquisition.session import CaptureEngine, RotationConfig, SpoolRepository
    from euv_acquisition.snapshot import SnapshotStore
    from euv_acquisition.simulator_controls import SimulatorFaultControls
    from euv_acquisition.sources.simulated import SimulatedPulseConfig, SimulatedPulseSource
    from chamber_ctl.backends import SIMULATED_CAPTURE_SOURCE
    controls = SimulatorFaultControls(
        upstream_triggers_enabled=adapter.trigger_enabled,
        upstream_euv_transmitting=adapter.euv_transmitting,
        upstream_trigger_rate_hz=adapter.trigger_rate_hz,
    )
    source = SimulatedPulseSource(
        pulse_config=SimulatedPulseConfig(seed=1), trigger_enabled=controls.trigger_enabled,
        euv_transmitting=controls.euv_transmitting, trigger_rate_hz=controls.trigger_rate_hz,
    )
    spool = root / "spool"
    engine = CaptureEngine(
        source, SnapshotStore(spool), SpoolRepository(spool),
        source_kind=SIMULATED_CAPTURE_SOURCE.source_kind, source_id=SIMULATED_CAPTURE_SOURCE.source_id,
        rotation=RotationConfig(),
    )
    server = AcquisitionServer(
        engine, ServiceConfig(host="127.0.0.1", control_port=11760, artifact_port=11761),
        simulator_controls=controls,
    )
    try:
        server.start()
        stop.wait()
    finally:
        server.close()


def _run_component(name, stop, data_root):
    configure_environment(data_root)
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    root = Path(data_root)
    with (root / "logs" / f"{name}.log").open("a", encoding="utf-8", buffering=1) as log:
        with contextlib.redirect_stdout(log), contextlib.redirect_stderr(log):
            print(f"Starting {name}, PID {os.getpid()}", flush=True)
            if name == "logger":
                from ipi_ecs.logging.logger_server import run_logger_server
                run_logger_server(("127.0.0.1", 11751), root / "logs" / "journal", stop_flag=_StopFlag(stop))
            elif name == "dds":
                from ipi_ecs.dds.server import get_server
                server = get_server("127.0.0.1", 11750)
                try:
                    server.start()
                    while not stop.wait(0.2):
                        if not server.ok():
                            raise RuntimeError("Local DDS server stopped unexpectedly.")
                finally:
                    server.close()
            elif name == "capture":
                _run_capture(stop, root)
            elif name == "lifecycle":
                from chamber_ctl.backends import Backend
                from chamber_ctl.subsystems.lifecycle_manager import main
                main(stop, backend=Backend.SIMULATION)
            elif name == "gui":
                import tkinter as tk
                from chamber_ctl.gui.central import CentralGUI
                window = tk.Tk()
                gui = CentralGUI(window)
                window.title("Chamber Control - Local Simulation")

                def check_stop():
                    if stop.is_set():
                        gui.on_close()
                    else:
                        window.after(200, check_stop)

                window.after(200, check_stop)
                window.mainloop()
            else:
                raise ValueError(f"Unknown simulation component: {name}")


class Simulation:
    def __init__(self, data_root):
        self.root = Path(data_root).resolve()
        self.children = []
        self.context = multiprocessing.get_context("spawn")

    def start(self, name, ports=()):
        stop = self.context.Event()
        process = self.context.Process(target=_run_component, args=(name, stop, str(self.root)), name=f"sim-{name}")
        process.start()
        self.children.append((name, process, stop))
        deadline = time.monotonic() + 15
        for port in ports:
            while True:
                if not process.is_alive():
                    raise RuntimeError(f"{name} exited with {process.exitcode}; see {self.root / 'logs' / (name + '.log')}")
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                        break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"{name} did not listen on port {port}.")
                    time.sleep(0.1)
        return process

    def check(self):
        for name, process, _stop in self.children:
            if name != "gui" and not process.is_alive():
                raise RuntimeError(f"Simulation component {name} exited with {process.exitcode}.")

    def close(self):
        # Keep acquisition, DDS, and logging alive while device cleanup drains.
        for name, process, stop in reversed(self.children):
            stop.set()
            process.join(timeout=3 if name == "gui" else 30)
            if process.is_alive():
                print(f"{name} did not exit within the shutdown deadline; terminating its simulation process tree.", flush=True)
                if os.name == "nt":
                    subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT, check=False)
                else:
                    process.terminate()
                process.join(timeout=5)
            process.close()
        self.children.clear()


def main(argv=None):
    parser = argparse.ArgumentParser(description="Run local simulation backends using the registered DDS and logger services.")
    parser.add_argument("--data-root", type=Path, default=Path(__file__).resolve().parents[3] / "simulation-data")
    parser.add_argument("--headless", action="store_true", help="Run until Ctrl+C without the central GUI.")
    parser.add_argument("--smoke-test", action="store_true", help="Check source ownership, simulated vacuum controls, and two timed exposures, then stop the simulation processes.")
    parser.add_argument("--check", action="store_true", help="Check simulation wiring, imports, and port availability without constructing device providers or starting services.")
    parser.add_argument("--isolated-services", action="store_true", help="Start private DDS/logger processes instead of reusing the running Windows services; all four ports must be free.")
    args = parser.parse_args(argv)
    configure_environment(args.data_root)
    verify_simulation_configuration()
    check_ports_available(PORTS if args.isolated_services else (11760, 11761))
    if not args.isolated_services:
        verify_existing_services()
    if args.check:
        print(f"Simulation checks passed. Data root: {args.data_root.resolve()}")
        return 0

    from chamber_ctl.simulation_setup import prepare_simulation
    from chamber_ctl.simulation_probe import connect_and_prepare
    import portalocker

    setup = prepare_simulation(args.data_root)
    (setup.data_root / "logs").mkdir(exist_ok=True)
    probe = None
    runtime = Simulation(setup.data_root)
    with portalocker.Lock(str(setup.data_root / ".simulation.lock"), timeout=0):
        try:
            if args.isolated_services:
                runtime.start("logger", (11751,))
                runtime.start("dds", (11750,))
            runtime.start("capture", (11760, 11761))
            runtime.start("lifecycle")
            probe = connect_and_prepare(setup)
            print(f"Simulation ready. Data: {setup.data_path}\nLogs: {setup.data_root / 'logs'}", flush=True)
            if args.smoke_test:
                report = probe.smoke_test()
                (setup.data_root / "smoke-result.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
                print(json.dumps(report, indent=2), flush=True)
            else:
                gui = None if args.headless else runtime.start("gui")
                print("Close the GUI or press Ctrl+C here to stop the complete simulation.", flush=True)
                while gui is None or gui.is_alive():
                    runtime.check()
                    time.sleep(0.25)
                if gui.exitcode != 0:
                    raise RuntimeError(f"Simulation GUI exited with {gui.exitcode}; see {setup.data_root / 'logs' / 'gui.log'}")
        except KeyboardInterrupt:
            print("Stopping simulation...", flush=True)
        finally:
            try:
                if probe is not None:
                    probe.close()
            finally:
                runtime.close()
    print("Simulation stopped.", flush=True)
    return 0


if __name__ == "__main__":
    multiprocessing.freeze_support()
    raise SystemExit(main())
