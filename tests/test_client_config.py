from __future__ import annotations

import argparse
import json
import subprocess
import sys
from types import SimpleNamespace

import pytest

import chamber_ctl
from chamber_ctl import config
from chamber_ctl.cli import browser, client, setup


@pytest.fixture(autouse=True)
def isolated_config(monkeypatch, tmp_path):
    monkeypatch.setenv("CHAMBER_CTL_CONFIG", str(tmp_path / "preferences" / "client.json"))
    for key in ("EUVL_PATH", "ECS_HOST", "ECS_PORT"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(config, "_runtime_library_path", None)


def library(path):
    path.mkdir(parents=True)
    (path / "library.sqlite3").touch()
    return path


def test_saved_library_is_actual_datasets_folder_and_environment_overrides_it(tmp_path, monkeypatch):
    saved = library(tmp_path / "Box Drive" / "datasets")
    env = library(tmp_path / "environment" / "datasets")
    explicit = library(tmp_path / "explicit")
    config.save_user_config(library_path=saved, ecs_host="chamber.example")
    assert config.resolve_library_path() == saved
    assert browser.data_path(None) == saved
    assert config.resolve_ecs_host() == "chamber.example"
    monkeypatch.setenv("EUVL_PATH", str(env.parent))
    monkeypatch.setenv("ECS_HOST", "environment.example")
    assert config.resolve_library_path() == env
    assert config.resolve_library_path(explicit) == explicit
    assert config.resolve_ecs_host() == "environment.example"
    assert config.resolve_ecs_host("explicit.example") == "explicit.example"


def test_bad_library_does_not_create_folder_or_overwrite_preferences(tmp_path):
    saved = library(tmp_path / "datasets")
    path = config.save_user_config(library_path=saved, ecs_host="chamber.example")
    previous = path.read_bytes()
    missing = tmp_path / "missing"
    with pytest.raises(ValueError, match="No experiment library"):
        config.save_user_config(library_path=missing)
    assert not missing.exists()
    assert path.read_bytes() == previous
    config.save_user_config(ecs_host="new.example")
    assert config.resolve_library_path() == saved
    assert config.resolve_ecs_host() == "new.example"


def test_absent_preferences_use_loopback_and_preserve_port_compatibility(monkeypatch):
    assert config.resolve_ecs_host() == "127.0.0.1"
    assert config.resolve_ecs_port() == 11750
    monkeypatch.setenv("ECS_PORT", "11755")
    assert config.resolve_ecs_port() == 11755
    assert config.resolve_ecs_port(11760) == 11760
    with pytest.raises(ValueError, match="1 to 65535"):
        config.resolve_ecs_port(70000)


def test_malformed_preferences_report_the_file_without_replacing_it():
    path = config.config_path()
    path.parent.mkdir(parents=True)
    path.write_text("broken JSON", encoding="utf-8")
    with pytest.raises(ValueError, match="Cannot read client settings"):
        config.resolve_library_path()
    assert path.read_text(encoding="utf-8") == "broken JSON"


def test_explicit_setup_needs_no_tk_and_exits_successfully(tmp_path, monkeypatch):
    saved = library(tmp_path / "datasets")
    monkeypatch.setattr(setup, "_choose_settings", lambda _args: pytest.fail("Unexpected GUI prompt"))
    assert setup.main(argparse.Namespace(data_path=str(saved), host="chamber.example")) is None
    assert json.loads(config.config_path().read_text(encoding="utf-8"))["library_path"] == str(saved)


def test_setup_update_reuses_saved_selection_without_dialogs_or_writes(tmp_path, monkeypatch):
    saved = library(tmp_path / "saved")
    ambient = library(tmp_path / "ambient" / "datasets")
    path = config.save_user_config(library_path=saved, ecs_host="saved.example")
    before = path.read_bytes()
    monkeypatch.setenv("EUVL_PATH", str(ambient.parent))
    monkeypatch.setenv("ECS_HOST", "ambient.example")
    monkeypatch.setattr(setup, "_choose_settings", lambda _args: pytest.fail("Update opened setup dialogs"))
    monkeypatch.setattr(setup, "save_user_config", lambda **_kwargs: pytest.fail("Update rewrote saved preferences"))
    setup.main(argparse.Namespace(data_path=None, host=None, reuse_existing=True))
    assert path.read_bytes() == before
    # Normal clients still retain the existing environment-variable precedence.
    assert config.resolve_library_path() == ambient
    assert config.resolve_ecs_host() == "ambient.example"


def test_setup_update_changes_only_explicit_host(tmp_path, monkeypatch):
    saved = library(tmp_path / "saved")
    config.save_user_config(library_path=saved, ecs_host="saved.example", ecs_port=11755)
    monkeypatch.setattr(setup, "_choose_settings", lambda _args: pytest.fail("Host update opened setup dialogs"))
    setup.main(argparse.Namespace(data_path=None, host="new.example", reuse_existing=True))
    assert config.load_user_config() == {
        "version": 1, "library_path": str(saved), "ecs_host": "new.example", "ecs_port": 11755,
    }


@pytest.mark.parametrize("saved_path", [None, "missing-library"])
def test_setup_update_chooses_library_when_saved_location_is_missing(tmp_path, monkeypatch, saved_path):
    if saved_path is not None:
        path = config.config_path()
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"version": 1, "library_path": str(tmp_path / saved_path)}), encoding="utf-8")
    calls = []
    monkeypatch.setattr(setup, "_choose_settings", lambda args: calls.append(args) or config.config_path())
    args = argparse.Namespace(data_path=None, host=None, reuse_existing=True)
    setup.main(args)
    assert calls == [args]


