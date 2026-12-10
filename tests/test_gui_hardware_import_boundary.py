"""Remote clients must not load the local instrument drivers."""
import importlib
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest


def test_remote_gui_and_shared_status_work_without_hardware_packages(tmp_path):
    source = str(Path(__file__).resolve().parents[1] / "src")
    environment = dict(os.environ)
    environment["EUVL_PATH"] = str(tmp_path)
    environment["PYTHONPATH"] = os.pathsep.join(filter(None, (source, environment.get("PYTHONPATH"))))
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    command = """
import importlib
import importlib.abc
import pickle
import socket
import sys

blocked = {
    'serial', 'pyvisa', 'scipy', 'labjack', 'sample_stage_ctl',
    'board', 'busio', 'RPi', 'adafruit_pcf8574',
    'chamber_ctl.subsystems.wf_laser',
    'chamber_ctl.subsystems.ljs_target_motion',
}

class NoHardwareImports(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if any(fullname == name or fullname.startswith(name + '.') for name in blocked):
            if fullname.startswith('chamber_ctl.'):
                raise AssertionError('Remote GUI imported local hardware: ' + fullname)
            raise ModuleNotFoundError('Hardware package is not installed: ' + fullname, name=fullname)

def no_connection(*args, **kwargs):
    raise AssertionError('Importing a remote GUI attempted a network connection')

socket.socket.connect = no_connection
socket.create_connection = no_connection
sys.meta_path.insert(0, NoHardwareImports())
assert not any(name in sys.modules for name in blocked)
# Central imports all of its panels and their shared widgets. The other entry
# points below cover the standalone/legacy GUIs and the lazy analysis window.
for name in (
    'chamber_ctl.gui.central',
    'chamber_ctl.gui.experiments_gui',
    'chamber_ctl.gui.langmuir_analysis',
    'chamber_ctl.gui.vacuum_alarm',
    'chamber_ctl.gui.development_gui',
    'chamber_ctl.gui.dosage',
    'chamber_ctl.gui.run_status',
):
    importlib.import_module(name)
assert not any(name in sys.modules for name in blocked)

from chamber_ctl.subsystems.laser import LaserSyncStatus
from chamber_ctl.subsystems.target_controller import TargetMotionControllerState
assert LaserSyncStatus.__module__ == 'chamber_ctl.subsystems.laser'
assert TargetMotionControllerState.__module__ == 'chamber_ctl.subsystems.target_controller'
laser = LaserSyncStatus(False, False, False, False, 2.0, 3.0)
target = TargetMotionControllerState((1., 2.), (3., 4.), False, False, False, False, 0., 0, (1., 2.))
for value in (laser, target):
    restored = type(value).decode(value.encode())
    assert type(restored) is type(value)
    assert vars(restored) == vars(value)
    assert type(pickle.loads(pickle.dumps(value))) is type(value)

# Exercise the actual plotting widget; it does not need the legacy scope reader.
import tkinter as tk
import numpy as np
from chamber_ctl.interfaces.scope_interface import PhosphorScopeTk
root = tk.Tk()
root.withdraw()
scope = None
try:
    scope = PhosphorScopeTk(root, grid_shape=(10, 10))
    scope.push(np.array([[0., 1.], [1e-6, 2.]]))
    assert scope.buf.sum() > 0
finally:
    if scope is not None:
        scope.close()
    root.destroy()

# Hosting a physical device remains an explicit operation with an actionable
# missing-extra error, rather than an implicit fallback to simulation.
blocked.discard('chamber_ctl.subsystems.wf_laser')
blocked.discard('chamber_ctl.subsystems.ljs_target_motion')
from chamber_ctl.subsystems import laser, target_controller
for factory, args in ((laser.create_hardware_provider, ()),
                      (target_controller.create_hardware_provider, (None, None))):
    try:
        factory(*args)
    except ModuleNotFoundError as exc:
        assert 'ipi-chamber-ctl[hardware]' in str(exc), str(exc)
    else:
        raise AssertionError('Physical device factory did not require its drivers')
"""
    result = subprocess.run(
        [sys.executable, "-c", command], env=environment,
        capture_output=True, text=True, check=False, timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_explicit_legacy_provider_exports_remain_the_same_classes():
    from chamber_ctl.interfaces import scope_interface
    from chamber_ctl.subsystems import laser, target_controller
    from chamber_ctl.subsystems.oscilloscope import OscilloscopeStream, ScopeReader
    from chamber_ctl.subsystems.ljs_target_motion import LJSerialTargetMotion
    from chamber_ctl.subsystems.wf_laser import WFLaserSyncProvider

    assert laser.WFLaserSyncProvider is WFLaserSyncProvider
    assert target_controller.LJSerialTargetMotion is LJSerialTargetMotion
    assert scope_interface.OscilloscopeStream is OscilloscopeStream
    assert scope_interface.ScopeReader is ScopeReader


@pytest.mark.parametrize("host", ["127.0.0.1", "chamber.example"])
@pytest.mark.parametrize("module_name, constructor_name", [
    ("chamber_ctl.interfaces.target_controller_interface", "TargetClient"),
    ("chamber_ctl.gui.sample_motion_gui", "SampleMotionDDSClient"),
    ("chamber_ctl.gui.development_gui", "DevelopmentMetricsDDSClient"),
])
def test_remote_client_routes_logging_and_dds_to_the_same_host(monkeypatch, host, module_name, constructor_name):
    module = importlib.import_module(module_name)
    log_endpoints, dds_endpoints, closed = [], [], []

    class Socket:
        def connect(self, endpoint): log_endpoints.append(endpoint)
        def start(self): pass
        def close(self): closed.append("logger")

    class DDS:
        def __init__(self, identifier, *, ip, logger, port=11750):
            dds_endpoints.append((ip, port))
        def when_ready(self): return SimpleNamespace(then=lambda callback: None)
        def close(self): closed.append("dds")

    class Daemon:
        def __init__(self, *args, **kwargs): pass
        def add(self, *args, **kwargs): pass
        def start(self): pass
        def stop(self): pass

    monkeypatch.setattr(module, "ECS_IP", host)
    monkeypatch.setattr(module.tcp, "TCPClientSocket", Socket)
    monkeypatch.setattr(module.client, "DDSClient", DDS)
    if hasattr(module, "daemon"):
        monkeypatch.setattr(module.daemon, "Daemon", Daemon)
    instance = getattr(module, constructor_name)()
    try:
        assert log_endpoints == [(host, 11751)]
        assert dds_endpoints == [(host, 11750)]
    finally:
        instance.close()
    assert sorted(closed) == ["dds", "logger"]
