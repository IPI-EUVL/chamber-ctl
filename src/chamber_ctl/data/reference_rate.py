from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from enum import Enum

from chamber_ctl.data.calibration import SourceKey


REFERENCE_RATE_POLICY_SCHEMA_VERSION = 1
REFERENCE_RATE_UNITS = "mJ/cm2/min"
DEFAULT_REFERENCE_RATE_MJ_CM2_MIN = 15.0
DEFAULT_REFERENCE_RATE_POLICY_ID = "production-reference-rate"


class ReferenceRateResolution(str, Enum):
    SOURCE_OVERRIDE = "source_override"
    DEFAULT = "default"


def _positive_finite(name: str, value: object) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(float(value))
        or float(value) <= 0
    ):
        raise ValueError(f"{name} must be finite and positive.")
    return float(value)


def _required_text(name: str, value: object, *, maximum: int = 128) -> str:
    if not isinstance(value, str) or not value or value != value.strip() or len(value) > maximum:
        raise ValueError(f"{name} must be non-empty trimmed text of at most {maximum} characters.")
    return value


@dataclass(frozen=True, order=True)
class SourceReferenceRate:
    source_key: SourceKey
    value_mj_cm2_min: float

    def __post_init__(self) -> None:
        if not isinstance(self.source_key, SourceKey):
            raise ValueError("Source reference rate requires a source key.")
        object.__setattr__(
            self,
            "value_mj_cm2_min",
            _positive_finite("Source reference rate", self.value_mj_cm2_min),
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "source_kind": self.source_key.source_kind,
            "source_id": self.source_key.source_id,
            "value_mj_cm2_min": self.value_mj_cm2_min,
        }

    @classmethod
    def from_dict(cls, value: object) -> "SourceReferenceRate":
        expected = {"source_kind", "source_id", "value_mj_cm2_min"}
        if not isinstance(value, dict) or set(value) != expected:
            raise ValueError("Source reference rate contains unknown or missing fields.")
        return cls(
            SourceKey(value["source_kind"], value["source_id"]),
            value["value_mj_cm2_min"],
        )


@dataclass(frozen=True)
class ResolvedReferenceRate:
    source_key: SourceKey
    value_mj_cm2_min: float
    resolution: ReferenceRateResolution
    policy_id: str
    policy_version: int
    policy_hash: str
    units: str = REFERENCE_RATE_UNITS

    def __post_init__(self) -> None:
        if not isinstance(self.source_key, SourceKey):
            raise ValueError("Resolved reference rate requires a source key.")
        object.__setattr__(
            self,
            "value_mj_cm2_min",
            _positive_finite("Resolved reference rate", self.value_mj_cm2_min),
        )
        try:
            object.__setattr__(self, "resolution", ReferenceRateResolution(self.resolution))
        except (TypeError, ValueError) as exc:
            raise ValueError("Resolved reference rate has an unsupported resolution.") from exc
        object.__setattr__(self, "policy_id", _required_text("policy_id", self.policy_id))
        if isinstance(self.policy_version, bool) or not isinstance(self.policy_version, int) or self.policy_version < 1:
            raise ValueError("Resolved reference rate policy_version must be a positive integer.")
        if (
            not isinstance(self.policy_hash, str)
            or len(self.policy_hash) != 64
            or any(character not in "0123456789abcdef" for character in self.policy_hash)
        ):
            raise ValueError("Resolved reference rate policy_hash must be a lowercase SHA-256 digest.")
        if self.units != REFERENCE_RATE_UNITS:
            raise ValueError(f"Resolved reference rate units must be {REFERENCE_RATE_UNITS}.")

    def to_dict(self) -> dict[str, object]:
        return {
            "source": self.source_key.to_dict(),
            "value_mj_cm2_min": self.value_mj_cm2_min,
            "resolution": self.resolution.value,
            "policy_id": self.policy_id,
            "policy_version": self.policy_version,
            "policy_hash": self.policy_hash,
            "units": self.units,
        }

    @classmethod
    def from_dict(cls, value: object) -> "ResolvedReferenceRate":
        expected = {
            "source",
            "value_mj_cm2_min",
            "resolution",
            "policy_id",
            "policy_version",
            "policy_hash",
            "units",
        }
        if not isinstance(value, dict) or set(value) != expected:
            raise ValueError("Resolved reference rate contains unknown or missing fields.")
        return cls(
            source_key=SourceKey.from_dict(value["source"]),
            value_mj_cm2_min=value["value_mj_cm2_min"],
            resolution=value["resolution"],
            policy_id=value["policy_id"],
            policy_version=value["policy_version"],
            policy_hash=value["policy_hash"],
            units=value["units"],
        )


