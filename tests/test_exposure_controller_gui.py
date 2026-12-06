import json
from types import SimpleNamespace
import uuid

import pytest

import chamber_ctl.gui.exposure_controller as exposure_controller_gui
from chamber_ctl.data.calibration import (
    SOURCE_CALIBRATIONS_TAG,
    PRIMARY_SOURCE_TAG,
    SourceConfiguration,
    SourceCalibrationBinding,
    SourceKey,
    CalibrationProfile,
    CalibrationRepository,
    decode_primary_source_tag,
    source_calibration_for_source,
    source_configuration_from_run_tags,
)
from chamber_ctl.gui.exposure_controller import ExposureControllerGUI, exposure_configuration_state
from chamber_ctl.subsystems.siglent_observer import observer_subsystem_uuid
from chamber_ctl.subsystems.exposure_controller import ExposureSettings
from chamber_ctl.subsystems.euv_acquisition_controller import resolve_acquisition_source_configuration
from ipi_ecs.dds import client


class _Value:
    def __init__(self, value):
        self.value = value

    def get(self, *_args):
        return self.value

    def set(self, value):
        self.value = value


class _RunTagInterface:
    def __init__(self):
        self.tags = None

    def set_run_tags(self, tags):
        self.tags = tags


class _Label:
    def __init__(self):
        self.text = None

    def config(self, *, text):
        self.text = text


class _GridLabel(_Label):
    def __init__(self, *_args, **kwargs):
        super().__init__()
        self.visible = False

    def grid(self, **_kwargs):
        self.visible = True

    def grid_remove(self):
        self.visible = False


class _RemoteHandle:
    def __init__(self):
        self.remotes = []

    def add_remote_kv(self, target, descriptor):
        value = _Value(None)
        self.remotes.append((target, descriptor.get_key(), value))
        return value


class _ReadResult:
    def __init__(self, value=None, state=client.TRANSOP_STATE_PENDING):
        self.value = value
        self.state = state

    def get_state(self):
        return self.state

    def get_value(self):
        return self.value

    def resolve(self, value):
        self.value = value
        self.state = client.TRANSOP_STATE_OK


def test_configuration_state_summarizes_exposure_and_automation_ownership() -> None:
    run_id = uuid.uuid4()

    assert exposure_configuration_state(None, None) == "No exposure running | Settings editable"
    assert exposure_configuration_state(None, "Batch Controller") == (
        "No exposure running | Automation: Batch Controller"
    )
    assert exposure_configuration_state(run_id, "Batch Controller") == f"Exposure active | Run UUID: {run_id}"


def _settings_form(target_type="dose"):
    gui = object.__new__(ExposureControllerGUI)
    gui._ExposureControllerGUI__name_input = _Value("Exposure")
    gui._ExposureControllerGUI__description_input = _Value("Fixture")
    gui._ExposureControllerGUI__target_input = _Value("10")
    gui._ExposureControllerGUI__target_type_var = _Value(target_type)
    gui._ExposureControllerGUI__operator_combo = _Value("Operator")
    gui._ExposureControllerGUI__zr_filter_combo = _Value("Zr")
    gui._ExposureControllerGUI__sample_combo = _Value("1")
    gui._ExposureControllerGUI__sample_type_combo = _Value("Sample")
    gui._ExposureControllerGUI__base_pressure_input = _Value("0")
    gui._ExposureControllerGUI__operating_pressure_input = _Value("0")
    gui._ExposureControllerGUI__flowrate_input = _Value("0")
    gui._ExposureControllerGUI__chopper_frequency_input = _Value("192")
    return gui


def test_current_settings_leaves_legacy_calibration_fields_unselected() -> None:
    gui = _settings_form()
    settings = gui._ExposureControllerGUI__get_current_settings()

    assert settings["calibration_profile_id"] == ""
    assert settings["calibration_revision"] == "0"
    assert all(isinstance(value, str) for value in settings.values())


