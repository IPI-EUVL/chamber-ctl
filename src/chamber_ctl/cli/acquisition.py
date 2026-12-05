from __future__ import annotations

import argparse
import json
import threading
import time
import uuid

from ipi_ecs.dds import client, subsystem as dds_subsystem, types
from ipi_ecs.dds.resource_session import ResourceSession

from chamber_ctl import ECS_IP
from chamber_ctl.subsystems import uuids


def add_parser(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser("acquisition", help="Operate EUV acquisition safety controls.")
    commands = parser.add_subparsers(dest="acquisition_command", required=True)

    resume = commands.add_parser("resume-interlock", help="Authorize motion recovery after stable pulse recovery.")
    resume.add_argument("--timeout-seconds", type=float, default=15.0)
    resume.set_defaults(func=main)

    recover = commands.add_parser("recover-orphan", help="Import, reconcile, and release an orphaned capture session.")
    recover.add_argument("--confirm", action="store_true", help="Required acknowledgement before artifacts can be imported and released.")
    recover.add_argument("--timeout-seconds", type=float, default=120.0)
    recover.set_defaults(func=main)

    test_start = commands.add_parser("test-start", help="Run continuous diagnostics in the foreground; Ctrl+C stops and releases control.")
    test_start.add_argument("--timeout-seconds", type=float, default=45.0)
    test_start.set_defaults(func=main)

    one_shot = commands.add_parser("test-one-shot", help="Capture and publish one diagnostic pulse window.")
    one_shot.add_argument("--timeout-seconds", type=float, default=75.0)
    one_shot.set_defaults(func=main)

    test_flush = commands.add_parser("test-flush", help="Publish the current continuous diagnostic window.")
    test_flush.add_argument("--timeout-seconds", type=float, default=15.0)
    test_flush.set_defaults(func=main)

    test_stop = commands.add_parser("test-stop", help="Stop continuous diagnostic acquisition and clean its artifacts.")
    test_stop.add_argument("--timeout-seconds", type=float, default=30.0)
    test_stop.set_defaults(func=main)

    simulator_set = commands.add_parser("simulator-set", help="Set a remote acquisition simulator input.")
    simulator_set.add_argument("name", choices=("laser_enabled", "chopper_enabled", "pll_locked"))
    simulator_set.add_argument("state", choices=("on", "off"))
    simulator_set.add_argument("--timeout-seconds", type=float, default=15.0)
    simulator_set.set_defaults(func=main)

    simulator_restore = commands.add_parser("simulator-restore", help="Restore all remote acquisition simulator inputs.")
    simulator_restore.add_argument("--timeout-seconds", type=float, default=15.0)
    simulator_restore.set_defaults(func=main)


def _wait_event_result(event_handle, timeout_seconds: float) -> str:
    deadline = time.monotonic() + timeout_seconds
    while event_handle.is_in_progress() and time.monotonic() < deadline:
        time.sleep(0.1)
    if event_handle.is_in_progress():
        event_handle.cancel(b"Acquisition CLI command timed out.")
        raise TimeoutError("Timed out waiting for the acquisition subsystem.")
    state = event_handle.get_state(uuids.UUID_EUV_ACQUISITION_CONTROLLER)
    result = event_handle.get_result(uuids.UUID_EUV_ACQUISITION_CONTROLLER)
    message = bytes(result or b"").decode("utf-8", errors="replace")
    if state != client.EVENT_OK:
        raise RuntimeError(message or "Acquisition control request failed.")
    return message or "Acquisition control request completed."


def _call_acquisition_event(event_name: bytes, payload: bytes, timeout_seconds: float) -> str:
    if timeout_seconds <= 0:
        raise ValueError("timeout must be positive.")
    configured = threading.Event()
    provider = []
    sessions = []
    stop_provider = []
    start_accepted = threading.Event()
    capture_observed = threading.Event()
    capture_finished = threading.Event()
    terminal_status = []
    dds_client = client.DDSClient(uuid.uuid4(), ip=ECS_IP)

    def on_status(value) -> None:
        # An initial idle subscription value is not evidence that the capture
        # just requested has finished. Observe its diagnostic state first.
        if not start_accepted.is_set():
            return
        try:
            status = json.loads(bytes(value))
        except (ValueError, TypeError, UnicodeError):
            return
        if not isinstance(status, dict):
            return
        state = status.get("state")
        if isinstance(state, str) and state.startswith("diagnostic_"):
            capture_observed.set()
        if capture_observed.is_set() and state in {"idle", "recovery_required", "diagnostic_error"}:
            terminal_status.append(status)
            capture_finished.set()

    def on_ready() -> None:
        handle = dds_client.register_subsystem(f"__acquisition_cli_{uuid.uuid4()}", uuid.uuid4(), temporary=True)
        provider.append(handle.add_event_provider(event_name))
        stop_provider.append(handle.add_event_provider(b"acquisition_test_stop"))
        mode = b"activity" if event_name in {b"acquisition_test_start", b"acquisition_test_one_shot"} else b"operator"
        sessions.append(ResourceSession(
            handle, [(uuids.UUID_EUV_ACQUISITION_CONTROLLER, b"control")],
            mode=mode, purpose=f"Acquisition CLI {event_name.decode('utf-8')}",
        ))
        if event_name == b"acquisition_test_start":
            status = handle.add_remote_kv(
                uuids.UUID_EUV_ACQUISITION_CONTROLLER,
                dds_subsystem.KVDescriptor(types.ByteTypeSpecifier(), b"acquisition_status", True, True, False),
            )
            status.on_new_data_received(on_status)
        configured.set()

    dds_client.when_ready().then(on_ready)
    try:
        if not configured.wait(timeout=min(timeout_seconds, 10.0)):
            raise TimeoutError("Timed out connecting to the acquisition subsystem.")
        session = sessions[0]
        event_handle = session.call(provider[0], payload, target=[uuids.UUID_EUV_ACQUISITION_CONTROLLER])
        if event_handle is None:
            raise RuntimeError("Failed to send the acquisition control request.")
        message = _wait_event_result(event_handle, timeout_seconds)
        if event_name == b"acquisition_test_start":
            start_accepted.set()
            print(message, flush=True)
            print("Diagnostic control is held by this process. Press Ctrl+C to stop and release it.", flush=True)
            try:
                while session.is_active() and dds_client.ok() and not capture_finished.is_set():
                    time.sleep(0.2)
            except KeyboardInterrupt:
                return _wait_event_result(
                    session.call(stop_provider[0], b"", target=[uuids.UUID_EUV_ACQUISITION_CONTROLLER]),
                    max(30.0, timeout_seconds),
                )
            if capture_finished.is_set():
                status = terminal_status[-1]
                if status.get("diagnostic_error"):
                    raise RuntimeError(str(status["diagnostic_error"]))
                return "Diagnostic capture stopped; control released."
            raise RuntimeError("Diagnostic control was lost; the provider is reconciling the capture.")
        return message
    finally:
        for session in sessions:
            released = threading.Event()
            session.close().then(lambda *_args: released.set()).catch(lambda *_args, **_kwargs: released.set())
            released.wait(timeout=min(timeout_seconds, 30.0))
        dds_client.close()


def main(args: argparse.Namespace) -> int:
    if args.acquisition_command == "resume-interlock":
        print(_call_acquisition_event(b"resume_acquisition_interlock", bytes(), args.timeout_seconds))
        return 0
    if args.acquisition_command == "recover-orphan":
        if not args.confirm:
            raise ValueError("recover-orphan requires --confirm.")
        print(_call_acquisition_event(b"recover_orphaned_capture_session", b"confirm", args.timeout_seconds))
        return 0
    diagnostic_events = {
        "test-start": b"acquisition_test_start",
        "test-one-shot": b"acquisition_test_one_shot",
        "test-flush": b"acquisition_test_flush",
        "test-stop": b"acquisition_test_stop",
    }
    if args.acquisition_command in diagnostic_events:
        print(_call_acquisition_event(diagnostic_events[args.acquisition_command], bytes(), args.timeout_seconds))
        return 0
    if args.acquisition_command == "simulator-set":
        payload = json.dumps(
            {"name": args.name, "enabled": args.state == "on"},
            separators=(",", ":"),
        ).encode("utf-8")
        print(_call_acquisition_event(b"set_acquisition_simulator_control", payload, args.timeout_seconds))
        return 0
    if args.acquisition_command == "simulator-restore":
        print(_call_acquisition_event(b"restore_acquisition_simulator_controls", bytes(), args.timeout_seconds))
        return 0
    raise ValueError(f"Unknown acquisition command {args.acquisition_command!r}.")