@dataclass(frozen=True)
class ReferenceRatePolicy:
    policy_id: str
    version: int
    default_value_mj_cm2_min: float
    source_overrides: tuple[SourceReferenceRate, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "policy_id", _required_text("policy_id", self.policy_id))
        if isinstance(self.version, bool) or not isinstance(self.version, int) or self.version < 1:
            raise ValueError("Reference rate policy version must be a positive integer.")
        object.__setattr__(
            self,
            "default_value_mj_cm2_min",
            _positive_finite("Default reference rate", self.default_value_mj_cm2_min),
        )
        overrides = tuple(self.source_overrides)
        if any(not isinstance(override, SourceReferenceRate) for override in overrides):
            raise ValueError("Reference rate overrides must be SourceReferenceRate values.")
        source_keys = [override.source_key for override in overrides]
        if len(set(source_keys)) != len(source_keys):
            raise ValueError("Reference rate overrides must have unique source identities.")
        object.__setattr__(
            self,
            "source_overrides",
            tuple(sorted(overrides, key=lambda override: override.source_key)),
        )

    def _content(self) -> dict[str, object]:
        return {
            "schema_version": REFERENCE_RATE_POLICY_SCHEMA_VERSION,
            "policy_id": self.policy_id,
            "version": self.version,
            "units": REFERENCE_RATE_UNITS,
            "default_value_mj_cm2_min": self.default_value_mj_cm2_min,
            "source_overrides": [override.to_dict() for override in self.source_overrides],
        }

    @property
    def policy_hash(self) -> str:
        payload = json.dumps(
            self._content(),
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()

    def to_dict(self) -> dict[str, object]:
        return self._content() | {"policy_hash": self.policy_hash}

    @classmethod
    def from_dict(cls, value: object) -> "ReferenceRatePolicy":
        expected = {
            "schema_version",
            "policy_id",
            "version",
            "units",
            "default_value_mj_cm2_min",
            "source_overrides",
            "policy_hash",
        }
        if not isinstance(value, dict) or set(value) != expected:
            raise ValueError("Reference rate policy contains unknown or missing fields.")
        if value["schema_version"] != REFERENCE_RATE_POLICY_SCHEMA_VERSION:
            raise ValueError("Reference rate policy has an unsupported schema version.")
        if value["units"] != REFERENCE_RATE_UNITS:
            raise ValueError(f"Reference rate policy units must be {REFERENCE_RATE_UNITS}.")
        overrides = value["source_overrides"]
        if not isinstance(overrides, list):
            raise ValueError("Reference rate policy source_overrides must be a list.")
        policy = cls(
            policy_id=value["policy_id"],
            version=value["version"],
            default_value_mj_cm2_min=value["default_value_mj_cm2_min"],
            source_overrides=tuple(SourceReferenceRate.from_dict(override) for override in overrides),
        )
        if value["policy_hash"] != policy.policy_hash:
            raise ValueError("Reference rate policy hash does not match its content.")
        return policy

    def resolve(self, source_key: SourceKey) -> ResolvedReferenceRate:
        if not isinstance(source_key, SourceKey):
            raise ValueError("Reference rate resolution requires a source key.")
        override = next(
            (override for override in self.source_overrides if override.source_key == source_key),
            None,
        )
        return ResolvedReferenceRate(
            source_key=source_key,
            value_mj_cm2_min=(
                self.default_value_mj_cm2_min if override is None else override.value_mj_cm2_min
            ),
            resolution=(
                ReferenceRateResolution.DEFAULT
                if override is None
                else ReferenceRateResolution.SOURCE_OVERRIDE
            ),
            policy_id=self.policy_id,
            policy_version=self.version,
            policy_hash=self.policy_hash,
        )


def encode_reference_rate_policy(policy: ReferenceRatePolicy) -> str:
    if not isinstance(policy, ReferenceRatePolicy):
        raise ValueError("Reference rate policy encoding requires a policy.")
    return json.dumps(
        policy.to_dict(),
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def decode_reference_rate_policy(value: object) -> ReferenceRatePolicy:
    if not isinstance(value, str) or not value:
        raise ValueError("Reference rate policy must be non-empty JSON text.")
    try:
        payload = json.loads(value)
    except json.JSONDecodeError as exc:
        raise ValueError("Reference rate policy is not valid JSON.") from exc
    return ReferenceRatePolicy.from_dict(payload)


DEFAULT_REFERENCE_RATE_POLICY = ReferenceRatePolicy(
    policy_id=DEFAULT_REFERENCE_RATE_POLICY_ID,
    version=1,
    default_value_mj_cm2_min=DEFAULT_REFERENCE_RATE_MJ_CM2_MIN,
)