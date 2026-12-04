import uuid

import chamber_ctl.gui.exposure_controller as exposure_controller_gui
from chamber_ctl.data.calibration import (
    SOURCE_CALIBRATIONS_TAG,
    PRIMARY_SOURCE_TAG,
    SourceConfiguration,
    SourceCalibrationBinding,
    SourceKey,
    decode_primary_source_tag,
    source_calibration_for_source,
)
from chamber_ctl.gui.exposure_controller import ExposureControllerGUI
from chamber_ctl.subsystems.siglent_observer import observer_subsystem_uuid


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


def test_current_settings_leaves_legacy_calibration_fields_unselected() -> None:
    gui = object.__new__(ExposureControllerGUI)
    gui._ExposureControllerGUI__name_input = _Value("Exposure")
    gui._ExposureControllerGUI__description_input = _Value("Fixture")
    gui._ExposureControllerGUI__target_input = _Value("10")
    gui._ExposureControllerGUI__target_type_var = _Value("dose")
    gui._ExposureControllerGUI__operator_combo = _Value("Operator")
    gui._ExposureControllerGUI__zr_filter_combo = _Value("Zr")
    gui._ExposureControllerGUI__sample_combo = _Value("1")
    gui._ExposureControllerGUI__sample_type_combo = _Value("Sample")
    gui._ExposureControllerGUI__base_pressure_input = _Value("0")
    gui._ExposureControllerGUI__operating_pressure_input = _Value("0")
    gui._ExposureControllerGUI__flowrate_input = _Value("0")
    gui._ExposureControllerGUI__chopper_frequency_input = _Value("192")

    settings = gui._ExposureControllerGUI__get_current_settings()

    assert settings["calibration_profile_id"] == ""
    assert settings["calibration_revision"] == "0"
    assert all(isinstance(value, str) for value in settings.values())


def test_source_calibration_editor_updates_direct_run_tags(monkeypatch) -> None:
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
    assert source_calibration_for_source(
        interface.tags[SOURCE_CALIBRATIONS_TAG],
        binding.source_key,
    ) == binding
    assert decode_primary_source_tag(interface.tags[PRIMARY_SOURCE_TAG]) == binding.source_key
    assert set(call["source_options"]) == {
        SourceKey("red_pitaya", "red-pitaya"),
        SourceKey("red_pitaya", "board-1"),
        SourceKey("siglent", "scope-1"),
    }
    assert call["data_path"] == "datasets"


def test_exposure_status_preserves_zero_runtime_from_acquisition_status() -> None:
    gui = object.__new__(ExposureControllerGUI)
    gui._ExposureControllerGUI__acquisition_status_kv = _Value(
        b'{"state":"running","transmitting_runtime_seconds":0.0}'
    )

    status = gui._ExposureControllerGUI__get_acquisition_status()

    assert status["transmitting_runtime_seconds"] == 0.0


def test_exposure_live_labels_prefer_acquisition_status_metrics() -> None:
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

    # The legacy scalar still publishes zero for an uncalibrated diagnostic;
    # the structured status must preserve the distinction from measured zero.
    gui._ExposureControllerGUI__acquisition_status_kv.value = (
        b'{"state":"diagnostic_running","accumulated_dose_mj_cm2":null,'
        b'"transmitting_runtime_seconds":0.0,"dose_rate_mj_cm2_s":null}'
    )
    gui._ExposureControllerGUI__update_live_status()

    assert gui._ExposureControllerGUI__live_dose_text.value == "N/A"
    assert gui._ExposureControllerGUI__live_dose_rate_text.value == "N/A"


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

def test_exposure_exposes_the_control_sources_selected_calibration() -> None:
    source = SourceKey("red_pitaya", "red-pitaya")
    binding = SourceCalibrationBinding(source.source_kind, source.source_id, uuid.uuid4(), 1)
    gui = object.__new__(ExposureControllerGUI)
    gui._ExposureControllerGUI__source_calibrations = (binding,)
    gui._ExposureControllerGUI__acquisition_status_kv = _Value(
        b'{"source_kind":"red_pitaya","source_id":"red-pitaya"}'
    )

    assert gui.get_control_source_calibration() == binding