def test_source_calibration_editor_leaves_run_tags_unchanged_until_apply(monkeypatch) -> None:
    binding = SourceCalibrationBinding("siglent", "scope-1", uuid.uuid4(), 2)
    interface = _RunTagInterface()
    gui = object.__new__(ExposureControllerGUI)
    gui._ExposureControllerGUI__settings_locked = False
    gui._ExposureControllerGUI__root = object()
    gui._ExposureControllerGUI__data_path = "datasets"
    gui._ExposureControllerGUI__source_options_provider = lambda: (SourceKey("siglent", "scope-1"),)
    gui._ExposureControllerGUI__acquisition_status_kv = _Value(
        b'{"configured_source_kind":"red_pitaya","configured_source_id":"board-1"}'
    )
    gui._ExposureControllerGUI__source_calibrations = ()
    gui._ExposureControllerGUI__primary_source = None
    gui._ExposureControllerGUI__source_calibration_options = {}
    gui._ExposureControllerGUI__source_calibration_text = _Value("None")
    gui._ExposureControllerGUI__exp_itf = interface
    call = {}

    def edit(*_args, **kwargs):
        call.update(kwargs)
        return SourceConfiguration((binding,), binding.source_key)

    monkeypatch.setattr(exposure_controller_gui, "edit_source_calibrations", edit)

    gui._ExposureControllerGUI__edit_source_calibrations()

    assert gui._ExposureControllerGUI__source_calibrations == (binding,)
    assert interface.tags is None
    assert set(call["source_options"]) == {
        SourceKey("red_pitaya", "red-pitaya"),
        SourceKey("red_pitaya", "board-1"),
        SourceKey("siglent", "scope-1"),
    }
    assert call["data_path"] == "datasets"


def _calibration_gui(tmp_path, *, with_source=True):
    data_path = tmp_path / "datasets"
    data_path.mkdir()
    calibration = CalibrationProfile(
        uuid.uuid4(), 1, "Test calibration", 0.0, "test-dose-v1", 1, 50.0, 0.14, 0.05,
        provenance="Unit test fixture; not a measured calibration.",
    )
    repository = CalibrationRepository(data_path)
    try:
        repository.create(calibration)
    finally:
        repository.close()
    setup = SimpleNamespace(
        data_path=data_path,
        source_key=SourceKey("simulated", "dds-timing-analytic-seed-1"),
        calibration=calibration,
        settings=ExposureSettings(target_time=3.0, calibration_profile_id=str(calibration.profile_id), calibration_revision=1),
    )
    gui = _settings_form()
    gui._ExposureControllerGUI__exp_itf = _RunTagInterface()
    gui._ExposureControllerGUI__source_calibrations = ()
    gui._ExposureControllerGUI__primary_source = None
    gui._ExposureControllerGUI__applied_source_configuration = None
    gui._ExposureControllerGUI__pending_legacy_calibration = None
    gui._ExposureControllerGUI__initial_read_handles = {}
    gui._ExposureControllerGUI__initial_settings_loaded = False
    gui._ExposureControllerGUI__initial_queue_loaded = False
    gui._ExposureControllerGUI__subsystem = None
    gui._ExposureControllerGUI__source_calibration_text = _Value("None")
    gui._ExposureControllerGUI__data_path = setup.data_path
    gui._ExposureControllerGUI__acquisition_status_kv = _Value(
        json.dumps({"configured_source_kind": setup.source_key.source_kind,
                    "configured_source_id": setup.source_key.source_id}).encode() if with_source else None)
    return gui, setup


