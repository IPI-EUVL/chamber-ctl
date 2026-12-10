"""Explicit provider injection and simulation motion without physical devices."""
import threading
import time
from types import SimpleNamespace

import pytest

import chamber_ctl.subsystems.laser as laser
import chamber_ctl.subsystems.sample_motion as sample
import chamber_ctl.subsystems.target_controller as target
from chamber_ctl.subsystems import ljs_target_motion, wf_laser


SIMULATION_DEFAULTS = laser.LaserDefaults(
    target_phase=10.0, skew_rate=20.0, laser_warmup_time=1.0, chopper_startup_time=0.5,
    chopper_settling_time=0.5,
)


class InertDaemon:
    def __init__(self, *args, **kwargs): pass
    def add(self, *args, **kwargs): pass
    def start(self): pass
    def stop(self): pass
    def is_ok(self): return True


@pytest.fixture
def inert_backends(monkeypatch):
    monkeypatch.setattr(sample.daemon, "Daemon", InertDaemon)


def test_sample_motion_reports_busy_immediately_and_finishes_at_target(inert_backends):
    stage = sample.MockStageController()
    stage.move_to(0.2, 3.0)
    assert stage.get_state() == sample.STATE_MOVING
    stage._MockStageController__advance(0.1)
    assert stage.get_position() == pytest.approx([0.05, 1.0])
    assert stage.get_state() == sample.STATE_MOVING
    stage._MockStageController__advance(1.0)
    assert stage.get_position() == [0.2, 3.0]
    assert stage.get_state() == sample.STATE_IDLE
    assert stage.is_enabled()
    position = stage.get_position()
    position[0] = 99
    assert stage.get_position() == [0.2, 3.0]


def test_sample_wait_idle_waits_for_completion(inert_backends):
    stage = sample.MockStageController()
    stage.move_to(0.2, 2.0)
    entered, completed = threading.Event(), threading.Event()
    def waiter():
        entered.set()
        stage.wait_idle()
        completed.set()
    worker = threading.Thread(target=waiter, daemon=True)
    worker.start()
    assert entered.wait(1.0)
    assert not completed.wait(0.02)
    stage._MockStageController__advance(1.0)
    assert completed.wait(1.0)
    worker.join(1.0)


def test_sample_rotational_home_preserves_linear_position_and_replaces_old_target(inert_backends):
    stage = sample.MockStageController()
    stage.move_to(0.5, 8.0)
    stage._MockStageController__advance(2.0)
    stage.move_to(1.0, 20.0)
    stage.home_rot()
    assert stage.get_state() == sample.STATE_HOMING
    stage._MockStageController__advance(2.0)
    assert stage.get_position() == [0.0, 8.0]
    assert stage.get_state() == sample.STATE_IDLE
    stage._MockStageController__advance(10.0)
    assert stage.get_position() == [0.0, 8.0]
    stage.home()
    assert stage.get_state() == sample.STATE_HOMING
    stage._MockStageController__advance(2.0)
    assert stage.get_position() == [0.0, 0.0]
    assert stage.get_state() == sample.STATE_IDLE


def test_sample_slot_move_uses_the_same_motion_and_close_is_offline(inert_backends):
    stage = sample.MockStageController()
    index = stage.slot_to_sample_index(0)
    expected = stage.calc_target_pose_for_sample_index(index, [0.0, 0.0])
    stage.goto_sample(index)
    assert stage.get_state() == sample.STATE_MOVING
    stage._MockStageController__advance(100.0)
    assert stage.get_position() == list(expected)
    stage.move_to(1.0, 2.0)
    stage.close()
    assert stage.get_state() == sample.STATE_OFFLINE
    assert not stage.is_enabled()
    with pytest.raises(ConnectionError):
        stage.wait_idle()


@pytest.mark.parametrize("mode", ["jog", "home", "move"])
def test_target_stop_cancels_all_future_motion(inert_backends, mode):
    motion = target.MockTargetMotion()
    motion.set_raw_position(4.0, 0.7)
    if mode == "jog":
        motion.jog(2.0, 0.2)
    elif mode == "home":
        motion.home()
    else:
        motion.move_to_position(10.0, 2.0, 1.0, 0.1)
    assert motion.is_moving()
    motion._MockTargetMotion__advance(0.1)
    motion.stop()
    stopped = motion.get_position()
    motion._MockTargetMotion__advance(10.0)
    assert motion.get_position() == stopped
    assert motion.get_target_position() == stopped
    assert not motion.is_moving()
    assert not motion.is_jogging()
    assert not motion.is_homing()
    assert motion.ready_for_move()


