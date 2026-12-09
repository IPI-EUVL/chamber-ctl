import abc
from dataclasses import dataclass


@dataclass(frozen=True)
class LaserSyncProviderStatus:
    desired_laser_on: bool
    laser_on: bool
    desired_chopper_on: bool
    chopper_on: bool
    chopper_starting_up: bool
    chopper_spinning: bool
    target_chopper_frequency_hz: int | None
    measured_chopper_frequency_hz: float | None
    chopper_connected: bool
    waveform_connected: bool
    chopper_recovery_exhausted: bool = False
    chopper_error: str | None = None
    waveform_error: str | None = None
    # Controller readback and synchronization readiness are distinct. None means
    # no fresh, valid controller observation is available.
    chopper_enabled: bool | None = None
    chopper_at_target: bool | None = None
    frequency_tolerance_hz: float | None = None
    requested_chopper_frequency_hz: int | None = None
    chopper_settled: bool | None = None
    chopper_settling_remaining: float | None = None
    # All output fields use the selected REF OUT ring, including INNER on the
    # high-precision blades. The controller target above remains in REF IN Hz.
    expected_output_frequency_hz: float | None = None
    output_frequency_tolerance_hz: float | None = None


class LaserSyncProvider(abc.ABC):
    @abc.abstractmethod
    def refresh_hardware_status(self) -> LaserSyncProviderStatus:
        pass

    @abc.abstractmethod
    def get_hardware_status(self) -> LaserSyncProviderStatus:
        pass

    @abc.abstractmethod
    def set_target_phase(self, phase: float) -> tuple[bool, str]:
        pass

    @abc.abstractmethod
    def get_target_phase(self) -> float:
        pass

    @abc.abstractmethod
    def set_current_phase(self, phase: float) -> tuple[bool, str]:
        pass

    @abc.abstractmethod
    def get_current_phase(self) -> float:
        pass

    @abc.abstractmethod
    def set_initial_phase(self, phase: float) -> tuple[bool, str]:
        pass

    @abc.abstractmethod
    def get_initial_phase(self) -> float:
        pass

    @abc.abstractmethod
    def set_chopper_on(self, on: bool) -> tuple[bool, str]:
        pass

    @abc.abstractmethod
    def get_chopper_on(self) -> bool:
        pass

    @abc.abstractmethod
    def get_chopper_starting_up(self) -> bool:
        pass

    @abc.abstractmethod
    def set_chopper_frequency_hz(self, frequency_hz: float) -> tuple[bool, str]:
        pass

    @abc.abstractmethod
    def get_chopper_frequency_hz(self) -> float | None:
        pass

    @abc.abstractmethod
    def set_laser_on(self, on: bool) -> tuple[bool, str]:
        pass

    @abc.abstractmethod
    def get_laser_on(self) -> bool:
        pass

    @abc.abstractmethod
    def get_laser_warming_up(self) -> bool:
        pass

    @abc.abstractmethod
    def set_skew_rate(self, skew_rate: float) -> tuple[bool, str]:
        pass

    @abc.abstractmethod
    def get_skew_rate(self) -> float:
        pass

    @abc.abstractmethod
    def set_laser_warmup_time(self, warmup_time: float) -> tuple[bool, str]:
        pass

    @abc.abstractmethod
    def get_laser_warmup_time(self) -> float:
        pass

    @abc.abstractmethod
    def set_chopper_startup_time(self, startup_time: float) -> tuple[bool, str]:
        pass

    @abc.abstractmethod
    def get_chopper_startup_time(self) -> float:
        pass

    @abc.abstractmethod
    def set_chopper_settling_time(self, settling_time: float) -> tuple[bool, str]:
        pass

    @abc.abstractmethod
    def get_chopper_settling_time(self) -> float:
        pass

    @abc.abstractmethod
    def set_chopper_output_tolerance_hz(self, tolerance_hz: float) -> tuple[bool, str]:
        pass

    @abc.abstractmethod
    def get_chopper_output_tolerance_hz(self) -> float:
        pass

    @abc.abstractmethod
    def get_chopper_settled(self) -> bool:
        pass

    @abc.abstractmethod
    def do_single_shot(self, expose_time: float) -> tuple[bool, str]:
        pass

    @abc.abstractmethod
    def start(self):
        pass

    @abc.abstractmethod
    def stop(self):
        pass
