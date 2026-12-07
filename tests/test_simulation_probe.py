import json
import time
import uuid
from types import SimpleNamespace

import h5py
import numpy as np
import pytest
import segment_bytes

from ipi_ecs.core.completion import Completion
from ipi_ecs.db.db_library import Library
from ipi_ecs.dds import client
from ipi_ecs.subsystems.experiment_controller import RunState

from chamber_ctl import simulation_probe as probe_module
from chamber_ctl.simulation_probe import SimulationProbe, _await, _assert_isolated, _assert_source_identity
from chamber_ctl.backends import SIMULATED_CAPTURE_SOURCE
from chamber_ctl.simulation_setup import prepare_simulation
from chamber_ctl.subsystems import uuids


def complete(value=None, *, failure=None):
    operation = Completion()
    if failure is None:
        operation.call(value)
    else:
        operation.throw(reason=failure)
    return operation.get_handle()


def test_retained_await_propagates_rejection_and_timeout():
    assert _await(complete(b"ready"), 0.1, "read") == b"ready"
    with pytest.raises(RuntimeError, match="wrong owner"):
        _await(complete(failure=b"wrong owner"), 0.1, "write")
    with pytest.raises(TimeoutError, match="timed out"):
        _await(Completion().get_handle(), 0, "pending")


def test_local_isolation_requires_explicit_dataset_and_loopback(tmp_path, monkeypatch):
    setup = prepare_simulation(tmp_path / "simulation")
    monkeypatch.delenv("EUVL_PATH", raising=False)
    with pytest.raises(ValueError, match="EUVL_PATH"):
        _assert_isolated(setup)
    monkeypatch.setenv("EUVL_PATH", str(setup.data_root))
    monkeypatch.setenv("ECS_HOST", "127.0.0.1")
    monkeypatch.setenv("EUV_ACQUISITION_HOST", "localhost")
    monkeypatch.setenv("ECS_PORT", "11750")
    _assert_isolated(setup)
    monkeypatch.setenv("EUV_ACQUISITION_HOST", "192.0.2.1")
    with pytest.raises(ValueError, match="loopback"):
        _assert_isolated(setup)


@pytest.mark.parametrize("status", [
    {"source_kind": "redpitaya", "source_id": "physical", "capabilities": {"simulator_controls": True}},
    {"source_kind": "simulated", "source_id": "standalone-analytic-seed-1", "capabilities": {"simulator_controls": True}},
    {"source_kind": "simulated", "source_id": "dds-timing-analytic-seed-1", "capabilities": None},
])
def test_identity_gate_rejects_physical_and_wrong_simulator(status):
    with pytest.raises(RuntimeError):
        _assert_source_identity(status)


def test_source_identity_is_checked_before_dds_or_managed_commands(tmp_path, monkeypatch):
    setup = prepare_simulation(tmp_path / "simulation")
    monkeypatch.setattr(probe_module, "_assert_isolated", lambda _setup: None)

    def reject(_deadline):
        raise RuntimeError("wrong simulator")

    monkeypatch.setattr(probe_module, "_verify_capture_service", reject)
    monkeypatch.setattr(probe_module, "_connect_client", lambda *_args: pytest.fail("DDS must not connect"))
    with pytest.raises(RuntimeError, match="wrong simulator"):
        probe_module.connect_and_prepare(setup)


def test_event_checks_target_result_and_reuses_provider_registration():
    target = uuid.uuid4()
    calls = []
    outcome = SimpleNamespace(
        is_in_progress=lambda: False,
        get_state=lambda owner: client.EVENT_OK if owner == target else None,
        get_result=lambda _owner: b"done",
    )
    provider = SimpleNamespace(call=lambda payload, **kwargs: calls.append((payload, kwargs)) or outcome)
    registrations = []
    handle = SimpleNamespace(add_event_provider=lambda name: registrations.append(name) or provider)
    probe = SimulationProbe(None, None, handle)
    assert probe._event(b"start_all_subsystems", b"", target, time.monotonic() + 1) == b"done"
    probe._event(b"start_all_subsystems", b"", target, time.monotonic() + 1)
    assert registrations == [b"start_all_subsystems"]
    assert calls[0] == (b"", {"target": [target]})
    outcome.get_state = lambda _owner: b"rejected"
    with pytest.raises(RuntimeError, match="rejected"):
        probe._event(b"start_all_subsystems", b"", target, time.monotonic() + 1)


