import time
import traceback
import uuid
import pickle
import os
import struct
import queue
import threading
from dataclasses import dataclass
from typing import Callable
import segment_bytes

from ipi_ecs.core import daemon
from ipi_ecs.dds.magics import OP_OK
import ipi_ecs.dds.client as client
import ipi_ecs.dds.subsystem as dds_subsystem
import ipi_ecs.dds.magics as magics
from ipi_ecs.dds.resources import ActivityResourcePolicy, ResourceRequirement, RESOURCE_ACTIVITY, RESOURCE_OPERATOR
from ipi_ecs.dds.subsystem import StatusItem
import ipi_ecs.dds.types as types
import ipi_ecs.core.tcp as tcp
import ipi_ecs.db.db_library as db_library

from ipi_ecs.logging.client import LogClient
from ipi_ecs.subsystems.experiment_client import ExperimentClient
from ipi_ecs.subsystems.run_events import (
    STREAM_END_KIND,
    STREAM_START_KIND,
    RunEventEmitter,
    RunEventStream,
    run_event_stream_id,
)

from chamber_ctl.subsystems import uuids
from chamber_ctl.subsystems.exposure_controller import ExposureSettings
from chamber_ctl.subsystems.laser_provider import LaserSyncProvider, LaserSyncProviderStatus
from chamber_ctl.subsystems.wf_laser import WFLaserSyncProvider
from euv_acquisition.health import AcquisitionHealth
from euv_acquisition.timing import LaserTimingState

class DummyLaserSyncProvider:
    def __init__(self, laser_warmup_time=5, chopper_startup_time=5):
        self.__laser_warmup_time = laser_warmup_time
        self.__chopper_startup_time = chopper_startup_time

        self.__target_phase = 0
        self.__laser_on = False
        self.__laser_started_time = None

        self.__chopper_on = False
        self.__chopper_started_time = None
        self.__chopper_frequency_hz = 192.0

        self.__skew_rate = 5 # degrees per second
        self.__current_phase = 0
        self.__initial_phase = 0

        self.__daemon = daemon.Daemon()
        self.__daemon.add(target=self.__thread)

    def set_target_phase(self, phase):
        self.__target_phase = phase
        return True, f"Target phase set to {phase:.3f}."

    def refresh_hardware_status(self) -> LaserSyncProviderStatus:
        return self.get_hardware_status()

    def get_hardware_status(self) -> LaserSyncProviderStatus:
        chopper_on = self.get_chopper_on()
        return LaserSyncProviderStatus(
            desired_laser_on=self.__laser_on,
            laser_on=self.__laser_on,
            desired_chopper_on=self.__chopper_on,
            chopper_on=chopper_on,
            chopper_starting_up=self.get_chopper_starting_up(),
            chopper_spinning=chopper_on,
            target_chopper_frequency_hz=int(self.__chopper_frequency_hz),
            measured_chopper_frequency_hz=self.__chopper_frequency_hz if chopper_on else 0.0,
            chopper_connected=True,
            waveform_connected=True,
            chopper_enabled=chopper_on,
            chopper_at_target=chopper_on,
            frequency_tolerance_hz=2.0,
        )

    def set_skew_rate(self, skew_rate: float):
        if skew_rate < 0:
            return False, "Skew rate must be non-negative."
        self.__skew_rate = float(skew_rate)
        return True, f"Skew rate set to {self.__skew_rate:.3f} deg/s."

    def get_skew_rate(self):
        return self.__skew_rate

    def set_laser_warmup_time(self, warmup_time: float):
        if warmup_time < 0:
            return False, "Laser warmup time must be non-negative."
        self.__laser_warmup_time = float(warmup_time)
        return True, f"Laser warmup time set to {self.__laser_warmup_time:.3f} s."

    def get_laser_warmup_time(self):
        return self.__laser_warmup_time

    def set_chopper_startup_time(self, startup_time: float):
        if startup_time < 0:
            return False, "Chopper startup time must be non-negative."
        self.__chopper_startup_time = float(startup_time)
        return True, f"Chopper startup time set to {self.__chopper_startup_time:.3f} s."

    def get_chopper_startup_time(self):
        return self.__chopper_startup_time

    def set_current_phase(self, phase):
        self.__current_phase = phase
        return True, f"Current phase set to {phase:.3f}."

    def set_initial_phase(self, phase):
        self.__initial_phase = phase
        return True, f"Initial phase set to {phase:.3f}."

    def get_initial_phase(self):
        return self.__initial_phase

    def get_target_phase(self):
        return self.__target_phase
    
    def get_current_phase(self):
        return self.__current_phase
    
    def set_chopper_on(self, on):
        self.__chopper_on = on
        self.__chopper_started_time = time.monotonic() if on else None
        if on:
            return True, "Chopper enabled."
        return True, "Chopper disabled."

    def get_chopper_on(self):
        return self.__chopper_on
    
    def get_chopper_starting_up(self):
        if not self.__chopper_on:
            return False
        if self.__chopper_started_time is None:
            return False
        
        return (time.monotonic() - self.__chopper_started_time) < self.__chopper_startup_time

    def set_chopper_frequency_hz(self, frequency_hz: float) -> tuple[bool, str]:
        if frequency_hz <= 0:
            return False, "Chopper frequency must be positive."
        self.__chopper_frequency_hz = float(frequency_hz)
        return True, f"Chopper frequency set to {self.__chopper_frequency_hz:.3f} Hz."

    def get_chopper_frequency_hz(self) -> float:
        return self.__chopper_frequency_hz

    def set_laser_on(self, on):
        self.__laser_on = on
        self.__laser_started_time = time.monotonic() if on else None
        if on:
            return True, "Laser enabled, warmup in progress."
        return True, "Laser disabled."

    def get_laser_on(self):
        return self.__laser_on
    
    def get_laser_warming_up(self):
        if not self.__laser_on:
            return False
        if self.__laser_started_time is None:
            return False
        
        return (time.monotonic() - self.__laser_started_time) < self.__laser_warmup_time
    
    def do_single_shot(self, shut_phase: float, open_phase: float, expose_time: float):
        if self.get_chopper_starting_up():
            return False, "Cannot do single shot while chopper is starting up."
        if self.get_laser_warming_up():
            return False, "Cannot do single shot while laser is warming up."
        # In a real implementation, this would trigger the laser and chopper for a single exposure of the given time.
        # Here we just simulate the timing.
        self.set_target_phase(open_phase) # Open chopper
        while abs(self.__current_phase - open_phase) > 1e-2:
            time.sleep(0.01)

        time.sleep(expose_time)

        self.set_target_phase(shut_phase) # Close chopper
        while abs(self.__current_phase - shut_phase) > 1e-2:
            time.sleep(0.01)
            
        return True, f"Single shot completed with expose time {expose_time:.3f} s."
    
    def __thread(self, stop_flag: daemon.StopFlag):
        last_time = time.monotonic()
        while stop_flag.run():
            time.sleep(0.01)
            
            t = time.monotonic()
            dt = t - last_time
            last_time = t

            if self.get_chopper_starting_up():
                continue

            if self.__current_phase != self.__target_phase:
                if self.__current_phase < self.__target_phase:
                    self.__current_phase += self.__skew_rate * dt
                    if self.__current_phase > self.__target_phase:
                        self.__current_phase = self.__target_phase
                else:
                    self.__current_phase -= self.__skew_rate * dt
                    if self.__current_phase < self.__target_phase:
                        self.__current_phase = self.__target_phase


    def start(self):
        self.__daemon.start()

    def stop(self):
        self.__daemon.stop()


class LaserSyncStatus:
    def __init__(self, laser_on: bool, laser_warming_up: bool, chopper_on: bool, chopper_starting_up: bool, current_phase: float, target_phase: float, preinit_phase=None, configured_target_phase=None, chopper_frequency_hz=None, desired_laser_on=None, desired_chopper_on=None, chopper_spinning=None, target_chopper_frequency_hz=None, chopper_connected=None, waveform_connected=None, chopper_recovery_exhausted=False, chopper_error=None, waveform_error=None, chopper_enabled=None, chopper_at_target=None, frequency_tolerance_hz=None, requested_chopper_frequency_hz=None):
        self.laser_on = laser_on
        self.laser_warming_up = laser_warming_up
        self.chopper_on = chopper_on
        self.chopper_starting_up = chopper_starting_up
        self.current_phase = current_phase
        self.target_phase = target_phase
        self.preinit_phase = preinit_phase
        self.configured_target_phase = configured_target_phase
        self.chopper_frequency_hz = chopper_frequency_hz
        self.desired_laser_on = desired_laser_on
        self.desired_chopper_on = desired_chopper_on
        self.chopper_spinning = chopper_spinning
        self.target_chopper_frequency_hz = target_chopper_frequency_hz
        self.chopper_connected = chopper_connected
        self.waveform_connected = waveform_connected
        self.chopper_recovery_exhausted = chopper_recovery_exhausted
        self.chopper_error = chopper_error
        self.waveform_error = waveform_error
        self.chopper_enabled = chopper_enabled
        self.chopper_at_target = chopper_at_target
        self.frequency_tolerance_hz = frequency_tolerance_hz
        self.requested_chopper_frequency_hz = requested_chopper_frequency_hz

    def encode(self) -> bytes:
        return pickle.dumps(self)

    @staticmethod
    def decode(data: bytes) -> "LaserSyncStatus":
        status = pickle.loads(data)
        for name, default in (
            ("desired_laser_on", None),
            ("desired_chopper_on", None),
            ("chopper_spinning", None),
            ("target_chopper_frequency_hz", None),
            ("chopper_connected", None),
            ("waveform_connected", None),
            ("chopper_recovery_exhausted", False),
            ("chopper_error", None),
            ("waveform_error", None),
            ("chopper_enabled", None),
            ("chopper_at_target", None),
            ("frequency_tolerance_hz", None),
            ("requested_chopper_frequency_hz", None),
        ):
            if not hasattr(status, name):
                setattr(status, name, default)
        return status


def create_hardware_provider() -> LaserSyncProvider:
    return WFLaserSyncProvider()


def create_simulated_provider() -> LaserSyncProvider:
    return DummyLaserSyncProvider()


@dataclass(frozen=True)
class LaserDefaults:
    """Initial settings for a new dataset; saved settings take precedence."""
    preinit_phase: float = 0.0
    target_phase: float = 0.0
    initial_phase: float = 0.0
    skew_rate: float = 1.0
    laser_warmup_time: float = 5.0
    chopper_startup_time: float = 5.0


