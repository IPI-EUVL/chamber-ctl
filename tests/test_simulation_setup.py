import json
from types import SimpleNamespace

import pytest

from chamber_ctl.data.calibration import CalibrationRepository, source_configuration_from_run_tags
from chamber_ctl.backends import SIMULATED_CAPTURE_SOURCE
from chamber_ctl.simulation_setup import (
    SIMULATION_MARKER,
    SIMULATION_PROFILE_ID,
    SIMULATION_SETTINGS,
    prepare_simulation,
)
from chamber_ctl.subsystems import euv_acquisition_controller


def test_prepares_synthetic_calibration_and_resolvable_timed_exposure(tmp_path):
    setup = prepare_simulation(tmp_path / "local-simulation")

    assert setup.data_path == setup.data_root / "datasets"
    assert setup.source_key == SIMULATED_CAPTURE_SOURCE
    assert setup.settings.get_target_time() == 3.0
    assert setup.settings.get_target_dose() == 0.0
    assert setup.settings.get_sample() == "0"
    assert setup.settings.get_chopper_frequency_hz() == 192.0
    assert "SIMULATION" in setup.settings.get_attr("name")
    assert "not a measured calibration" in setup.calibration.provenance
    configuration = source_configuration_from_run_tags(setup.run_tags)
    assert configuration.primary_source == setup.source_key
    assert configuration.calibration_for(setup.source_key).profile_id == SIMULATION_PROFILE_ID
    primary, profile = euv_acquisition_controller.resolve_acquisition_source_configuration(
        setup.settings, setup.run_tags, setup.source_key, setup.data_path,
    )
    assert primary == setup.source_key
    assert profile == setup.calibration
    assert setup.run_tags["simulation"] == "1"


def test_repeated_setup_preserves_edited_settings_and_calibration_revisions(tmp_path):
    first = prepare_simulation(tmp_path / "local-simulation")
    repository = CalibrationRepository(first.data_path)
    revised = first.calibration.revised(created_at=1.0, notes="User-selected synthetic revision")
    repository.save_revision(revised)
    repository.close()
    settings_file = first.data_root / SIMULATION_SETTINGS
    settings = json.loads(settings_file.read_text())
    settings.update(target_time=5.0, name="Edited simulation test", calibration_revision=2)
    user_content = json.dumps(settings, indent=4)
    settings_file.write_text(user_content, encoding="utf-8")

    second = prepare_simulation(first.data_root)

    assert settings_file.read_text(encoding="utf-8") == user_content
    assert second.settings.get_target_time() == 5.0
    assert second.calibration == revised
    configuration = source_configuration_from_run_tags(second.run_tags)
    assert configuration.calibration_for(second.source_key).revision == 2
    repository = CalibrationRepository(second.data_path)
    assert len(repository.list_all()) == 2
    repository.close()


def test_refuses_unmarked_nonempty_dataset_without_writing_into_it(tmp_path):
    existing = tmp_path / "existing-data"
    existing.mkdir()
    (existing / "user-data.txt").write_text("keep")

    with pytest.raises(ValueError, match="non-empty"):
        prepare_simulation(existing)

    assert [path.name for path in existing.iterdir()] == ["user-data.txt"]
    assert (existing / "user-data.txt").read_text() == "keep"


def test_invalid_edited_settings_are_not_replaced_with_defaults(tmp_path):
    setup = prepare_simulation(tmp_path / "local-simulation")
    settings_file = setup.data_root / SIMULATION_SETTINGS
    edited = setup.settings.get_dict() | {"target_time": 3.0, "target_dose": 10.0}
    user_content = json.dumps(edited)
    settings_file.write_text(user_content)

    with pytest.raises(ValueError, match="either a positive target time or target dose"):
        prepare_simulation(setup.data_root)

    assert settings_file.read_text() == user_content


def test_wrong_marker_is_not_treated_as_a_simulation_root(tmp_path):
    root = tmp_path / "other"
    root.mkdir()
    marker = root / SIMULATION_MARKER
    marker.write_text('{"purpose":"another application"}')

    with pytest.raises(ValueError, match="unrecognized marker"):
        prepare_simulation(root)

    assert not (root / "datasets").exists()
    assert not (root / SIMULATION_SETTINGS).exists()


@pytest.mark.parametrize("selected", [None, SIMULATED_CAPTURE_SOURCE])
def test_acquisition_entry_point_preserves_hardware_default_and_accepts_simulation(monkeypatch, selected):
    calls = []
    subsystem = SimpleNamespace(ok=lambda: True, close=lambda: calls.append("closed"))
    monkeypatch.setattr(
        euv_acquisition_controller, "EuvAcquisitionSubsystem",
        lambda **kwargs: calls.append(kwargs) or subsystem,
    )

    arguments = {} if selected is None else {"source_key": selected}
    euv_acquisition_controller.main(SimpleNamespace(is_set=lambda: True), **arguments)

    expected = euv_acquisition_controller.DEFAULT_CAPTURE_SOURCE if selected is None else selected
    assert calls == [{"source_key": expected}, "closed"]