def test_settings_use_fieldwise_segment_encoding_and_readback(tmp_path):
    setup = prepare_simulation(tmp_path / "simulation")
    changes = []

    def set_kv(target, key, payload):
        assert target == uuids.UUID_EXPOSURE_CONTROLLER
        assert key == b"settings"
        changes.append(segment_bytes.decode(payload))
        return complete()

    handle = SimpleNamespace(
        set_kv=set_kv,
        get_kv=lambda _target, _key: complete(json.dumps(setup.settings.get_dict()).encode()),
    )
    probe = SimulationProbe(setup, None, handle)
    probe._apply_settings(time.monotonic() + 1)
    assert changes[:2] == [[b"target_time", b"0.0"], [b"target_dose", b"0.0"]]
    assert [b"target_time", b"3.0"] in changes
    assert len(changes) == len(setup.settings.get_dict()) + 2


def test_first_run_waits_for_unset_finalization_and_ignores_older_run(monkeypatch):
    run_id = uuid.uuid4()
    replies = iter([
        RuntimeError("run_finalized: Value has not been set yet!"),
        segment_bytes.encode([uuid.uuid4().bytes, b"STOPPED", b"Old run"]),
        segment_bytes.encode([run_id.bytes, b"STOPPED", b"Target time reached"]),
    ])
    probe = SimulationProbe(None, None, None)

    def get(target, key, _deadline):
        assert target == uuids.UUID_EXPOSURE_CONTROLLER
        assert key == b"run_finalized"
        reply = next(replies)
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(probe, "_get", get)
    monkeypatch.setattr(probe_module.time, "sleep", lambda _seconds: None)
    probe._wait_run_finalized(run_id, time.monotonic() + 1)
    assert list(replies) == []


def test_finalization_wait_does_not_swallow_other_dds_failures(monkeypatch):
    probe = SimulationProbe(None, None, None)

    def fail(*_args):
        raise RuntimeError("run_finalized: Provider disconnected")

    monkeypatch.setattr(probe, "_get", fail)
    with pytest.raises(RuntimeError, match="Provider disconnected"):
        probe._wait_run_finalized(uuid.uuid4(), time.monotonic() + 1)


def test_acquisition_idle_waits_for_publication_after_this_run(monkeypatch):
    probe = SimulationProbe(None, None, None)
    run_id = uuid.uuid4()
    observations = iter([
        {"state": "finalizing", "run_id": str(run_id)},
        {"state": "idle", "last_run_id": str(uuid.uuid4())},
        {"state": "idle", "last_run_id": str(run_id)},
    ])
    monkeypatch.setattr(probe, "_assert_acquisition", lambda _deadline: next(observations))
    monkeypatch.setattr(probe_module.time, "sleep", lambda _seconds: None)
    result = probe._wait_acquisition_idle(run_id, time.monotonic() + 1)
    assert result == {"state": "idle", "last_run_id": str(run_id)}


