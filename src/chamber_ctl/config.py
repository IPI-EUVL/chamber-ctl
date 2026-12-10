"""Local client preferences, independent of chamber services and hardware."""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile

from platformdirs import user_config_path


DEFAULT_ECS_HOST = "127.0.0.1"
DEFAULT_ECS_PORT = 11750
_runtime_library_path: str | None = None


def config_path() -> Path:
    """Return the preferences file; the override is useful for isolated installs."""
    override = os.environ.get("CHAMBER_CTL_CONFIG")
    return Path(override).expanduser() if override else user_config_path("chamber-ctl", appauthor=False) / "client.json"


def load_user_config() -> dict:
    path = config_path()
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise ValueError(f"Cannot read client settings at {path}: {exc}") from exc
    if not isinstance(value, dict) or value.get("version", 1) != 1:
        raise ValueError(f"Unsupported client settings at {path}.")
    return value


def _host(value) -> str:
    if not isinstance(value, str) or not value.strip() or any(c.isspace() for c in value.strip()):
        raise ValueError("The ECS host must be a hostname or IP address.")
    return value.strip()


def _port(value) -> int:
    try:
        port = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("The ECS port must be an integer from 1 to 65535.") from exc
    if isinstance(value, bool) or not 1 <= port <= 65535 or (isinstance(value, float) and value != port):
        raise ValueError("The ECS port must be an integer from 1 to 65535.")
    return port


def resolve_ecs_host(value=None) -> str:
    if value is not None:
        return _host(value)
    if os.environ.get("ECS_HOST"):
        return _host(os.environ["ECS_HOST"])
    return _host(load_user_config().get("ecs_host", DEFAULT_ECS_HOST))


def resolve_ecs_port(value=None) -> int:
    if value is not None:
        return _port(value)
    if os.environ.get("ECS_PORT"):
        return _port(os.environ["ECS_PORT"])
    return _port(load_user_config().get("ecs_port", DEFAULT_ECS_PORT))


def resolve_library_path(value=None, *, must_exist: bool = True) -> Path:
    """Resolve an actual datasets directory, never an inferred parent of one."""
    if value is None:
        value = _runtime_library_path
    if value is None and os.environ.get("EUVL_PATH"):
        value = Path(os.environ["EUVL_PATH"]).expanduser() / "datasets"
    if value is None:
        value = load_user_config().get("library_path")
    if not isinstance(value, (str, os.PathLike)) or not str(value).strip():
        raise ValueError("Set EUVL_PATH, provide --data-path, or run chamber-setup to choose an experiment library.")
    path = Path(value).expanduser().resolve()
    if must_exist and not (path / "library.sqlite3").is_file():
        raise ValueError(f"No experiment library found at {path}. Select the datasets directory containing library.sqlite3.")
    return path


def save_user_config(*, library_path=None, ecs_host=None, ecs_port=None) -> Path:
    """Validate and atomically update preferences without changing the library."""
    settings = load_user_config()
    settings["version"] = 1
    if library_path is not None:
        settings["library_path"] = str(resolve_library_path(library_path))
    if ecs_host is not None:
        settings["ecs_host"] = _host(ecs_host)
    if ecs_port is not None:
        settings["ecs_port"] = _port(ecs_port)
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, prefix=".client-", suffix=".json", delete=False) as output:
            temporary = Path(output.name)
            json.dump(settings, output, indent=2)
            output.write("\n")
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return path


def configure_process(*, data_path=None, host=None, port=None) -> Path:
    """Apply launch arguments before importing GUI modules with legacy constants."""
    import chamber_ctl

    library = resolve_library_path(data_path)
    endpoint_host, endpoint_port = resolve_ecs_host(host), resolve_ecs_port(port)
    global _runtime_library_path
    _runtime_library_path = str(library)
    chamber_ctl.ECS_IP = endpoint_host
    chamber_ctl.ECS_PORT = endpoint_port
    return library
