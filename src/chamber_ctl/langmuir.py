"""Configuration and waveform interpretation for time-resolved probe sweeps."""
from __future__ import annotations

from decimal import Decimal
import json
import math

from ipi_ecs.subsystems.experiment_controller import RunSettings
from euv_acquisition.waveforms import WaveformCaptureConfig


class LangmuirSettings(RunSettings):
    def __init__(self):
        self.data = dict(
            name="Langmuir sweep", description="", operator="",
            acquisition_mode="sweep", test_bias_v=0.0, test_captures=50,
            waveform_mode="individual",
            intensity_mode="sweep", euv_calibration_profile_id="", euv_calibration_revision=0,
            euv_source_kind="", euv_source_id="",
            bias_start_v=-150.0, bias_stop_v=60.0, bias_step_v=1.0,
            captures_per_bias=500, settle_seconds=2.0,
            smu_resource="", current_limit_a="",
            source_kind="mxo", source_id="", acquisition_deployment="local",
            acquisition_host="127.0.0.1",
            acquisition_control_port=11762, acquisition_artifact_port=11763,
            acquisition_visa_resource="",
            current_channel=2, voltage_channel=1, trigger_channel="4",
            current_probe_ratio=50.0, voltage_probe_ratio=10.0,
            current_waveform_scale=1.0, voltage_waveform_scale=1.0,
            sense_resistance_ohm=1000.0, current_sign=-1,
            sample_rate_hz=100000000.0, window_seconds=0.0001,
            pretrigger_seconds=0.00001, trigger_level_volts=1.0,
            trigger_slope="positive", capture_timeout_seconds=60.0,
            chopper_frequency_hz="",
        )

    @classmethod
    def decode(cls, data):
        value = json.loads(data)
        if not isinstance(value, dict):
            raise ValueError("Langmuir settings must be an object.")
        result = cls()
        # Existing runs and presets refer to an externally hosted service. Keep
        # their endpoint, especially when reopening a retained capture.
        if "acquisition_deployment" not in value:
            result.data["acquisition_deployment"] = "remote"
        unknown = set(value) - set(result.data)
        if unknown:
            raise ValueError(f"Unknown Langmuir settings: {sorted(unknown)}")
        for key, item in value.items():
            result.set_attr(key, item)
        return result

    def set_attr(self, key, value):
        if key not in self.data:
            raise ValueError(f"Unknown Langmuir setting {key!r}.")
        expected = type(self.data[key])
        if expected is int:
            numeric = float(value)
            if not math.isfinite(numeric) or not numeric.is_integer():
                raise ValueError(f"{key} must be an integer.")
            value = int(numeric)
        else:
            value = expected(value)
        self.data[key] = value

    def get_chopper_frequency_hz(self):
        return None if not self.data["chopper_frequency_hz"] else float(self.data["chopper_frequency_hz"])

    @property
    def current_limit_a(self):
        value = self.data["current_limit_a"].strip()
        return None if not value else float(value)

    def bias_voltages(self):
        mode = self.data["acquisition_mode"]
        if mode not in ("sweep", "single_point"):
            raise ValueError("Select sweep or single_point acquisition mode.")
        if mode == "single_point":
            voltage = self.data["test_bias_v"]
            if not math.isfinite(voltage) or abs(voltage) > 200:
                raise ValueError("Single-point test bias must be finite and within ±200 V.")
            return (float(voltage),)
        start, stop, step = (Decimal(str(self.data[k])) for k in
                             ("bias_start_v", "bias_stop_v", "bias_step_v"))
        if not all(v.is_finite() for v in (start, stop, step)) or step == 0:
            raise ValueError("Bias limits and step must be finite; step cannot be zero.")
        if max(abs(start), abs(stop)) > 200:
            raise ValueError("Keithley 2450 bias must remain within ±200 V.")
        distance = (stop - start) / step
        if distance < 0 or distance != distance.to_integral_value():
            raise ValueError("Bias step must reach the stop voltage exactly in the selected direction.")
        if distance > 100000:
            raise ValueError("A sweep may contain at most 100001 bias points.")
        return tuple(float(start + i * step) for i in range(int(distance) + 1))

    @property
    def captures_per_point(self):
        return self.data["test_captures"] if self.data["acquisition_mode"] == "single_point" else self.data["captures_per_bias"]

    @property
    def waveforms_per_point(self):
        return 1 if self.data["waveform_mode"] == "average" else self.captures_per_point

    @property
    def record_intensity(self):
        return self.data["intensity_mode"] == "always" or (
            self.data["intensity_mode"] == "sweep" and self.data["acquisition_mode"] == "sweep")

    def intensity_calibration(self):
        if not self.data["euv_calibration_profile_id"]:
            return None
        import uuid
        from chamber_ctl.data.calibration import SourceCalibrationBinding
        return SourceCalibrationBinding(self.data["euv_source_kind"], self.data["euv_source_id"],
            uuid.UUID(self.data["euv_calibration_profile_id"]), self.data["euv_calibration_revision"]).to_dict()

    def capture_config(self):
        channels = [self.data["current_channel"]]
        if self.data["voltage_channel"]:
            channels.append(self.data["voltage_channel"])
        trigger = self.data["trigger_channel"]
        return WaveformCaptureConfig(
            channels=tuple(channels), sample_rate_hz=self.data["sample_rate_hz"],
            window_seconds=self.data["window_seconds"], pretrigger_seconds=self.data["pretrigger_seconds"],
            trigger_channel="external" if trigger == "external" else int(trigger),
            trigger_level_volts=self.data["trigger_level_volts"],
            trigger_slope=self.data["trigger_slope"], timeout_seconds=self.data["capture_timeout_seconds"],
            waveform_mode=self.data["waveform_mode"],
            averaging_count=self.captures_per_point if self.data["waveform_mode"] == "average" else 1,
        )

    def validate(self, *, simulated=False):
        self.bias_voltages()
        config = self.capture_config()
        if self.data["intensity_mode"] not in ("sweep", "always", "off"):
            raise ValueError("Select EUV recording for sweeps, all runs, or off.")
        if self.record_intensity:
            self.intensity_calibration()
        if self.data["source_kind"] not in ("mxo", "siglent", "red_pitaya", "simulated"):
            raise ValueError("Select MXO, Siglent, Red Pitaya, or simulated acquisition.")
        if self.data["waveform_mode"] == "average" and self.data["source_kind"] not in ("mxo", "simulated"):
            raise ValueError("Scope averaging is available with MXO or simulated acquisition.")
        deployment = self.data["acquisition_deployment"]
        if deployment not in ("local", "remote"):
            raise ValueError("Select local acquisition or a remote acquisition service.")
        if deployment == "local" and self.data["source_kind"] == "red_pitaya":
            raise ValueError("Red Pitaya acquisition uses a remote service on the board.")
        if simulated != (self.data["source_kind"] == "simulated"):
            raise ValueError("The acquisition selection must match the controller's hardware/simulation backend.")
        if not simulated and not self.data["smu_resource"].strip():
            raise ValueError("Select the Keithley VISA resource before starting.")
        limit = self.current_limit_a
        if limit is not None and (not math.isfinite(limit) or not 0 < limit <= 1):
            raise ValueError("Current limit must be positive and at most 1 A, or blank to keep the instrument setting.")
        if not 1 <= self.captures_per_point <= 100000:
            raise ValueError("Captures per point must be between 1 and 100000.")
        if config.sample_count * len(config.channels) * min(500, self.waveforms_per_point) > 100000000:
            raise ValueError("Capture window is too large for one waveform transfer; reduce the window or sample rate.")
        for key in ("sense_resistance_ohm", "current_probe_ratio", "voltage_probe_ratio",
                    "current_waveform_scale", "voltage_waveform_scale"):
            if not math.isfinite(self.data[key]) or self.data[key] <= 0:
                raise ValueError(f"{key} must be positive and finite.")
        if self.data["current_sign"] not in (-1, 1):
            raise ValueError("Current sign must be +1 or -1.")
        if not math.isfinite(self.data["settle_seconds"]) or self.data["settle_seconds"] < 0:
            raise ValueError("Bias settling time must be finite and nonnegative.")
        if self.data["acquisition_mode"] == "sweep":
            frequency = self.get_chopper_frequency_hz()
            if frequency is not None and (not math.isfinite(frequency) or frequency <= 0):
                raise ValueError("Chopper frequency must be positive, or blank to use the source setting.")
        if deployment == "remote":
            for key in ("acquisition_control_port", "acquisition_artifact_port"):
                if not 1 <= self.data[key] <= 65535:
                    raise ValueError(f"{key} must be a valid TCP port.")
            if not self.data["acquisition_host"].strip():
                raise ValueError("Acquisition host cannot be blank.")
        return self


def probe_current_a(batch, settings):
    """Return derived current without modifying the saved instrument voltages."""
    values = settings.data if isinstance(settings, LangmuirSettings) else settings
    return (batch.channels[values["current_channel"]] * values["current_waveform_scale"]
            * values["current_sign"] / values["sense_resistance_ohm"])


def probe_voltage_v(batch, settings):
    values = settings.data if isinstance(settings, LangmuirSettings) else settings
    channel = values["voltage_channel"]
    return None if not channel else batch.channels[channel] * values["voltage_waveform_scale"]