def test_legacy_calibration_waits_for_source_then_binds_to_simulator(tmp_path):
    gui, setup = _calibration_gui(tmp_path, with_source=False)
    gui._ExposureControllerGUI__migrate_legacy_calibration(setup.calibration.profile_id, 1)

    assert gui._ExposureControllerGUI__source_calibrations == ()
    assert gui._ExposureControllerGUI__exp_itf.tags is None
    pending_settings = gui._ExposureControllerGUI__get_current_settings()
    assert pending_settings["calibration_profile_id"] == str(setup.calibration.profile_id)
    assert pending_settings["calibration_revision"] == "1"

    gui._ExposureControllerGUI__acquisition_status_kv.value = json.dumps({
        "configured_source_kind": setup.source_key.source_kind,
        "configured_source_id": setup.source_key.source_id,
    }).encode()
    gui._ExposureControllerGUI__sync_initial_calibration()

    configuration = source_configuration_from_run_tags(gui._ExposureControllerGUI__exp_itf.tags)
    assert configuration.primary_source == setup.source_key
    assert configuration.calibration_for(setup.source_key).profile_id == setup.calibration.profile_id
    assert configuration.calibration_for(SourceKey("red_pitaya", "red-pitaya")) is None
    gui._ExposureControllerGUI__validate_start()


def test_initial_settings_reply_defers_binding_until_ui_tick(tmp_path):
    gui, setup = _calibration_gui(tmp_path)
    received = _ReadResult()
    calls = []

    def get(*args):
        calls.append(args)
        return received

    gui._ExposureControllerGUI__subsystem = SimpleNamespace(get_kv=get)
    gui._ExposureControllerGUI__sync_initial_calibration()
    gui._ExposureControllerGUI__sync_initial_calibration()
    received.resolve(setup.settings.encode().encode())

    assert gui._ExposureControllerGUI__source_calibrations == ()
    gui._ExposureControllerGUI__sync_initial_calibration()
    assert gui._ExposureControllerGUI__primary_source == setup.source_key
    assert gui._ExposureControllerGUI__initial_settings_loaded
    assert calls == [(exposure_controller_gui.uuids.UUID_EXPOSURE_CONTROLLER, b"settings", client.KVP_RET_HANDLE)]


def test_initial_settings_read_retries_after_synchronous_disconnect(tmp_path):
    gui, setup = _calibration_gui(tmp_path)
    calls = []

    def get(*_args):
        calls.append(True)
        if len(calls) == 1:
            raise IOError("DDS disconnected")
        return _ReadResult(setup.settings.encode().encode(), client.TRANSOP_STATE_OK)

    gui._ExposureControllerGUI__subsystem = SimpleNamespace(get_kv=get)
    gui._ExposureControllerGUI__sync_initial_calibration()
    assert not gui._ExposureControllerGUI__initial_read_handles
    gui._ExposureControllerGUI__sync_initial_calibration()
    gui._ExposureControllerGUI__sync_initial_calibration()
    assert len(calls) == 2
    assert gui._ExposureControllerGUI__primary_source == setup.source_key
    gui._ExposureControllerGUI__validate_start()


def test_subsystem_ready_callback_does_not_read_queue_or_touch_widgets(monkeypatch):
    gui = object.__new__(ExposureControllerGUI)
    handle = _RemoteHandle()
    handle.add_event_provider = lambda _name: object()

    def forbidden(*_args, **_kwargs):
        pytest.fail("DDS readiness callback must not wait for responses or update widgets")

    monkeypatch.setattr(gui, "_ExposureControllerGUI__refresh_queue_from_remote", forbidden)
    monkeypatch.setattr(gui, "_ExposureControllerGUI__refresh_observer_live_sources", forbidden)
    gui._ExposureControllerGUI__on_got_subsystem(handle)
    assert gui._ExposureControllerGUI__subsystem is handle
    assert any(key == b"acquisition_status" for _, key, _ in handle.remotes)


