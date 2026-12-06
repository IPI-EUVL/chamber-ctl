"""Explicit backend selection for chamber process entry points."""
from enum import Enum

from chamber_ctl.data.calibration import SourceKey


class Backend(str, Enum):
    HARDWARE = "hardware"
    SIMULATION = "simulation"


SIMULATED_CAPTURE_SOURCE = SourceKey("simulated", "dds-timing-analytic-seed-1")
