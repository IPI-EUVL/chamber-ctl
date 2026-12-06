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
    monkeypatch.setattr(probe, "_assert_acquisition", lambda _deadline: {"state": "idle"})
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
        assert trace == ["idle", "prepare", "finalized", "idle", "prepare", "finalized", "idle"]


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
    monkeypatch.setattr(probe, "_wait_resources_idle", lambda _deadline: None)
    monkeypatch.setattr(probe, "_smoke_exposure", lambda _deadline: next(reports))
    with pytest.raises(RuntimeError, match="Consecutive exposures reused"):
        probe.smoke_test()