def test_target_move_clamps_both_axes_and_homing_clears_jog(inert_backends):
    motion = target.MockTargetMotion()
    motion.move_to_position(0.2, -0.3, 1.0, 1.0)
    motion._MockTargetMotion__advance(1.0)
    assert motion.get_position() == (0.2, -0.3)
    assert not motion.is_moving()
    motion.jog(1.0, 1.0)
    motion.home()
    assert not motion.is_jogging()
    assert motion.is_homing()
    motion._MockTargetMotion__advance(100.0)
    assert motion.get_position() == (0.0, 0.0)
    assert not motion.is_homing()
    motion.set_raw_position(3.0, 1.0)
    assert not motion.is_moving()


class LocalSocket:
    def connect(self, address): assert address == ("127.0.0.1", 11751)
    def start(self): pass
    def close(self): pass


class InertDDS:
    def __init__(self, *args, **kwargs): pass
    def when_ready(self): return SimpleNamespace(then=lambda _callback: None)
    def close(self): pass


@pytest.fixture
def isolated_provider_constructors(inert_backends, monkeypatch, tmp_path):
    def physical(*args, **kwargs): pytest.fail("Simulation selected a physical device constructor")
    (tmp_path / "datasets").mkdir()
    monkeypatch.setenv("EUVL_PATH", str(tmp_path))
    monkeypatch.setattr(laser.tcp, "TCPClientSocket", LocalSocket)
    monkeypatch.setattr(laser.client, "DDSClient", InertDDS)
    logger = SimpleNamespace(log=lambda *args, **kwargs: None)
    for module in (laser, sample, target):
        monkeypatch.setattr(module, "LogClient", lambda *args, **kwargs: logger)
    monkeypatch.setattr(wf_laser, "WFLaserSyncProvider", physical)
    monkeypatch.setattr(ljs_target_motion, "LJSerialTargetMotion", physical)
    monkeypatch.setattr(sample, "PiStageController", physical)
    monkeypatch.setattr(sample, "StepperClient", physical)
    monkeypatch.setattr(target.TargetController, "_TargetController__load_profile", lambda self: None)
    return tmp_path


def test_simulation_provider_constructors_never_select_physical_drivers(isolated_provider_constructors):
    source = laser.LaserSyncSubsystem(sync_factory=laser.create_simulated_provider)
    motion = target.TargetMotionController(motion_factory=target.create_simulated_provider)
    target_subsystem = target.TargetController(motion_factory=target.create_simulated_provider)
    stage = sample.SampleMotionSubsystem(stage_factory=sample.create_simulated_provider)
    assert isinstance(source._LaserSyncSubsystem__sync, laser.DummyLaserSyncProvider)
    assert isinstance(motion.get_motion(), target.MockTargetMotion)
    assert isinstance(target_subsystem._TargetController__motion_controller.get_motion(), target.MockTargetMotion)
    assert isinstance(stage._SampleMotionSubsystem__stage, sample.MockStageController)


@pytest.mark.parametrize("module,constructor", [
    (laser, laser.LaserSyncSubsystem),
    (target, target.TargetMotionController),
    (target, target.TargetController),
    (sample, sample.SampleMotionSubsystem),
])
def test_default_construction_resolves_physical_factory_at_runtime(isolated_provider_constructors, monkeypatch, module, constructor):
    selected = []
    simulated = module.create_simulated_provider

    def physical(*args):
        selected.append(args)
        return simulated(*args)

    monkeypatch.setattr(module, "create_hardware_provider", physical)
    monkeypatch.setattr(module, "create_simulated_provider", lambda *_a: pytest.fail("Implicit mock fallback"))

    constructor()

    assert len(selected) == 1


@pytest.mark.parametrize("explicit", [False, True])
@pytest.mark.parametrize("module,constructor,argument,driver", [
    (laser, laser.LaserSyncSubsystem, "sync_factory", "WFLaserSyncProvider"),
    (target, target.TargetMotionController, "motion_factory", "LJSerialTargetMotion"),
    (target, target.TargetController, "motion_factory", "LJSerialTargetMotion"),
    (sample, sample.SampleMotionSubsystem, "stage_factory", "StepperClient"),
])
def test_physical_construction_failure_never_falls_back_to_mock(isolated_provider_constructors, monkeypatch,
                                                              explicit, module, constructor, argument, driver):
    def unavailable(*_args, **_kwargs):
        raise ConnectionError("Physical device unavailable")

    driver_module = {laser: wf_laser, target: ljs_target_motion}.get(module, module)
    monkeypatch.setattr(driver_module, driver, unavailable)
    monkeypatch.setattr(laser, "DummyLaserSyncProvider", lambda *_a: pytest.fail("Implicit laser mock fallback"))
    monkeypatch.setattr(target, "MockTargetMotion", lambda *_a: pytest.fail("Implicit target mock fallback"))
    monkeypatch.setattr(sample, "MockStageController", lambda *_a: pytest.fail("Implicit stage mock fallback"))

    with pytest.raises(ConnectionError, match="Physical device unavailable"):
        constructor(**({argument: module.create_hardware_provider} if explicit else {}))