def test_acquisition_idle_wait_has_deadline_and_keeps_last_observed_state(monkeypatch):
    probe = SimulationProbe(None, None, None)
    clock = [0.0]
    monkeypatch.setattr(probe_module.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(probe_module.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    monkeypatch.setattr(probe, "_assert_acquisition", lambda _deadline: {"state": "finalizing"})
    with pytest.raises(TimeoutError, match="state finalizing"):
        probe._wait_acquisition_idle(uuid.uuid4(), 0.2)


def test_acquisition_idle_wait_preserves_recovery_failure_and_dds_errors(monkeypatch):
    probe = SimulationProbe(None, None, None)
    monkeypatch.setattr(probe, "_assert_acquisition", lambda _deadline:
                        {"state": "recovery_required", "finalization_detail": "Spool release failed"})
    with pytest.raises(RuntimeError, match="Spool release failed"):
        probe._wait_acquisition_idle(uuid.uuid4(), time.monotonic() + 1)

    def disconnected(_deadline):
        raise RuntimeError("Provider disconnected")

    monkeypatch.setattr(probe, "_assert_acquisition", disconnected)
    with pytest.raises(RuntimeError, match="Provider disconnected"):
        probe._wait_acquisition_idle(uuid.uuid4(), time.monotonic() + 1)


@pytest.mark.parametrize("rejection,success", [
    (b"Resource is claimed or cleanup is still pending.", True),
    (b"Provider disconnected", False),
])
def test_arbitration_accepts_only_actual_conflict_and_cleans_up(monkeypatch, rejection, success):
    sessions = []
    own_handle, other_handle = object(), object()
    other_closed = []

    class Session:
        def __init__(self, handle, _identity, *, mode, purpose):
            self.competing = handle is other_handle and mode == b"activity"
            self.active = False
            self.closed = False
            sessions.append(self)

        def acquire(self):
            if self.competing:
                return complete(failure=rejection)
            self.active = True
            return complete(self)

        def is_active(self):
            return self.active

        def release(self, _reason=b""):
            self.active = False
            self.closed = True
            return complete(self)

        close = release

    monkeypatch.setattr(probe_module, "ResourceSession", Session)
    monkeypatch.setattr(probe_module, "_connect_client", lambda *_args: (
        SimpleNamespace(close=lambda: other_closed.append(True)), other_handle,
    ))
    probe = SimulationProbe(None, None, own_handle)
    if success:
        report = probe._check_claim_policy(time.monotonic() + 1)
        assert report["activity_conflict_rejected"] and report["operator_coexists"]
    else:
        with pytest.raises(RuntimeError, match="unexpected reason.*Provider disconnected"):
            probe._check_claim_policy(time.monotonic() + 1)
    assert len(sessions) == 3
    assert all(session.closed and not session.active for session in sessions)
    assert other_closed == [True]


def _write_run_artifacts(setup, *, source_id=None, with_raw=True, filename="raw.h5", tags=None):
    library = Library(setup.data_path)
    run_id = uuid.uuid4()
    try:
        entry = library.create_entry("Simulation", "Synthetic waveform fixture")
        entry.set_tag("run", run_id.hex)
        entry.set_tag("experiment", "exposure")
        entry.set_tag("status", "STOPPED")
        for key, value in (tags or {}).items():
            entry.set_tag(key, value)
        with entry.resource("run.json", "run_state", "w") as output:
            output.write(RunState("exposure", setup.settings, run_id).encode())
        with entry.resource("metadata.json", "metadata", "w") as output:
            json.dump({"event_uuid": None, "created_at": 0.0, "version": 2}, output)
        # Analysis files need not contain raw source metadata.
        with entry.resource("analysis.h5", "analysis", "wb") as output, h5py.File(output, "w") as artifact:
            artifact.create_dataset("summary", data=[1])
        if with_raw:
            with entry.resource(filename, "euv_snapshot", "wb") as output, h5py.File(output, "w") as artifact:
                artifact.attrs["source_kind"] = SIMULATED_CAPTURE_SOURCE.source_kind
                artifact.attrs["source_id"] = source_id or SIMULATED_CAPTURE_SOURCE.source_id
                artifact.create_dataset("samples_v", data=np.zeros((3, 8), dtype=np.float32))
    finally:
        library.close()
    return run_id


def test_persisted_check_reads_actual_run_record_and_raw_hdf5(tmp_path):
    setup = prepare_simulation(tmp_path / "simulation")
    run_id = _write_run_artifacts(setup)
    report = SimulationProbe(setup, None, None)._verify_persisted_run(run_id)
    assert report == {"raw_waveform_count": 3, "hdf5_artifacts": ["raw.h5"]}


@pytest.mark.parametrize("with_raw,source_id,message", [
    (False, None, "no persisted raw"),
    (True, "another-source", "different acquisition source"),
])
def test_persisted_check_requires_raw_waveforms_from_simulator(tmp_path, with_raw, source_id, message):
    setup = prepare_simulation(tmp_path / "simulation")
    run_id = _write_run_artifacts(setup, source_id=source_id, with_raw=with_raw)
    with pytest.raises(RuntimeError, match=message):
        SimulationProbe(setup, None, None)._verify_persisted_run(run_id)


@pytest.mark.parametrize("cleanup_fails", [False, True])
def test_smoke_runs_twice_only_after_confirmed_cleanup_with_fresh_records_and_waveforms(tmp_path, monkeypatch, cleanup_fails):
    setup = prepare_simulation(tmp_path / "simulation")
    probe = SimulationProbe(setup, None, None)
    run_ids = []
    ownership = {"held": False, "finalized": False}
    trace = []
    monkeypatch.setattr(probe_module, "_assert_isolated", lambda _setup: None)
    monkeypatch.setattr(probe, "_assert_acquisition", lambda _deadline:
                        {"state": "idle", "last_run_id": run_ids[-1] if run_ids else None})
    monkeypatch.setattr(probe, "_smoke_vacuum", lambda _deadline: {"returned_to_zero": True})
    monkeypatch.setattr(probe, "_smoke_source", lambda _deadline: trace.append("source") or {
        "state": "off", "claims_released": True,
    })
    monkeypatch.setattr(probe, "_begin_batch_scope", lambda _deadline: trace.append("batch acquire"))
    monkeypatch.setattr(probe, "_end_batch_scope", lambda _deadline: trace.append("batch release"))
    monkeypatch.setattr(probe, "_check_claim_policy", lambda _deadline: {
        "activity_conflict_rejected": True, "operator_coexists": True,
    })

    def event(name, payload, target, _deadline):
        assert name == b"prepare_exposure_with_tags"
        assert target == uuids.UUID_EXPOSURE_CONTROLLER
        assert not ownership["held"], "Second exposure began before claim cleanup"
        ownership.update(held=True, finalized=False)
        tags = json.loads(payload)["tags"]
        run_id = _write_run_artifacts(setup, tags=tags, filename=f"snap_{uuid.uuid4()}.h5")
        run_ids.append(str(run_id))
        trace.append("prepare")

    def finalized(run_id, _deadline):
        assert str(run_id) == run_ids[-1]
        ownership["finalized"] = True
        trace.append("finalized")

    def idle(_deadline):
        if ownership["held"]:
            assert ownership["finalized"]
            if cleanup_fails:
                raise TimeoutError("Resource cleanup remains pending")
            ownership["held"] = False
        trace.append("idle")

    monkeypatch.setattr(probe, "_event", event)
    monkeypatch.setattr(probe, "_wait_run_finalized", finalized)
    monkeypatch.setattr(probe, "_wait_resources_idle", idle)
    if cleanup_fails:
        with pytest.raises(TimeoutError, match="cleanup remains pending"):
            probe.smoke_test()
        assert len(run_ids) == 1
    else:
        report = probe.smoke_test()
        assert report["run_count"] == 2
        assert report["run_ids"] == run_ids and len(set(run_ids)) == 2
        assert report["raw_waveform_count"] == 6
        assert report["claims_released"]
        assert all(run["status"] == "STOPPED" and run["claims_released"] for run in report["runs"])
        assert report["runs"][0]["hdf5_artifacts"] != report["runs"][1]["hdf5_artifacts"]
        assert trace == ["idle", "source", "batch acquire", "prepare", "finalized", "idle",
                         "prepare", "finalized", "idle", "batch release"]
        assert report["source_control"]["claims_released"]


@pytest.mark.parametrize("reuse", ["identity", "artifacts"])
def test_smoke_rejects_reused_run_or_waveform_identity(tmp_path, monkeypatch, reuse):
    setup = prepare_simulation(tmp_path / "simulation")
    probe = SimulationProbe(setup, None, None)
    first = {"run_id": str(uuid.uuid4()), "hdf5_artifacts": ["first.h5"], "raw_waveform_count": 3}
    second = {"run_id": str(uuid.uuid4()), "hdf5_artifacts": ["second.h5"], "raw_waveform_count": 3}
    field = "run_id" if reuse == "identity" else "hdf5_artifacts"
    second[field] = first[field]
    reports = iter([first, second])
    monkeypatch.setattr(probe_module, "_assert_isolated", lambda _setup: None)
    monkeypatch.setattr(probe, "_assert_acquisition", lambda _deadline: {})
    monkeypatch.setattr(probe, "_check_claim_policy", lambda _deadline: {})
    monkeypatch.setattr(probe, "_smoke_vacuum", lambda _deadline: {"returned_to_zero": True})
    monkeypatch.setattr(probe, "_smoke_source", lambda _deadline: {"state": "off", "claims_released": True})
    monkeypatch.setattr(probe, "_begin_batch_scope", lambda _deadline: None)
    monkeypatch.setattr(probe, "_end_batch_scope", lambda _deadline: None)
    monkeypatch.setattr(probe, "_wait_resources_idle", lambda _deadline: None)
    monkeypatch.setattr(probe, "_smoke_exposure", lambda _deadline: next(reports))
    with pytest.raises(RuntimeError, match="Consecutive exposures reused"):
        probe.smoke_test()


def test_vacuum_smoke_refuses_hardware_before_acquiring_or_commanding(monkeypatch):
    probe = SimulationProbe(None, None, None)
    monkeypatch.setattr(probe, "_get", lambda *_args: b'{"backend":"hardware"}')
    monkeypatch.setattr(probe_module, "ResourceSession", lambda *_args, **_kwargs: pytest.fail("Claimed hardware"))
    with pytest.raises(RuntimeError, match="not explicitly simulated"):
        probe._smoke_vacuum(time.monotonic() + 1)


def test_vacuum_smoke_checks_response_and_releases_control(monkeypatch):
    calls, closed = [], []
    state = {"backend": "simulation", "control": {"gas_flow_enabled": False, "gas_generation": 1}, "gauges": [
        {"channel_id": "chamber", "pressure_mbar": 1e-5}], "mfcs": [
        {"channel_id": "gas_1", "full_scale": 20.0, "units": "SLPM", "setpoint": 0.0,
         "measured_flow": 0.0}]}
    target = uuids.UUID_VACUUM_CONTROLLER

    class Session:
        def __init__(self, _handle, resources, **_kwargs):
            assert resources == [(target, b"control")]

        def call(self, _event, payload, **kwargs):
            assert kwargs == {"target": [target]}
            data = json.loads(payload)
            if _event == b"pressure_control":
                calls.append(data["action"])
                state["control"]["gas_flow_enabled"] = data["action"] == "gas_enable"
                state["control"]["gas_generation"] += 1
                if data["action"] == "gas_disable":
                    state["mfcs"][0].update(setpoint=0, measured_flow=0)
            else:
                assert data["gas_generation"] == state["control"]["gas_generation"]
                assert state["control"]["gas_flow_enabled"]
                value = data["value"]
                calls.append(value)
                state["mfcs"][0].update(setpoint=value, measured_flow=value / 2)
                state["gauges"][0]["pressure_mbar"] = 0.02
            return SimpleNamespace(is_in_progress=lambda: False,
                                   get_state=lambda _target: client.EVENT_OK,
                                   get_result=lambda _target: probe_module.OP_OK + b'{"ok":true}')

        def close(self):
            closed.append(True)
            return complete()

    monkeypatch.setattr(probe_module, "ResourceSession", Session)
    handle = SimpleNamespace(add_event_provider=lambda name: name)
    probe = SimulationProbe(None, None, handle)
    monkeypatch.setattr(probe, "_get", lambda *_args: json.dumps(state).encode())
    monkeypatch.setattr(probe, "_wait_resources_idle", lambda _deadline: None)
    report = probe._smoke_vacuum(time.monotonic() + 1)
    assert calls == ["gas_enable", 0.035, "gas_disable"]
    assert closed == [True]
    assert report["confirmed_setpoint"] == 0.035 and report["returned_to_zero"]
    assert report["pressure_mbar"] > report["initial_pressure_mbar"]
    assert not state["control"]["gas_flow_enabled"]


def test_source_is_in_both_registration_and_cleanup_inventories():
    assert uuids.UUID_SOURCE_CONTROLLER in probe_module.CONTROL_PROVIDERS
    assert probe_module.PARTICIPANTS.count(uuids.UUID_SOURCE_CONTROLLER) == 1


def test_source_smoke_refuses_hardware_before_claiming_or_commanding(monkeypatch):
    probe = SimulationProbe(None, None, None)
    monkeypatch.setattr(probe, "_get", lambda *_args: b'{"backend":"hardware","state":"off"}')
    monkeypatch.setattr(probe_module, "_connect_client", lambda *_args: pytest.fail("Connected an operator"))
    monkeypatch.setattr(probe_module, "ResourceSession", lambda *_args, **_kwargs: pytest.fail("Claimed hardware"))
    with pytest.raises(RuntimeError, match="not explicitly simulated"):
        probe._smoke_source(time.monotonic() + 1)


def _source_smoke_fixture(monkeypatch, *, restart_on_revoke=False, expire=True, reject_start=False,
                          blocked_phase=True, target_phase=True):
    clock = [0.0]
    sessions, commands, closes, idle_checks = [], [], [], []
    source_session = str(uuid.uuid4())
    target = uuids.UUID_SOURCE_CONTROLLER
    state = {
        "backend": "simulation", "state": "off", "session_id": None, "run_id": None,
        "beam_permitted": False, "laser_on": False, "laser_warming_up": False,
        "target_running": False, "chopper_ready": False, "laser_status_fresh": True,
        "target_status_fresh": True, "device_claims_held": False,
        "phase_at_blocked": blocked_phase, "phase_at_target": target_phase,
    }
    expires = [None]
    own_handle = SimpleNamespace(add_event_provider=lambda name: ("activity", name))
    other_handle = SimpleNamespace(add_event_provider=lambda name: ("operator", name))

    class Session:
        def __init__(self, handle, resources, *, mode, purpose):
            assert resources == [(target, b"control")]
            assert handle is (other_handle if mode == b"operator" else own_handle)
            self.mode, self.active = mode, False
            sessions.append(self)

        def acquire(self):
            self.active = True
            return complete(self)

        def is_active(self):
            return self.active

        def call(self, event, payload, *, target):
            assert target == [uuids.UUID_SOURCE_CONTROLLER]
            actor, name = event
            assert actor == self.mode.decode(), "Protected event must belong to the claim's requester"
            assert self.active
            body = json.loads(payload)
            commands.append((self.mode, name, body))
            outcome = client.EVENT_OK
            result = b"{}"
            if name == b"source_on":
                if reject_start:
                    outcome, result = b"rejected", b"Cannot start simulated source"
                else:
                    state.update(state="ready", session_id=source_session, laser_on=True,
                                 laser_warming_up=False, target_running=True, chopper_ready=True,
                                 device_claims_held=True)
                    result = json.dumps({"session_id": source_session}).encode()
            elif name == b"source_permit":
                assert body["session_id"] == source_session
                if body["allowed"]:
                    assert self.mode == b"activity"
                    state.update(state="transmitting", run_id=body["run_id"], beam_permitted=True)
                    expires[0] = clock[0] + 2.0
                else:
                    state.update(state="ready", beam_permitted=False, laser_warming_up=restart_on_revoke)
                    expires[0] = None
            elif name == b"source_off":
                state.update(state="off", laser_on=False, laser_warming_up=False,
                             target_running=False, chopper_ready=False, device_claims_held=False,
                             beam_permitted=False)
                expires[0] = None
            else:
                pytest.fail(f"Unexpected source command {name!r}")
            return SimpleNamespace(is_in_progress=lambda: False, get_state=lambda _target: outcome,
                                   get_result=lambda _target: result)

        def release(self, _reason=b""):
            self.active = False
            closes.append(self.mode)
            return complete(self)

        close = release

    monkeypatch.setattr(probe_module, "ResourceSession", Session)
    monkeypatch.setattr(probe_module, "_connect_client", lambda *_args: (
        SimpleNamespace(close=lambda: closes.append("connection")), other_handle,
    ))
    monkeypatch.setattr(probe_module.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(probe_module.time, "sleep", lambda duration: clock.__setitem__(0, clock[0] + duration))
    probe = SimulationProbe(None, None, own_handle)

    def get(provider, key, _deadline):
        assert (provider, key) == (target, b"status")
        if expire and expires[0] is not None and clock[0] >= expires[0]:
            state.update(state="ready", beam_permitted=False)
            expires[0] = None
        return json.dumps(state).encode()

    monkeypatch.setattr(probe, "_get", get)
    monkeypatch.setattr(probe, "_wait_resources_idle", lambda _deadline: idle_checks.append(True))
    return probe, sessions, commands, closes, idle_checks, state


def test_source_smoke_preserves_warm_session_across_runs_and_expires_permission(monkeypatch):
    probe, sessions, commands, closes, idle_checks, state = _source_smoke_fixture(monkeypatch)
    report = probe._smoke_source(10.0)
    assert [name for _mode, name, _payload in commands] == [
        b"source_on", b"source_permit", b"source_permit", b"source_permit", b"source_off",
    ]
    grants = [body for _mode, name, body in commands if name == b"source_permit" and body["allowed"]]
    assert len({grant["run_id"] for grant in grants}) == 2
    assert len({grant["session_id"] for grant in grants}) == 1
    assert commands[2][0] == b"operator" and not commands[2][2]["allowed"]
    assert report["warm_between_runs"] and report["permit_expiry_blocks"] and report["claims_released"]
    assert report["operator_coexists"] and report["operator_withdrawal_blocks"]
    assert report["sampled_states"] == ["ready", "transmitting", "off"]
    assert all(not session.active for session in sessions)
    assert state["state"] == "off" and not state["device_claims_held"]
    assert closes[-1] == "connection" and idle_checks == [True]


@pytest.mark.parametrize("failure,message", [
    ("restart", "Laser restarted"),
    ("expiry", "source state ready.*timed out"),
    ("start", "source_on rejected"),
])
def test_source_smoke_fails_boundedly_and_cleans_up(monkeypatch, failure, message):
    probe, sessions, commands, closes, idle_checks, state = _source_smoke_fixture(
        monkeypatch, restart_on_revoke=failure == "restart", expire=failure != "expiry",
        reject_start=failure == "start",
    )
    with pytest.raises((RuntimeError, TimeoutError), match=message):
        probe._smoke_source(4.0)
    assert commands[-1][1] == b"source_off"
    assert all(not session.active for session in sessions)
    assert closes[-1] == "connection" and idle_checks == []
    assert state["state"] == "off"


@pytest.mark.parametrize("phase,message", [
    ("blocked", "without fresh modeled blocked-phase confirmation"),
    ("target", "without the current run's beam permission"),
])
def test_source_smoke_requires_phase_evidence_beyond_permission_flag(monkeypatch, phase, message):
    probe, sessions, commands, closes, _idle_checks, state = _source_smoke_fixture(
        monkeypatch, blocked_phase=phase != "blocked", target_phase=phase != "target",
    )
    with pytest.raises(RuntimeError, match=message):
        probe._smoke_source(4.0)
    assert commands[-1][1] == b"source_off"
    assert all(not session.active for session in sessions)
    assert state["state"] == "off" and closes[-1] == "connection"


@pytest.mark.parametrize("payload", [b"", b"not json", b"null", b"[]"])
def test_source_smoke_requires_status_before_claiming(monkeypatch, payload):
    probe = SimulationProbe(None, None, None)
    monkeypatch.setattr(probe, "_get", lambda *_args: payload)
    monkeypatch.setattr(probe_module, "_connect_client", lambda *_args: pytest.fail("Connected an operator"))
    with pytest.raises(RuntimeError, match="Source provider has not published"):
        probe._smoke_source(time.monotonic() + 1)


def test_warm_batch_checks_stable_session_and_real_blocking(monkeypatch):
    probe = SimulationProbe(None, None, None)
    state = {"state": "ready", "phase_at_blocked": True, "beam_permitted": False,
             "laser_on": True, "laser_warming_up": False, "target_running": True,
             "session_id": str(uuid.uuid4())}
    monkeypatch.setattr(probe, "_get", lambda *_args: json.dumps(state).encode())
    identity = probe._assert_warm_source(time.monotonic() + 1)
    assert probe._assert_warm_source(time.monotonic() + 1) == identity
    state["phase_at_blocked"] = False
    with pytest.raises(RuntimeError, match="warm and blocked"):
        probe._assert_warm_source(time.monotonic() + 1)
    state.update(phase_at_blocked=True, session_id=str(uuid.uuid4()))
    with pytest.raises(RuntimeError, match="restarted its source session"):
        probe._assert_warm_source(time.monotonic() + 1)


def test_batch_scope_release_requires_all_claims_gone_and_source_off(monkeypatch):
    probe = SimulationProbe(None, None, None)
    calls = []
    monkeypatch.setattr(probe, "_event", lambda name, _payload, target, _deadline:
                        calls.append((name, target, probe._automation_scope)))
    monkeypatch.setattr(probe, "_wait_resources_idle", lambda _deadline:
                        calls.append(("idle", probe._automation_scope)))
    monkeypatch.setattr(probe, "_get", lambda *_args: b'{"state":"off","device_claims_held":false}')
    probe._begin_batch_scope(time.monotonic() + 1)
    probe._end_batch_scope(time.monotonic() + 1)
    assert calls == [
        (b"acquire_exposure_automation", uuids.UUID_EXPOSURE_CONTROLLER, True),
        (b"release_exposure_automation", uuids.UUID_EXPOSURE_CONTROLLER, True),
        ("idle", False),
    ]


def test_between_run_cleanup_accepts_only_the_expected_retained_source_owner(monkeypatch):
    from ipi_ecs.dds.resources import RESOURCE_READY
    probe = SimulationProbe(None, None, None)
    probe._automation_scope = True
    holder = [uuids.UUID_EXPOSURE_CONTROLLER]
    claim = SimpleNamespace(get_state=lambda: b"active", get_requester_uuid=lambda: holder[0])
    status = SimpleNamespace(get_claims=lambda: [claim], get_state=lambda: RESOURCE_READY, get_reason=lambda: b"")
    probe._resources[uuids.UUID_SOURCE_CONTROLLER] = SimpleNamespace(get_status=lambda: complete(status))
    monkeypatch.setattr(probe_module, "CONTROL_PROVIDERS", (uuids.UUID_SOURCE_CONTROLLER,))
    probe._wait_resources_idle(time.monotonic() + 1)
    holder[0] = uuid.uuid4()
    with pytest.raises(TimeoutError, match="idle resource cleanup"):
        probe._wait_resources_idle(time.monotonic() + 0.02)


@pytest.mark.parametrize("unresponsive_stage", ["discovery", "readiness"])
def test_resource_readiness_bounds_reads_and_identifies_unresponsive_provider(monkeypatch, unresponsive_stage):
    provider = uuid.uuid4()
    clock = [0.0]
    resource = SimpleNamespace(get_status=lambda: "readiness")
    handle = SimpleNamespace(get_resource=lambda *_args: "discovery")
    probe = SimulationProbe(None, None, handle)
    waits = []

    def await_read(operation, timeout, label):
        waits.append((operation, timeout, label))
        if operation == unresponsive_stage:
            clock[0] = 31.0
            raise TimeoutError(f"{label} timed out")
        return resource

    monkeypatch.setattr(probe_module, "CONTROL_PROVIDERS", (provider,))
    monkeypatch.setattr(probe_module, "_await", await_read)
    monkeypatch.setattr(probe_module.time, "monotonic", lambda: clock[0])
    with pytest.raises(TimeoutError, match=str(provider)) as failure:
        probe._wait_resources_idle(30.0)
    assert f"control {unresponsive_stage}" in str(failure.value)
    assert all(timeout == 3.0 and str(provider) in label for _, timeout, label in waits)