class LaserSyncSubsystem(ExperimentClient):
    PHASE_EPSILON = 1e-2
    WATCHDOG_STOP_TIMEOUT_SECONDS = 5.0
    DIAGNOSTIC_STREAM_NAME = "laser.diagnostics"

    def __init__(self, sync_factory: Callable[[], LaserSyncProvider] | None = None,
                 defaults: LaserDefaults | None = None):
        defaults = LaserDefaults() if defaults is None else defaults
        self.__run = True
        c_uuid = uuid.uuid4()
        self.__control_lock = threading.RLock()
        self.__control_claims = {}
        self.__control_used = set()

        self.__logger_sock = tcp.TCPClientSocket()
        self.__logger_sock.connect(("127.0.0.1", 11751))
        self.__logger_sock.start()

        self.__logger = LogClient(self.__logger_sock, origin_uuid=c_uuid)

        self.__did_config = False
        self.__subsystem = None

        self.__preinit_handle = None
        self.__start_handle = None
        self.__stop_handle = None

        self.__test_preinit_handle = None
        self.__test_init_handle = None
        self.__test_stop_handle = None

        self.__test_laser_on_handle = None
        self.__test_laser_off_handle = None
        self.__test_chopper_on_handle = None
        self.__test_chopper_off_handle = None
        self.__test_set_phase_handle = None

        self.__do_timed_exposure_handle = None
        self.__do_continuous_exposure_handle = None
        self.__laser_shut_handle = None

        self.__experiment_active = False
        self.__test_active = False

        self.__preinit_phase = defaults.preinit_phase
        self.__target_phase = defaults.target_phase
        self.__initial_phase = defaults.initial_phase
        self.__skew_rate = defaults.skew_rate
        self.__laser_warmup_time = defaults.laser_warmup_time
        self.__chopper_startup_time = defaults.chopper_startup_time
        self.__requested_chopper_frequency_hz = None
        self.__status_publisher = None
        self.__timing_status_publisher = None
        self.__run_event_provider = None
        self.__run_event_emitter = RunEventEmitter(uuids.UUID_EXPOSURE_CONTROLLER)
        self.__diagnostic_stream = None
        self.__diagnostic_run_id = None
        self.__diagnostic_phase = None
        self.__last_diagnostic_fingerprint = None
        self.__last_laser_status = None
        self.__pending_run_id = None
        self.__status_item_cache = dict()
        self.__acquisition_health = None
        self.__acquisition_health_received_at = 0.0
        self.__target_status = None
        self.__watchdog_stop_event = None
        self.__watchdog_stop_request = None
        self.__watchdog_next_stop_attempt = 0.0
        self.__watchdog_stop_requested_at = 0.0
        self.__watchdog_stop_error = None
        self.__watchdog_shutdown_pending = False
        self.__watchdog_shutdown_ok = False
        self.__watchdog_next_shutdown_attempt = 0.0
        self.__watchdog_alarm_context = None
        self.__watchdog_alarm_state = None
        self.__watchdog_alarm_error = None

        self.__setter_queue = queue.Queue()

        self.__preinit_setup_pending = False
        self.__start_setup_pending = False
        self.__stop_setup_pending = False
        self.__stop_without_output = False

        self.__test_preinit_setup_pending = False
        self.__test_init_setup_pending = False
        self.__test_stop_setup_pending = False

        self.__config_save_queue = queue.Queue()
        self.__config_save_in_progress = False

        self.__SAVE_PATH = os.path.join(os.environ["EUVL_PATH"], "datasets")
        self.__load_config()

        self.__sync: LaserSyncProvider = (create_hardware_provider if sync_factory is None else sync_factory)()
        ok, status = self.__sync.set_initial_phase(self.__initial_phase)
        if not ok:
            raise RuntimeError(f"Failed to set initial phase during startup: {status}")
        ok, status = self.__sync.set_skew_rate(self.__skew_rate)
        if not ok:
            raise RuntimeError(f"Failed to set skew rate during startup: {status}")
        ok, status = self.__sync.set_laser_warmup_time(self.__laser_warmup_time)
        if not ok:
            raise RuntimeError(f"Failed to set laser warmup time during startup: {status}")
        ok, status = self.__sync.set_chopper_startup_time(self.__chopper_startup_time)
        if not ok:
            raise RuntimeError(f"Failed to set chopper startup time during startup: {status}")
        ok, status = self.__sync.set_target_phase(self.__initial_phase)
        if not ok:
            raise RuntimeError(f"Failed to set target phase during startup: {status}")
        ok, status = self.__sync.set_current_phase(self.__initial_phase)
        if not ok:
            raise RuntimeError(f"Failed to set current phase during startup: {status}")
        self.__sync.start()

        def _on_ready():
            if self.__did_config:
                return

            self.__did_config = True
            sh = self.__client.register_subsystem("Laser Sync", uuids.UUID_LASER_CONTROLLER)
            self.__on_got_subsystem(sh)

        self.__client = client.DDSClient(c_uuid, logger=self.__logger)
        self.__client.when_ready().then(_on_ready)

        self.__daemon = daemon.Daemon(exception_handler=self.handle_exception)
        self.__daemon.add(target=self.__thread)
        self.__daemon.add(target=self.__setter_worker_thread)
        self.__daemon.add(target=self.__config_saver_thread)
        self.__daemon.start()

        super().__init__("exposure", "Laser Sync", self.__logger)
        self.register_experiment_settings_type(ExposureSettings)

    def handle_exception(self, e: Exception):
        self.__log("Caught exception on daemon thread!", level="ERROR")
        for line in traceback.format_exception(None, e, e.__traceback__):
            for split in line.split('\n'):
                self.__log(split, level="ERROR")

    def __log(self, msg, level = "INFO", **data):
        if self.__logger is None:
            print(level, msg)
            return
        
        self.__logger.log(msg, level=level, l_type="SW", subsystem="Laser Sync Controller", **data)

    def __load_config(self):
        library = db_library.Library(self.__SAVE_PATH)
        recs = library.query({"name": "Laser Sync Controller Save State", "limit": 1})

        try:
            if not recs:
                rec = library.create_entry("Laser Sync Controller Save State", "Saves the phase configuration of the Laser Sync Controller")
            else:
                rec = recs[0]

            res = rec.resource("laser_config.bin", "Laser Config", "rb")
            b_data = res.read()
            res.close()

            values = segment_bytes.decode(b_data)
            self.__preinit_phase = float(pickle.loads(values[0]))
            self.__target_phase = float(pickle.loads(values[1]))
            if len(values) >= 3:
                self.__initial_phase = float(pickle.loads(values[2]))
            else:
                self.__initial_phase = 0.0
            if len(values) >= 4:
                self.__skew_rate = float(pickle.loads(values[3]))
            else:
                self.__skew_rate = 1.0
            if len(values) >= 5:
                self.__laser_warmup_time = float(pickle.loads(values[4]))
            else:
                self.__laser_warmup_time = 5.0
            if len(values) >= 6:
                self.__chopper_startup_time = float(pickle.loads(values[5]))
            else:
                self.__chopper_startup_time = 5.0

            self.__logger.log(
                f"Loaded laser config preinit_phase={self.__preinit_phase}, target_phase={self.__target_phase}, initial_phase={self.__initial_phase}, skew_rate={self.__skew_rate}, laser_warmup_time={self.__laser_warmup_time}, chopper_startup_time={self.__chopper_startup_time}",
                level="DEBUG",
                l_type="CTRL",
                subsystem="Laser Sync Controller",
                event="load_laser_config",
            )
        except (FileNotFoundError, ValueError, IndexError, TypeError, struct.error, pickle.UnpicklingError):
            self.__logger.log(
                "No saved laser config found, or saved config is invalid. Using defaults.",
                level="WARN",
                l_type="CTRL",
                subsystem="Laser Sync Controller",
                event="load_laser_config",
            )

            if not recs:
                rec = library.create_entry("Laser Sync Controller Save State", "Saves the phase configuration of the Laser Sync Controller")
            else:
                rec = recs[0]

            res = rec.resource("laser_config.bin", "Laser Config", "wb")
            bdata = segment_bytes.encode([
                pickle.dumps(self.__preinit_phase),
                pickle.dumps(self.__target_phase),
                pickle.dumps(self.__initial_phase),
                pickle.dumps(self.__skew_rate),
                pickle.dumps(self.__laser_warmup_time),
                pickle.dumps(self.__chopper_startup_time),
            ])
            res.write(bdata)
            res.close()
        finally:
            library.close()

    def __save_config(self):
        library = db_library.Library(self.__SAVE_PATH)
        recs = library.query({"name": "Laser Sync Controller Save State", "limit": 1})

        try:
            if not recs:
                self.__logger.log(
                    "Could not find laser config record while saving. Creating new record.",
                    level="WARN",
                    l_type="CTRL",
                    subsystem="Laser Sync Controller",
                    event="save_laser_config",
                )
                rec = library.create_entry("Laser Sync Controller Save State", "Saves the phase configuration of the Laser Sync Controller")
            else:
                rec = recs[0]

            self.__logger.log(
                f"Saving laser config preinit_phase={self.__preinit_phase}, target_phase={self.__target_phase}, initial_phase={self.__initial_phase}, skew_rate={self.__skew_rate}, laser_warmup_time={self.__laser_warmup_time}, chopper_startup_time={self.__chopper_startup_time}",
                level="DEBUG",
                l_type="CTRL",
                subsystem="Laser Sync Controller",
                event="save_laser_config",
            )

            res = rec.resource("laser_config.bin", "Laser Config", "wb")
            bdata = segment_bytes.encode([
                pickle.dumps(self.__preinit_phase),
                pickle.dumps(self.__target_phase),
                pickle.dumps(self.__initial_phase),
                pickle.dumps(self.__skew_rate),
                pickle.dumps(self.__laser_warmup_time),
                pickle.dumps(self.__chopper_startup_time),
            ])
            res.write(bdata)
            res.close()
        finally:
            library.close()

    def __request_config_save(self):
        self.__config_save_queue.put(1)

    def __config_saver_thread(self, stop_flag: daemon.StopFlag):
        while stop_flag.run() and self.__run:
            try:
                self.__config_save_queue.get(timeout=0.2)
            except queue.Empty:
                continue

            while not self.__config_save_queue.empty():
                try:
                    self.__config_save_queue.get_nowait()
                except queue.Empty:
                    break

            self.__config_save_in_progress = True
            try:
                self.__save_config()
            except Exception as exc:
                self.__logger.log(
                    f"Failed to save laser config: {exc}",
                    level="ERROR",
                    l_type="CTRL",
                    subsystem="Laser Sync Controller",
                    event="save_laser_config",
                )
            finally:
                self.__config_save_in_progress = False

    @staticmethod
    def __to_bytes(status: str | bytes | None) -> bytes:
        if status is None:
            return b""
        if isinstance(status, bytes):
            return status
        return str(status).encode("utf-8", errors="replace")

    def __provider_set(self, handle, step_label: str, setter, *args):
        if handle is not None:
            handle.feedback(magics.OP_IN_PROGRESS + f": {step_label}...".encode("utf-8"))

        try:
            context = None
            if handle is not None:
                context = handle.get_context() if hasattr(handle, "get_context") else None
                if context is not None:
                    context.check_active()
                    self.__mark_control_use(context)
            if context is not None and args and args[0] is True and setter in (self.__sync.set_laser_on, self.__sync.set_chopper_on):
                with self.__control_lock:
                    context.check_active()
                    if not any(claim.get_mode() == RESOURCE_ACTIVITY for claim in self.__control_claims.values()):
                        return False, b"Enabling laser or chopper requires a live activity; the previous activity has ended."
                    self.__control_used.update(claim.get_uuid() for claim in self.__control_claims.values()
                                               if claim.get_mode() == RESOURCE_ACTIVITY)
                    ok, status = setter(*args)
            else:
                ok, status = setter(*args)
        except Exception as exc:
            self.__log(
                f"Provider operation {step_label} raised an exception: {exc}",
                level="ERROR",
                event="laser_provider_operation",
                step=step_label,
            )
            return False, self.__to_bytes(f"{step_label} failed: {exc}")
        b_status = self.__to_bytes(status)

        if handle is not None and b_status:
            handle.feedback(magics.OP_IN_PROGRESS + b": " + b_status)

        if not ok:
            self.__log(
                f"Provider operation {step_label} failed: {b_status.decode('utf-8', errors='replace')}",
                level="ERROR",
                event="laser_provider_operation",
                step=step_label,
            )

        return bool(ok), b_status

    def __put_status_item_if_changed(self, code: int, severity: int, message: str):
        if self.__subsystem is None:
            return

        status = (severity, message)
        if self.__status_item_cache.get(code) == status:
            return

        self.__subsystem.put_status_item(StatusItem(severity, code, message))
        self.__status_item_cache[code] = status
        if severity == StatusItem.STATE_ALARM:
            self.__log(message, level="ERROR", event="laser_status_alarm", status_code=code)
        elif severity == StatusItem.STATE_WARN:
            self.__log(message, level="WARNING", event="laser_status_warning", status_code=code)

    def __clear_status_item_if_exists(self, code: int):
        if self.__subsystem is None:
            return

        if self.__subsystem.get_status_item_exists(code):
            self.__subsystem.clear_status_item(code)

        self.__status_item_cache.pop(code, None)

    def __record_chopper_on_result(self, ok: bool, status: bytes | str | None):
        if ok:
            self.__clear_status_item_if_exists(200)
            return

        msg = self.__to_bytes(status).decode("utf-8", errors="replace")
        self.__put_status_item_if_changed(200, StatusItem.STATE_ALARM, f"Chopper failed to turn on: {msg}")

    def __get_provider_status(self) -> LaserSyncProviderStatus | None:
        refresh = getattr(self.__sync, "refresh_hardware_status", None)
        if not callable(refresh):
            return None
        try:
            return refresh()
        except Exception as exc:
            self.__log(
                f"Unable to refresh physical laser status: {exc}",
                level="ERROR",
                event="laser_provider_status",
            )
            return None

    @staticmethod
    def __chopper_ready(status) -> bool:
        """Keep sync readiness separate from the controller's enable readback."""
        if getattr(status, "chopper_connected", None) is False:
            return False
        if getattr(status, "chopper_enabled", None) is False:
            return False
        at_target = getattr(status, "chopper_at_target", None)
        if at_target is not None:
            return bool(at_target)
        if getattr(status, "chopper_enabled", None) is not None:
            return False  # Modern readback exists, but its frequency is unknown.
        return bool(status.chopper_on)  # Legacy providers reported readiness here.

    def __update_status_items(self):
        provider_status = self.__get_provider_status()
        laser_on = provider_status.laser_on if provider_status is not None else self.__sync.get_laser_on()
        chopper_on = provider_status.chopper_on if provider_status is not None else self.__sync.get_chopper_on()
        chopper_ready = self.__chopper_ready(provider_status) if provider_status is not None else self.__sync.get_chopper_on()
        laser_warming = self.__sync.get_laser_warming_up()
        chopper_starting = provider_status.chopper_starting_up if provider_status is not None else self.__sync.get_chopper_starting_up()

        self.__update_watchdog_alarm_status()
        if self.__watchdog_alarm_context is not None:
            self.__put_status_item_if_changed(0, StatusItem.STATE_INFO, "Acquisition watchdog active")
        elif provider_status is not None and not provider_status.chopper_connected:
            self.__put_status_item_if_changed(0, StatusItem.STATE_WARN, "Chopper state unavailable")
        elif provider_status is not None and provider_status.chopper_error:
            self.__put_status_item_if_changed(0, StatusItem.STATE_WARN, provider_status.chopper_error)
        elif laser_warming:
            self.__put_status_item_if_changed(0, StatusItem.STATE_INFO, "Warming up")
        elif chopper_starting:
            self.__put_status_item_if_changed(0, StatusItem.STATE_INFO, "Starting")
        elif laser_on and chopper_ready and not self.__phase_at(self.__sync.get_target_phase()):
            self.__put_status_item_if_changed(0, StatusItem.STATE_INFO, "Moving phase")
        elif laser_on and chopper_ready:
            self.__put_status_item_if_changed(0, StatusItem.STATE_INFO, "Ready")
        elif chopper_on and not chopper_ready:
            self.__put_status_item_if_changed(0, StatusItem.STATE_WARN, "Chopper not at target frequency")
        elif provider_status is not None and not chopper_on and provider_status.chopper_spinning:
            self.__put_status_item_if_changed(0, StatusItem.STATE_INFO, "Chopper disabled; still spinning")
        elif laser_on:
            self.__put_status_item_if_changed(0, StatusItem.STATE_INFO, "Laser on")
        elif chopper_on:
            self.__put_status_item_if_changed(0, StatusItem.STATE_INFO, "Chopper on")
        else:
            self.__put_status_item_if_changed(0, StatusItem.STATE_INFO, "Idle")

        if laser_on and not chopper_ready:
            self.__put_status_item_if_changed(100, StatusItem.STATE_ALARM, "Laser enabled while chopper is not at target frequency.")
            self.__put_status_item_if_changed(101, StatusItem.STATE_ALARM, "Laser has no valid chopper sync source.")
        else:
            self.__clear_status_item_if_exists(100)
            self.__clear_status_item_if_exists(101)

        if provider_status is not None and not provider_status.chopper_connected:
            detail = provider_status.chopper_error or "No connection to chopper controller."
            self.__put_status_item_if_changed(102, StatusItem.STATE_ALARM, f"Chopper controller disconnected: {detail}")
        else:
            self.__clear_status_item_if_exists(102)

        if provider_status is not None and not provider_status.waveform_connected:
            detail = provider_status.waveform_error or "No connection to waveform generator."
            self.__put_status_item_if_changed(103, StatusItem.STATE_ALARM, f"Waveform generator disconnected: {detail}")
        else:
            self.__clear_status_item_if_exists(103)

        if provider_status is not None and provider_status.chopper_recovery_exhausted:
            detail = provider_status.chopper_error or "Automatic recovery limit reached."
            self.__put_status_item_if_changed(104, StatusItem.STATE_ALARM, f"Chopper recovery exhausted: {detail}")
        else:
            self.__clear_status_item_if_exists(104)

        if chopper_on:
            self.__put_status_item_if_changed(1, StatusItem.STATE_INFO, "Chopper on")
        else:
            self.__clear_status_item_if_exists(1)

        if laser_on:
            self.__put_status_item_if_changed(2, StatusItem.STATE_INFO, "Laser on")
        else:
            self.__clear_status_item_if_exists(2)

        if laser_warming and chopper_starting:
            self.__put_status_item_if_changed(3, StatusItem.STATE_INFO, "Laser warming, chopper starting")
        elif laser_warming:
            self.__put_status_item_if_changed(3, StatusItem.STATE_INFO, "Laser warming")
        elif chopper_starting:
            self.__put_status_item_if_changed(3, StatusItem.STATE_INFO, "Chopper starting")
        else:
            self.__clear_status_item_if_exists(3)

    def __reset_to_initial_phase(self, handle=None):
        ok, status = self.__provider_set(handle, "Setting initial target phase", self.__sync.set_target_phase, self.__initial_phase)
        if not ok:
            return False, status

        ok, status = self.__provider_set(handle, "Resetting current phase", self.__sync.set_current_phase, self.__initial_phase)
        if not ok:
            return False, status

        return True, f"Reset to initial phase {self.__initial_phase:.3f}.".encode("utf-8")

    def __on_control_claim(self, _requester, claim, handle):
        with self.__control_lock:
            self.__control_claims[claim.get_uuid()] = claim
        handle.ret()

    def __mark_control_use(self, context):
        if not hasattr(context, "get_wire"):
            return
        with self.__control_lock:
            context.check_active()
            self.__control_used.update(claim.get_uuid() for claim in context.get_wire().get_claims()
                                       if claim.get_mode() == RESOURCE_ACTIVITY and claim.get_uuid() in self.__control_claims)

    def __activity_was_used(self, handle):
        context = handle.get_context() if hasattr(handle, "get_context") else None
        if context is None or not hasattr(context, "get_wire"):
            return True
        with self.__control_lock:
            claims = [claim for claim in context.get_wire().get_claims() if claim.get_mode() == RESOURCE_ACTIVITY]
            return not claims or any(claim.get_uuid() in self.__control_used for claim in claims)

    def __on_control_release(self, claim, _reason, handle):
        with self.__control_lock:
            self.__control_claims.pop(claim.get_uuid(), None)
            used = claim.get_uuid() in self.__control_used
            self.__control_used.discard(claim.get_uuid())
            cleanup = ((claim.get_mode() == RESOURCE_ACTIVITY and used)
                       or (claim.get_mode() == RESOURCE_OPERATOR and not self.__control_claims))
        if cleanup:
            self.__enqueue_setter_job("control_cleanup", (handle, claim.get_mode() == RESOURCE_ACTIVITY))
        else:
            # The SDK still drains this claim's outstanding command contexts.
            handle.ret()

    def __on_control_recover(self, _action, handle):
        with self.__control_lock:
            self.__control_claims.clear()
            self.__control_used.clear()
        self.__enqueue_setter_job("control_cleanup", (handle, True))

    def __execute_control_cleanup(self, payload):
        handle, activity_cleanup = payload
        with self.__control_lock:
            if not activity_cleanup and self.__control_claims:
                handle.ret()
                return
        # Execute in the same queue as normal setters, after any physical call
        # already in progress. SDK cleanup acknowledgement also waits for its
        # cancelled command contexts to finish.
        self.__discard_cancelled_handles()
        ok, reason = self.__provider_set(None, "Releasing laser control", self.__sync.set_laser_on, False)
        if not ok or self.__sync.get_laser_on():
            handle.fail(reason or b"Laser output did not disable during ownership cleanup.")
            return
        self.__experiment_active = False
        self.__test_active = False
        handle.ret()

    def __discard_cancelled_handles(self):
        for name in ("preinit", "start", "stop", "test_preinit", "test_init", "test_stop",
                     "test_laser_on", "test_laser_off", "test_chopper_on", "test_chopper_off",
                     "test_set_phase", "do_timed_exposure", "do_continuous_exposure", "laser_shut"):
            attribute = "_LaserSyncSubsystem__" + name + "_handle"
            handle = getattr(self, attribute, None)
            context = handle.get_context() if handle is not None and hasattr(handle, "get_context") else None
            if context is None:
                continue
            try:
                context.check_active()
            except RuntimeError as exc:
                handle.fail(str(exc).encode())
                setattr(self, attribute, None)
                pending = "_LaserSyncSubsystem__" + name + "_setup_pending"
                if hasattr(self, pending):
                    setattr(self, pending, False)

    def __control_event(self, callback, pending_name):
        def invoke(requester, value, handle):
            with self.__control_lock:
                if getattr(self, "_LaserSyncSubsystem__" + pending_name + "_handle", None) is not None:
                    handle.fail(b"This laser command is already in progress.")
                    return
                context = handle.get_context()
                if context is not None:
                    context.begin()
                callback(requester, value, handle)
        return invoke

    def __control_kv(self, setter):
        def invoke(requester, value, handle):
            self.__enqueue_setter_job("control_kv", (setter, requester, value, handle))
        return invoke

    def __execute_control_kv(self, payload):
        setter, requester, value, handle = payload
        try:
            context = handle.get_context()
            if context is not None:
                context.begin()
                self.__mark_control_use(context)
            state, result = setter(None, requester, value)
            if state == magics.TRANSOP_STATE_OK:
                handle.ret(result)
            else:
                handle.fail(result)
        except Exception as exc:
            handle.fail(str(exc).encode())

    def __enqueue_setter_job(self, job_name: str, payload=None):
        owner = {
            "exp_preinit": "preinit", "exp_preinit_laser": "preinit", "exp_start": "start", "exp_stop": "stop",
            "test_preinit_laser": "test_preinit",
        }.get(job_name, job_name)
        attribute = "_LaserSyncSubsystem__" + owner + "_handle"
        expected = getattr(self, attribute, None)
        self.__setter_queue.put((job_name, payload, attribute, expected))

    def __setter_worker_thread(self, stop_flag: daemon.StopFlag):
        while stop_flag.run() and self.__run:
            try:
                job_name, payload, attribute, expected = self.__setter_queue.get(timeout=0.1)
            except queue.Empty:
                continue

            try:
                if expected is not None and getattr(self, attribute, None) is not expected:
                    continue
                if job_name == "control_cleanup":
                    self.__execute_control_cleanup(payload)
                elif job_name == "retire_startup":
                    # This queue boundary drains any physical setter that was
                    # already executing when stop detached its lifecycle handle.
                    for handle in payload:
                        handle.fail(b"Laser startup was interrupted by stop.")
                elif job_name == "control_kv":
                    self.__execute_control_kv(payload)
                elif job_name == "exp_preinit":
                    self.__execute_exp_preinit_setters()
                elif job_name == "exp_preinit_laser":
                    self.__execute_exp_preinit_laser_setters()
                elif job_name == "exp_start":
                    self.__execute_exp_start_setters()
                elif job_name == "exp_stop":
                    self.__execute_exp_stop_setters()
                elif job_name == "test_preinit":
                    self.__execute_test_preinit_setters()
                elif job_name == "test_preinit_laser":
                    self.__execute_test_preinit_laser_setters()
                elif job_name == "test_init":
                    self.__execute_test_init_setters()
                elif job_name == "test_stop":
                    self.__execute_test_stop_setters()
                elif job_name == "test_laser_on":
                    self.__execute_test_laser_on_setters()
                elif job_name == "test_laser_off":
                    self.__execute_test_laser_off_setters()
                elif job_name == "test_chopper_on":
                    self.__execute_test_chopper_on_setters()
                elif job_name == "test_chopper_off":
                    self.__execute_test_chopper_off_setters()
                elif job_name == "test_set_phase":
                    self.__execute_test_set_phase_setters(float(payload))
                elif job_name == "do_timed_exposure":
                    self.__execute_do_timed_exposure(float(payload))
                elif job_name == "do_continuous_exposure":
                    self.__execute_do_continuous_exposure()
                elif job_name == "laser_shut":
                    self.__execute_laser_shut()
                elif job_name == "watchdog_shutdown":
                    self.__execute_watchdog_shutdown()
            except Exception as exc:
                self.__logger.log(
                    f"Setter worker error in {job_name}: {exc}",
                    level="ERROR",
                    l_type="CTRL",
                    subsystem="Laser Sync Controller",
                    event="setter_worker",
                )

    def __execute_exp_preinit_setters(self):
        handle = self.__preinit_handle
        if handle is None:
            self.__preinit_setup_pending = False
            return

        ok, status = self.__provider_set(
            handle,
            "Setting chopper frequency",
            self.__sync.set_chopper_frequency_hz,
            self.__requested_chopper_frequency_hz,
        )
        if not ok:
            handle.fail(b"Preinit failed: " + status)
            self.__preinit_handle = None
            self.__preinit_setup_pending = False
            self.__experiment_active = False
            return

        ok, status = self.__provider_set(handle, "Turning chopper on", self.__sync.set_chopper_on, True)
        self.__record_chopper_on_result(ok, status)
        if not ok:
            handle.fail(b"Preinit failed: " + status)
            self.__preinit_handle = None
            self.__preinit_setup_pending = False
            self.__experiment_active = False
            return

        self.__preinit_setup_pending = False
        handle.feedback(b"Chopper enable requested, waiting for target frequency before enabling laser.")

    def __execute_exp_preinit_laser_setters(self):
        handle = self.__preinit_handle
        if handle is None:
            self.__preinit_setup_pending = False
            return

        if self.__watchdog_alarm_context is not None or self.__stop_handle is not None:
            self.__preinit_setup_pending = False
            return
        ok, status = self.__provider_set(handle, "Turning laser on", self.__sync.set_laser_on, True)
        if not ok:
            handle.fail(b"Preinit failed while enabling laser: " + status)
            self.__preinit_handle = None
            self.__preinit_setup_pending = False
            self.__experiment_active = False
            return

        ok, status = self.__provider_set(handle, "Setting preinit phase", self.__sync.set_target_phase, self.__preinit_phase)
        if not ok:
            handle.fail(b"Preinit failed: " + status)
            self.__preinit_handle = None
            self.__preinit_setup_pending = False
            self.__experiment_active = False
            return

        self.__preinit_setup_pending = False
        handle.feedback(b"Laser enabled, waiting for warmup and preinit phase.")

    def __execute_exp_start_setters(self):
        handle = self.__start_handle
        if handle is None:
            self.__start_setup_pending = False
            return
        if self.__watchdog_alarm_context is not None or self.__stop_handle is not None:
            self.__start_setup_pending = False
            return

        ok, status = self.__provider_set(handle, "Setting target phase", self.__sync.set_target_phase, self.__target_phase)
        if not ok:
            handle.fail(b"Init failed: " + status)
            self.__start_handle = None
            self.__start_setup_pending = False
            return

        self.__start_setup_pending = False
        handle.feedback(b"Init setup complete, waiting for target phase.")

    def __execute_exp_stop_setters(self):
        handle = self.__stop_handle
        if handle is None:
            self.__stop_setup_pending = False
            return

        if not self.__activity_was_used(handle):
            self.__stop_without_output = True
            self.__stop_setup_pending = False
            return

        ok, status = self.__provider_set(handle, "Turning laser off", self.__sync.set_laser_on, False)
        if not ok:
            handle.fail(b"Stop failed: " + status)
            self.__stop_handle = None
            self.__stop_setup_pending = False
            return

        ok, status = self.__reset_to_initial_phase(handle)
        if not ok:
            handle.fail(b"Stop failed: " + status)
            self.__stop_handle = None
            self.__stop_setup_pending = False
            return

        self.__stop_setup_pending = False
        handle.feedback(b"Stop complete, waiting for laser to disable.")

    def __execute_test_preinit_setters(self):
        handle = self.__test_preinit_handle
        if handle is None:
            self.__test_preinit_setup_pending = False
            return

        ok, status = self.__provider_set(handle, "Turning chopper on", self.__sync.set_chopper_on, True)
        self.__record_chopper_on_result(ok, status)
        if not ok:
            self.__test_active = False
            handle.fail(status)
            self.__test_preinit_handle = None
            self.__test_preinit_setup_pending = False
            return

        self.__test_preinit_setup_pending = False
        handle.feedback(magics.OP_IN_PROGRESS + b": chopper enable requested; waiting for target frequency.")

    def __execute_test_preinit_laser_setters(self):
        handle = self.__test_preinit_handle
        if handle is None:
            self.__test_preinit_setup_pending = False
            return

        ok, status = self.__provider_set(handle, "Turning laser on", self.__sync.set_laser_on, True)
        if not ok:
            self.__test_active = False
            handle.fail(status)
            self.__test_preinit_handle = None
            self.__test_preinit_setup_pending = False
            return

        ok, status = self.__provider_set(handle, "Setting preinit phase", self.__sync.set_target_phase, self.__preinit_phase)
        if not ok:
            self.__test_active = False
            handle.fail(status)
            self.__test_preinit_handle = None
            self.__test_preinit_setup_pending = False
            return

        self.__test_preinit_setup_pending = False
        handle.feedback(magics.OP_IN_PROGRESS + b": laser enabled; waiting for warmup and preinit phase.")

    def __execute_test_init_setters(self):
        handle = self.__test_init_handle
        if handle is None:
            self.__test_init_setup_pending = False
            return

        ok, status = self.__provider_set(handle, "Setting target phase", self.__sync.set_target_phase, self.__target_phase)
        if not ok:
            self.__test_active = False
            handle.fail(status)
            self.__test_init_handle = None
            self.__test_init_setup_pending = False
            return

        self.__test_init_setup_pending = False
        handle.feedback(magics.OP_IN_PROGRESS + b": test init setup complete.")

    def __execute_test_stop_setters(self):
        handle = self.__test_stop_handle
        if handle is None:
            self.__test_stop_setup_pending = False
            return

        ok, status = self.__provider_set(handle, "Turning laser off", self.__sync.set_laser_on, False)
        if not ok:
            handle.fail(status)
            self.__test_stop_handle = None
            self.__test_stop_setup_pending = False
            return

        ok, status = self.__reset_to_initial_phase(handle)
        if not ok:
            handle.fail(status)
            self.__test_stop_handle = None
            self.__test_stop_setup_pending = False
            return

        self.__test_stop_setup_pending = False
        handle.feedback(magics.OP_IN_PROGRESS + b": test stop setup complete.")

    def __execute_test_laser_on_setters(self):
        handle = self.__test_laser_on_handle
        if handle is None:
            return

        ok, status = self.__provider_set(handle, "Turning laser on", self.__sync.set_laser_on, True)
        self.__test_laser_on_handle = None
        if not ok:
            handle.fail(status)
            return

        self.__refresh_test_active()
        handle.ret(OP_OK + b": " + status)

    def __execute_test_laser_off_setters(self):
        handle = self.__test_laser_off_handle
        if handle is None:
            return

        ok, status = self.__provider_set(handle, "Turning laser off", self.__sync.set_laser_on, False)
        if not ok:
            self.__test_laser_off_handle = None
            handle.fail(status)
            return

        ok, status = self.__reset_to_initial_phase(handle)
        self.__test_laser_off_handle = None
        if not ok:
            handle.fail(status)
            return

        self.__refresh_test_active()
        handle.ret(OP_OK + b": " + status)

    def __execute_test_chopper_on_setters(self):
        print("Executing test chopper on setters")
        handle = self.__test_chopper_on_handle
        if handle is None:
            return

        ok, status = self.__provider_set(handle, "Turning chopper on", self.__sync.set_chopper_on, True)
        self.__test_chopper_on_handle = None
        self.__record_chopper_on_result(ok, status)
        if not ok:
            handle.fail(status)
            return

        self.__refresh_test_active()
        handle.ret(OP_OK + b": " + status)

    def __execute_test_chopper_off_setters(self):
        print("Executing test chopper off setters")
        handle = self.__test_chopper_off_handle
        if handle is None:
            return

        ok, status = self.__provider_set(handle, "Turning chopper off", self.__sync.set_chopper_on, False)
        self.__test_chopper_off_handle = None
        if not ok:
            handle.fail(status)
            return

        self.__refresh_test_active()
        handle.ret(OP_OK + b": " + status)

    def __execute_test_set_phase_setters(self, phase: float):
        handle = self.__test_set_phase_handle
        if handle is None:
            return

        ok, status = self.__provider_set(handle, "Setting manual phase", self.__sync.set_target_phase, phase)
        self.__test_set_phase_handle = None
        if not ok:
            handle.fail(status)
            return

        self.__refresh_test_active()
        handle.ret(OP_OK + b": " + status)

    def __execute_do_timed_exposure(self, expose_time: float):
        handle = self.__do_timed_exposure_handle
        if handle is None:
            return

        self.__do_timed_exposure_handle = None
        try:
            ok, status = self.__provider_set(handle, "Running timed exposure", self.__sync.do_single_shot, self.__preinit_phase, self.__target_phase, expose_time)
        except Exception as exc:
            handle.fail(self.__to_bytes(f"Timed exposure failed: {exc}"))
            return

        if not ok:
            handle.fail(status)
            return

        handle.ret(OP_OK + b": " + status)

    def __execute_do_continuous_exposure(self):
        handle = self.__do_continuous_exposure_handle
        if handle is None:
            return

        self.__do_continuous_exposure_handle = None
        try:
            ok, status = self.__provider_set(handle, "Starting continuous exposure", self.__sync.set_target_phase, self.__target_phase)
        except Exception as exc:
            handle.fail(self.__to_bytes(f"Continuous exposure failed: {exc}"))
            return

        if not ok:
            handle.fail(status)
            return

        handle.ret(OP_OK + b": " + status)

    def __execute_laser_shut(self):
        handle = self.__laser_shut_handle
        if handle is None:
            return

        self.__laser_shut_handle = None
        try:
            ok, status = self.__provider_set(handle, "Shutting laser", self.__sync.set_target_phase, self.__preinit_phase)
        except Exception as exc:
            handle.fail(self.__to_bytes(f"Laser shut failed: {exc}"))
            return

        if not ok:
            handle.fail(status)
            return

        handle.ret(OP_OK + b": " + status)

    def __update_watchdog_alarm_status(self):
        context = self.__watchdog_alarm_context
        if context is None:
            self.__clear_status_item_if_exists(105)
            return
        state = self.__watchdog_alarm_state
        action = {
            "shutdown_pending": "exposure stop requested; laser disable pending",
            "shutdown_accepted": "exposure stop requested; laser disable command accepted",
            "shutdown_failed": "exposure stop requested; laser disable FAILED",
        }.get(state, "exposure stop requested")
        message = f"Acquisition watchdog: {action}. {context['reason']}"
        details = []
        if context["last_pulse_age_seconds"] is not None:
            details.append(f"last pulse {context['last_pulse_age_seconds']:.3f} s ago")
        if context["last_sequence"] is not None:
            details.append(f"sequence {context['last_sequence']}")
        if context["session_id"] is not None:
            details.append(f"session {context['session_id'][:8]}")
        if details:
            message += " (" + "; ".join(details) + ")"
        if self.__watchdog_alarm_error is not None:
            message += f" Provider error: {self.__watchdog_alarm_error}"
        if self.__watchdog_stop_error is not None:
            message += f" Exposure stop request: {self.__watchdog_stop_error}"
        self.__put_status_item_if_changed(105, StatusItem.STATE_ALARM, message)

    def __reset_watchdog_alarm(self):
        self.__watchdog_alarm_context = None
        self.__watchdog_alarm_state = None
        self.__watchdog_alarm_error = None
        self.__watchdog_stop_request = None
        self.__watchdog_next_stop_attempt = 0.0
        self.__watchdog_stop_requested_at = 0.0
        self.__watchdog_stop_error = None
        self.__watchdog_shutdown_pending = False
        self.__watchdog_shutdown_ok = False
        self.__watchdog_next_shutdown_attempt = 0.0
        self.__clear_status_item_if_exists(105)

    def __watchdog_log(self, message: str, *, event: str, level: str, context=None, **data):
        # Keep the triggering observation, even if newer healthy data has arrived.
        context = self.__watchdog_alarm_context if context is None else context
        self.__logger.log(
            message, level=level, l_type="CTRL", subsystem="Laser Sync Controller",
            event=event, **(context or {}), **data,
        )

    def __execute_watchdog_shutdown(self):
        # Disable the trigger output independently of DDS/coordinator progress.
        # Provider success acknowledges a command, not measured beam extinction.
        try:
            ok, status = self.__sync.set_laser_on(False)
            if not ok:
                raise RuntimeError(self.__to_bytes(status).decode("utf-8", errors="replace"))
            self.__watchdog_shutdown_ok = True
            self.__watchdog_alarm_state = "shutdown_accepted"
            self.__watchdog_alarm_error = None
            self.__watchdog_log(
                "Acquisition watchdog laser disable command accepted; exposure stop requested.",
                level="ERROR", event="acquisition_watchdog_disable_accepted",
            )
        except Exception as exc:
            self.__watchdog_shutdown_ok = False
            self.__watchdog_alarm_state = "shutdown_failed"
            self.__watchdog_alarm_error = f"{type(exc).__name__}: {exc}"
            self.__watchdog_log(
                f"Acquisition watchdog could not disable laser output: {self.__watchdog_alarm_error}",
                level="ERROR", event="acquisition_watchdog_disable_failed",
                provider_error=self.__watchdog_alarm_error,
            )
        finally:
            self.__watchdog_next_shutdown_attempt = time.monotonic() + 1.0
            self.__watchdog_shutdown_pending = False
            self.__update_watchdog_alarm_status()

    def __request_watchdog_exposure_stop(self):
        if self.__stop_handle is not None:
            return
        now = time.monotonic()
        request = self.__watchdog_stop_request
        if request is not None:
            if request.is_in_progress():
                if now - self.__watchdog_stop_requested_at < self.WATCHDOG_STOP_TIMEOUT_SECONDS:
                    return
                # DDS event handles do not expire automatically. Abandon this
                # request before retrying if our normal stop callback never arrived.
                try:
                    request.abort()
                except Exception as exc:
                    self.__watchdog_log(
                        f"Acquisition watchdog expired stop request cleanup failed: {exc}",
                        level="ERROR", event="acquisition_watchdog_stop_abort_failed",
                    )
                self.__watchdog_stop_error = "delivery timed out before laser stop callback; retrying"
            elif request.get_state(uuids.UUID_EXPOSURE_CONTROLLER) == magics.EVENT_OK:
                return
            else:
                self.__watchdog_stop_error = "delivery failed; retrying"
            self.__watchdog_stop_request = None
            self.__watchdog_next_stop_attempt = now + 1.0
            self.__watchdog_log(
                f"Acquisition watchdog exposure stop {self.__watchdog_stop_error}.",
                level="ERROR", event="acquisition_watchdog_stop_failed",
            )
        if self.__stop_handle is not None or now < self.__watchdog_next_stop_attempt:
            return
        self.__watchdog_next_stop_attempt = now + 1.0
        try:
            if self.__watchdog_stop_event is None:
                raise RuntimeError("Exposure stop event is unavailable.")
            reason = "Acquisition watchdog: " + self.__watchdog_alarm_context["reason"]
            self.__watchdog_stop_requested_at = now
            self.__watchdog_stop_request = self.__watchdog_stop_event.call(
                reason.encode("utf-8"), [uuids.UUID_EXPOSURE_CONTROLLER],
            )
            self.__watchdog_stop_error = None
            self.__watchdog_log(
                "Acquisition watchdog requested a coordinated exposure stop.",
                level="ERROR", event="acquisition_watchdog_stop_requested",
            )
        except Exception as exc:
            self.__watchdog_stop_error = f"{type(exc).__name__}: {exc}"
            self.__watchdog_log(
                f"Acquisition watchdog exposure stop request failed: {self.__watchdog_stop_error}",
                level="ERROR", event="acquisition_watchdog_stop_failed",
            )

    def __phase_at(self, phase: float) -> bool:
        return abs(self.__sync.get_current_phase() - phase) <= self.PHASE_EPSILON

    def __emit_diagnostic_event(self, kind: str, payload: dict) -> bool:
        if self.__diagnostic_stream is None:
            return False
        try:
            timestamp_ns = time.time_ns()
            event = self.__diagnostic_stream.event(
                kind,
                payload,
                producer_unix_ns=timestamp_ns,
                producer_monotonic_ns=time.monotonic_ns(),
            )
            self.__run_event_emitter.emit(event)
            return True
        except Exception as exc:
            try:
                self.__log(
                    f"Laser diagnostic telemetry failed: {type(exc).__name__}: {exc}",
                    level="ERROR",
                    event="laser_diagnostic_telemetry_failed",
                )
            except Exception:
                pass
            return False

    def __open_diagnostic_stream(self, run_id: uuid.UUID | None) -> None:
        if run_id is None:
            return
        if self.__diagnostic_stream is not None and self.__diagnostic_run_id == run_id:
            return
        self.__diagnostic_run_id = run_id
        self.__diagnostic_phase = "PREINIT"
        self.__last_diagnostic_fingerprint = None
        self.__diagnostic_stream = RunEventStream(
            run_id,
            run_event_stream_id(run_id, uuids.UUID_LASER_CONTROLLER, self.DIAGNOSTIC_STREAM_NAME),
            self.DIAGNOSTIC_STREAM_NAME,
            uuids.UUID_LASER_CONTROLLER,
        )
        self.__emit_diagnostic_event(
            STREAM_START_KIND,
            {
                "source": "Laser Sync",
                "preinit_phase": self.__preinit_phase,
                "configured_target_phase": self.__target_phase,
                "requested_chopper_frequency_hz": self.__requested_chopper_frequency_hz,
            },
        )
        if self.__last_laser_status is not None:
            self.__record_diagnostic_state(self.__last_laser_status)

    def __set_diagnostic_phase(self, phase: str) -> None:
        if self.__diagnostic_stream is None or self.__diagnostic_phase == phase:
            return
        self.__diagnostic_phase = phase
        self.__last_diagnostic_fingerprint = None
        if self.__last_laser_status is not None:
            self.__record_diagnostic_state(self.__last_laser_status)

    def __record_diagnostic_state(self, status: LaserSyncStatus) -> None:
        self.__last_laser_status = status
        if self.__diagnostic_stream is None or self.__diagnostic_phase is None:
            return

        phase_target = (
            self.__preinit_phase
            if self.__diagnostic_phase == "PREINIT"
            else self.__target_phase
        )
        phase_ready = abs(status.current_phase - phase_target) <= self.PHASE_EPSILON
        laser_ready = status.laser_on and not status.laser_warming_up
        chopper_ready = self.__chopper_ready(status) and not status.chopper_starting_up
        if self.__diagnostic_phase == "STOPPING":
            gate_ready = not status.laser_on
            blockers = [] if gate_ready else ["laser_on"]
        else:
            blockers = []
            if not status.chopper_on:
                blockers.append("chopper_off")
            elif status.chopper_starting_up:
                blockers.append("chopper_starting")
            elif not chopper_ready:
                blockers.append("chopper_not_at_target")
            if not status.laser_on:
                blockers.append("laser_off")
            elif status.laser_warming_up:
                blockers.append("laser_warming")
            if not phase_ready:
                blockers.append("phase_positioning")
            gate_ready = laser_ready and chopper_ready and phase_ready

        recovery_active = bool(
            status.desired_chopper_on
            and not status.chopper_on
            and not status.chopper_recovery_exhausted
            and getattr(status, "chopper_enabled", None) is None
        )
        diagnostics = []
        if status.chopper_connected is False:
            diagnostics.append("chopper_disconnected")
        if status.waveform_connected is False:
            diagnostics.append("waveform_disconnected")
        if recovery_active:
            diagnostics.append("chopper_recovery_active")
        if status.chopper_recovery_exhausted:
            diagnostics.append("chopper_recovery_exhausted")
        if status.chopper_error:
            diagnostics.append("chopper_error")
        if status.waveform_error:
            diagnostics.append("waveform_error")

        fingerprint = (
            self.__diagnostic_phase,
            gate_ready,
            tuple(blockers),
            tuple(diagnostics),
            status.desired_laser_on,
            status.laser_on,
            status.laser_warming_up,
            status.desired_chopper_on,
            status.chopper_on,
            status.chopper_starting_up,
            status.chopper_spinning,
            status.chopper_enabled,
            status.chopper_at_target,
            status.target_chopper_frequency_hz,
            status.chopper_connected,
            status.waveform_connected,
            status.chopper_recovery_exhausted,
            status.chopper_error,
            status.waveform_error,
            phase_ready,
            status.target_phase,
        )
        if fingerprint == self.__last_diagnostic_fingerprint:
            return

        payload = {
            "phase": self.__diagnostic_phase,
            "gate_ready": gate_ready,
            "blockers": blockers,
            "diagnostics": diagnostics,
            "laser": {
                "desired_on": status.desired_laser_on,
                "on": status.laser_on,
                "warming_up": status.laser_warming_up,
                "ready": laser_ready,
            },
            "chopper": {
                "desired_on": status.desired_chopper_on,
                "on": status.chopper_on,
                "starting_up": status.chopper_starting_up,
                "spinning": status.chopper_spinning,
                "enabled": status.chopper_enabled,
                "at_target": status.chopper_at_target,
                "ready": chopper_ready,
                "target_frequency_hz": status.target_chopper_frequency_hz,
                "measured_frequency_hz": status.chopper_frequency_hz,
                "frequency_tolerance_hz": status.frequency_tolerance_hz,
                "connected": status.chopper_connected,
                "recovery_active": recovery_active,
                "recovery_exhausted": status.chopper_recovery_exhausted,
                "error": status.chopper_error,
            },
            "waveform": {
                "connected": status.waveform_connected,
                "error": status.waveform_error,
            },
            "phase_position": {
                "current": status.current_phase,
                "commanded_target": status.target_phase,
                "required_target": phase_target,
                "ready": phase_ready,
            },
        }
        if self.__emit_diagnostic_event("laser.readiness", payload):
            self.__last_diagnostic_fingerprint = fingerprint

    def __close_diagnostic_stream(self, outcome: str) -> None:
        if self.__diagnostic_stream is None:
            return
        if self.__last_laser_status is not None:
            self.__record_diagnostic_state(self.__last_laser_status)
        self.__emit_diagnostic_event(STREAM_END_KIND, {"outcome": outcome})
        self.__diagnostic_stream = None
        self.__diagnostic_run_id = None
        self.__diagnostic_phase = None
        self.__last_diagnostic_fingerprint = None

    def __preinit_ready(self) -> bool:
        return (
            self.__sync.get_laser_on()
            and self.__sync.get_chopper_on()
            and not self.__sync.get_laser_warming_up()
            and not self.__sync.get_chopper_starting_up()
            and self.__phase_at(self.__preinit_phase)
        )

    def __init_ready(self) -> bool:
        return self.__phase_at(self.__target_phase)

    def __thread(self, stop_flag: daemon.StopFlag):
        last_status_publish = time.monotonic()
        while stop_flag.run() and self.__run:
            time.sleep(0.01)

            self.__discard_cancelled_handles()

            if (self.__preinit_handle is not None and not self.__preinit_setup_pending
                    and self.__watchdog_alarm_context is None):
                if not self.__sync.get_laser_on() and self.__sync.get_chopper_on():
                    self.__preinit_setup_pending = True
                    self.__enqueue_setter_job("exp_preinit_laser")
                elif self.__preinit_ready():
                    self._on_did_preinit(b"Preinit complete.")
                    self.__preinit_handle = None

            if (self.__start_handle is not None and not self.__start_setup_pending
                    and self.__watchdog_alarm_context is None and self.__init_ready()):
                self.__set_diagnostic_phase("RUNNING")
                self._on_did_start(b"Target phase reached.")
                self.__start_handle = None

            if self.__stop_handle is not None:
                if not self.__stop_setup_pending and (getattr(self, "_LaserSyncSubsystem__stop_without_output", False) or not self.__sync.get_laser_on()):
                    self.__close_diagnostic_stream("STOPPED")
                    self._on_did_stop(b"Unused activity ended; laser output unchanged." if getattr(self, "_LaserSyncSubsystem__stop_without_output", False) else b"Laser disabled.")
                    self.__stop_handle = None
                    self.__experiment_active = False
                    # Keep the watchdog cause visible after stopping; a new run resets it.

            if self.__test_preinit_handle is not None and not self.__test_preinit_setup_pending:
                if not self.__sync.get_laser_on() and self.__sync.get_chopper_on():
                    self.__test_preinit_setup_pending = True
                    self.__enqueue_setter_job("test_preinit_laser")
                elif self.__preinit_ready():
                    self.__test_preinit_handle.ret(OP_OK + b": test preinit complete.")
                    self.__test_preinit_handle = None

            if self.__test_init_handle is not None and not self.__test_init_setup_pending and self.__init_ready():
                self.__test_init_handle.ret(OP_OK + b": test init complete.")
                self.__test_init_handle = None

            if self.__test_stop_handle is not None:
                if not self.__test_stop_setup_pending and not self.__sync.get_laser_on():
                    self.__test_stop_handle.ret(OP_OK + b": test stop complete.")
                    self.__test_stop_handle = None
                    self.__test_active = False

            if self.__status_publisher is not None and (time.monotonic() - last_status_publish) > 0.1:
                last_status_publish = time.monotonic()
                self.__update_acquisition_watchdog()
                status = self.__get_status()
                self.__record_diagnostic_state(status)
                self.__status_publisher.value = status.encode()
                if self.__timing_status_publisher is not None:
                    self.__timing_status_publisher.value = self.__get_timing_status(
                        sampled_at_unix_ns=time.time_ns(),
                        sampled_at_monotonic_ns=time.monotonic_ns(),
                    ).encode()
                self.__update_status_items()

    def __get_status(self) -> LaserSyncStatus:
        provider_status = self.__get_provider_status()
        return LaserSyncStatus(
            laser_on=provider_status.laser_on if provider_status is not None else self.__sync.get_laser_on(),
            laser_warming_up=self.__sync.get_laser_warming_up(),
            chopper_on=provider_status.chopper_on if provider_status is not None else self.__sync.get_chopper_on(),
            chopper_starting_up=provider_status.chopper_starting_up if provider_status is not None else self.__sync.get_chopper_starting_up(),
            current_phase=self.__sync.get_current_phase(),
            target_phase=self.__sync.get_target_phase(),
            preinit_phase=self.__preinit_phase,
            configured_target_phase=self.__target_phase,
            chopper_frequency_hz=provider_status.measured_chopper_frequency_hz if provider_status is not None else self.__sync.get_chopper_frequency_hz(),
            desired_laser_on=provider_status.desired_laser_on if provider_status is not None else None,
            desired_chopper_on=provider_status.desired_chopper_on if provider_status is not None else None,
            chopper_spinning=provider_status.chopper_spinning if provider_status is not None else None,
            target_chopper_frequency_hz=provider_status.target_chopper_frequency_hz if provider_status is not None else None,
            chopper_connected=provider_status.chopper_connected if provider_status is not None else None,
            waveform_connected=provider_status.waveform_connected if provider_status is not None else None,
            chopper_recovery_exhausted=provider_status.chopper_recovery_exhausted if provider_status is not None else False,
            chopper_error=provider_status.chopper_error if provider_status is not None else None,
            waveform_error=provider_status.waveform_error if provider_status is not None else None,
            chopper_enabled=getattr(provider_status, "chopper_enabled", None),
            chopper_at_target=getattr(provider_status, "chopper_at_target", None),
            frequency_tolerance_hz=getattr(provider_status, "frequency_tolerance_hz", None),
            requested_chopper_frequency_hz=getattr(provider_status, "requested_chopper_frequency_hz", None),
        )

    def __get_timing_status(
        self,
        *,
        sampled_at_unix_ns: int | None = None,
        sampled_at_monotonic_ns: int | None = None,
    ) -> LaserTimingState:
        provider_status = self.__get_provider_status()
        return LaserTimingState(
            laser_on=provider_status.laser_on if provider_status is not None else self.__sync.get_laser_on(),
            laser_warming_up=self.__sync.get_laser_warming_up(),
            # The acquisition timing contract uses this field as sync readiness.
            chopper_on=self.__chopper_ready(provider_status) if provider_status is not None else self.__sync.get_chopper_on(),
            chopper_starting_up=provider_status.chopper_starting_up if provider_status is not None else self.__sync.get_chopper_starting_up(),
            current_phase=self.__sync.get_current_phase(),
            preinit_phase=self.__preinit_phase,
            configured_target_phase=self.__target_phase,
            chopper_frequency_hz=provider_status.measured_chopper_frequency_hz if provider_status is not None else self.__sync.get_chopper_frequency_hz(),
            sampled_at_unix_ns=sampled_at_unix_ns,
            sampled_at_monotonic_ns=sampled_at_monotonic_ns,
        )

    def __on_acquisition_health(self, payload: bytes) -> None:
        try:
            health = AcquisitionHealth.decode(payload)
        except ValueError:
            return
        self.__acquisition_health = health
        self.__acquisition_health_received_at = time.monotonic()

    def __on_target_status(self, payload) -> None:
        try:
            value = payload[0] if isinstance(payload, (tuple, list)) else payload
            self.__target_status = pickle.loads(bytes(value))
        except (IndexError, TypeError, ValueError, pickle.PickleError):
            self.__target_status = None

    def __target_motion_is_running(self) -> bool:
        return bool(getattr(self.__target_status, "is_running", False))

    def __update_acquisition_watchdog(self) -> None:
        if not self.__experiment_active:
            return
        health = self.__acquisition_health
        now = time.monotonic()
        stale = (
            self.__acquisition_health_received_at > 0
            and now - self.__acquisition_health_received_at > 1.0
        )
        if self.__watchdog_alarm_context is None:
            if self.__stop_handle is not None or not (stale or (health is not None and health.pulse_loss)):
                return
            health_age = now - self.__acquisition_health_received_at
            self.__watchdog_alarm_context = {
                "reason_code": "stale_health" if stale else "pulse_loss",
                "reason": (
                    f"Acquisition health is stale ({health_age:.3f} s without an update)."
                    if stale else (health.reason or "Pulse reports stopped while triggers were expected.")
                ),
                "health_age_seconds": health_age,
                "last_pulse_age_seconds": None if health is None else health.last_pulse_age_seconds,
                "last_sequence": None if health is None else health.last_sequence,
                "session_id": None if health is None or health.session_id is None else str(health.session_id),
                "capture_active": None if health is None else health.capture_active,
            }
            self.__watchdog_alarm_state = "shutdown_pending"
            self.__watchdog_log(
                "Acquisition watchdog tripped; disabling laser output and stopping exposure.",
                event="acquisition_watchdog_tripped", level="ERROR",
            )
        if (not self.__watchdog_shutdown_ok and not self.__watchdog_shutdown_pending
                and now >= self.__watchdog_next_shutdown_attempt):
            self.__watchdog_shutdown_pending = True
            self.__enqueue_setter_job("watchdog_shutdown")
        self.__request_watchdog_exposure_stop()
        self.__update_watchdog_alarm_status()

    def _on_preinit(self, handle):
        self.__open_diagnostic_stream(self.__pending_run_id)
        self.__experiment_active = True
        # A prior exposure's latched health must not trip this new exposure.
        # A missing fresh update still trips the ordinary stale-health deadline.
        self.__acquisition_health = None
        self.__acquisition_health_received_at = time.monotonic()
        self.__reset_watchdog_alarm()
        self.__preinit_handle = handle
        self.__preinit_setup_pending = True
        self.__enqueue_setter_job("exp_preinit")

        self.__logger.log(
            f"Laser preinit started (phase={self.__preinit_phase}).",
            level="INFO",
            l_type="CTRL",
            subsystem="Laser Sync Controller",
            event="preinit_laser",
        )

        return True, b": preinit accepted, configuring laser/chopper."

    def _on_start(self, handle):
        self.__set_diagnostic_phase("INIT")
        self.__start_handle = handle
        self.__start_setup_pending = True
        self.__enqueue_setter_job("exp_start")

        self.__logger.log(
            f"Laser init started (target phase={self.__target_phase}).",
            level="INFO",
            l_type="CTRL",
            subsystem="Laser Sync Controller",
            event="init_laser",
        )

        return True, b": init accepted, configuring target phase."

    def _on_stop(self, handle):
        # Cancel queued startup actions before disabling the trigger output.
        interrupted = tuple(pending for pending in (self.__preinit_handle, self.__start_handle)
                            if pending is not None)
        self.__preinit_handle = None
        self.__start_handle = None
        self.__preinit_setup_pending = False
        self.__start_setup_pending = False
        self.__set_diagnostic_phase("STOPPING")
        self.__stop_handle = handle
        self.__stop_without_output = False
        self.__stop_setup_pending = True
        if interrupted:
            # Detached handles must finish, but never while an earlier hardware
            # call still runs. Keep retirement independent of the stop handle,
            # so revoking the stop cannot strand those command contexts.
            self.__enqueue_setter_job("retire_startup", interrupted)
        self.__enqueue_setter_job("exp_stop")

        self.__logger.log(
            "Laser stop requested.",
            level="INFO",
            l_type="CTRL",
            subsystem="Laser Sync Controller",
            event="stop_laser",
        )

        return True, b": stop accepted, disabling laser trigger output."

    def _on_continue_state(self):
        # Watchdog failures use the normal stop event so acquisition can drain.
        if self.__experiment_active or self.__preinit_handle is not None or self.__start_handle is not None or self.__stop_handle is not None:
            return True, self.EXP_IN_PROGRESS

        return False, b"Laser/chopper are not active."

    def _can_preinit(self, settings, state):
        frequency = settings.get_chopper_frequency_hz()
        try:
            frequency = float(frequency)
        except (TypeError, ValueError):
            return False, b"Exposure requires a configured chopper frequency."
        if not frequency > 0:
            return False, b"Exposure chopper frequency must be positive."
        if self.__test_active or self.__test_in_progress() or self.__exposure_control_in_progress():
            return False, b"Laser test control is active."

        self.__requested_chopper_frequency_hz = frequency
        self.__pending_run_id = None if state is None else state.get_uuid()
        return super()._can_preinit(settings, state)

    def __test_in_progress(self) -> bool:
        return (
            self.__test_preinit_handle is not None
            or self.__test_init_handle is not None
            or self.__test_stop_handle is not None
            or self.__test_laser_on_handle is not None
            or self.__test_laser_off_handle is not None
            or self.__test_chopper_on_handle is not None
            or self.__test_chopper_off_handle is not None
            or self.__test_set_phase_handle is not None
        )

    def __exposure_control_in_progress(self) -> bool:
        return (
            self.__do_timed_exposure_handle is not None
            or self.__do_continuous_exposure_handle is not None
            or self.__laser_shut_handle is not None
        )

    def __refresh_test_active(self):
        self.__test_active = (
            not self.__experiment_active
            and (self.__sync.get_laser_on() or self.__sync.get_chopper_on() or self.__test_in_progress())
        )

    def __on_test_preinit(self, _s_uuid, _param, handle: client._EventHandler._IncomingEventHandle):
        self.__test_active = True
        self.__test_preinit_handle = handle
        self.__test_preinit_setup_pending = True
        self.__enqueue_setter_job("test_preinit")
        handle.feedback(magics.OP_IN_PROGRESS + b": test preinit started.")

    def __on_test_init(self, _s_uuid, _param, handle: client._EventHandler._IncomingEventHandle):
        self.__test_active = True
        self.__test_init_handle = handle
        self.__test_init_setup_pending = True
        self.__enqueue_setter_job("test_init")
        handle.feedback(magics.OP_IN_PROGRESS + b": test init started.")

    def __on_test_stop(self, _s_uuid, _param, handle: client._EventHandler._IncomingEventHandle):
        self.__test_stop_handle = handle
        self.__test_stop_setup_pending = True
        self.__enqueue_setter_job("test_stop")
        handle.feedback(magics.OP_IN_PROGRESS + b": test stop started.")

    def __on_test_laser_on(self, _s_uuid, _param, handle: client._EventHandler._IncomingEventHandle):
        self.__test_laser_on_handle = handle
        self.__enqueue_setter_job("test_laser_on")
        handle.feedback(magics.OP_IN_PROGRESS + b": manual laser on started.")

    def __on_test_laser_off(self, _s_uuid, _param, handle: client._EventHandler._IncomingEventHandle):
        self.__test_laser_off_handle = handle
        self.__enqueue_setter_job("test_laser_off")
        handle.feedback(magics.OP_IN_PROGRESS + b": manual laser off started.")

    def __on_test_chopper_on(self, _s_uuid, _param, handle: client._EventHandler._IncomingEventHandle):
        self.__test_chopper_on_handle = handle
        self.__enqueue_setter_job("test_chopper_on")
        handle.feedback(magics.OP_IN_PROGRESS + b": manual chopper on started.")

    def __on_test_chopper_off(self, _s_uuid, _param, handle: client._EventHandler._IncomingEventHandle):
        self.__test_chopper_off_handle = handle
        self.__enqueue_setter_job("test_chopper_off")
        handle.feedback(magics.OP_IN_PROGRESS + b": manual chopper off started.")

    def __on_test_set_phase(self, _s_uuid, param, handle: client._EventHandler._IncomingEventHandle):
        self.__test_set_phase_handle = handle
        try:
            phase = float(pickle.loads(param))
        except (TypeError, ValueError, pickle.UnpicklingError):
            self.__test_set_phase_handle = None
            handle.fail(b"Invalid phase payload.")
            return

        self.__enqueue_setter_job("test_set_phase", phase)
        handle.feedback(magics.OP_IN_PROGRESS + b": manual phase set started.")

    def __on_do_timed_exposure(self, _s_uuid, param, handle: client._EventHandler._IncomingEventHandle):
        if self.__preinit_handle is not None or self.__start_handle is not None or self.__stop_handle is not None:
            handle.fail(b"Cannot perform timed exposure during laser lifecycle transitions.")
            return

        if self.__test_in_progress() or self.__exposure_control_in_progress():
            handle.fail(b"Laser control already in progress.")
            return

        self.__do_timed_exposure_handle = handle
        try:
            expose_time = struct.unpack('d', param)[0]
        except (struct.error, IndexError):
            self.__do_timed_exposure_handle = None
            handle.fail(b"Invalid exposure time payload.")
            return

        if expose_time < 0:
            self.__do_timed_exposure_handle = None
            handle.fail(b"Exposure time must be non-negative.")
            return

        self.__enqueue_setter_job("do_timed_exposure", expose_time)
        handle.feedback(magics.OP_IN_PROGRESS + b": timed exposure started.")

    def __on_do_continuous_exposure(self, _s_uuid, _param, handle: client._EventHandler._IncomingEventHandle):
        if self.__preinit_handle is not None or self.__start_handle is not None or self.__stop_handle is not None:
            handle.fail(b"Cannot perform continuous exposure during laser lifecycle transitions.")
            return

        if self.__test_in_progress() or self.__exposure_control_in_progress():
            handle.fail(b"Laser control already in progress.")
            return

        self.__do_continuous_exposure_handle = handle
        self.__enqueue_setter_job("do_continuous_exposure")
        handle.feedback(magics.OP_IN_PROGRESS + b": continuous exposure started.")

    def __on_laser_shut(self, _s_uuid, _param, handle: client._EventHandler._IncomingEventHandle):
        if self.__preinit_handle is not None or self.__start_handle is not None or self.__stop_handle is not None:
            handle.fail(b"Cannot shut laser during lifecycle transitions.")
            return

        if self.__test_in_progress() or self.__exposure_control_in_progress():
            handle.fail(b"Laser control already in progress.")
            return

        self.__laser_shut_handle = handle
        self.__enqueue_setter_job("laser_shut")
        handle.feedback(magics.OP_IN_PROGRESS + b": laser shut started.")

    def __on_preinit_phase_write(self, _h, _requester, value: float):
        self.__preinit_phase = value
        self.__request_config_save()
        self.__logger.log(
            f"Updated preinit phase to {value}.",
            level="DEBUG",
            l_type="CTRL",
            subsystem="Laser Sync Controller",
            event="set_preinit_phase",
        )
        return (magics.TRANSOP_STATE_OK, OP_OK)

    def __on_preinit_phase_read(self, _requester):
        return (magics.TRANSOP_STATE_OK, self.__preinit_phase)

    def __on_target_phase_write(self, _h, _requester, value: float):
        self.__target_phase = value
        self.__request_config_save()
        self.__logger.log(
            f"Updated target phase to {value}.",
            level="DEBUG",
            l_type="CTRL",
            subsystem="Laser Sync Controller",
            event="set_target_phase",
        )
        return (magics.TRANSOP_STATE_OK, OP_OK)

    def __on_target_phase_read(self, _requester):
        return (magics.TRANSOP_STATE_OK, self.__target_phase)

    def __on_initial_phase_write(self, _h, _requester, value: float):
        self.__initial_phase = value
        ok, status = self.__sync.set_initial_phase(value)
        if not ok:
            return (magics.TRANSOP_STATE_REJ, self.__to_bytes(status))
        if not self.__sync.get_laser_on():
            ok, status = self.__reset_to_initial_phase()
            if not ok:
                return (magics.TRANSOP_STATE_REJ, status)
        self.__request_config_save()
        self.__logger.log(
            f"Updated initial phase to {value}.",
            level="DEBUG",
            l_type="CTRL",
            subsystem="Laser Sync Controller",
            event="set_initial_phase",
        )
        return (magics.TRANSOP_STATE_OK, OP_OK)

    def __on_initial_phase_read(self, _requester):
        return (magics.TRANSOP_STATE_OK, self.__initial_phase)

    def __on_skew_rate_write(self, _h, _requester, value: float):
        ok, status = self.__sync.set_skew_rate(value)
        if not ok:
            return (magics.TRANSOP_STATE_REJ, self.__to_bytes(status))
        self.__skew_rate = value
        self.__request_config_save()
        self.__logger.log(
            f"Updated skew rate to {value}.",
            level="DEBUG",
            l_type="CTRL",
            subsystem="Laser Sync Controller",
            event="set_skew_rate",
        )
        return (magics.TRANSOP_STATE_OK, OP_OK)

    def __on_skew_rate_read(self, _requester):
        return (magics.TRANSOP_STATE_OK, self.__skew_rate)

    def __on_laser_warmup_time_write(self, _h, _requester, value: float):
        ok, status = self.__sync.set_laser_warmup_time(value)
        if not ok:
            return (magics.TRANSOP_STATE_REJ, self.__to_bytes(status))
        self.__laser_warmup_time = value
        self.__request_config_save()
        self.__logger.log(
            f"Updated laser warmup time to {value}.",
            level="DEBUG",
            l_type="CTRL",
            subsystem="Laser Sync Controller",
            event="set_laser_warmup_time",
        )
        return (magics.TRANSOP_STATE_OK, OP_OK)

    def __on_laser_warmup_time_read(self, _requester):
        return (magics.TRANSOP_STATE_OK, self.__laser_warmup_time)

    def __on_chopper_startup_time_write(self, _h, _requester, value: float):
        ok, status = self.__sync.set_chopper_startup_time(value)
        if not ok:
            return (magics.TRANSOP_STATE_REJ, self.__to_bytes(status))
        self.__chopper_startup_time = value
        self.__request_config_save()
        self.__logger.log(
            f"Updated chopper startup time to {value}.",
            level="DEBUG",
            l_type="CTRL",
            subsystem="Laser Sync Controller",
            event="set_chopper_startup_time",
        )
        return (magics.TRANSOP_STATE_OK, OP_OK)

    def __on_chopper_startup_time_read(self, _requester):
        return (magics.TRANSOP_STATE_OK, self.__chopper_startup_time)

    def __on_chopper_frequency_write(self, _h, _requester, value: float):
        if (
            self.__experiment_active
            or self.__preinit_handle is not None
            or self.__start_handle is not None
            or self.__stop_handle is not None
        ):
            return (magics.TRANSOP_STATE_REJ, b"Cannot change chopper target during an active exposure.")
        ok, status = self.__sync.set_chopper_frequency_hz(value)
        if not ok:
            return (magics.TRANSOP_STATE_REJ, self.__to_bytes(status))
        self.__logger.log(
            f"Updated chopper target frequency to {float(value):.0f} Hz.",
            level="INFO",
            l_type="CTRL",
            subsystem="Laser Sync Controller",
            event="set_chopper_frequency",
        )
        return (magics.TRANSOP_STATE_OK, OP_OK)

    def __on_chopper_frequency_read(self, _requester):
        refresh = getattr(self.__sync, "refresh_hardware_status", self.__sync.get_hardware_status)
        target_hz = refresh().target_chopper_frequency_hz
        if target_hz is None:
            return (magics.TRANSOP_STATE_REJ, b"Chopper target frequency is unavailable.")
        return (magics.TRANSOP_STATE_OK, float(target_hz))

    def __on_got_subsystem(self, handle: client._RegisteredSubsystemHandle):
        self.__subsystem = handle
        control = handle.add_resource(b"control", ActivityResourcePolicy())
        control.on_claim(self.__on_control_claim).on_release(self.__on_control_release).on_recover(self.__on_control_recover)
        ordinary = [ResourceRequirement(b"control", (RESOURCE_ACTIVITY, RESOURCE_OPERATOR))]
        activity = [ResourceRequirement(b"control", (RESOURCE_ACTIVITY,))]
        self.__watchdog_stop_event = handle.add_event_provider(b"stop_exposure")
        self.__run_event_provider = handle.add_event_provider(b"append_exposure_run_event")
        self.__run_event_emitter.set_provider(self.__run_event_provider)

        handle.add_event_handler(b"laser_test_preinit").set_resources(activity).on_called(self.__control_event(self.__on_test_preinit, "test_preinit"))
        handle.add_event_handler(b"laser_test_init").set_resources(activity).on_called(self.__control_event(self.__on_test_init, "test_init"))
        handle.add_event_handler(b"laser_test_stop").set_resources(ordinary).on_called(self.__control_event(self.__on_test_stop, "test_stop"))
        handle.add_event_handler(b"laser_test_laser_on").set_resources(ordinary).on_called(self.__control_event(self.__on_test_laser_on, "test_laser_on"))
        handle.add_event_handler(b"laser_test_laser_off").set_resources(ordinary).on_called(self.__control_event(self.__on_test_laser_off, "test_laser_off"))
        handle.add_event_handler(b"laser_test_chopper_on").set_resources(ordinary).on_called(self.__control_event(self.__on_test_chopper_on, "test_chopper_on"))
        handle.add_event_handler(b"laser_test_chopper_off").set_resources(ordinary).on_called(self.__control_event(self.__on_test_chopper_off, "test_chopper_off"))
        handle.add_event_handler(b"laser_test_set_phase").set_resources(ordinary).on_called(self.__control_event(self.__on_test_set_phase, "test_set_phase"))

        handle.add_event_handler(b"laser_do_timed_exposure").set_resources(activity).on_called(self.__control_event(self.__on_do_timed_exposure, "do_timed_exposure"))
        handle.add_event_handler(b"laser_do_continuous_exposure").set_resources(activity).on_called(self.__control_event(self.__on_do_continuous_exposure, "do_continuous_exposure"))
        handle.add_event_handler(b"laser_shut").set_resources(ordinary).on_called(self.__control_event(self.__on_laser_shut, "laser_shut"))

        self.__status_publisher = handle.get_kv_property(b"status", False, True, True)
        self.__status_publisher.set_type(types.ByteTypeSpecifier())
        self.__status_publisher.value = self.__get_status().encode()
        self.__timing_status_publisher = handle.get_kv_property(b"timing_status", False, True, True)
        self.__timing_status_publisher.set_type(types.ByteTypeSpecifier())
        self.__timing_status_publisher.value = self.__get_timing_status(
            sampled_at_unix_ns=time.time_ns(),
            sampled_at_monotonic_ns=time.monotonic_ns(),
        ).encode()
        acquisition_health_kv = handle.add_remote_kv(
            uuids.UUID_EUV_ACQUISITION_CONTROLLER,
            dds_subsystem.KVDescriptor(types.ByteTypeSpecifier(), b"acquisition_health", True, True, False),
        )
        acquisition_health_kv.on_new_data_received(self.__on_acquisition_health)
        target_status_kv = handle.add_remote_kv(
            uuids.UUID_TARGET_CONTROLLER,
            dds_subsystem.KVDescriptor(types.VectorTypeSpecifier(types.ByteTypeSpecifier(), 2), b"status", True, True, False),
        )
        target_status_kv.on_new_data_received(self.__on_target_status)

        preinit_phase_kv = handle.add_kv_handler(b"preinit_phase")
        preinit_phase_kv.set_type(types.FloatTypeSpecifier())
        preinit_phase_kv.on_set(self.__on_preinit_phase_write)
        preinit_phase_kv.set_write_resources(ordinary).on_set_request(self.__control_kv(self.__on_preinit_phase_write))
        preinit_phase_kv.on_get(self.__on_preinit_phase_read)

        target_phase_kv = handle.add_kv_handler(b"target_phase")
        target_phase_kv.set_type(types.FloatTypeSpecifier())
        target_phase_kv.on_set(self.__on_target_phase_write)
        target_phase_kv.set_write_resources(ordinary).on_set_request(self.__control_kv(self.__on_target_phase_write))
        target_phase_kv.on_get(self.__on_target_phase_read)

        initial_phase_kv = handle.add_kv_handler(b"initial_phase")
        initial_phase_kv.set_type(types.FloatTypeSpecifier())
        initial_phase_kv.on_set(self.__on_initial_phase_write)
        initial_phase_kv.set_write_resources(ordinary).on_set_request(self.__control_kv(self.__on_initial_phase_write))
        initial_phase_kv.on_get(self.__on_initial_phase_read)

        skew_rate_kv = handle.add_kv_handler(b"skew_rate")
        skew_rate_kv.set_type(types.FloatTypeSpecifier())
        skew_rate_kv.on_set(self.__on_skew_rate_write)
        skew_rate_kv.set_write_resources(ordinary).on_set_request(self.__control_kv(self.__on_skew_rate_write))
        skew_rate_kv.on_get(self.__on_skew_rate_read)

        laser_warmup_kv = handle.add_kv_handler(b"laser_warmup_time")
        laser_warmup_kv.set_type(types.FloatTypeSpecifier())
        laser_warmup_kv.on_set(self.__on_laser_warmup_time_write)
        laser_warmup_kv.set_write_resources(ordinary).on_set_request(self.__control_kv(self.__on_laser_warmup_time_write))
        laser_warmup_kv.on_get(self.__on_laser_warmup_time_read)

        chopper_startup_kv = handle.add_kv_handler(b"chopper_startup_time")
        chopper_startup_kv.set_type(types.FloatTypeSpecifier())
        chopper_startup_kv.on_set(self.__on_chopper_startup_time_write)
        chopper_startup_kv.set_write_resources(ordinary).on_set_request(self.__control_kv(self.__on_chopper_startup_time_write))
        chopper_startup_kv.on_get(self.__on_chopper_startup_time_read)

        chopper_frequency_kv = handle.add_kv_handler(b"chopper_frequency_hz")
        chopper_frequency_kv.set_type(types.FloatTypeSpecifier())
        chopper_frequency_kv.on_set(self.__on_chopper_frequency_write)
        chopper_frequency_kv.set_write_resources(ordinary).on_set_request(self.__control_kv(self.__on_chopper_frequency_write))
        chopper_frequency_kv.on_get(self.__on_chopper_frequency_read)

        self._setup_subsystem(handle, resource_name=b"control")
        handle.register_resources().catch(lambda *args, **kwargs: self.__log(f"Laser control registration failed: {args} {kwargs}", level="ERROR"))

    def ok(self):
        return self.__run and self.__client.ok() and self.__daemon.is_ok()

    def close(self):
        self.__request_config_save()

        begin = time.monotonic()
        while (not self.__config_save_queue.empty() or self.__config_save_in_progress) and (time.monotonic() - begin) < 2.0:
            time.sleep(0.05)

        self.__close_diagnostic_stream("SHUTDOWN")
        self.__daemon.stop()
        self.__sync.stop()

        if not self.__run_event_emitter.flush(5.0):
            self.__log(
                "Laser diagnostic events did not flush before shutdown.",
                level="ERROR",
                event="laser_diagnostic_flush_timeout",
            )
        self.__run_event_emitter.close()

        self.__client.close()
        self.__logger_sock.close()

        self.__run = False


def main(stop_event, *, sync_factory=None, defaults=None):
    subsystem = LaserSyncSubsystem(sync_factory=sync_factory, defaults=defaults)
    print("Laser sync subsystem started.")

    try:
        while subsystem.ok() and not (stop_event is not None and stop_event.is_set()):
            time.sleep(0.1)
    except KeyboardInterrupt:
        pass
    finally:
        print("Shutting down laser sync subsystem...")
        subsystem.close()


if __name__ == "__main__":
    main(None)
