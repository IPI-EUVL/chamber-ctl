from __future__ import annotations

import copy

import pytest

from chamber_ctl.data.analysis_policy import (
    DEFAULT_ANALYSIS_INCLUSION_POLICY,
    AnalysisInclusionPolicy,
    AnalysisInclusionRule,
    AnalysisPolicyEntity,
    AnalysisPolicyField,
    AnalysisPolicyOperator,
    InclusionFactSource,
    resolve_inclusion_fact,
)


def _rule(
    rule_id: str,
    operator: AnalysisPolicyOperator,
    values: tuple[str, ...],
) -> AnalysisInclusionRule:
    return AnalysisInclusionRule(
        rule_id=rule_id,
        entity=AnalysisPolicyEntity.RUN,
        field=AnalysisPolicyField.SAMPLE_TYPE,
        operator=operator,
        values=values,
        exclusion_reason=f"Matched {rule_id}.",
    )


@pytest.mark.parametrize("sample_type", ["TEST", "test", " Test ", "\tTeSt\n"])
def test_default_policy_excludes_normalized_test(sample_type: str) -> None:
    decision = DEFAULT_ANALYSIS_INCLUSION_POLICY.evaluate(
        AnalysisPolicyEntity.RUN,
        {"sample_type": sample_type},
    )

    assert decision.included is False
    assert decision.matched_rule_ids == ("exclude-test-sample-type",)


@pytest.mark.parametrize("facts", [{}, {"sample_type": None}, {"sample_type": "production"}])
def test_default_policy_includes_non_test_and_unknown_values(facts: dict[str, object]) -> None:
    decision = DEFAULT_ANALYSIS_INCLUSION_POLICY.evaluate(AnalysisPolicyEntity.RUN, facts)

    assert decision.included is True
    assert decision.matched_rule_ids == ()
    assert decision.exclusion_reasons == ()


def test_exact_and_normalized_operators_have_distinct_semantics() -> None:
    policy = AnalysisInclusionPolicy(
        "operator-test",
        1,
        (
            _rule("exact", AnalysisPolicyOperator.EQUALS, ("TEST",)),
            _rule("normalized", AnalysisPolicyOperator.NORMALIZED_EQUALS, ("TEST",)),
        ),
    )

    decision = policy.evaluate(AnalysisPolicyEntity.RUN, {"sample_type": " test "})

    assert decision.matched_rule_ids == ("normalized",)


def test_exact_rule_values_preserve_whitespace() -> None:
    exact = _rule("exact", AnalysisPolicyOperator.EQUALS, (" TEST ",))

    assert exact.values == (" TEST ",)
    assert exact.matches(" TEST ") is True
    assert exact.matches("TEST") is False


def test_membership_operators_support_exact_and_normalized_values() -> None:
    exact = _rule("exact", AnalysisPolicyOperator.IN, ("CONTROL", "TEST"))
    normalized = _rule("normalized", AnalysisPolicyOperator.NORMALIZED_IN, ("Control", "TEST"))

    assert exact.matches("CONTROL") is True
    assert exact.matches(" control ") is False
    assert normalized.matches(" control ") is True
    assert normalized.values == ("control", "test")


def test_policy_round_trip_and_hash_are_canonical() -> None:
    first = AnalysisInclusionPolicy(
        "canonical",
        3,
        (
            _rule("z-rule", AnalysisPolicyOperator.IN, ("z", "a")),
            _rule("a-rule", AnalysisPolicyOperator.NORMALIZED_IN, ("TEST", "Control")),
        ),
    )
    second = AnalysisInclusionPolicy(
        "canonical",
        3,
        (
            _rule("a-rule", AnalysisPolicyOperator.NORMALIZED_IN, ("control", "test")),
            _rule("z-rule", AnalysisPolicyOperator.IN, ("a", "z")),
        ),
    )

    assert first.policy_hash == second.policy_hash
    assert first.to_dict() == second.to_dict()
    assert AnalysisInclusionPolicy.from_dict(first.to_dict()) == first


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        (lambda value: value.update(schema_version=99), "unsupported schema"),
        (lambda value: value.update(default_included=False), "default to including"),
        (lambda value: value.update(extra=True), "unknown or missing"),
        (lambda value: value.update(policy_hash="0" * 64), "hash does not match"),
    ],
)
def test_policy_rejects_invalid_serialized_content(mutation: object, message: str) -> None:
    value = copy.deepcopy(DEFAULT_ANALYSIS_INCLUSION_POLICY.to_dict())
    mutation(value)

    with pytest.raises(ValueError, match=message):
        AnalysisInclusionPolicy.from_dict(value)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("entity", "sample"),
        ("field", "run_name"),
        ("operator", "contains"),
    ],
)
def test_rule_rejects_unsupported_capabilities(field: str, value: str) -> None:
    serialized = DEFAULT_ANALYSIS_INCLUSION_POLICY.rules[0].to_dict()
    serialized[field] = value

    with pytest.raises(ValueError, match="unsupported"):
        AnalysisInclusionRule.from_dict(serialized)


