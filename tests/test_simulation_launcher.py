"""Supervisor boundaries using fake sockets and processes, never hardware."""

import json
import os
from pathlib import Path
import subprocess
import sys
from types import ModuleType, SimpleNamespace

import pytest

from chamber_ctl import simulation


def test_environment_overrides_local_endpoints_without_rewriting_unrelated_settings(monkeypatch, tmp_path):
    environment = dict(os.environ)
    environment.update(ECS_HOST="192.0.2.1", ECS_PORT="9999", EUVL_PATH="physical-data",
                       EUV_ACQUISITION_HOST="192.0.2.2", KEEP_THIS_SETTING="unchanged")
    monkeypatch.setattr(simulation.os, "environ", environment)
    monkeypatch.setattr(simulation.sys, "path", list(sys.path))
    root = tmp_path / "simulation"
    simulation.configure_environment(root)
    simulation.configure_environment(root)
    assert environment["EUVL_PATH"] == str(root.resolve())
    assert environment["ECS_HOST"] == environment["EUV_ACQUISITION_HOST"] == "127.0.0.1"
    assert environment["ECS_PORT"] == "11750" and environment["ECS_LOG_PORT"] == "11751"
    assert environment["EUV_ACQUISITION_CONTROL_PORT"] == "11760"
    assert environment["EUV_ACQUISITION_ARTIFACT_PORT"] == "11761"
    assert environment["ECS_LOG_DIR"] == environment["IPI_ECS_LOG_DIR"] == str(root.resolve() / "logs" / "journal")
    assert environment["KEEP_THIS_SETTING"] == "unchanged"
    assert not root.exists()  # Configuration does not initialize data or services.
    stage = str(Path(simulation.__file__).resolve().parents[2] / "sample-stage-ctl" / "src")
    if Path(stage).is_dir():
        assert simulation.sys.path.count(stage) == 1


def test_child_configuration_does_not_change_its_parent_environment(monkeypatch, tmp_path):
    monkeypatch.setenv("ECS_HOST", "192.0.2.10")
    monkeypatch.setenv("EUVL_PATH", "parent-data-root")
    source = str(Path(simulation.__file__).resolve().parents[1])
    environment = dict(os.environ)
    environment["PYTHONPATH"] = source
    command = (
        "import json,os,sys; from chamber_ctl.simulation import configure_environment; "
        "configure_environment(sys.argv[1]); "
        "print(json.dumps({key:os.environ[key] for key in ('ECS_HOST','EUVL_PATH')}))"
    )
    child = subprocess.run([sys.executable, "-c", command, str(tmp_path)], env=environment,
                           capture_output=True, text=True, check=True, timeout=10)
    assert json.loads(child.stdout) == {"ECS_HOST": "127.0.0.1", "EUVL_PATH": str(tmp_path.resolve())}
    assert os.environ["ECS_HOST"] == "192.0.2.10"
    assert os.environ["EUVL_PATH"] == "parent-data-root"


def test_fresh_configuration_imports_use_isolated_data_without_constructing_devices(tmp_path):
    source = str(Path(simulation.__file__).resolve().parents[1])
    environment = dict(os.environ)
    environment.update(ECS_HOST="192.0.2.10", EUVL_PATH="physical-data-root")
    environment["PYTHONPATH"] = os.pathsep.join(filter(None, (source, environment.get("PYTHONPATH"))))
    command = """
import json, os, socket, sys
def forbidden(*args, **kwargs):
    raise AssertionError('Configuration verification attempted device construction or network access')
socket.socket.connect = forbidden
socket.create_connection = forbidden
from chamber_ctl.simulation import configure_environment, verify_simulation_configuration
configure_environment(sys.argv[1])
from chamber_ctl.subsystems import lifecycle_manager, laser, sample_motion, target_controller
laser.WFLaserSyncProvider = laser.DummyLaserSyncProvider = forbidden
sample_motion.StepperClient = sample_motion.PiStageController = sample_motion.MockStageController = forbidden
target_controller.LJSerialTargetMotion = target_controller.MockTargetMotion = forbidden
lifecycle_manager.LifecycleManager = forbidden
verify_simulation_configuration()
from chamber_ctl.gui.central import DEFAULT_DATA_PATH
print(json.dumps({'data_root': os.environ['EUVL_PATH'], 'gui': DEFAULT_DATA_PATH}))
"""
    child = subprocess.run([sys.executable, "-c", command, str(tmp_path)], env=environment,
                           capture_output=True, text=True, check=False, timeout=20)
    assert child.returncode == 0, child.stderr
    expected = str(tmp_path.resolve() / "datasets")
    assert json.loads(child.stdout.splitlines()[-1]) == {"data_root": str(tmp_path.resolve()), "gui": expected}
    assert not list(tmp_path.iterdir())


