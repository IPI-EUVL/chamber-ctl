from __future__ import annotations

import copy
import math

import pytest

from chamber_ctl.data.batch_analysis import (
    ConfidenceLevel,
    CoverageStatus,
    EvidenceCoverage,
    EvidenceProvenance,
    EvidenceSourceReference,
    EvidenceValue,
    QualityIssue,
    cap_confidence,
    evidence_confidence,
    weakest_confidence,
)


RUN_CONFIG = EvidenceSourceReference(
    "run_resource",
    "run/00000000-0000-0000-0000-000000000001/run.json#config.sample_type",
    "a" * 64,
)
MANIFEST = EvidenceSourceReference(
    "batch_resource",
    "batch/00000000-0000-0000-0000-000000000002/batch_manifest.json#plan",
    "b" * 64,
)


def test_available_evidence_round_trips_with_bounds_and_coverage() -> None:
    evidence = EvidenceValue(
        value=12.5,
        confidence=ConfidenceLevel.MEDIUM,
        provenance=EvidenceProvenance.RECONSTRUCTED,
        sources=(RUN_CONFIG,),
        issues=(QualityIssue("post_hoc", "Value was reconstructed after the run.", RUN_CONFIG),),
        coverage=EvidenceCoverage(
            CoverageStatus.COMPLETE,
            observed_count=4,
            expected_count=4,
            start_unix_ns=100,
            end_unix_ns=200,
        ),
        lower_bound=12.0,
        upper_bound=13.0,
        units="mJ/cm2/min",
    )

    assert EvidenceValue.from_dict(evidence.to_dict()) == evidence


def test_available_evidence_requires_value_provenance_and_source() -> None:
    with pytest.raises(ValueError, match="must have a value"):
        EvidenceValue(None, ConfidenceLevel.HIGH, EvidenceProvenance.OBSERVED, (RUN_CONFIG,))
    with pytest.raises(ValueError, match="include provenance"):
        EvidenceValue("CAR", ConfidenceLevel.HIGH, None, (RUN_CONFIG,))
    with pytest.raises(ValueError, match="at least one source"):
        EvidenceValue("CAR", ConfidenceLevel.HIGH, EvidenceProvenance.OBSERVED, ())


def test_unavailable_evidence_is_null_and_explains_why() -> None:
    evidence = EvidenceValue(
        None,
        ConfidenceLevel.UNAVAILABLE,
        None,
        (),
        (QualityIssue("missing_events", "The historical run has no event journal."),),
    )

    assert EvidenceValue.from_dict(evidence.to_dict()) == evidence
    with pytest.raises(ValueError, match="null value"):
        EvidenceValue(
            0,
            ConfidenceLevel.UNAVAILABLE,
            None,
            (),
            (QualityIssue("missing", "Evidence is missing."),),
        )
    with pytest.raises(ValueError, match="include a quality issue"):
        EvidenceValue(None, ConfidenceLevel.UNAVAILABLE, None, (), ())
    with pytest.raises(ValueError, match="cannot claim provenance"):
        EvidenceValue(
            None,
            ConfidenceLevel.UNAVAILABLE,
            EvidenceProvenance.OBSERVED,
            (),
            (QualityIssue("missing", "Evidence is missing."),),
        )


def test_legacy_inference_is_capped_at_low_confidence() -> None:
    low = EvidenceValue(
        "legacy-group",
        ConfidenceLevel.LOW,
        EvidenceProvenance.LEGACY_INFERRED,
        (MANIFEST,),
    )

    assert low.confidence is ConfidenceLevel.LOW
    with pytest.raises(ValueError, match="cannot exceed LOW"):
        EvidenceValue(
            "legacy-group",
            ConfidenceLevel.MEDIUM,
            EvidenceProvenance.LEGACY_INFERRED,
            (MANIFEST,),
        )


def test_confidence_uses_weakest_required_input() -> None:
    high = EvidenceValue("value", ConfidenceLevel.HIGH, EvidenceProvenance.OBSERVED, (RUN_CONFIG,))
    medium = EvidenceValue("value", ConfidenceLevel.MEDIUM, EvidenceProvenance.RECONSTRUCTED, (RUN_CONFIG,))
    unavailable = EvidenceValue(
        None,
        ConfidenceLevel.UNAVAILABLE,
        None,
        (),
        (QualityIssue("missing", "Required input is missing."),),
    )

    assert weakest_confidence(ConfidenceLevel.HIGH, ConfidenceLevel.LOW) is ConfidenceLevel.LOW
    assert evidence_confidence(high, medium) is ConfidenceLevel.MEDIUM
    assert evidence_confidence(high, unavailable) is ConfidenceLevel.UNAVAILABLE
    assert cap_confidence(ConfidenceLevel.HIGH, ConfidenceLevel.LOW) is ConfidenceLevel.LOW
    assert cap_confidence(ConfidenceLevel.UNAVAILABLE, ConfidenceLevel.LOW) is ConfidenceLevel.UNAVAILABLE


