"""Bounded checks for the local simulator supervisor; never a hardware launcher."""
from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import threading
import time
import uuid

import h5py
import segment_bytes

from euv_acquisition.service import AcquisitionClient
from ipi_ecs.dds import client, subsystem as dds_subsystem
from ipi_ecs.dds.resource_session import ResourceSession
from ipi_ecs.dds.magics import OP_OK
from ipi_ecs.dds.resources import CLAIM_RELEASED, RESOURCE_READY
from ipi_ecs.subsystems.experiment_controller import ExperimentReader, encode_prepare_run_tags

from chamber_ctl.backends import SIMULATED_CAPTURE_SOURCE
from chamber_ctl.simulation_setup import SimulationSetup
from chamber_ctl.subsystems import uuids
from chamber_ctl.subsystems.vacuum_provider import convert_flow_units
from chamber_ctl.subsystems.vacuum_sim import REFERENCE_FLOW_SCCM


CONTROL_PROVIDERS = (
    uuids.UUID_LASER_CONTROLLER,
    uuids.UUID_TARGET_CONTROLLER,
    uuids.UUID_SAMPLE_MOTION_CONTROLLER,
    uuids.UUID_EUV_ACQUISITION_CONTROLLER,
    uuids.UUID_VACUUM_CONTROLLER,
    uuids.UUID_SOURCE_CONTROLLER,
)
PARTICIPANTS = CONTROL_PROVIDERS + (
    uuids.UUID_EXPOSURE_CONTROLLER,
    uuids.UUID_EXPERIMENT_QUEUE_CONTROLLER,
    uuids.UUID_EXPOSURE_BATCH_CONTROLLER,
    uuids.UUID_DEVELOPMENT_METRICS_CONTROLLER,
)


def _await(operation, timeout: float, label: str):
    if operation is None:
        raise RuntimeError(f"{label}: operation was not sent")
    completed = threading.Event()
    result, failure = [], []

    def success(*args, **kwargs):
        result.append(args[0] if args else kwargs)
        completed.set()

    def failed(*args, **kwargs):
        reason = kwargs.get("reason", args[-1] if args else "operation failed")
        failure.append(reason.decode("utf-8", errors="replace") if isinstance(reason, bytes) else str(reason))
        completed.set()

    operation.then(success).catch(failed)
    if not completed.wait(max(0.0, timeout)):
        raise TimeoutError(f"{label} timed out")
    if failure:
        raise RuntimeError(f"{label}: {failure[0]}")
    return result[0]


def _remaining(deadline: float, label: str, *, cap: float = 5.0) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError(f"{label} timed out")
    return min(cap, remaining)


def _assert_isolated(setup: SimulationSetup) -> None:
    if setup.source_key != SIMULATED_CAPTURE_SOURCE:
        raise ValueError("The probe requires the exact analytic simulated source identity.")
    if not os.environ.get("EUVL_PATH") or Path(os.environ["EUVL_PATH"]).resolve() != setup.data_root:
        raise ValueError("EUVL_PATH must explicitly point to this isolated simulation root.")
    for key in ("ECS_HOST", "EUV_ACQUISITION_HOST"):
        if os.environ.get(key, "127.0.0.1") not in {"127.0.0.1", "localhost"}:
            raise ValueError(f"{key} must route only to loopback for simulation checks.")
    if os.environ.get("ECS_PORT", "11750") != "11750":
        raise ValueError("This simulation probe uses DDS loopback port 11750.")


def _assert_source_identity(status: dict) -> None:
    if (status.get("source_kind"), status.get("source_id")) != (
        SIMULATED_CAPTURE_SOURCE.source_kind, SIMULATED_CAPTURE_SOURCE.source_id,
    ):
        raise RuntimeError("Acquisition service is not the expected analytic simulator; no managed test command was sent.")
    capabilities = status.get("capabilities")
    if not isinstance(capabilities, dict) or capabilities.get("simulator_controls") is not True:
        raise RuntimeError("Acquisition service does not advertise simulator fault controls.")