def test_physical_factories_preserve_driver_arguments(monkeypatch):
    expected, config, logger, client = object(), object(), object(), object()
    calls = []
    monkeypatch.setattr(wf_laser, "WFLaserSyncProvider", lambda: expected)
    monkeypatch.setattr(ljs_target_motion, "LJSerialTargetMotion", lambda *args, **kwargs: calls.append((args, kwargs)) or expected)
    monkeypatch.setattr(sample, "StepperClient", lambda *args: calls.append(args) or client)
    monkeypatch.setattr(sample, "PiStageController", lambda *args: calls.append(args) or expected)

    assert laser.create_hardware_provider() is expected
    assert target.create_hardware_provider(config, logger) is expected
    assert sample.create_hardware_provider(logger) is expected
    assert calls == [((config, logger), {"port": "COM3"}), (sample.PORT, sample.PI_ADDR), (client, logger)]


@pytest.mark.parametrize("module,constructor,arguments", [
    (laser, "LaserSyncSubsystem", {"sync_factory": laser.create_simulated_provider, "defaults": SIMULATION_DEFAULTS}),
    (target, "TargetController", {"motion_factory": target.create_simulated_provider}),
    (sample, "SampleMotionSubsystem", {"stage_factory": sample.create_simulated_provider}),
])
def test_component_entrypoints_forward_selected_providers(monkeypatch, module, constructor, arguments):
    received, closed = [], []
    monkeypatch.setattr(module, constructor, lambda **kwargs: received.append(kwargs) or
                        SimpleNamespace(ok=lambda: False, close=lambda: closed.append(True)))

    module.main(None, **arguments)

    assert received == [arguments]
    assert closed == [True]


def test_mock_worker_threads_finish_motion_and_obey_stop():
    stage = sample.MockStageController()
    motion = target.MockTargetMotion()
    motion.start()
    try:
        stage.move_to(0.03, 0.1)
        motion.jog(0.5, 0.2)
        deadline = time.monotonic() + 2.0
        while (stage.get_state() != sample.STATE_IDLE or motion.get_position()[0] == 0.0) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert stage.get_position() == [0.03, 0.1]
        assert stage.get_state() == sample.STATE_IDLE
        assert motion.get_position()[0] > 0.0
        motion.stop()
        stopped = motion.get_position()
        time.sleep(0.15)
        assert motion.get_position() == stopped
        assert not motion.is_moving()
    finally:
        motion.close()
        stage.close()


def test_new_laser_dataset_uses_injected_defaults(isolated_provider_constructors):
    source = laser.LaserSyncSubsystem(sync_factory=laser.create_simulated_provider, defaults=SIMULATION_DEFAULTS)
    assert source._LaserSyncSubsystem__target_phase == 10.0
    assert source._LaserSyncSubsystem__preinit_phase == 0.0
    assert source._LaserSyncSubsystem__initial_phase == 0.0
    assert source._LaserSyncSubsystem__skew_rate == 20.0
    assert source._LaserSyncSubsystem__laser_warmup_time == 1.0
    assert source._LaserSyncSubsystem__chopper_startup_time == 0.5
    assert source._LaserSyncSubsystem__chopper_settling_time == 0.5


def test_saved_laser_configuration_wins_over_simulation_defaults(isolated_provider_constructors):
    source = laser.LaserSyncSubsystem(sync_factory=laser.create_simulated_provider, defaults=SIMULATION_DEFAULTS)
    source._LaserSyncSubsystem__target_phase = 24.0
    source._LaserSyncSubsystem__preinit_phase = 2.0
    source._LaserSyncSubsystem__skew_rate = 3.0
    source._LaserSyncSubsystem__laser_warmup_time = 7.0
    source._LaserSyncSubsystem__chopper_startup_time = 8.0
    source._LaserSyncSubsystem__chopper_settling_time = 2.5
    source._LaserSyncSubsystem__chopper_output_tolerance_hz = 0.75
    source._LaserSyncSubsystem__save_config()
    restored = laser.LaserSyncSubsystem(sync_factory=laser.create_simulated_provider, defaults=SIMULATION_DEFAULTS)
    assert restored._LaserSyncSubsystem__target_phase == 24.0
    assert restored._LaserSyncSubsystem__preinit_phase == 2.0
    assert restored._LaserSyncSubsystem__skew_rate == 3.0
    assert restored._LaserSyncSubsystem__laser_warmup_time == 7.0
    assert restored._LaserSyncSubsystem__chopper_startup_time == 8.0
    assert restored._LaserSyncSubsystem__chopper_settling_time == 2.5
    assert restored._LaserSyncSubsystem__chopper_output_tolerance_hz == 0.75
    assert restored._LaserSyncSubsystem__sync.get_chopper_output_tolerance_hz() == 0.75


