"""Chamber clients share an environment-compatible local configuration."""
from chamber_ctl.config import resolve_ecs_host, resolve_ecs_port


def __getattr__(name):
    # Resolve lazily so setup/help remains usable when a saved setting needs repair.
    # Existing `from chamber_ctl import ECS_IP, ECS_PORT` clients keep their API.
    if name == "ECS_IP":
        return resolve_ecs_host()
    if name == "ECS_PORT":
        return resolve_ecs_port()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