def _unused_device_main(_stop=None):
    raise AssertionError("Configuration checks must not construct device providers")


def test_configuration_check_requests_explicit_simulation_without_constructing_devices(monkeypatch):
    from chamber_ctl.backends import Backend
    calls = []
    lifecycle = ModuleType("chamber_ctl.subsystems.lifecycle_manager")
    def targets(*, backend):
        calls.append(backend)
        return {simulation.uuid.uuid4(): _unused_device_main}
    lifecycle.get_subsystem_targets = targets
    monkeypatch.setitem(sys.modules, lifecycle.__name__, lifecycle)
    simulation.verify_simulation_configuration()
    assert calls == [Backend.SIMULATION]


@pytest.mark.parametrize("targets", [
    {}, {"invalid subsystem UUID": _unused_device_main}, {simulation.uuid.uuid4(): None},
])
def test_configuration_check_rejects_invalid_lifecycle_targets(monkeypatch, targets):
    lifecycle = ModuleType("chamber_ctl.subsystems.lifecycle_manager")
    lifecycle.get_subsystem_targets = lambda **_kwargs: targets
    monkeypatch.setitem(sys.modules, lifecycle.__name__, lifecycle)
    with pytest.raises(RuntimeError, match="Simulation lifecycle"):
        simulation.verify_simulation_configuration()


def test_configuration_check_rejects_non_picklable_spawn_target(monkeypatch):
    lifecycle = ModuleType("chamber_ctl.subsystems.lifecycle_manager")
    lifecycle.get_subsystem_targets = lambda **_kwargs: {simulation.uuid.uuid4(): lambda: None}
    monkeypatch.setitem(sys.modules, lifecycle.__name__, lifecycle)
    with pytest.raises((AttributeError, simulation.pickle.PicklingError)):
        simulation.verify_simulation_configuration()


def test_lifecycle_child_explicitly_selects_simulation_backend(monkeypatch, tmp_path):
    from chamber_ctl.backends import Backend
    (tmp_path / "logs").mkdir()
    calls = []
    stop = object()
    lifecycle = ModuleType("chamber_ctl.subsystems.lifecycle_manager")
    lifecycle.main = lambda event, *, backend: calls.append((event, backend))
    monkeypatch.setitem(sys.modules, lifecycle.__name__, lifecycle)
    monkeypatch.setattr(simulation.signal, "signal", lambda *_args: None)
    monkeypatch.setattr(simulation, "configure_environment", lambda root: None)
    simulation._run_component("lifecycle", stop, tmp_path)
    assert calls == [(stop, Backend.SIMULATION)]


class Socket:
    def __init__(self, trace, busy=None):
        self.trace, self.busy, self.closed = trace, busy, False
    def __enter__(self): return self
    def __exit__(self, *_error):
        self.closed = True
        self.trace.append(("socket-close",))
    def setsockopt(self, *args): self.trace.append(("socket-option", *args))
    def bind(self, address):
        self.trace.append(("bind", address))
        if address[1] == self.busy:
            raise OSError("address already in use")


@pytest.mark.parametrize("busy", [None, 11761])
def test_port_guard_binds_without_contacting_any_existing_server(monkeypatch, busy):
    trace, sockets = [], []

    def create(*_args):
        value = Socket(trace, busy)
        sockets.append(value)
        return value

    monkeypatch.setattr(simulation.socket, "socket", create)
    monkeypatch.setattr(simulation.socket, "create_connection", lambda *_args, **_kwargs: pytest.fail("Port guard connected to a service"))
    if busy is None:
        simulation.check_ports_available((11760, 11761))
    else:
        with pytest.raises(RuntimeError, match="11761"):
            simulation.check_ports_available((11760, 11761))
    assert [entry for entry in trace if entry[0] == "bind"] == [
        ("bind", ("127.0.0.1", 11760)), ("bind", ("127.0.0.1", 11761)),
    ]
    assert all(value.closed for value in sockets)


class Stop:
    def __init__(self, name, trace): self.name, self.trace, self.stopped = name, trace, False
    def set(self):
        self.stopped = True
        self.trace.append(("stop", self.name))