def _verify_capture_service(deadline: float) -> dict:
    """Read identity before asking the lifecycle manager to launch providers."""
    control = int(os.environ.get("EUV_ACQUISITION_CONTROL_PORT", "11760"))
    artifact = int(os.environ.get("EUV_ACQUISITION_ARTIFACT_PORT", "11761"))
    last_error = None
    while True:
        capture = AcquisitionClient(
            ("127.0.0.1", control), ("127.0.0.1", artifact),
            timeout_seconds=_remaining(deadline, "simulator service readiness", cap=2.0),
        )
        try:
            capture.connect()
            status = capture.command("status")
        except (ConnectionError, OSError, TimeoutError) as exc:
            last_error = exc
        else:
            _assert_source_identity(status)
            if status.get("capture_active") or status.get("session") is not None:
                raise RuntimeError("Simulator already has an active or retained session; explicit recovery is required.")
            return status
        finally:
            capture.close()
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Simulator service did not become ready: {last_error}")
        time.sleep(0.1)


def _connect_client(deadline: float, name: str):
    connection = client.DDSClient(uuid.uuid4(), ip="127.0.0.1", port=11750)
    try:
        _await(connection.when_ready(), _remaining(deadline, "DDS connection", cap=15.0), "DDS connection")
        handle = connection.register_subsystem(name, uuid.uuid4(), temporary=True)
        return connection, handle
    except BaseException:
        connection.close()
        raise