def test_older_laser_config_preserves_existing_fields_and_uses_profile_settling_default(isolated_provider_constructors):
    source = laser.LaserSyncSubsystem(sync_factory=laser.create_simulated_provider, defaults=SIMULATION_DEFAULTS)
    source._LaserSyncSubsystem__target_phase = 24.0
    source._LaserSyncSubsystem__save_config()
    library = laser.db_library.Library(source._LaserSyncSubsystem__SAVE_PATH)
    try:
        record = library.query({"name": "Laser Sync Controller Save State", "limit": 1})[0]
        resource = record.resource("laser_config.bin", "Laser Config", "rb")
        old_values = laser.segment_bytes.decode(resource.read())[:6]
        resource.close()
        resource = record.resource("laser_config.bin", "Laser Config", "wb")
        resource.write(laser.segment_bytes.encode(old_values))
        resource.close()
    finally:
        library.close()
    restored = laser.LaserSyncSubsystem(sync_factory=laser.create_simulated_provider, defaults=SIMULATION_DEFAULTS)
    assert restored._LaserSyncSubsystem__target_phase == 24.0
    assert restored._LaserSyncSubsystem__chopper_settling_time == 0.5
    assert restored._LaserSyncSubsystem__chopper_output_tolerance_hz == 2.0


def test_physical_laser_defaults_remain_unchanged_without_profile(isolated_provider_constructors):
    source = laser.LaserSyncSubsystem(sync_factory=laser.create_simulated_provider)
    assert source._LaserSyncSubsystem__target_phase == 0.0
    assert source._LaserSyncSubsystem__skew_rate == 1.0
    assert source._LaserSyncSubsystem__laser_warmup_time == 5.0
    assert source._LaserSyncSubsystem__chopper_startup_time == 5.0
    assert source._LaserSyncSubsystem__chopper_settling_time == 5.0


def test_simulated_chopper_settling_and_laser_warmup_are_distinct(monkeypatch, inert_backends):
    clock = [0.0]
    monkeypatch.setattr(laser, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    provider = laser.DummyLaserSyncProvider(laser_warmup_time=3.0, chopper_startup_time=1.0, chopper_settling_time=2.0)
    provider.set_chopper_on(True)
    assert provider.set_laser_on(True)[0]
    clock[0] = 1.0
    assert not provider.get_chopper_starting_up()
    assert not provider.get_chopper_settled()
    clock[0] = 3.0
    assert provider.get_chopper_settled()
    assert provider.set_laser_on(True)[0]
    assert provider.get_laser_warming_up()
    clock[0] = 6.0
    assert not provider.get_laser_warming_up()
    provider.set_chopper_frequency_hz(180)
    assert provider.get_laser_on()
    assert not provider.get_chopper_settled()


@pytest.mark.parametrize("value", [-1, float("nan"), float("inf")])
def test_simulated_settling_rejects_invalid_times(inert_backends, value):
    provider = laser.DummyLaserSyncProvider()
    assert not provider.set_chopper_settling_time(value)[0]
    with pytest.raises(ValueError):
        laser.DummyLaserSyncProvider(chopper_settling_time=value)


def test_chopper_output_tolerance_kv_updates_provider_and_saved_setting(isolated_provider_constructors):
    source = laser.LaserSyncSubsystem(sync_factory=laser.create_simulated_provider)
    state, _ = source._LaserSyncSubsystem__on_chopper_output_tolerance_write(None, None, 0.5)
    assert state == laser.magics.TRANSOP_STATE_OK
    assert source._LaserSyncSubsystem__sync.get_chopper_output_tolerance_hz() == 0.5
    assert source._LaserSyncSubsystem__on_chopper_output_tolerance_read(None) == (laser.magics.TRANSOP_STATE_OK, 0.5)
    state, _ = source._LaserSyncSubsystem__on_chopper_output_tolerance_write(None, None, 0)
    assert state == laser.magics.TRANSOP_STATE_REJ
    source._LaserSyncSubsystem__save_config()
    restored = laser.LaserSyncSubsystem(sync_factory=laser.create_simulated_provider)
    assert restored._LaserSyncSubsystem__sync.get_chopper_output_tolerance_hz() == 0.5
