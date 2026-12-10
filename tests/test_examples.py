from __future__ import annotations

from importlib.resources import files
import json

import pytest

from chamber_ctl.cli import examples


def test_install_quickstart_copies_packaged_notebook_into_new_directory(tmp_path):
    destination, created = examples.install_quickstart(tmp_path / "My notebooks" / "LP")

    assert created
    assert destination.name == "LP_Data_Quickstart.ipynb"
    assert destination.read_bytes() == files("chamber_ctl").joinpath("examples", examples.QUICKSTART_NAME).read_bytes()
    notebook = json.loads(destination.read_text(encoding="utf-8"))
    assert notebook["nbformat"] == 4
    assert any(cell["cell_type"] == "code" for cell in notebook["cells"])


@pytest.mark.parametrize("existing", [b"", b'{"my_work": "keep these notebook edits"}\n'])
def test_install_quickstart_preserves_existing_file_and_timestamp(tmp_path, existing):
    destination = tmp_path / examples.QUICKSTART_NAME
    destination.write_bytes(existing)
    original_stat = destination.stat()

    path, created = examples.install_quickstart(tmp_path)

    assert path == destination
    assert not created
    assert destination.read_bytes() == existing
    assert destination.stat().st_mtime_ns == original_stat.st_mtime_ns


def test_example_command_can_be_rerun_after_notebook_edits(tmp_path, capsys):
    examples.main(["--output", str(tmp_path)])
    assert "Created notebook:" in capsys.readouterr().out
    destination = tmp_path / examples.QUICKSTART_NAME
    destination.write_text("My edited analysis", encoding="utf-8")

    examples.main(["--output", str(tmp_path)])

    assert "Kept existing notebook:" in capsys.readouterr().out
    assert destination.read_text(encoding="utf-8") == "My edited analysis"