def test_initial_queue_reply_is_polled_independently_of_settings(tmp_path, monkeypatch):
    gui, setup = _calibration_gui(tmp_path)
    settings_reply = _ReadResult()
    queue_reply = _ReadResult()
    gui._ExposureControllerGUI__queue_list = [b"old"]
    gui._ExposureControllerGUI__subsystem = SimpleNamespace(
        get_kv=lambda _target, key, _ret: settings_reply if key == b"settings" else queue_reply)
    refreshed = []
    monkeypatch.setattr(gui, "_ExposureControllerGUI__refresh_queue_listbox", lambda: refreshed.append(True))

    gui._ExposureControllerGUI__sync_initial_calibration()
    gui._ExposureControllerGUI__sync_initial_queue()
    assert not refreshed
    queue_reply.resolve(b"")
    assert gui._ExposureControllerGUI__queue_list == [b"old"]
    gui._ExposureControllerGUI__sync_initial_queue()
    assert gui._ExposureControllerGUI__queue_list == []
    assert gui._ExposureControllerGUI__initial_queue_loaded
    assert not gui._ExposureControllerGUI__initial_settings_loaded
    assert refreshed == [True]

    settings_reply.resolve(setup.settings.encode().encode())
    gui._ExposureControllerGUI__sync_initial_calibration()
    gui._ExposureControllerGUI__sync_initial_queue()
    assert refreshed == [True]
    gui._ExposureControllerGUI__validate_start()


def test_stalled_initial_settings_read_retries_without_accepting_late_reply(tmp_path, monkeypatch):
    gui, setup = _calibration_gui(tmp_path)
    old_reply = _ReadResult()
    new_reply = _ReadResult(setup.settings.encode().encode(), client.TRANSOP_STATE_OK)
    replies = iter((old_reply, new_reply))
    gui._ExposureControllerGUI__subsystem = SimpleNamespace(get_kv=lambda *_args: next(replies))
    now = [0.0]
    monkeypatch.setattr(exposure_controller_gui.time, "monotonic", lambda: now[0])

    gui._ExposureControllerGUI__sync_initial_calibration()
    now[0] = 5.0
    gui._ExposureControllerGUI__sync_initial_calibration()
    assert not gui._ExposureControllerGUI__initial_read_handles
    old_reply.resolve(b"outdated response")
    gui._ExposureControllerGUI__sync_initial_calibration()
    gui._ExposureControllerGUI__validate_start()


@pytest.mark.parametrize("target_type", ["time", "dose"])
def test_switching_exposure_target_clears_inactive_target_before_setting_new_value(target_type):
    gui = _settings_form(target_type)
    settings = ExposureSettings(target_time=3.0 if target_type == "dose" else 0.0,
                                target_dose=5.0 if target_type == "time" else 0.0)
    for key, value in gui._ExposureControllerGUI__get_current_settings().items():
        settings.set_attr(key, value)
    assert settings.get_target_time() == (10.0 if target_type == "time" else 0.0)
    assert settings.get_target_dose() == (10.0 if target_type == "dose" else 0.0)


def test_apply_preserves_calibration_and_commits_source_tags_only_after_success(tmp_path, monkeypatch):
    gui, setup = _calibration_gui(tmp_path)
    gui._ExposureControllerGUI__migrate_legacy_calibration(setup.calibration.profile_id, 1)
    initial_tags = dict(gui._ExposureControllerGUI__exp_itf.tags)
    repository = CalibrationRepository(setup.data_path)
    revised = setup.calibration.revised(created_at=1.0, notes="User-selected fixture revision")
    try:
        repository.save_revision(revised)
    finally:
        repository.close()
    binding = SourceCalibrationBinding(setup.source_key.source_kind, setup.source_key.source_id, revised.profile_id, revised.revision)
    gui._ExposureControllerGUI__source_calibrations = (binding,)
    gui._ExposureControllerGUI__primary_source = binding.source_key
    gui._ExposureControllerGUI__settings_locked = False
    gui._ExposureControllerGUI__root = object()
    monkeypatch.setattr(gui, "_ExposureControllerGUI__sync_settings_from_run_state", lambda: None)
    writes = []
    gui._ExposureControllerGUI__exp_ctl = SimpleNamespace(
        do_update_settings=lambda settings, **kwargs: writes.append((settings, kwargs["on_applied"])))

    with pytest.raises(ValueError, match="have not been applied"):
        gui._ExposureControllerGUI__validate_start()
    gui._ExposureControllerGUI__on_apply_settings()

    settings, applied = writes[0]
    assert settings["calibration_profile_id"] == str(revised.profile_id)
    assert settings["calibration_revision"] == str(revised.revision)
    assert gui._ExposureControllerGUI__exp_itf.tags == initial_tags
    with pytest.raises(ValueError, match="have not been applied"):
        gui._ExposureControllerGUI__validate_start()
    applied()
    gui._ExposureControllerGUI__validate_start()
    tags = gui._ExposureControllerGUI__exp_itf.tags
    assert source_configuration_from_run_tags(tags).calibration_for(setup.source_key) == binding
    encoded = gui._ExposureControllerGUI__settings_to_bytes(settings)
    assert resolve_acquisition_source_configuration(
        ExposureSettings.decode(encoded.decode()), tags, setup.source_key, setup.data_path,
    ) == (setup.source_key, revised)
    # Later run/form refreshes must preserve the user's applied revision.
    gui._ExposureControllerGUI__migrate_legacy_calibration(setup.calibration.profile_id, 1)
    assert gui._ExposureControllerGUI__exp_itf.tags == tags


