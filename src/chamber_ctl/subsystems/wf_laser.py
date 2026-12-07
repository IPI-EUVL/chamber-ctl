from __future__ import annotations

import logging
import math
import re
import threading
import time
from typing import Callable

import pyvisa
import serial

from ipi_ecs.core import daemon

from chamber_ctl.subsystems.laser_provider import LaserSyncProvider, LaserSyncProviderStatus


LOGGER = logging.getLogger(__name__)

CHOPPER_PORT = "COM4"
WAVEFORM_RESOURCE = "USB0::0x0957::0x1507::MY48009073::INSTR"
CHOPPER_RESPONSE_BYTE_LIMIT = 4096
CHOPPER_RESPONSE_TIMEOUT_SECONDS = 2.0


class WFLaserSyncProvider(LaserSyncProvider):
    def __init__(
        self,
        laser_warmup_time: float = 5.0,
        chopper_startup_time: float = 5.0,
        *,
        chopper_settling_time: float = 5.0,
        chopper_port: str = CHOPPER_PORT,
        waveform_resource: str = WAVEFORM_RESOURCE,
        frequency_tolerance_hz: float = 2.0,  # Selected REF OUT frequency, in Hz.
        recovery_max_attempts: int = 5,
        recovery_window_seconds: float = 120.0,
        recovery_delay_seconds: float = 5.0,
        reconnect_interval_seconds: float = 2.0,
        status_poll_interval_seconds: float = 1.0,
        serial_factory: Callable[..., object] = serial.Serial,
        visa_resource_manager_factory: Callable[[], object] = pyvisa.ResourceManager,
        monotonic: Callable[[], float] = time.monotonic,
    ):
        if not math.isfinite(frequency_tolerance_hz) or frequency_tolerance_hz <= 0:
            raise ValueError("frequency_tolerance_hz must be finite and positive.")
        if not math.isfinite(chopper_settling_time) or chopper_settling_time < 0:
            raise ValueError("chopper_settling_time must be finite and non-negative.")
        if recovery_max_attempts < 1:
            raise ValueError("recovery_max_attempts must be positive.")
        for name, value in (
            ("recovery_window_seconds", recovery_window_seconds),
            ("recovery_delay_seconds", recovery_delay_seconds),
            ("reconnect_interval_seconds", reconnect_interval_seconds),
            ("status_poll_interval_seconds", status_poll_interval_seconds),
        ):
            if not math.isfinite(value) or value <= 0:
                raise ValueError(f"{name} must be finite and positive.")

        self.__laser_warmup_time = float(laser_warmup_time)
        self.__chopper_startup_time = float(chopper_startup_time)
        self.__chopper_settling_time = float(chopper_settling_time)
        self.__chopper_stable_since: float | None = None
        self.__target_phase = 0.0
        self.__current_phase = 0.0
        self.__initial_phase = 0.0
        self.__skew_rate = 1.0

        self.__desired_laser_on = False
        self.__laser_on = False
        self.__laser_started_at: float | None = None
        self.__desired_chopper_on = False
        self.__target_chopper_frequency_hz: int | None = None
        self.__requested_chopper_frequency_hz: int | None = None
        self.__chopper_enabled: bool | None = None
        self.__measured_chopper_frequency_hz: float | None = None
        self.__chopper_blade: int | None = None
        self.__chopper_reference: int | None = None
        self.__chopper_output: int | None = None
        self.__last_good_chopper_poll = float("-inf")
        self.__chopper_started_at: float | None = None

        self.__chopper_port_name = chopper_port
        self.__waveform_resource_name = waveform_resource
        self.__frequency_tolerance_hz = float(frequency_tolerance_hz)
        self.__reconnect_interval_seconds = float(reconnect_interval_seconds)
        self.__status_poll_interval_seconds = float(status_poll_interval_seconds)
        self.__serial_factory = serial_factory
        self.__visa_resource_manager_factory = visa_resource_manager_factory
        self.__monotonic = monotonic

        self.__lock = threading.RLock()
        self.__port = None
        self.__waveform = None
        self.__visa_resource_manager = None
        self.__last_chopper_connect_attempt = float("-inf")
        self.__last_waveform_connect_attempt = float("-inf")
        self.__last_chopper_poll = float("-inf")
        self.__last_waveform_probe = float("-inf")
        # Retry arguments remain accepted for configuration compatibility. A
        # front-panel stop must never trigger an automatic motor restart.
        self.__chopper_recovery_exhausted = False
        self.__chopper_error: str | None = None
        self.__waveform_error: str | None = None

        self.__daemon = daemon.Daemon(exception_handler=self.__handle_daemon_exception)
        self.__daemon.add(target=self.__thread)

    def refresh_hardware_status(self) -> LaserSyncProviderStatus:
        with self.__lock:
            now = self.__monotonic()
            self.__ensure_chopper_connection_locked(now)
            self.__ensure_waveform_connection_locked(now)
            if self.__port_is_open_locked():
                if now - self.__last_chopper_poll >= self.__status_poll_interval_seconds:
                    self.__poll_chopper_status_locked()
            if self.__chopper_is_at_target_locked():
                self.__clear_chopper_error_locked()
            return self.__status_locked()

    def get_hardware_status(self) -> LaserSyncProviderStatus:
        with self.__lock:
            return self.__status_locked()

    def set_target_phase(self, phase: float) -> tuple[bool, str]:
        if not self.__is_finite_number(phase):
            return False, "Target phase must be finite."
        with self.__lock:
            self.__target_phase = float(phase)
        return True, f"Target phase set to {float(phase):.3f}."

    def get_target_phase(self) -> float:
        with self.__lock:
            return self.__target_phase

    def set_current_phase(self, phase: float) -> tuple[bool, str]:
        if not self.__is_finite_number(phase):
            return False, "Current phase must be finite."
        with self.__lock:
            if self.__laser_on and not self.__set_waveform_phase_locked(float(phase)):
                return False, "Waveform generator phase command failed."
            self.__current_phase = float(phase)
        return True, f"Current phase set to {float(phase):.3f}."

    def get_current_phase(self) -> float:
        with self.__lock:
            return self.__current_phase

    def set_initial_phase(self, phase: float) -> tuple[bool, str]:
        if not self.__is_finite_number(phase):
            return False, "Initial phase must be finite."
        with self.__lock:
            self.__initial_phase = float(phase)
        return True, f"Initial phase set to {float(phase):.3f}."

    def get_initial_phase(self) -> float:
        with self.__lock:
            return self.__initial_phase

    def set_chopper_on(self, on: bool) -> tuple[bool, str]:
        if not isinstance(on, bool):
            return False, "Chopper state must be boolean."
        with self.__lock:
            self.__desired_chopper_on = on
            if not self.__send_chopper_command_locked(f"enable={int(on)}"):
                return False, self.__chopper_error or "Chopper controller is disconnected."
            if not self.__poll_chopper_status_locked():
                return False, self.__chopper_error or "Could not verify chopper enable state."
            if self.__chopper_enabled is not on:
                message = f"Controller did not confirm chopper {'enable' if on else 'disable'}."
                self.__set_chopper_error_locked(message)
                return False, message
            return True, f"Chopper {'enabled' if on else 'disabled'}; confirmed by controller."

    def get_chopper_on(self) -> bool:
        with self.__lock:
            return self.__chopper_is_settled_locked()

    def get_chopper_starting_up(self) -> bool:
        with self.__lock:
            return self.__chopper_is_starting_locked()

    def set_chopper_frequency_hz(self, frequency_hz: float) -> tuple[bool, str]:
        if not self.__is_finite_number(frequency_hz) or float(frequency_hz) <= 0:
            return False, "Chopper frequency must be finite and positive."
        if not float(frequency_hz).is_integer():
            return False, "MC2000B chopper frequency must be an integer number of Hz."

        target_hz = int(frequency_hz)
        with self.__lock:
            self.__requested_chopper_frequency_hz = target_hz
            if not self.__poll_chopper_status_locked():
                return False, self.__chopper_error or "Cannot set chopper frequency while disconnected."
            if not self.__chopper_uses_internal_reference_locked():
                message = "Chopper uses an external reference; its frequency is controlled by that source."
                self.__set_chopper_error_locked(message)
                return False, message
            if not self.__send_chopper_command_locked(f"freq={target_hz}"):
                return False, self.__chopper_error or "Chopper frequency command failed."
            if not self.__poll_chopper_status_locked():
                return False, self.__chopper_error or "Could not verify chopper frequency."
            if self.__target_chopper_frequency_hz != target_hz:
                message = (
                    f"Controller did not accept {target_hz} Hz; "
                    f"read back {self.__target_chopper_frequency_hz} Hz."
                )
                self.__set_chopper_error_locked(message)
                return False, message
            self.__requested_chopper_frequency_hz = None
            return True, f"Chopper target frequency set to {target_hz} Hz; confirmed by controller."

    def get_chopper_frequency_hz(self) -> float | None:
        with self.__lock:
            return self.__measured_chopper_frequency_hz if self.__chopper_readback_is_fresh_locked() else None

    def set_laser_on(self, on: bool) -> tuple[bool, str]:
        if not isinstance(on, bool):
            return False, "Laser state must be boolean."
        with self.__lock:
            if not on:
                self.__desired_laser_on = False
            if not self.__ensure_waveform_connection_locked(self.__monotonic()):
                self.__desired_laser_on = False
                return False, "Cannot control laser because waveform generator is disconnected."
            if on and not self.__set_waveform_phase_locked(self.__current_phase):
                return False, "Cannot enable laser because the pending phase command failed."
            try:
                self.__waveform.write("OUTPut " + ("ON" if on else "OFF"))
            except Exception as exc:
                self.__mark_waveform_disconnected_locked(f"Waveform generator command failed: {exc}")
                self.__desired_laser_on = False
                return False, "Waveform generator command failed."

            if on:
                self.__desired_laser_on = True
                self.__laser_on = True
                self.__laser_started_at = self.__monotonic()
                return True, "Laser enabled, warmup in progress."
            self.__laser_on = False
            self.__laser_started_at = None
            return True, "Laser disabled."

    def get_laser_on(self) -> bool:
        with self.__lock:
            return self.__laser_on

    def get_laser_warming_up(self) -> bool:
        with self.__lock:
            if not self.__laser_on or self.__laser_started_at is None:
                return False
            return self.__monotonic() - self.__laser_started_at < self.__laser_warmup_time

    def set_skew_rate(self, skew_rate: float) -> tuple[bool, str]:
        if not self.__is_finite_number(skew_rate) or float(skew_rate) < 0:
            return False, "Skew rate must be finite and non-negative."
        with self.__lock:
            self.__skew_rate = float(skew_rate)
        return True, f"Skew rate set to {float(skew_rate):.3f} deg/s."

    def get_skew_rate(self) -> float:
        with self.__lock:
            return self.__skew_rate

    def set_laser_warmup_time(self, warmup_time: float) -> tuple[bool, str]:
        if not self.__is_finite_number(warmup_time) or float(warmup_time) < 0:
            return False, "Laser warmup time must be finite and non-negative."
        with self.__lock:
            self.__laser_warmup_time = float(warmup_time)
        return True, f"Laser warmup time set to {float(warmup_time):.3f} s."

    def get_laser_warmup_time(self) -> float:
        with self.__lock:
            return self.__laser_warmup_time

    def set_chopper_startup_time(self, startup_time: float) -> tuple[bool, str]:
        if not self.__is_finite_number(startup_time) or float(startup_time) < 0:
            return False, "Chopper startup time must be finite and non-negative."
        with self.__lock:
            self.__chopper_startup_time = float(startup_time)
        return True, f"Chopper startup time set to {float(startup_time):.3f} s."

    def get_chopper_startup_time(self) -> float:
        with self.__lock:
            return self.__chopper_startup_time

    def set_chopper_settling_time(self, settling_time: float) -> tuple[bool, str]:
        if not self.__is_finite_number(settling_time) or float(settling_time) < 0:
            return False, "Chopper settling time must be finite and non-negative."
        with self.__lock:
            self.__chopper_settling_time = float(settling_time)
        return True, f"Chopper settling time set to {float(settling_time):.3f} s."

    def get_chopper_settling_time(self) -> float:
        with self.__lock:
            return self.__chopper_settling_time

    def set_chopper_output_tolerance_hz(self, tolerance_hz: float) -> tuple[bool, str]:
        if not self.__is_finite_number(tolerance_hz) or tolerance_hz <= 0:
            return False, "Chopper output tolerance must be finite and positive."
        with self.__lock:
            self.__frequency_tolerance_hz = float(tolerance_hz)
            if not self.__chopper_is_at_target_locked():
                self.__chopper_stable_since = None
        return True, f"Chopper output tolerance set to {tolerance_hz:g} Hz."

    def get_chopper_output_tolerance_hz(self) -> float:
        with self.__lock:
            return self.__frequency_tolerance_hz

    def get_chopper_settled(self) -> bool:
        with self.__lock:
            return self.__chopper_is_settled_locked()

    def do_single_shot(self, shut_phase: float, open_phase: float, expose_time: float) -> tuple[bool, str]:
        if not self.__is_finite_number(expose_time) or float(expose_time) < 0:
            return False, "Exposure time must be finite and non-negative."
        ok, status = self.set_target_phase(open_phase)
        if not ok:
            return ok, status
        while abs(self.get_current_phase() - float(open_phase)) > 1e-2:
            if not self.get_laser_on():
                return False, "Laser output stopped during exposure."
            time.sleep(0.01)
        deadline = self.__monotonic() + float(expose_time)
        while self.__monotonic() < deadline:
            if not self.get_laser_on():
                return False, "Laser output stopped during exposure."
            time.sleep(0.01)
        ok, status = self.set_target_phase(shut_phase)
        if not ok:
            return ok, status
        while abs(self.get_current_phase() - float(shut_phase)) > 1e-2:
            if not self.get_laser_on():
                return False, "Laser output stopped during exposure."
            time.sleep(0.01)
        return True, f"Single shot completed with expose time {float(expose_time):.3f} s."

    def start(self) -> None:
        self.__daemon.start()

    def stop(self) -> None:
        self.__daemon.stop()
        with self.__lock:
            self.__mark_chopper_disconnected_locked("Chopper provider stopped.", log_level=logging.INFO)
            self.__mark_waveform_disconnected_locked("Waveform provider stopped.", log_level=logging.INFO)

    def __thread(self, stop_flag: daemon.StopFlag) -> None:
        last_time = self.__monotonic()
        while stop_flag.run():
            time.sleep(0.1)
            try:
                status = self.refresh_hardware_status()
                now = self.__monotonic()
                with self.__lock:
                    dt = now - last_time
                    last_time = now
                    if status.laser_on:
                        self.__advance_phase_locked(dt)
            except Exception as exc:
                LOGGER.exception("Unexpected physical laser provider worker error: %s", exc)

    def __handle_daemon_exception(self, exc: Exception) -> None:
        LOGGER.error("Physical laser provider daemon failed: %s", exc)

    def __advance_phase_locked(self, dt: float) -> None:
        phase = self.__current_phase
        if self.__current_phase < self.__target_phase:
            phase = min(self.__target_phase, self.__current_phase + self.__skew_rate * dt)
        elif self.__current_phase > self.__target_phase:
            phase = max(self.__target_phase, self.__current_phase - self.__skew_rate * dt)
        if self.__set_waveform_phase_locked(phase):
            self.__current_phase = phase

    def __ensure_chopper_connection_locked(self, now: float) -> bool:
        if self.__port_is_open_locked():
            return True
        if now - self.__last_chopper_connect_attempt < self.__reconnect_interval_seconds:
            return False
        self.__last_chopper_connect_attempt = now
        try:
            self.__port = self.__serial_factory(
                self.__chopper_port_name,
                baudrate=115200,
                bytesize=8,
                parity="N",
                stopbits=1,
                timeout=1.0,
                write_timeout=1.0,
            )
        except Exception as exc:
            self.__port = None
            self.__set_chopper_error_locked(f"Chopper controller unavailable on {self.__chopper_port_name}: {exc}")
            return False
        self.__last_chopper_poll = float("-inf")
        LOGGER.info("Connected to chopper controller on %s.", self.__chopper_port_name)
        return True

    def __ensure_waveform_connection_locked(self, now: float) -> bool:
        if self.__waveform is not None:
            if now - self.__last_waveform_probe >= self.__status_poll_interval_seconds:
                self.__last_waveform_probe = now
                query = getattr(self.__waveform, "query", None)
                if callable(query):
                    try:
                        query("*IDN?")
                    except Exception as exc:
                        self.__mark_waveform_disconnected_locked(f"Waveform generator probe failed: {exc}")
                        return False
            return True
        if now - self.__last_waveform_connect_attempt < self.__reconnect_interval_seconds:
            return False
        self.__last_waveform_connect_attempt = now
        try:
            if self.__visa_resource_manager is None:
                self.__visa_resource_manager = self.__visa_resource_manager_factory()
            waveform = self.__visa_resource_manager.open_resource(self.__waveform_resource_name)
            waveform.timeout = 1000
            waveform.write_termination = "\n"
            waveform.read_termination = "\n"
            self.__waveform = waveform
            if self.__laser_on and not self.__desired_laser_on:
                # A failed earlier command left output potentially enabled.
                # Reconnection must disable it before phase motion can resume.
                waveform.write("OUTPut OFF")
                self.__laser_on = False
                self.__laser_started_at = None
        except Exception as exc:
            self.__mark_waveform_disconnected_locked(f"Waveform generator unavailable or reconnect shutdown failed at {self.__waveform_resource_name}: {exc}")
            return False
        self.__clear_waveform_error_locked()
        LOGGER.info("Connected to waveform generator at %s.", self.__waveform_resource_name)
        return True

    def __poll_chopper_status_locked(self) -> bool:
        # Publish a complete observation atomically, never a mixture of old and
        # new fields. Opening a serial port is not evidence of device state.
        values = {}
        for command in ("enable?", "freq?", "blade?", "ref?", "output?", "refoutfreq?"):
            response = self.__query_chopper_command_locked(command)
            if response is None:
                return False
            try:
                value = float(response)
                if not math.isfinite(value) or value < 0:
                    raise ValueError("expected a finite non-negative number")
                if command != "refoutfreq?" and not value.is_integer():
                    raise ValueError("expected an integer")
                values[command] = value
            except ValueError as exc:
                self.__mark_chopper_disconnected_locked(f"Invalid chopper {command} response {response!r}: {exc}")
                return False
        if values["enable?"] not in (0, 1) or values["freq?"] <= 0 or values["blade?"] not in range(15):
            self.__mark_chopper_disconnected_locked("Invalid chopper enable, frequency, or blade readback.")
            return False
        blade = int(values["blade?"])
        reference = int(values["ref?"])
        output = int(values["output?"])
        max_reference = 3 if blade in (0, 6, 7) else 1
        max_output = 4 if blade >= 10 else (2 if blade in (0, 6, 7) else 1)
        if reference > max_reference or output > max_output:
            self.__mark_chopper_disconnected_locked("Invalid chopper reference or output mode readback.")
            return False
        now = self.__monotonic()
        was_fresh = self.__chopper_readback_is_fresh_locked()
        previous_target = self.__target_chopper_frequency_hz
        previous_mode = (self.__chopper_blade, self.__chopper_reference, self.__chopper_output)
        enabled = bool(values["enable?"])
        if enabled and self.__chopper_enabled is not True:
            self.__chopper_started_at = now
        elif not enabled:
            self.__chopper_started_at = None
        self.__chopper_enabled = enabled
        self.__desired_chopper_on = enabled
        self.__chopper_blade = blade
        self.__chopper_reference = reference
        self.__chopper_output = output
        self.__target_chopper_frequency_hz = (
            int(values["freq?"]) if self.__chopper_uses_internal_reference_locked() else None
        )
        # TARGET reference output is synthesized, not a speed observation.
        self.__measured_chopper_frequency_hz = values["refoutfreq?"] if output != 0 else None
        self.__last_chopper_poll = now
        self.__last_good_chopper_poll = now
        if (not was_fresh or previous_target != self.__target_chopper_frequency_hz
                or previous_mode != (blade, reference, output)
                or not self.__chopper_is_at_target_locked()):
            self.__chopper_stable_since = None
        if self.__chopper_is_at_target_locked() and self.__chopper_stable_since is None:
            self.__chopper_stable_since = now
        if output == 0:
            self.__set_chopper_error_locked("Chopper reference output is TARGET; actual wheel frequency is unavailable.")
        elif not self.__chopper_uses_internal_reference_locked():
            self.__set_chopper_error_locked("Chopper uses an external reference; internal target is not the active speed target.")
        elif not self.__chopper_target_comparison_supported_locked():
            self.__set_chopper_error_locked("Chopper reference output mode does not support target comparison.")
        else:
            self.__clear_chopper_error_locked()
        return True

    def __chopper_uses_internal_reference_locked(self) -> bool:
        return self.__chopper_reference in ((0, 1) if self.__chopper_blade in (0, 6, 7) else (0,))

    def __chopper_target_comparison_supported_locked(self) -> bool:
        return self.__chopper_output_to_reference_ratio_locked() is not None

    def __chopper_output_to_reference_ratio_locked(self) -> float | None:
        # MC2000B manual TTN102010-D02, sections 5.3/5.4, 6.5 and 8.1-8.4:
        # freq? is the internal reference; refoutfreq? is the selected output.
        # High-precision blades normally lock the outer slots and output INNER.
        # Convert the expected target to the selected output ring. Readiness
        # tolerance and laser timing use the measured REF OUT frequency.
        # TARGET is synthesized and never proves wheel motion.
        if not self.__chopper_uses_internal_reference_locked():
            return None
        if self.__chopper_blade in (0, 6, 7):
            if self.__chopper_output not in (1, 2):
                return None
            inner_slots = 10 if self.__chopper_blade == 6 else 2
            reference_slots = 100 if self.__chopper_reference == 0 else inner_slots
            output_slots = 100 if self.__chopper_output == 1 else inner_slots
            return reference_slots / output_slots
        return 1.0 if self.__chopper_output == 1 else None

    def __send_chopper_command_locked(self, command: str) -> bool:
        now = self.__monotonic()
        if not self.__ensure_chopper_connection_locked(now):
            return False
        try:
            self.__write_chopper_command_locked(command)
            self.__read_chopper_response_locked(command, expect_value=False)
            return True
        except Exception as exc:
            self.__mark_chopper_disconnected_locked(f"Chopper command {command!r} failed: {exc}")
            return False

    def __query_chopper_command_locked(self, command: str) -> str | None:
        now = self.__monotonic()
        if not self.__ensure_chopper_connection_locked(now):
            return None
        try:
            self.__write_chopper_command_locked(command)
            return self.__read_chopper_response_locked(command, expect_value=True)
        except Exception as exc:
            self.__mark_chopper_disconnected_locked(f"Chopper command {command!r} failed: {exc}")
            return None

    def __write_chopper_command_locked(self, command: str) -> None:
        reset_input_buffer = getattr(self.__port, "reset_input_buffer", None)
        if callable(reset_input_buffer):
            reset_input_buffer()
        self.__port.write(f"{command}\r".encode("utf-8"))
        flush = getattr(self.__port, "flush", None)
        if callable(flush):
            flush()

    def __read_chopper_response_locked(self, command: str, *, expect_value: bool) -> str:
        # The command echo only acknowledges received bytes. The terminating
        # prompt marks the end of the response, including any rejection message.
        # Read through it so a delayed error cannot be discarded by the next
        # command's input-buffer reset. Chunks may end in the middle of a line.
        response = bytearray()
        prompt_only = False
        deadline = time.monotonic() + CHOPPER_RESPONSE_TIMEOUT_SECONDS
        for _ in range(CHOPPER_RESPONSE_BYTE_LIMIT):
            if time.monotonic() >= deadline:
                raise TimeoutError("controller response deadline exceeded")
            chunk = self.__port.read_until(b">")
            if not chunk:
                if prompt_only and not expect_value:
                    return ""
                raise TimeoutError("controller response did not end with a prompt")
            response.extend(chunk)
            if len(response) > CHOPPER_RESPONSE_BYTE_LIMIT:
                raise ValueError("controller response exceeded byte limit")
            if b">" not in chunk:
                continue
            decoded = response.decode("ascii").strip()
            lines = [line.strip() for line in re.split(r"[\r\n>]", decoded) if line.strip()]
            echoed = any(line.casefold() == command.casefold() for line in lines)
            lines = [line for line in lines if line.casefold() != command.casefold()]
            if not lines and (expect_value or not echoed):
                # An initial prompt can precede an echoed command. Continue to
                # its terminating prompt; never treat the echo as a value.
                prompt_only = not echoed
                continue
            if expect_value:
                if len(lines) != 1:
                    raise ValueError(f"ambiguous controller response: {lines!r}")
                return lines[0]
            if lines:
                raise ValueError(f"controller rejected command: {'; '.join(lines)}")
            return ""
        raise TimeoutError("controller response exceeded chunk limit")

    def __set_waveform_phase_locked(self, phase: float) -> bool:
        if self.__waveform is None:
            return False
        try:
            self.__waveform.write(f"BURSt:PHASe {phase}")
            return True
        except Exception as exc:
            self.__mark_waveform_disconnected_locked(f"Waveform generator phase command failed: {exc}")
            self.__desired_laser_on = False
            return False


    def __chopper_is_at_target_locked(self) -> bool:
        expected_output = self.__expected_output_frequency_locked()
        return (
            self.__chopper_readback_is_fresh_locked()
            and self.__chopper_enabled is True
            and expected_output is not None
            and self.__measured_chopper_frequency_hz is not None
            and self.__measured_chopper_frequency_hz > 0
            and abs(self.__measured_chopper_frequency_hz - expected_output)
            <= self.__frequency_tolerance_hz
        )

    def __expected_output_frequency_locked(self) -> float | None:
        ratio = self.__chopper_output_to_reference_ratio_locked()
        if ratio is None or self.__target_chopper_frequency_hz is None:
            return None
        return self.__target_chopper_frequency_hz / ratio

    def __chopper_readback_is_fresh_locked(self) -> bool:
        return (
            self.__port_is_open_locked()
            and self.__monotonic() - self.__last_good_chopper_poll <= 2 * self.__status_poll_interval_seconds
        )

    def __chopper_is_settled_locked(self) -> bool:
        if not self.__chopper_is_at_target_locked():
            self.__chopper_stable_since = None
            return False
        return (self.__chopper_stable_since is not None
                and self.__monotonic() - self.__chopper_stable_since >= self.__chopper_settling_time)

    def __chopper_is_starting_locked(self) -> bool:
        return (
            self.__chopper_readback_is_fresh_locked()
            and self.__chopper_enabled is True
            and self.__chopper_target_comparison_supported_locked()
            and not self.__chopper_is_at_target_locked()
            and self.__chopper_started_at is not None
            and self.__monotonic() - self.__chopper_started_at < self.__chopper_startup_time
        )

    def __status_locked(self) -> LaserSyncProviderStatus:
        fresh = self.__chopper_readback_is_fresh_locked()
        measured_frequency_hz = self.__measured_chopper_frequency_hz if fresh else None
        chopper_spinning = measured_frequency_hz is not None and measured_frequency_hz > 0
        enabled = self.__chopper_enabled if fresh else None
        at_target = self.__chopper_is_at_target_locked() if fresh and self.__chopper_target_comparison_supported_locked() else None
        error = self.__chopper_error
        settled = self.__chopper_is_settled_locked()
        remaining = (max(0.0, self.__chopper_settling_time - (self.__monotonic() - self.__chopper_stable_since))
                     if self.__chopper_stable_since is not None else None)
        if not fresh and error is None:
            error = "Chopper controller readback is unavailable or stale."
        return LaserSyncProviderStatus(
            desired_laser_on=self.__desired_laser_on,
            laser_on=self.__laser_on,
            desired_chopper_on=self.__desired_chopper_on,
            chopper_on=enabled is True,
            chopper_starting_up=self.__chopper_is_starting_locked(),
            chopper_spinning=chopper_spinning,
            target_chopper_frequency_hz=self.__target_chopper_frequency_hz if fresh else None,
            measured_chopper_frequency_hz=measured_frequency_hz,
            chopper_connected=fresh,
            waveform_connected=self.__waveform is not None,
            chopper_recovery_exhausted=self.__chopper_recovery_exhausted,
            chopper_error=error,
            waveform_error=self.__waveform_error,
            chopper_enabled=enabled,
            chopper_at_target=at_target,
            frequency_tolerance_hz=self.__frequency_tolerance_hz,
            expected_output_frequency_hz=self.__expected_output_frequency_locked() if fresh else None,
            output_frequency_tolerance_hz=self.__frequency_tolerance_hz,
            requested_chopper_frequency_hz=self.__requested_chopper_frequency_hz,
            chopper_settled=settled,
            chopper_settling_remaining=remaining,
        )

    def __port_is_open_locked(self) -> bool:
        return self.__port is not None and bool(getattr(self.__port, "is_open", True))

    def __mark_chopper_disconnected_locked(self, message: str, *, log_level: int = logging.WARNING) -> None:
        port = self.__port
        self.__port = None
        self.__measured_chopper_frequency_hz = None
        self.__target_chopper_frequency_hz = None
        self.__chopper_enabled = None
        self.__chopper_started_at = None
        self.__chopper_stable_since = None
        self.__last_good_chopper_poll = float("-inf")
        if port is not None:
            try:
                port.close()
            except Exception:
                pass
        self.__set_chopper_error_locked(message, log_level=log_level)

    def __mark_waveform_disconnected_locked(self, message: str, *, log_level: int = logging.WARNING) -> None:
        waveform = self.__waveform
        self.__waveform = None
        # Communication loss does not establish that the output has disabled.
        # Keep the last accepted state, qualified by waveform_connected=False.
        self.__desired_laser_on = False
        if waveform is not None:
            try:
                waveform.close()
            except Exception:
                pass
        self.__set_waveform_error_locked(message, log_level=log_level)

    def __set_chopper_error_locked(self, message: str, *, log_level: int = logging.WARNING) -> None:
        if self.__chopper_error != message:
            LOGGER.log(log_level, "%s", message)
        self.__chopper_error = message

    def __clear_chopper_error_locked(self) -> None:
        if self.__chopper_error is not None and not self.__chopper_recovery_exhausted:
            LOGGER.info("Chopper controller communication recovered.")
            self.__chopper_error = None

    def __set_waveform_error_locked(self, message: str, *, log_level: int = logging.WARNING) -> None:
        if self.__waveform_error != message:
            LOGGER.log(log_level, "%s", message)
        self.__waveform_error = message

    def __clear_waveform_error_locked(self) -> None:
        if self.__waveform_error is not None:
            LOGGER.info("Waveform generator communication recovered.")
            self.__waveform_error = None

    @staticmethod
    def __is_finite_number(value: object) -> bool:
        return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(float(value))