class SimulationProbe:
    def __init__(self, setup: SimulationSetup, connection, handle):
        self.setup = setup
        self._client, self._handle = connection, handle
        self._resources = {}
        self._events = {}
        self._closed = False
        self._automation_scope = False
        self._warm_source_session = None

    def _event(self, name: bytes, payload: bytes, target: uuid.UUID, deadline: float):
        if name not in self._events:
            self._events[name] = self._handle.add_event_provider(name)
        provider = self._events[name]
        operation = provider.call(payload, target=[target])
        return self._finish_event(operation, name, target, deadline)

    def _protected_event(self, session, name: bytes, payload: bytes, target: uuid.UUID, deadline: float):
        if name not in self._events:
            self._events[name] = self._handle.add_event_provider(name)
        operation = session.call(self._events[name], payload, target=[target])
        return self._finish_event(operation, name, target, deadline)

    @staticmethod
    def _finish_event(operation, name: bytes, target: uuid.UUID, deadline: float):
        if operation is None:
            raise RuntimeError(f"{name.decode()}: command was not sent")
        while operation.is_in_progress():
            if time.monotonic() >= deadline:
                operation.abort()
                raise TimeoutError(f"{name.decode()} timed out; last result: {operation.get_result(target)!r}")
            time.sleep(0.05)
        if operation.get_state(target) != client.EVENT_OK:
            raise RuntimeError(f"{name.decode()} rejected: {operation.get_result(target)!r}")
        return operation.get_result(target)

    def _get(self, target: uuid.UUID, key: bytes, deadline: float):
        return _await(self._handle.get_kv(target, key), _remaining(deadline, key.decode()), key.decode())

    def _assert_no_managed_participants(self) -> None:
        collisions = [
            handle.get_info().get_name() for handle, state in self._handle.get_all()
            if handle.get_info().get_uuid() in PARTICIPANTS
            and state.get_status() == dds_subsystem.SubsystemStatus.STATE_ALIVE
        ]
        if collisions:
            raise RuntimeError("Managed chamber subsystems are already running: " + ", ".join(collisions))

    def _wait_participants(self, expected, deadline: float) -> None:
        while True:
            visible = {
                handle.get_info().get_uuid() for handle, state in self._handle.get_all()
                if state.get_status() == dds_subsystem.SubsystemStatus.STATE_ALIVE
            }
            missing = set(expected) - visible
            if not missing:
                return
            _remaining(deadline, f"participant registration ({', '.join(map(str, missing))})")
            time.sleep(0.1)

    def _wait_resources_idle(self, deadline: float) -> None:
        last = ""
        while True:
            ready = True
            for provider in CONTROL_PROVIDERS:
                try:
                    if provider not in self._resources:
                        self._resources[provider] = _await(
                            self._handle.get_resource(provider, b"control"),
                            _remaining(deadline, f"{provider} control discovery", cap=3.0),
                            f"{provider} control discovery",
                        )
                    status = _await(self._resources[provider].get_status(),
                                    _remaining(deadline, f"{provider} control readiness", cap=3.0),
                                    f"{provider} control readiness")
                    occupied = [claim for claim in status.get_claims() if claim.get_state() != CLAIM_RELEASED]
                    retained = {
                        uuids.UUID_SOURCE_CONTROLLER: uuids.UUID_EXPOSURE_CONTROLLER,
                        uuids.UUID_LASER_CONTROLLER: uuids.UUID_SOURCE_CONTROLLER,
                        uuids.UUID_TARGET_CONTROLLER: uuids.UUID_SOURCE_CONTROLLER,
                    } if self._automation_scope else {}
                    claims_ok = (len(occupied) == 1 and occupied[0].get_requester_uuid() == retained[provider]
                                 and occupied[0].get_state() == b"active") if provider in retained else not occupied
                    if status.get_state() != RESOURCE_READY or not claims_ok:
                        ready = False
                        last = f"{provider}: {status.get_state()!r}, {len(occupied)} claim(s), {status.get_reason()!r}"
                except (RuntimeError, TimeoutError) as exc:
                    ready = False
                    last = f"{provider}: {exc}"
            if ready:
                return
            _remaining(deadline, f"idle resource cleanup ({last})")
            time.sleep(0.1)

    def _assert_acquisition(self, deadline: float) -> dict:
        while True:
            payload = self._get(uuids.UUID_EUV_ACQUISITION_CONTROLLER, b"acquisition_status", deadline)
            status = json.loads(payload) if payload else {}
            if status.get("source_kind") is not None and status.get("source_id") is not None:
                break
            _remaining(deadline, "acquisition identity publication")
            time.sleep(0.1)
        _assert_source_identity(status)
        if (status.get("configured_source_kind"), status.get("configured_source_id")) != (
            self.setup.source_key.source_kind, self.setup.source_key.source_id,
        ):
            raise RuntimeError("The acquisition controller is configured for a different source.")
        return status

    def _wait_acquisition_idle(self, run_id: uuid.UUID, deadline: float) -> dict:
        # Ownership cleanup and status publication use separate workers. The
        # cached KV may still describe finalization after cleanup acknowledged.
        # Match the completed run so an older idle publication cannot pass.
        while True:
            status = self._assert_acquisition(deadline)
            state = status.get("state")
            if state == "idle" and status.get("last_run_id") == str(run_id):
                return status
            if state not in ("idle", "running", "finalizing"):
                detail = status.get("finalization_detail") or status.get("diagnostic_error")
                raise RuntimeError(f"Acquisition did not return idle: {state}; {detail or 'no further detail'}")
            _remaining(deadline, f"acquisition idle after run {run_id} "
                       f"(state {state}, last run {status.get('last_run_id')})")
            time.sleep(0.1)

    def _apply_settings(self, deadline: float) -> None:
        settings = self.setup.settings.get_dict()
        # Reset the mutually exclusive targets before applying a persisted choice.
        updates = [("target_time", 0.0), ("target_dose", 0.0)] + list(settings.items())
        for name, value in updates:
            payload = segment_bytes.encode([name.encode(), str(value).encode()])
            _await(self._handle.set_kv(uuids.UUID_EXPOSURE_CONTROLLER, b"settings", payload),
                   _remaining(deadline, f"setting {name}"), f"setting {name}")
        actual = json.loads(self._get(uuids.UUID_EXPOSURE_CONTROLLER, b"settings", deadline))
        if any(actual.get(key) != value for key, value in settings.items()):
            raise RuntimeError("Exposure settings did not round-trip through DDS.")

    def _check_claim_policy(self, deadline: float) -> dict:
        other, other_handle = _connect_client(deadline, "__simulation_competing_operator")
        identity = [(uuids.UUID_EUV_ACQUISITION_CONTROLLER, b"control")]
        activity = ResourceSession(self._handle, identity, mode=b"activity", purpose="Simulation arbitration check")
        operator = ResourceSession(other_handle, identity, mode=b"operator", purpose="Simulation operator coexistence")
        competitor = ResourceSession(other_handle, identity, mode=b"activity", purpose="Expected conflicting simulation activity")
        try:
            _await(activity.acquire(), _remaining(deadline, "first activity"), "first activity")
            _await(operator.acquire(), _remaining(deadline, "operator coexistence"), "operator coexistence")
            if not activity.is_active() or not operator.is_active():
                raise RuntimeError("The activity and operator were not both active after admission.")
            try:
                _await(competitor.acquire(), _remaining(deadline, "conflicting activity"), "conflicting activity")
            except TimeoutError:
                raise
            except RuntimeError as exc:
                rejection = str(exc)
                if rejection != "conflicting activity: Resource is claimed or cleanup is still pending.":
                    raise RuntimeError(f"Competing activity failed for an unexpected reason: {rejection}") from exc
            else:
                raise RuntimeError("Two activities were admitted for one acquisition resource.")
            _await(operator.release(b"Simulation operator check ended"),
                   _remaining(deadline, "operator release"), "operator release")
            if not activity.is_active():
                raise RuntimeError("Operator release revoked the independent activity.")
            return {"activity_conflict_rejected": True, "operator_coexists": True, "rejection": rejection}
        finally:
            cleanup_errors = []
            cleanup_deadline = max(deadline, time.monotonic() + 10.0)
            try:
                for session in (competitor, operator, activity):
                    try:
                        _await(session.close(), _remaining(cleanup_deadline, "claim check cleanup"), "claim check cleanup")
                    except (RuntimeError, TimeoutError) as exc:
                        cleanup_errors.append(str(exc))
            finally:
                other.close()
            if cleanup_errors:
                raise RuntimeError("Ownership check cleanup remains unconfirmed: " + "; ".join(cleanup_errors))

    def _wait_run_finalized(self, run_id: uuid.UUID, deadline: float) -> None:
        while True:
            try:
                payload = self._get(uuids.UUID_EXPOSURE_CONTROLLER, b"run_finalized", deadline)
            except RuntimeError as exc:
                if str(exc) != "run_finalized: Value has not been set yet!":
                    raise
                # A fresh exposure controller has no terminal result to publish
                # until its first run finishes; this is a normal pending state.
                payload = b""
            fields = segment_bytes.decode(payload) if payload else []
            if len(fields) == 3 and fields[0] == run_id.bytes:
                if fields[1] != b"STOPPED":
                    raise RuntimeError(f"Simulation exposure ended {fields[1]!r}: {fields[2]!r}")
                return
            _remaining(deadline, "timed exposure finalization")
            time.sleep(0.1)

    def smoke_test(self, timeout: float = 150.0) -> dict:
        """Exercise arbitration, source permission, and a two-run warm batch."""
        _assert_isolated(self.setup)
        if self.setup.settings.get_target_time() <= 0.1 or self.setup.settings.get_target_dose() > 0.1:
            raise ValueError("The automated smoke check requires a timed exposure setting.")
        deadline = time.monotonic() + timeout
        self._assert_acquisition(deadline)
        policy = self._check_claim_policy(deadline)
        self._wait_resources_idle(deadline)
        vacuum = self._smoke_vacuum(deadline)
        source_control = self._smoke_source(deadline)
        runs = []
        try:
            self._begin_batch_scope(deadline)
            for _index in range(2):
                report = self._smoke_exposure(deadline)
                if any(report["run_id"] == prior["run_id"] for prior in runs):
                    raise RuntimeError("Consecutive exposures reused the same run identity.")
                prior_artifacts = {name for prior in runs for name in prior["hdf5_artifacts"]}
                if prior_artifacts.intersection(report["hdf5_artifacts"]):
                    raise RuntimeError("Consecutive exposures reused raw waveform artifacts.")
                runs.append(report)
        finally:
            self._end_batch_scope(max(deadline, time.monotonic() + 45.0))
        return policy | {
            "status": "STOPPED", "claims_released": True,
            "source_kind": self.setup.source_key.source_kind,
            "source_id": self.setup.source_key.source_id,
            "run_count": len(runs), "run_ids": [run["run_id"] for run in runs], "runs": runs,
            "raw_waveform_count": sum(run["raw_waveform_count"] for run in runs),
            "vacuum": vacuum,
            "source_control": source_control,
            "batch_source_session_id": self._warm_source_session,
            "batch_source_off_confirmed": True,
        }

    def _begin_batch_scope(self, deadline):
        self._automation_scope = True  # A timed-out request may already own it.
        self._warm_source_session = None
        self._event(b"acquire_exposure_automation", b"Simulation warm batch",
                    uuids.UUID_EXPOSURE_CONTROLLER, deadline)

    def _end_batch_scope(self, deadline):
        if not self._automation_scope:
            return
        self._event(b"release_exposure_automation", b"", uuids.UUID_EXPOSURE_CONTROLLER, deadline)
        self._automation_scope = False
        self._wait_resources_idle(deadline)
        source = json.loads(self._get(uuids.UUID_SOURCE_CONTROLLER, b"status", deadline))
        if source.get("state") != "off" or source.get("device_claims_held"):
            raise RuntimeError("Batch automation release did not confirm source OFF and ownership cleanup.")

    def _assert_warm_source(self, deadline):
        source = json.loads(self._get(uuids.UUID_SOURCE_CONTROLLER, b"status", deadline))
        if (source.get("state") != "ready" or source.get("phase_at_blocked") is not True
                or source.get("beam_permitted") is not False or source.get("laser_on") is not True
                or source.get("laser_warming_up") is not False or source.get("target_running") is not True):
            raise RuntimeError("Batch source did not remain warm and blocked between exposures.")
        identity = str(uuid.UUID(source["session_id"]))
        if self._warm_source_session is not None and identity != self._warm_source_session:
            raise RuntimeError("Batch restarted its source session between exposures.")
        self._warm_source_session = identity
        return identity

    def _smoke_vacuum(self, deadline: float) -> dict:
        """Exercise the simulated provider through the same protected event as the GUI."""
        target = uuids.UUID_VACUUM_CONTROLLER

        def read_state():
            payload = self._get(target, b"state", deadline)
            state = json.loads(bytes(payload) if isinstance(payload, list) else payload)
            if state.get("backend") != "simulation":
                raise RuntimeError("Vacuum provider is not explicitly simulated; no flow command was sent.")
            return state

        state = read_state()
        while not state.get("gauges") or not state.get("mfcs") or any(
            row.get("pressure_mbar") is None for row in state["gauges"]
        ) or any(row.get("setpoint") is None for row in state["mfcs"]):
            _remaining(deadline, "simulated vacuum readings")
            time.sleep(0.1)
            state = read_state()
        gauge = state["gauges"][0]
        mfc = state["mfcs"][0]
        requested = min(float(mfc["full_scale"]),
                        convert_flow_units(REFERENCE_FLOW_SCCM, "SCCM", mfc["units"]))
        initial_pressure = gauge["pressure_mbar"]
        session = ResourceSession(self._handle, [(target, b"control")], mode=b"operator",
                                  purpose="Simulated vacuum flow check")
        event = self._handle.add_event_provider(b"set_mfc_setpoint")
        gas_event = self._handle.add_event_provider(b"pressure_control")

        def command(value, command_deadline, *, gas_action=None):
            latest = read_state().get("control", {})
            if gas_action is None:
                data = {"channel_id": mfc["channel_id"], "value": value,
                        "gas_generation": latest.get("gas_generation")}
            else:
                data = {"action": gas_action}
                if gas_action == "gas_enable":
                    data["gas_generation"] = latest.get("gas_generation")
            operation = session.call(gas_event if gas_action else event, json.dumps(data).encode(), target=[target])
            while operation.is_in_progress():
                if time.monotonic() >= command_deadline:
                    operation.abort()
                    raise TimeoutError("Simulated MFC command timed out")
                time.sleep(0.05)
            if operation.get_state(target) != client.EVENT_OK:
                raise RuntimeError(f"Simulated MFC command rejected: {operation.get_result(target)!r}")
            raw = operation.get_result(target)
            if isinstance(raw, (list, bytearray)):
                raw = bytes(raw)
            if isinstance(raw, bytes) and raw.startswith(OP_OK):
                raw = raw[len(OP_OK):]
            result = json.loads(raw)
            if not result.get("ok"):
                raise RuntimeError(f"Simulated MFC command failed: {result.get('message')}")

        try:
            command(None, deadline, gas_action="gas_enable")
            while read_state().get("control", {}).get("gas_flow_enabled") is not True:
                _remaining(deadline, "explicit simulated gas-flow permission")
                time.sleep(.05)
            command(requested, deadline)
            while True:
                state = read_state()
                actual = next(row for row in state["mfcs"] if row["channel_id"] == mfc["channel_id"])
                pressure = next(row for row in state["gauges"] if row["channel_id"] == gauge["channel_id"])
                if (actual.get("setpoint") == requested and (actual.get("measured_flow") or 0) > 0
                        and pressure.get("pressure_mbar") is not None
                        and pressure["pressure_mbar"] > initial_pressure):
                    break
                _remaining(deadline, "simulated flow and pressure response")
                time.sleep(0.1)
            report = {"backend": "simulation", "channel_id": mfc["channel_id"],
                      "requested_setpoint": requested, "confirmed_setpoint": actual["setpoint"],
                      "units": mfc["units"], "measured_flow": actual["measured_flow"],
                      "initial_pressure_mbar": initial_pressure,
                      "pressure_mbar": pressure["pressure_mbar"]}
        finally:
            cleanup_deadline = max(deadline, time.monotonic() + 10.0)
            try:
                command(None, cleanup_deadline, gas_action="gas_disable")
            finally:
                _await(session.close(), _remaining(cleanup_deadline, "vacuum operator release"),
                       "vacuum operator release")
        report["returned_to_zero"] = True
        self._wait_resources_idle(deadline)
        return report

    def _smoke_source(self, deadline: float) -> dict:
        """Check the standalone source before handing devices back to exposure."""
        target = uuids.UUID_SOURCE_CONTROLLER

        def read_state(read_deadline):
            payload = self._get(target, b"status", read_deadline)
            try:
                state = json.loads(bytes(payload) if isinstance(payload, list) else payload)
            except (TypeError, ValueError) as exc:
                raise RuntimeError("Source provider has not published a valid JSON status.") from exc
            if not isinstance(state, dict):
                raise RuntimeError("Source provider has not published a JSON status object.")
            if state.get("backend") != "simulation":
                raise RuntimeError("Source provider is not explicitly simulated; no source command was sent.")
            return state

        initial = read_state(deadline)
        if initial.get("state") != "off" or initial.get("device_claims_held"):
            raise RuntimeError("Source must be OFF with no retained device ownership before its smoke check.")
        other, other_handle = _connect_client(deadline, "__simulation_source_operator")
        identity = [(target, b"control")]
        activity = ResourceSession(self._handle, identity, mode=b"activity", purpose="Simulated source check")
        operator = ResourceSession(other_handle, identity, mode=b"operator", purpose="Simulated source operator")
        source_started = source_off = False
        session_id = None
        sampled_states = []
        operator_events = {}

        def command(owner, name, payload, command_deadline):
            if owner is operator:
                if name not in operator_events:
                    operator_events[name] = other_handle.add_event_provider(name)
                operation = owner.call(operator_events[name], json.dumps(payload).encode(), target=[target])
                return self._finish_event(operation, name, target, command_deadline)
            return self._protected_event(owner, name, json.dumps(payload).encode(), target, command_deadline)

        def permit(owner, run_id, allowed, command_deadline):
            return command(owner, b"source_permit", {
                "session_id": session_id, "run_id": run_id, "allowed": allowed,
            }, command_deadline)

        def require_warm(state):
            if any(state.get(key) is not True for key in (
                "laser_on", "target_running", "chopper_ready", "laser_status_fresh", "target_status_fresh",
            )):
                raise RuntimeError("Source lost warm laser, target, or chopper readiness while changing permission.")
            if state.get("laser_warming_up") is not False:
                raise RuntimeError("Laser restarted or warmup became unknown while changing permission.")

        def wait_state(expected, wait_deadline, *, warm=False, refresh_run=None):
            refresh_at = time.monotonic() + 0.5
            while True:
                state = read_state(wait_deadline)
                sampled_states.append(state.get("state"))
                if state.get("fault_latched") or state.get("cleanup_failed"):
                    raise RuntimeError(f"Source fault during smoke check: {state.get('reason')}")
                if session_id is not None and state.get("session_id") != session_id:
                    raise RuntimeError("Source session changed during the smoke check.")
                if warm:
                    require_warm(state)
                if state.get("state") == expected:
                    return state
                _remaining(wait_deadline, f"source state {expected} (last {state.get('state')})")
                if refresh_run is not None and time.monotonic() >= refresh_at:
                    permit(activity, refresh_run, True, wait_deadline)
                    refresh_at = time.monotonic() + 0.5
                time.sleep(0.05)

        def require_blocked(state):
            if state.get("beam_permitted") is not False:
                raise RuntimeError("Source reported ready while beam permission was still granted.")
            if state.get("phase_at_blocked") is not True:
                raise RuntimeError("Source reported ready without fresh modeled blocked-phase confirmation.")

        try:
            _await(activity.acquire(), _remaining(deadline, "source activity"), "source activity")
            _await(operator.acquire(), _remaining(deadline, "source operator"), "source operator")
            if not activity.is_active() or not operator.is_active():
                raise RuntimeError("Source activity and operator did not coexist.")
            source_started = True  # A timed-out source_on may already be executing.
            result = command(activity, b"source_on", {}, deadline)
            if isinstance(result, (list, bytearray)):
                result = bytes(result)
            if isinstance(result, bytes) and result.startswith(OP_OK):
                result = result[len(OP_OK):]
            session_id = str(uuid.UUID(json.loads(result)["session_id"]))
            ready = wait_state("ready", deadline)
            require_warm(ready)
            require_blocked(ready)

            first_run, next_run = str(uuid.uuid4()), str(uuid.uuid4())
            permit(activity, first_run, True, deadline)
            transmitting = wait_state("transmitting", deadline, warm=True, refresh_run=first_run)
            if (transmitting.get("run_id") != first_run or transmitting.get("beam_permitted") is not True
                    or transmitting.get("phase_at_target") is not True):
                raise RuntimeError("Source transmitted without the current run's beam permission.")
            permit(operator, first_run, False, deadline)
            require_blocked(wait_state("ready", deadline, warm=True))
            _await(operator.release(b"Source operator withdrawal checked"),
                   _remaining(deadline, "source operator release"), "source operator release")
            if not activity.is_active():
                raise RuntimeError("Source operator release revoked the independent activity.")

            permit(activity, next_run, True, deadline)
            transmitting = wait_state("transmitting", deadline, warm=True, refresh_run=next_run)
            if (transmitting.get("run_id") != next_run or transmitting.get("beam_permitted") is not True
                    or transmitting.get("phase_at_target") is not True):
                raise RuntimeError("Source did not accept a fresh run in the same warm session.")
            # Stop refreshing deliberately: expiry must close the beam while warm.
            require_blocked(wait_state("ready", deadline, warm=True))
            command(activity, b"source_off", {}, deadline)
            stopped = wait_state("off", deadline)
            if stopped.get("laser_on") is not False or stopped.get("device_claims_held"):
                raise RuntimeError("Source OFF did not confirm laser disable and device ownership release.")
            source_off = True
        finally:
            cleanup_deadline = max(deadline, time.monotonic() + 15.0)
            cleanup_errors = []
            try:
                if source_started and not source_off:
                    try:
                        command(activity, b"source_off", {}, cleanup_deadline)
                    except (RuntimeError, TimeoutError) as exc:
                        cleanup_errors.append(str(exc))
                for owner in (operator, activity):
                    try:
                        _await(owner.close(), _remaining(cleanup_deadline, "source claim cleanup"),
                               "source claim cleanup")
                    except (RuntimeError, TimeoutError) as exc:
                        cleanup_errors.append(str(exc))
            finally:
                other.close()
            if cleanup_errors:
                raise RuntimeError("Source cleanup remains unconfirmed: " + "; ".join(cleanup_errors))
        self._wait_resources_idle(deadline)
        return {
            "backend": "simulation", "state": "off", "session_id": session_id,
            "run_ids": [first_run, next_run], "operator_coexists": True,
            "operator_withdrawal_blocks": True, "warm_between_runs": True,
            "permit_expiry_blocks": True, "claims_released": True,
            "sampled_states": list(dict.fromkeys(sampled_states)),
        }

    def _smoke_exposure(self, deadline: float) -> dict:
        """Return only after this run's data and ownership cleanup finish."""
        marker = uuid.uuid4().hex
        tags = self.setup.run_tags | {"simulation_smoke_id": marker}
        started = False
        finalized = False
        try:
            started = True  # A timed-out prepare can already be executing.
            self._event(b"prepare_exposure_with_tags", encode_prepare_run_tags(tags),
                        uuids.UUID_EXPOSURE_CONTROLLER, deadline)
            run_id = None
            while run_id is None:
                with closing(ExperimentReader(str(self.setup.data_path), "exposure", read_only=True)) as reader:
                    runs = reader.query({"tags": {"simulation_smoke_id": marker}})
                    if len(runs) == 1:
                        run_id = runs[0].get_state().get_uuid()
                if run_id is None:
                    _remaining(deadline, "new exposure record")
                    time.sleep(0.1)
            self._wait_run_finalized(run_id, deadline)
            finalized = True
            self._wait_resources_idle(deadline)
            self._wait_acquisition_idle(run_id, deadline)
            persisted = self._verify_persisted_run(run_id)
            report = {"run_id": str(run_id), "status": "STOPPED", "claims_released": True} | persisted
            if self._automation_scope:
                report["source_session_id"] = self._assert_warm_source(deadline)
                report["source_scope_retained"] = True
            return report
        finally:
            if started and not finalized:
                try:
                    self._event(b"stop_exposure", b"Simulation smoke check aborted", uuids.UUID_EXPOSURE_CONTROLLER,
                                time.monotonic() + 15.0)
                except (RuntimeError, TimeoutError):
                    pass  # Supervisor teardown disconnects any remaining owner.

    def _verify_persisted_run(self, run_id: uuid.UUID) -> dict:
        with closing(ExperimentReader(str(self.setup.data_path), "exposure", read_only=True)) as reader:
            record = reader.get_run(run_id)
            entry = record.get_record()
            if entry.get_tags().get("status") != "STOPPED":
                raise RuntimeError("Persisted exposure record is not STOPPED.")
            filenames = []
            pulse_count = 0
            for filename, resource_type in entry.list_resources():
                if resource_type != "euv_snapshot" or not filename.endswith(".h5"):
                    continue
                with entry.resource(filename, resource_type, "rb") as source, h5py.File(source, "r") as snapshot:
                    if (snapshot.attrs.get("source_kind"), snapshot.attrs.get("source_id")) != (
                        self.setup.source_key.source_kind, self.setup.source_key.source_id,
                    ):
                        raise RuntimeError("Persisted waveform belongs to a different acquisition source.")
                    samples = snapshot["samples_v"]
                    if samples.ndim != 2 or samples.shape[1] < 2:
                        raise RuntimeError("Persisted artifact does not contain raw pulse waveforms.")
                    pulse_count += samples.shape[0]
                    filenames.append(filename)
            if pulse_count <= 0:
                raise RuntimeError("The exposure has no persisted raw waveform captures.")
            return {"raw_waveform_count": pulse_count, "hdf5_artifacts": filenames}

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._client.close()


def connect_and_prepare(setup: SimulationSetup, timeout: float = 45.0) -> SimulationProbe:
    _assert_isolated(setup)
    deadline = time.monotonic() + timeout
    _verify_capture_service(deadline)
    connection, handle = _connect_client(deadline, "__local_simulation_probe")
    probe = SimulationProbe(setup, connection, handle)
    try:
        _await(handle.register_resources(), _remaining(deadline, "DDS resource protocol", cap=10.0),
               "DDS resource protocol")
        probe._wait_participants((uuids.UUID_LIFECYCLE_MANAGER,), deadline)
        probe._assert_no_managed_participants()
        probe._event(b"start_all_subsystems", b"", uuids.UUID_LIFECYCLE_MANAGER, deadline)
        probe._wait_participants(PARTICIPANTS, deadline)
        probe._wait_resources_idle(deadline)
        probe._assert_acquisition(deadline)
        probe._apply_settings(deadline)
        return probe
    except BaseException:
        probe.close()
        raise