def test_resolver_uses_tag_then_config_then_effective_manifest_precedence() -> None:
    tag = resolve_inclusion_fact(
        AnalysisPolicyField.SAMPLE_TYPE,
        run_tags={"sample_type": "tag"},
        run_config={"sample_type": "config"},
        manifest_template={"sample_type": "template"},
        manifest_overrides={"sample_type": "override"},
    )
    config = resolve_inclusion_fact(
        AnalysisPolicyField.SAMPLE_TYPE,
        run_config='{"sample_type":"config"}',
        manifest_template={"sample_type": "template"},
        manifest_overrides={"sample_type": "override"},
    )
    manifest = resolve_inclusion_fact(
        AnalysisPolicyField.SAMPLE_TYPE,
        manifest_template={"sample_type": "template"},
        manifest_overrides={"sample_type": "override"},
    )

    assert (tag.value, tag.source) == ("tag", InclusionFactSource.RUN_TAG)
    assert (config.value, config.source) == ("config", InclusionFactSource.RUN_CONFIG)
    assert (manifest.value, manifest.source) == ("override", InclusionFactSource.MANIFEST)


def test_resolver_retains_conflicts_without_treating_case_as_a_conflict() -> None:
    resolved = resolve_inclusion_fact(
        AnalysisPolicyField.SAMPLE_TYPE,
        run_tags={"sample_type": " TEST "},
        run_config={"sample_type": "test"},
        manifest_template={"sample_type": "production"},
    )

    assert resolved.value == " TEST "
    assert [issue.code for issue in resolved.issues] == ["conflicting_inclusion_fact"]
    assert resolved.issues[0].source is InclusionFactSource.MANIFEST


def test_resolver_preserves_raw_text_for_exact_policy_operators() -> None:
    resolved = resolve_inclusion_fact(
        AnalysisPolicyField.SAMPLE_TYPE,
        run_tags={"sample_type": " TEST "},
    )
    exact_policy = AnalysisInclusionPolicy(
        "exact",
        1,
        (_rule("exact", AnalysisPolicyOperator.EQUALS, ("TEST",)),),
    )

    facts = {resolved.field.value: resolved.value}
    assert exact_policy.evaluate(AnalysisPolicyEntity.RUN, facts).included is True
    assert DEFAULT_ANALYSIS_INCLUSION_POLICY.evaluate(AnalysisPolicyEntity.RUN, facts).included is False


def test_resolver_falls_back_from_invalid_config_and_preserves_issue() -> None:
    resolved = resolve_inclusion_fact(
        AnalysisPolicyField.SAMPLE_TYPE,
        run_config="not-json",
        manifest_template={"sample_type": "production"},
    )

    assert (resolved.value, resolved.source) == ("production", InclusionFactSource.MANIFEST)
    assert [issue.code for issue in resolved.issues] == ["invalid_run_config"]


def test_unknown_fact_is_included_with_an_explicit_issue() -> None:
    resolved = resolve_inclusion_fact(
        AnalysisPolicyField.SAMPLE_TYPE,
        run_tags={"run_name": "TEST qualification"},
        run_config={"sample_name": "TEST wafer"},
        manifest_template={"label": "TEST"},
    )
    decision = DEFAULT_ANALYSIS_INCLUSION_POLICY.evaluate(
        AnalysisPolicyEntity.RUN,
        {resolved.field.value: resolved.value},
    )

    assert resolved.value is None
    assert resolved.source is InclusionFactSource.UNKNOWN
    assert [issue.code for issue in resolved.issues] == ["unknown_inclusion_fact"]
    assert decision.included is True