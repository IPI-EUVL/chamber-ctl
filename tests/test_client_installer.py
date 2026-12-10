"""Windows installer prerequisites and installed update-launcher behavior."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest


INSTALL = Path(__file__).resolve().parents[1] / "install"
POWERSHELL = shutil.which("powershell.exe")
pytestmark = pytest.mark.skipif(sys.platform != "win32" or not POWERSHELL, reason="Windows PowerShell installer")


def run_script(path: Path, *arguments: str, env=None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [POWERSHELL, "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(path), *arguments],
        capture_output=True, text=True, timeout=30, check=False, env=env,
    )


@pytest.fixture
def installer(tmp_path: Path) -> Path:
    directory = tmp_path / "installer with spaces %"
    directory.mkdir()
    for name in ("install-client.ps1", "launch-client.ps1", "Setup.cmd", "client-requirements.txt"):
        shutil.copyfile(INSTALL / name, directory / name)
    return directory


@pytest.mark.parametrize("name", ["install-client.ps1", "launch-client.ps1"])
def test_scripts_parse_with_windows_powershell(tmp_path: Path, name: str) -> None:
    parser = tmp_path / "parse.ps1"
    parser.write_text(
        "param([string]$Target)\n"
        "$tokens = $null; $parseErrors = $null\n"
        "[void][System.Management.Automation.Language.Parser]::ParseFile($Target, [ref]$tokens, [ref]$parseErrors)\n"
        "if ($parseErrors.Count) { $parseErrors | Format-List; exit 1 }\n",
        encoding="utf-8",
    )
    result = run_script(parser, str(INSTALL / name))
    assert result.returncode == 0, result.stdout + result.stderr


def test_check_prerequisites_uses_explicit_python_without_installing(installer: Path, tmp_path: Path) -> None:
    destination = tmp_path / "new client %"
    result = run_script(installer / "install-client.ps1", "-CheckPrerequisites", "-PythonExe", sys.executable, "-InstallDir", str(destination))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Prerequisites verified" in result.stdout
    assert str(Path(sys.executable)) in result.stdout
    assert not destination.exists()


def test_missing_requirements_is_rejected_before_installation(installer: Path, tmp_path: Path) -> None:
    destination = tmp_path / "new client"
    result = run_script(installer / "install-client.ps1", "-RequirementsPath", str(tmp_path / "absent.txt"), "-InstallDir", str(destination), "-NoLaunch", "-NoShortcuts")
    assert result.returncode != 0
    assert "Installer file not found" in result.stdout
    assert not destination.exists()


def test_unrelated_nonempty_directory_is_preserved(installer: Path, tmp_path: Path) -> None:
    destination = tmp_path / "unrelated project"
    destination.mkdir()
    sentinel = destination / "important.txt"
    sentinel.write_text("keep this", encoding="utf-8")
    result = run_script(installer / "install-client.ps1", "-CheckPrerequisites", "-InstallDir", str(destination))
    assert result.returncode != 0
    assert "not an IPI client installation" in result.stdout
    assert sentinel.read_text(encoding="utf-8") == "keep this"
    assert list(destination.iterdir()) == [sentinel]


def test_missing_python_override_is_rejected(installer: Path, tmp_path: Path) -> None:
    destination = tmp_path / "new client"
    result = run_script(installer / "install-client.ps1", "-CheckPrerequisites", "-PythonExe", str(tmp_path / "missing-python.exe"), "-InstallDir", str(destination))
    assert result.returncode != 0
    assert "Python was not found" in result.stdout
    assert not destination.exists()


def test_missing_git_is_rejected_before_provisioning(installer: Path, tmp_path: Path) -> None:
    environment = dict(os.environ, PATH=str(tmp_path))
    destination = tmp_path / "new client"
    result = run_script(installer / "install-client.ps1", "-CheckPrerequisites", "-PythonExe", sys.executable, "-InstallDir", str(destination), env=environment)
    assert result.returncode != 0
    assert "Git is required" in result.stdout
    assert not destination.exists()


@pytest.mark.parametrize("environment_name", ["client", "python-3.13.12-0123456789abcdef"])
def test_installed_update_retains_install_options(tmp_path: Path, environment_name: str) -> None:
    root = tmp_path / "installed client %"
    root.mkdir()
    script = root / "launch-client.ps1"
    shutil.copyfile(INSTALL / "launch-client.ps1", script)
    interpreter = root / "environments" / environment_name / "Scripts" / "python.exe"
    interpreter.parent.mkdir(parents=True)
    interpreter.write_bytes(b"update must not execute this interpreter")
    uv = root / "uv.exe"
    uv.write_bytes(b"passed to updater only")
    config = root / "settings %" / "client.json"
    (root / "client-launch.json").write_text(json.dumps({
        "schema_version": 1, "environment": environment_name,
        "config_path": str(config), "uv_path": str(uv), "shortcuts": False,
    }), encoding="utf-8")
    installed_scripts = root / "installer"
    installed_scripts.mkdir()
    (installed_scripts / "install-client.ps1").write_text(
        "param([string]$InstallDir, [string]$ConfigPath, [string]$UvPath, [switch]$NoLaunch, [switch]$NoShortcuts)\n"
        "@{ install = $InstallDir; config = $ConfigPath; uv = $UvPath; no_launch = $NoLaunch.IsPresent; no_shortcuts = $NoShortcuts.IsPresent } | "
        "ConvertTo-Json | Set-Content -LiteralPath (Join-Path $InstallDir 'update-arguments.json') -Encoding UTF8\nexit 0\n",
        encoding="utf-8",
    )
    result = run_script(script, "-Mode", "update")
    assert result.returncode == 0, result.stdout + result.stderr
    saved = json.loads((root / "update-arguments.json").read_text(encoding="utf-8-sig"))
    assert saved == {"install": str(root), "config": str(config), "uv": str(uv), "no_launch": True, "no_shortcuts": True}


def test_launcher_rejects_environment_outside_installation(tmp_path: Path) -> None:
    script = tmp_path / "launch-client.ps1"
    shutil.copyfile(INSTALL / "launch-client.ps1", script)
    (tmp_path / "client-launch.json").write_text(json.dumps({
        "schema_version": 1, "environment": "..\\outside", "config_path": "",
    }), encoding="utf-8")
    result = run_script(script, "-Mode", "browser")
    assert result.returncode != 0
    assert "launcher configuration is invalid" in result.stdout
