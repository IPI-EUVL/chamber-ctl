from __future__ import annotations

import copy
import math

import pytest

from chamber_ctl.data.calibration import SourceKey
from chamber_ctl.data.reference_rate import (
    DEFAULT_REFERENCE_RATE_MJ_CM2_MIN,
    DEFAULT_REFERENCE_RATE_POLICY,
    REFERENCE_RATE_UNITS,
    ReferenceRatePolicy,
    ReferenceRateResolution,
    ResolvedReferenceRate,
    SourceReferenceRate,
    decode_reference_rate_policy,
    encode_reference_rate_policy,
)


RED_PITAYA = SourceKey("red_pitaya", "primary")
SIGLENT = SourceKey("siglent", "secondary")


def test_default_policy_resolves_explicit_default_snapshot() -> None:
    resolved = DEFAULT_REFERENCE_RATE_POLICY.resolve(RED_PITAYA)

    assert resolved.source_key == RED_PITAYA
    assert resolved.value_mj_cm2_min == DEFAULT_REFERENCE_RATE_MJ_CM2_MIN
    assert resolved.resolution is ReferenceRateResolution.DEFAULT
    assert resolved.units == REFERENCE_RATE_UNITS
    assert resolved.policy_id == DEFAULT_REFERENCE_RATE_POLICY.policy_id
    assert resolved.policy_version == DEFAULT_REFERENCE_RATE_POLICY.version
    assert resolved.policy_hash == DEFAULT_REFERENCE_RATE_POLICY.policy_hash


def test_source_override_requires_exact_source_identity() -> None:
    policy = ReferenceRatePolicy(
        "fixture",
        2,
        15.0,
        (SourceReferenceRate(RED_PITAYA, 12.5),),
    )

    overridden = policy.resolve(RED_PITAYA)
    different_case = policy.resolve(SourceKey("RED_PITAYA", "primary"))

    assert overridden.value_mj_cm2_min == 12.5
    assert overridden.resolution is ReferenceRateResolution.SOURCE_OVERRIDE
    assert different_case.value_mj_cm2_min == 15.0
    assert different_case.resolution is ReferenceRateResolution.DEFAULT


def test_policy_json_and_resolution_snapshot_round_trip() -> None:
    policy = ReferenceRatePolicy(
        "fixture",
        3,
        16.0,
        (
            SourceReferenceRate(SIGLENT, 14.0),
            SourceReferenceRate(RED_PITAYA, 13.0),
        ),
    )
    encoded = encode_reference_rate_policy(policy)
    resolved = policy.resolve(SIGLENT)

    assert decode_reference_rate_policy(encoded) == policy
    assert ResolvedReferenceRate.from_dict(resolved.to_dict()) == resolved


def test_policy_hash_and_encoding_are_canonical_by_source_key() -> None:
    first = ReferenceRatePolicy(
        "canonical",
        1,
        15,
        (
            SourceReferenceRate(SIGLENT, 14),
            SourceReferenceRate(RED_PITAYA, 13),
        ),
    )
    second = ReferenceRatePolicy(
        "canonical",
        1,
        15.0,
        (
            SourceReferenceRate(RED_PITAYA, 13.0),
            SourceReferenceRate(SIGLENT, 14.0),
        ),
    )

    assert first.policy_hash == second.policy_hash
    assert first.to_dict() == second.to_dict()
    assert encode_reference_rate_policy(first) == encode_reference_rate_policy(second)


@pytest.mark.parametrize("value", [0, -1, math.nan, math.inf, True])
def test_policy_rejects_invalid_rates(value: object) -> None:
    with pytest.raises(ValueError, match="finite and positive"):
        ReferenceRatePolicy("invalid", 1, value)
    with pytest.raises(ValueError, match="finite and positive"):
        SourceReferenceRate(RED_PITAYA, value)


def test_policy_rejects_duplicate_source_overrides() -> None:
    with pytest.raises(ValueError, match="unique source identities"):
        ReferenceRatePolicy(
            "duplicates",
            1,
            15.0,
            (
                SourceReferenceRate(RED_PITAYA, 12.0),
                SourceReferenceRate(RED_PITAYA, 13.0),
            ),
        )


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        (lambda value: value.update(schema_version=2), "unsupported schema"),
        (lambda value: value.update(units="mJ/cm2/s"), "units must be"),
        (lambda value: value.update(policy_hash="0" * 64), "hash does not match"),
        (lambda value: value.update(extra=True), "unknown or missing"),
    ],
)
def test_policy_rejects_invalid_serialized_content(mutation: object, message: str) -> None:
    value = copy.deepcopy(DEFAULT_REFERENCE_RATE_POLICY.to_dict())
    mutation(value)

    with pytest.raises(ValueError, match=message):
        ReferenceRatePolicy.from_dict(value)


def test_policy_decoder_rejects_malformed_json() -> None:
    with pytest.raises(ValueError, match="not valid JSON"):
        decode_reference_rate_policy("not-json")