def test_confidence_helpers_require_inputs() -> None:
    with pytest.raises(ValueError, match="At least one"):
        weakest_confidence()
    with pytest.raises(ValueError, match="at least one evidence"):
        evidence_confidence()


def test_sources_and_issues_are_deduplicated_and_canonicalized() -> None:
    issue_a = QualityIssue("a", "First issue.")
    issue_z = QualityIssue("z", "Last issue.")

    evidence = EvidenceValue(
        "CAR",
        ConfidenceLevel.HIGH,
        EvidenceProvenance.OBSERVED,
        (RUN_CONFIG, MANIFEST, RUN_CONFIG),
        (issue_z, issue_a, issue_z),
    )

    assert evidence.sources == (MANIFEST, RUN_CONFIG)
    assert evidence.issues == (issue_a, issue_z)


def test_source_ordering_handles_the_same_reference_with_an_optional_hash() -> None:
    unhashed = EvidenceSourceReference(RUN_CONFIG.kind, RUN_CONFIG.reference)
    unhashed_issue = QualityIssue("source_quality", "Source digest availability differs.", unhashed)
    hashed_issue = QualityIssue("source_quality", "Source digest availability differs.", RUN_CONFIG)

    evidence = EvidenceValue(
        "CAR",
        ConfidenceLevel.HIGH,
        EvidenceProvenance.OBSERVED,
        (RUN_CONFIG, unhashed),
        (hashed_issue, unhashed_issue),
    )

    assert evidence.sources == (unhashed, RUN_CONFIG)
    assert evidence.issues == (unhashed_issue, hashed_issue)


@pytest.mark.parametrize(
    ("lower", "upper", "message"),
    [
        (2.0, 1.0, "cannot exceed"),
        (math.nan, None, "must be finite"),
        (None, math.inf, "must be finite"),
    ],
)
def test_evidence_rejects_invalid_bounds(
    lower: float | None,
    upper: float | None,
    message: str,
) -> None:
    with pytest.raises(ValueError, match=message):
        EvidenceValue(
            1.5,
            ConfidenceLevel.MEDIUM,
            EvidenceProvenance.RECONSTRUCTED,
            (RUN_CONFIG,),
            lower_bound=lower,
            upper_bound=upper,
        )


def test_evidence_bounds_must_contain_a_numeric_value() -> None:
    with pytest.raises(ValueError, match="Only numeric"):
        EvidenceValue(
            "about ten",
            ConfidenceLevel.MEDIUM,
            EvidenceProvenance.RECONSTRUCTED,
            (RUN_CONFIG,),
            lower_bound=9,
            upper_bound=11,
        )
    with pytest.raises(ValueError, match="below its lower_bound"):
        EvidenceValue(
            8,
            ConfidenceLevel.MEDIUM,
            EvidenceProvenance.RECONSTRUCTED,
            (RUN_CONFIG,),
            lower_bound=9,
        )


def test_evidence_rejects_non_finite_json_value() -> None:
    with pytest.raises(ValueError, match="finite JSON"):
        EvidenceValue(
            {"rate": math.nan},
            ConfidenceLevel.HIGH,
            EvidenceProvenance.OBSERVED,
            (RUN_CONFIG,),
        )


def test_coverage_validates_counts_and_interval() -> None:
    with pytest.raises(ValueError, match="equal observed and expected"):
        EvidenceCoverage(CoverageStatus.COMPLETE, observed_count=2, expected_count=3)
    with pytest.raises(ValueError, match="provided together"):
        EvidenceCoverage(CoverageStatus.PARTIAL, start_unix_ns=100)
    with pytest.raises(ValueError, match="cannot precede"):
        EvidenceCoverage(CoverageStatus.PARTIAL, start_unix_ns=200, end_unix_ns=100)


def test_source_reference_requires_valid_optional_digest() -> None:
    assert EvidenceSourceReference.from_dict(RUN_CONFIG.to_dict()) == RUN_CONFIG
    with pytest.raises(ValueError, match="lowercase SHA-256"):
        EvidenceSourceReference("resource", "run.json", "ABC")


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        (lambda value: value.update(schema_version=2), "unsupported schema"),
        (lambda value: value.update(extra=True), "unknown or missing"),
        (lambda value: value.update(sources={}), "must be lists"),
    ],
)
def test_evidence_rejects_invalid_serialized_content(mutation: object, message: str) -> None:
    evidence = EvidenceValue("CAR", ConfidenceLevel.HIGH, EvidenceProvenance.OBSERVED, (RUN_CONFIG,))
    value = copy.deepcopy(evidence.to_dict())
    mutation(value)

    with pytest.raises(ValueError, match=message):
        EvidenceValue.from_dict(value)