class Process:
    def __init__(self, name, stop, trace, alive=True):
        self.name, self.stop, self.trace, self.alive = name, stop, trace, alive
        self.exitcode, self.pid = 7, 12345
    def start(self): self.trace.append(("start", self.name))
    def is_alive(self): return self.alive
    def join(self, timeout):
        self.trace.append(("join", self.name, timeout))
        if self.stop.stopped:
            self.alive = False
    def close(self): self.trace.append(("close", self.name))


def runtime(monkeypatch, tmp_path, trace, *, alive=True):
    def event(): return Stop("pending", trace)
    def process(*, target, args, name):
        component, stop, root = args
        assert target is simulation._run_component and root == str(tmp_path.resolve())
        assert name == f"sim-{component}"
        stop.name = component
        return Process(component, stop, trace, alive)
    context = SimpleNamespace(Event=event, Process=process)

    def get_context(method):
        assert method == "spawn"
        return context

    monkeypatch.setattr(simulation.multiprocessing, "get_context", get_context)
    return simulation.Simulation(tmp_path)


def test_start_tracks_child_before_probing_its_local_port(monkeypatch, tmp_path):
    trace = []
    instance = runtime(monkeypatch, tmp_path, trace)

    def connect(address, timeout):
        assert len(instance.children) == 1
        trace.append(("connect", address, timeout))
        return Socket(trace)

    monkeypatch.setattr(simulation.socket, "create_connection", connect)
    process = instance.start("capture", (11760, 11761))
    assert trace[:3] == [("start", "capture"), ("connect", ("127.0.0.1", 11760), 0.2), ("socket-close",)]
    assert instance.children[0][1] is process
    instance.close()


def test_dead_child_is_rejected_before_a_readiness_connection(monkeypatch, tmp_path):
    trace = []
    instance = runtime(monkeypatch, tmp_path, trace, alive=False)
    monkeypatch.setattr(simulation.socket, "create_connection", lambda *_args, **_kwargs: pytest.fail("Connected after child exit"))
    with pytest.raises(RuntimeError, match="capture exited with 7"):
        instance.start("capture", (11760,))
    assert len(instance.children) == 1
    instance.close()


def test_failed_readiness_keeps_child_tracked_for_cleanup(monkeypatch, tmp_path):
    trace = []
    instance = runtime(monkeypatch, tmp_path, trace)
    clock = iter((100.0, 116.0))
    monkeypatch.setattr(simulation.time, "monotonic", lambda: next(clock))

    def refused(*_args, **_kwargs): raise OSError("not listening")

    monkeypatch.setattr(simulation.socket, "create_connection", refused)
    with pytest.raises(TimeoutError, match="capture did not listen"):
        instance.start("capture", (11760,))
    assert len(instance.children) == 1
    instance.close()
    assert ("stop", "capture") in trace


def test_shutdown_drains_gui_and_lifecycle_before_capture_and_infrastructure():
    trace = []
    instance = object.__new__(simulation.Simulation)
    instance.children = []
    for name in ("logger", "dds", "capture", "lifecycle", "gui"):
        stop = Stop(name, trace)
        instance.children.append((name, Process(name, stop, trace), stop))
    instance.close()
    assert [entry[1] for entry in trace if entry[0] == "stop"] == ["gui", "lifecycle", "capture", "dds", "logger"]
    assert [entry for entry in trace if entry[0] == "join"] == [
        ("join", "gui", 3), ("join", "lifecycle", 30), ("join", "capture", 30),
        ("join", "dds", 30), ("join", "logger", 30),
    ]
    assert instance.children == []


