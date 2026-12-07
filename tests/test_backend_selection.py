"""The same subsystem lifecycle uses explicitly selected device factories."""
import pickle
from functools import partial
from types import SimpleNamespace

import pytest

from chamber_ctl.backends import Backend, SIMULATED_CAPTURE_SOURCE
from chamber_ctl.subsystems import lifecycle_manager, uuids


def test_default_backend_preserves_physical_entry_points(monkeypatch):
    monkeypatch.setenv("CHAMBER_BACKEND", "simulation")
    targets = lifecycle_manager.get_subsystem_targets()
    assert targets == lifecycle_manager.get_subsystem_targets(Backend.HARDWARE)
    assert targets[uuids.UUID_LASER_CONTROLLER] is lifecycle_manager.laser.main
    assert targets[uuids.UUID_SOURCE_CONTROLLER] is lifecycle_manager.source_controller.main
    assert targets[uuids.UUID_VACUUM_CONTROLLER] is lifecycle_manager.vacuum.main
    assert targets[uuids.UUID_TARGET_CONTROLLER] is lifecycle_manager.target_controller.main
    assert targets[uuids.UUID_SAMPLE_MOTION_CONTROLLER] is lifecycle_manager.sample_motion.main
    assert targets[uuids.UUID_EUV_ACQUISITION_CONTROLLER] is lifecycle_manager.euv_acquisition_controller.main


def test_simulation_selects_all_device_factories_without_constructing_them(monkeypatch):
    for module in (lifecycle_manager.laser, lifecycle_manager.target_controller, lifecycle_manager.sample_motion,
                   lifecycle_manager.vacuum):
        monkeypatch.setattr(module, "create_hardware_provider", lambda *_args: pytest.fail("Physical factory called"))
    targets = lifecycle_manager.get_subsystem_targets(Backend.SIMULATION)
    laser = targets[uuids.UUID_LASER_CONTROLLER]
    assert laser.func is lifecycle_manager.laser.main
    assert laser.keywords["sync_factory"] is lifecycle_manager.laser.create_simulated_provider
    assert laser.keywords["defaults"].target_phase == 10.0
    assert laser.keywords["defaults"].laser_warmup_time == 1.0
    assert laser.keywords["defaults"].chopper_settling_time == 0.5
    assert targets[uuids.UUID_SOURCE_CONTROLLER].func is lifecycle_manager.source_controller.main
    assert targets[uuids.UUID_SOURCE_CONTROLLER].keywords["backend"] == Backend.SIMULATION
    assert targets[uuids.UUID_VACUUM_CONTROLLER].keywords["provider_factory"] is lifecycle_manager.vacuum.create_simulated_provider
    assert targets[uuids.UUID_TARGET_CONTROLLER].keywords["motion_factory"] is lifecycle_manager.target_controller.create_simulated_provider
    assert targets[uuids.UUID_SAMPLE_MOTION_CONTROLLER].keywords["stage_factory"] is lifecycle_manager.sample_motion.create_simulated_provider
    assert targets[uuids.UUID_EUV_ACQUISITION_CONTROLLER].keywords["source_key"] == SIMULATED_CAPTURE_SOURCE
    hardware = lifecycle_manager.get_subsystem_targets(Backend.HARDWARE)
    for identifier, target in targets.items():
        if not isinstance(target, partial):
            assert target is hardware[identifier]


@pytest.mark.parametrize("backend", list(Backend))
def test_backend_targets_survive_windows_spawn_serialization(backend):
    targets = lifecycle_manager.get_subsystem_targets(backend)
    restored = pickle.loads(pickle.dumps(targets))
    assert restored.keys() == targets.keys()
    for identifier, target in targets.items():
        other = restored[identifier]
        if isinstance(target, partial):
            assert other.func is target.func
            assert other.args == target.args
            assert other.keywords == target.keywords
        else:
            assert other is target


def test_unknown_backend_is_rejected_before_starting_lifecycle(monkeypatch):
    monkeypatch.setattr(lifecycle_manager, "LifecycleManager", lambda *_args: pytest.fail("Started lifecycle"))
    with pytest.raises(ValueError):
        lifecycle_manager.main(None, backend="simulaton")


@pytest.mark.parametrize("backend", list(Backend))
def test_lifecycle_registers_selected_targets(backend, monkeypatch):
    registered, closed = {}, []
    manager = SimpleNamespace(add_subsystem=registered.__setitem__, ok=lambda: False,
                              close=lambda: closed.append(True))
    monkeypatch.setattr(lifecycle_manager, "LifecycleManager", lambda *_args: manager)
    lifecycle_manager.main(None, backend=backend)
    expected = lifecycle_manager.get_subsystem_targets(backend)
    assert registered.keys() == expected.keys()
    for identifier, target in registered.items():
        if isinstance(target, partial):
            assert target.func is expected[identifier].func
            assert target.keywords == expected[identifier].keywords
        else:
            assert target is expected[identifier]
    assert closed == [True]


def test_windows_service_registers_source_vacuum_and_the_same_physical_subsystems(monkeypatch):
    import importlib.util
    from pathlib import Path
    import sys

    # Exercise the service's registration method without installing pywin32,
    # opening SCM, or constructing a service/device on the test host.
    for name in ("win32serviceutil", "win32service", "win32event", "servicemanager"):
        monkeypatch.setitem(sys.modules, name, SimpleNamespace())
    monkeypatch.setitem(sys.modules, "ipi_ecs.services.lifecycle_manager_service",
                        SimpleNamespace(LifecycleManagerService=object))
    monkeypatch.setenv("CHAMBER_BACKEND", "simulation")
    path = Path(lifecycle_manager.__file__).parents[1] / "services" / "lifecycle_manager_service.py"
    spec = importlib.util.spec_from_file_location("_chamber_service_registration_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    registered = {}
    service = object.__new__(module.ChamberLifecycleManagerService)
    service._lifecycle_manager = SimpleNamespace(add_subsystem=registered.__setitem__)
    service.add_subsystems()
    assert registered[uuids.UUID_SOURCE_CONTROLLER] is lifecycle_manager.source_controller.main
    assert registered[uuids.UUID_VACUUM_CONTROLLER] is lifecycle_manager.vacuum.main
    assert registered[uuids.UUID_SAMPLE_MOTION_CONTROLLER] is lifecycle_manager.sample_motion.main
    assert registered[uuids.UUID_EUV_ACQUISITION_CONTROLLER] is lifecycle_manager.euv_acquisition_controller.main
    assert registered == lifecycle_manager.get_subsystem_targets(Backend.HARDWARE)
