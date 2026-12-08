import argparse

import pytest

from chamber_ctl.cli.browser import add_parser, data_path


def test_browser_accepts_explicit_library_and_initial_type_without_environment(monkeypatch, tmp_path):
    monkeypatch.delenv("EUVL_PATH", raising=False)
    (tmp_path / "library.sqlite3").touch()
    parser = argparse.ArgumentParser()
    add_parser(parser.add_subparsers())
    args = parser.parse_args(["browse", "--type", "langmuir", "--data-path", str(tmp_path)])
    assert args.experiment_type == "langmuir"
    assert data_path(args.data_path) == tmp_path
    # Importing the top-level CLI must not initialize the legacy reader.
    import chamber_ctl.cli.main


def test_browser_defaults_to_existing_experiment_library(monkeypatch, tmp_path):
    monkeypatch.setenv("EUVL_PATH", str(tmp_path))
    library = tmp_path / "datasets"
    library.mkdir()
    (library / "library.sqlite3").touch()
    assert data_path(None) == library


def test_browser_rejects_missing_library_without_creating_it(monkeypatch, tmp_path):
    monkeypatch.delenv("EUVL_PATH", raising=False)
    with pytest.raises(ValueError, match="Set EUVL_PATH"):
        data_path(None)
    path = tmp_path / "missing"
    with pytest.raises(ValueError, match="No experiment library"):
        data_path(str(path))
    assert not path.exists()