def test_setup_update_explicit_library_preserves_saved_host(tmp_path, monkeypatch):
    saved = library(tmp_path / "saved")
    chosen = library(tmp_path / "chosen")
    config.save_user_config(library_path=saved, ecs_host="saved.example")
    monkeypatch.setenv("EUVL_PATH", str(tmp_path / "ambient"))
    monkeypatch.setattr(setup, "_choose_settings", lambda _args: pytest.fail("Explicit library opened setup dialogs"))
    setup.main(argparse.Namespace(data_path=str(chosen), host=None, reuse_existing=True))
    assert config.load_user_config()["library_path"] == str(chosen)
    assert config.load_user_config()["ecs_host"] == "saved.example"


@pytest.mark.parametrize("cancel_at", ["library", "host"])
def test_cancelled_setup_fails_without_changing_preferences_or_library(tmp_path, monkeypatch, capsys, cancel_at):
    import tkinter as tk
    from tkinter import filedialog, messagebox, simpledialog

    saved = library(tmp_path / "saved")
    selected = library(tmp_path / "selected")
    path = config.save_user_config(library_path=saved, ecs_host="saved.example")
    before = path.read_bytes()
    library_before = (saved / "library.sqlite3").read_bytes()
    destroyed = []
    monkeypatch.setattr(tk, "Tk", lambda: SimpleNamespace(withdraw=lambda: None, destroy=lambda: destroyed.append(True)))
    monkeypatch.setattr(filedialog, "askdirectory", lambda **_kwargs: "" if cancel_at == "library" else str(selected))
    monkeypatch.setattr(simpledialog, "askstring", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(messagebox, "showinfo", lambda *_args, **_kwargs: pytest.fail("Cancelled setup reported success"))
    with pytest.raises(SystemExit, match="Setup cancelled") as error:
        setup.main(argparse.Namespace(data_path=None, host=None))
    assert error.value.code != 0
    assert path.read_bytes() == before
    assert (saved / "library.sqlite3").read_bytes() == library_before
    assert (selected / "library.sqlite3").read_bytes() == b""
    assert destroyed == [True]
    assert "saved" not in capsys.readouterr().out


def test_saved_host_is_available_to_existing_imports_in_a_fresh_process(tmp_path):
    saved = library(tmp_path / "datasets")
    config.save_user_config(library_path=saved, ecs_host="chamber.example")
    process = subprocess.run([sys.executable, "-c",
        "import sys; from chamber_ctl import ECS_IP, ECS_PORT; "
        "assert ECS_IP == 'chamber.example'; assert ECS_PORT == 11750; "
        "assert 'tkinter' not in sys.modules; assert 'ipi_ecs' not in sys.modules"],
        capture_output=True, text=True, timeout=20)
    assert process.returncode == 0, process.stderr


def test_fresh_gui_imports_capture_the_launch_host_override(tmp_path):
    saved = library(tmp_path / "datasets")
    config.save_user_config(library_path=saved, ecs_host="saved.example")
    process = subprocess.run([sys.executable, "-c",
        "from chamber_ctl.config import configure_process; "
        "configure_process(host='launch.example'); "
        "from chamber_ctl.gui import central, exposure_controller, langmuir, acquisition, vacuum; "
        "assert all(module.ECS_IP == 'launch.example' for module in "
        "(central, exposure_controller, langmuir, acquisition, vacuum))"],
        capture_output=True, text=True, timeout=30)
    assert process.returncode == 0, process.stderr


def test_launcher_applies_arguments_before_gui_import_and_does_not_save_them(tmp_path, monkeypatch):
    saved = library(tmp_path / "saved")
    explicit = library(tmp_path / "explicit")
    config.save_user_config(library_path=saved, ecs_host="saved.example")
    calls = []
    monkeypatch.setattr(chamber_ctl, "ECS_IP", "saved.example")
    monkeypatch.setattr(chamber_ctl, "ECS_PORT", 11750)
    monkeypatch.setitem(sys.modules, "chamber_ctl.gui.central", SimpleNamespace(
        main=lambda **kwargs: calls.append((kwargs, chamber_ctl.ECS_IP))))
    client.main(argparse.Namespace(data_path=str(explicit), host="temporary.example"))
    assert calls == [({"data_path": str(explicit)}, "temporary.example")]
    assert config.resolve_library_path() == explicit
    assert config.load_user_config()["library_path"] == str(saved)
    assert config.load_user_config()["ecs_host"] == "saved.example"


@pytest.mark.parametrize("prefix", [[], ["browse"]])
def test_standalone_browser_accepts_direct_arguments(tmp_path, monkeypatch, prefix):
    saved = library(tmp_path / "datasets")
    calls = []
    monkeypatch.setattr(browser, "main", calls.append)
    monkeypatch.setattr(sys, "argv", ["chamber-browser", *prefix, "--data-path", str(saved), "--type", "langmuir"])
    browser.launch()
    assert calls[0].data_path == str(saved)
    assert calls[0].experiment_type == "langmuir"
