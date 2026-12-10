from ipi_ecs.db.db_library import Library

from chamber_ctl.cli.install_check import check_installation, main


def test_install_check_queries_configured_library_without_changing_it(tmp_path, monkeypatch):
    monkeypatch.delenv("EUVL_PATH", raising=False)
    monkeypatch.setenv("CHAMBER_CTL_CONFIG", str(tmp_path / "absent-settings.json"))
    data = tmp_path / "datasets"
    data.mkdir()
    library = Library(str(data))
    entry = library.create_entry("Saved experiment", "Preserve this record")
    entry.set_tag("experiment", "langmuir")
    library.close()
    before = {path.relative_to(data): path.read_bytes() for path in data.rglob("*") if path.is_file()}
    result = check_installation(data_path=data, gui=False)
    assert result["library_and_waveforms"] == "passed"
    assert result["langmuir_runs"] == 1
    assert {path.relative_to(data): path.read_bytes() for path in data.rglob("*") if path.is_file()} == before


def test_install_check_rejects_sqlite_file_without_library_schema(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CHAMBER_CTL_CONFIG", str(tmp_path / "absent-settings.json"))
    (tmp_path / "library.sqlite3").touch()
    assert main(["--data-path", str(tmp_path), "--no-gui", "--json"]) == 1
    assert '"ok": false' in capsys.readouterr().out
    assert (tmp_path / "library.sqlite3").read_bytes() == b""