def test_source_preflight_rejects_wrong_control_source_before_any_prepare(tmp_path):
    gui, setup = _calibration_gui(tmp_path)
    binding = SourceCalibrationBinding("red_pitaya", "red-pitaya", setup.calibration.profile_id, 1)
    gui._ExposureControllerGUI__source_calibrations = (binding,)
    gui._ExposureControllerGUI__primary_source = binding.source_key
    gui._ExposureControllerGUI__applied_source_configuration = SourceConfiguration((binding,), binding.source_key)
    with pytest.raises(ValueError, match="No calibration is selected.*simulated/dds-timing-analytic-seed-1"):
        gui._ExposureControllerGUI__validate_start()
    assert gui._ExposureControllerGUI__exp_itf.tags is None


def test_exposure_status_preserves_zero_runtime_from_acquisition_status() -> None:
    gui = object.__new__(ExposureControllerGUI)
    gui._ExposureControllerGUI__acquisition_status_kv = _Value(
        b'{"state":"running","transmitting_runtime_seconds":0.0}'
    )

    status = gui._ExposureControllerGUI__get_acquisition_status()

    assert status["transmitting_runtime_seconds"] == 0.0


def test_exposure_live_labels_fall_back_to_acquisition_status_metrics() -> None:
    gui = object.__new__(ExposureControllerGUI)
    gui._ExposureControllerGUI__acquisition_status_kv = _Value(
        b'{"state":"running","accumulated_dose_mj_cm2":2.5,"transmitting_runtime_seconds":0.0,'
        b'"dose_rate_mj_cm2_s":1.25,"dose_rate_window_seconds":0.5}'
    )
    gui._ExposureControllerGUI__dose_kv = _Value(0.0)
    gui._ExposureControllerGUI__time_kv = _Value(99.0)
    gui._ExposureControllerGUI__status_dose_value = _Label()
    gui._ExposureControllerGUI__status_time_value = _Label()
    gui._ExposureControllerGUI__live_dose_text = _Value(None)
    gui._ExposureControllerGUI__live_dose_rate_text = _Value(None)
    gui._ExposureControllerGUI__live_dose_rate_window_text = _Value(None)
    gui._ExposureControllerGUI__live_runtime_text = _Value(None)
    gui._ExposureControllerGUI__status_control_source_value = _Label()
    gui._ExposureControllerGUI__live_sources_frame = None
    gui._ExposureControllerGUI__subsystem = None
    gui._ExposureControllerGUI__observer_live_kvs = {}
    gui._ExposureControllerGUI__observer_live_labels = {}
    gui._ExposureControllerGUI__source_calibrations = ()
    gui._ExposureControllerGUI__source_options_provider = None
    gui._ExposureControllerGUI__primary_source = None
    gui._ExposureControllerGUI__status_acquisition_value = None
    gui._ExposureControllerGUI__status_laser_value = None
    gui._ExposureControllerGUI__status_chopper_value = None
    gui._ExposureControllerGUI__status_chopper_phase_value = None
    gui._ExposureControllerGUI__status_target_value = None
    gui._ExposureControllerGUI__status_target_time_value = None
    gui._ExposureControllerGUI__laser_status_canvas = None
    gui._ExposureControllerGUI__root = None

    gui._ExposureControllerGUI__update_live_status()

    assert gui._ExposureControllerGUI__status_dose_value.text == "2.50 mJ/cm²"
    assert gui._ExposureControllerGUI__status_time_value.text == "0.00 s"
    assert gui._ExposureControllerGUI__live_dose_text.value == "2.50 mJ/cm2"
    assert gui._ExposureControllerGUI__live_dose_rate_text.value == "1.250 mJ/cm2/s"
    assert gui._ExposureControllerGUI__live_dose_rate_window_text.value == "500 ms rolling"
    assert gui._ExposureControllerGUI__live_runtime_text.value == "Transmitting time: 0.00 s"