@pytest.fixture
def launcher(monkeypatch, tmp_path):
    harness = SimpleNamespace(trace=[], root=tmp_path, fail_start=None, fail_probe_close=False)
    trace = harness.trace
    monkeypatch.setattr(simulation, "configure_environment", lambda root: trace.append(("environment", root)))
    monkeypatch.setattr(simulation, "verify_simulation_configuration", lambda: trace.append(("backends",)))
    monkeypatch.setattr(simulation, "check_ports_available", lambda ports: trace.append(("ports", tuple(ports))))
    monkeypatch.setattr(simulation, "verify_existing_services", lambda: trace.append(("existing-services",)))

    setup_module = ModuleType("chamber_ctl.simulation_setup")
    probe_module = ModuleType("chamber_ctl.simulation_probe")
    lock_module = ModuleType("portalocker")
    setup = SimpleNamespace(data_root=tmp_path, data_path=tmp_path / "datasets")

    def prepare(root):
        trace.append(("prepare", root))
        return setup

    class Probe:
        def smoke_test(self):
            trace.append(("smoke",))
            return {"passed": True}
        def close(self):
            trace.append(("probe-close",))
            if harness.fail_probe_close:
                raise RuntimeError("probe close failed")

    def connect(value):
        assert value is setup
        trace.append(("prepare-probe",))
        return Probe()

    class Runtime:
        def __init__(self, root):
            assert root == tmp_path
            trace.append(("runtime",))
        def start(self, name, ports=()):
            trace.append(("start", name, tuple(ports)))
            if harness.fail_start == name:
                raise RuntimeError("child startup failed")
            return SimpleNamespace(is_alive=lambda: False)
        def close(self): trace.append(("runtime-close",))

    class Lock:
        def __init__(self, path, timeout):
            assert Path(path) == tmp_path / ".simulation.lock" and timeout == 0
        def __enter__(self): trace.append(("lock",))
        def __exit__(self, *_error): trace.append(("unlock",))

    setup_module.prepare_simulation = prepare
    probe_module.connect_and_prepare = connect
    lock_module.Lock = Lock
    monkeypatch.setitem(sys.modules, setup_module.__name__, setup_module)
    monkeypatch.setitem(sys.modules, probe_module.__name__, probe_module)
    monkeypatch.setitem(sys.modules, lock_module.__name__, lock_module)
    monkeypatch.setattr(simulation, "Simulation", Runtime)
    return harness


@pytest.mark.parametrize("isolated", [False, True])
def test_check_only_uses_requested_service_mode_without_starting_or_preparing(launcher, isolated):
    arguments = ["--check", "--data-root", str(launcher.root)]
    if isolated:
        arguments.append("--isolated-services")
    assert simulation.main(arguments) == 0
    trace = launcher.trace
    assert ("ports", simulation.PORTS if isolated else (11760, 11761)) in trace
    assert (("existing-services",) in trace) is not isolated
    assert not any(entry[0] in ("prepare", "runtime", "start") for entry in trace)


def test_default_data_root_remains_the_workspaces_simulation_directory(launcher):
    assert simulation.main(["--check"]) == 0
    expected = Path(simulation.__file__).resolve().parents[3] / "simulation-data"
    assert launcher.trace[0] == ("environment", expected)


@pytest.mark.parametrize("isolated", [False, True])
def test_smoke_startup_reuses_services_by_default_and_closes_only_owned_processes(launcher, isolated):
    arguments = ["--smoke-test", "--data-root", str(launcher.root)]
    if isolated:
        arguments.append("--isolated-services")
    assert simulation.main(arguments) == 0
    expected = ([('start', 'logger', (11751,)), ('start', 'dds', (11750,))] if isolated else [])
    expected += [('start', 'capture', (11760, 11761)), ('start', 'lifecycle', ())]
    assert [entry for entry in launcher.trace if entry[0] == "start"] == expected
    assert launcher.trace[-3:] == [("probe-close",), ("runtime-close",), ("unlock",)]
    assert json.loads((launcher.root / "smoke-result.json").read_text()) == {"passed": True}


def test_busy_capture_port_aborts_before_contacting_reused_services_or_preparing_data(launcher, monkeypatch):
    def busy(_ports): raise RuntimeError("11760 already occupied")

    monkeypatch.setattr(simulation, "check_ports_available", busy)
    with pytest.raises(RuntimeError, match="11760"):
        simulation.main(["--smoke-test", "--data-root", str(launcher.root)])
    assert not any(entry[0] in ("existing-services", "prepare", "runtime", "start") for entry in launcher.trace)


def test_startup_failure_still_closes_previously_started_children(launcher):
    launcher.fail_start = "lifecycle"
    with pytest.raises(RuntimeError, match="child startup failed"):
        simulation.main(["--smoke-test", "--data-root", str(launcher.root)])
    assert launcher.trace[-2:] == [("runtime-close",), ("unlock",)]
    assert not any(entry[0] == "prepare-probe" for entry in launcher.trace)


def test_probe_close_failure_does_not_skip_child_shutdown(launcher):
    launcher.fail_probe_close = True
    with pytest.raises(RuntimeError, match="probe close failed"):
        simulation.main(["--smoke-test", "--data-root", str(launcher.root)])
    assert launcher.trace[-3:] == [("probe-close",), ("runtime-close",), ("unlock",)]