def test_exposure_subscribes_to_source_qualified_observer_live_values() -> None:
    source = SourceKey("siglent", "scope-1")
    handle = _RemoteHandle()
    gui = object.__new__(ExposureControllerGUI)
    gui._ExposureControllerGUI__subsystem = handle
    gui._ExposureControllerGUI__observer_live_kvs = {}
    gui._ExposureControllerGUI__source_calibrations = ()
    gui._ExposureControllerGUI__source_options_provider = lambda: (source,)
    gui._ExposureControllerGUI__acquisition_status_kv = _Value(
        b'{"source_kind":"red_pitaya","source_id":"red-pitaya"}'
    )

    gui._ExposureControllerGUI__refresh_observer_live_sources()

    assert [(target, key) for target, key, _value in handle.remotes] == [
        (observer_subsystem_uuid(source), b"cur_dose"),
        (observer_subsystem_uuid(source), b"cur_time"),
    ]




def test_exposure_renders_control_and_default_observer_live_rows(monkeypatch) -> None:
    source = SourceKey("siglent", "scope-1")
    binding = SourceCalibrationBinding(source.source_kind, source.source_id, uuid.uuid4(), 1)
    gui = object.__new__(ExposureControllerGUI)
    gui._ExposureControllerGUI__status_dose_value = _Label()
    gui._ExposureControllerGUI__status_time_value = _Label()
    gui._ExposureControllerGUI__status_control_source_value = _Label()
    gui._ExposureControllerGUI__live_sources_frame = object()
    gui._ExposureControllerGUI__observer_live_labels = {}
    gui._ExposureControllerGUI__observer_live_kvs = {source: (_Value(7.5), _Value(1.25))}
    gui._ExposureControllerGUI__source_calibrations = (binding,)
    gui._ExposureControllerGUI__source_options_provider = lambda: (source,)
    gui._ExposureControllerGUI__primary_source = source
    gui._ExposureControllerGUI__acquisition_status_kv = _Value(
        b'{"source_kind":"red_pitaya","source_id":"red-pitaya"}'
    )
    monkeypatch.setattr(exposure_controller_gui.ttk, "Label", _GridLabel)

    gui._ExposureControllerGUI__update_live_source_rows(2.5, 0.5)

    assert gui._ExposureControllerGUI__status_control_source_value.text == (
        "red_pitaya/red-pitaya (control)"
    )
    assert gui._ExposureControllerGUI__status_dose_value.text == "2.50 mJ/cm²"
    assert gui._ExposureControllerGUI__status_time_value.text == "0.50 s"
    observer_labels = gui._ExposureControllerGUI__observer_live_labels[source]
    assert [label.text for label in observer_labels] == [
        "siglent/scope-1 (default)",
        "7.50 mJ/cm²",
        "1.25 s",
    ]
    assert all(label.visible for label in observer_labels)
