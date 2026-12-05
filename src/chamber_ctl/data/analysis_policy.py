from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from typing import Any


ANALYSIS_INCLUSION_POLICY_SCHEMA_VERSION = 1
DEFAULT_ANALYSIS_INCLUSION_POLICY_ID = "production-default"


class AnalysisPolicyEntity(str, Enum):
    RUN = "run"


class AnalysisPolicyField(str, Enum):
    SAMPLE_TYPE = "sample_type"


class AnalysisPolicyOperator(str, Enum):
    EQUALS = "equals"
    NORMALIZED_EQUALS = "normalized_equals"
    IN = "in"
    NORMALIZED_IN = "normalized_in"


class InclusionFactSource(str, Enum):
    RUN_TAG = "run_tag"
    RUN_CONFIG = "run_config"
    MANIFEST = "manifest"
    UNKNOWN = "unknown"


def normalize_policy_text(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError("Normalized policy values must be text.")
    return value.strip().casefold()


def _required_text(name: str, value: object, *, maximum: int = 256) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be text.")
    normalized = value.strip()
    if not normalized or len(normalized) > maximum:
        raise ValueError(f"{name} must be non-empty trimmed text of at most {maximum} characters.")
    return normalized


def _rule_value(value: object) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 256:
        raise ValueError("rule value must be non-blank text of at most 256 characters.")
    return value


@dataclass(frozen=True)
class AnalysisInclusionRule:
    rule_id: str
    entity: AnalysisPolicyEntity
    field: AnalysisPolicyField
    operator: AnalysisPolicyOperator
    values: tuple[str, ...]
    exclusion_reason: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "rule_id", _required_text("rule_id", self.rule_id, maximum=128))
        object.__setattr__(self, "exclusion_reason", _required_text("exclusion_reason", self.exclusion_reason))
        try:
            object.__setattr__(self, "entity", AnalysisPolicyEntity(self.entity))
            object.__setattr__(self, "field", AnalysisPolicyField(self.field))
            operator = AnalysisPolicyOperator(self.operator)
        except (TypeError, ValueError) as exc:
            raise ValueError("Inclusion rule contains an unsupported entity, field, or operator.") from exc
        object.__setattr__(self, "operator", operator)
        if isinstance(self.values, (str, bytes)) or not isinstance(self.values, Sequence):
            raise ValueError("Inclusion rule values must be a sequence of text values.")
        values = tuple(_rule_value(value) for value in self.values)
        if operator in (AnalysisPolicyOperator.NORMALIZED_EQUALS, AnalysisPolicyOperator.NORMALIZED_IN):
            values = tuple(normalize_policy_text(value) for value in values)
        values = tuple(sorted(set(values)))
        if not values:
            raise ValueError("Inclusion rules require at least one value.")
        if operator in (AnalysisPolicyOperator.EQUALS, AnalysisPolicyOperator.NORMALIZED_EQUALS) and len(values) != 1:
            raise ValueError("Equality inclusion rules require exactly one value.")
        object.__setattr__(self, "values", values)

    def to_dict(self) -> dict[str, object]:
        return {
            "rule_id": self.rule_id,
            "entity": self.entity.value,
            "field": self.field.value,
            "operator": self.operator.value,
            "values": list(self.values),
            "exclusion_reason": self.exclusion_reason,
        }

    @classmethod
    def from_dict(cls, value: object) -> "AnalysisInclusionRule":
        expected = {"rule_id", "entity", "field", "operator", "values", "exclusion_reason"}
        if not isinstance(value, dict) or set(value) != expected:
            raise ValueError("Inclusion rule contains unknown or missing fields.")
        values = value["values"]
        if not isinstance(values, list):
            raise ValueError("Inclusion rule values must be a list.")
        return cls(
            rule_id=value["rule_id"],
            entity=value["entity"],
            field=value["field"],
            operator=value["operator"],
            values=tuple(values),
            exclusion_reason=value["exclusion_reason"],
        )

    def matches(self, value: object) -> bool:
        if not isinstance(value, str):
            return False
        candidate = (
            normalize_policy_text(value)
            if self.operator in (AnalysisPolicyOperator.NORMALIZED_EQUALS, AnalysisPolicyOperator.NORMALIZED_IN)
            else value
        )
        if self.operator in (AnalysisPolicyOperator.EQUALS, AnalysisPolicyOperator.NORMALIZED_EQUALS):
            return candidate == self.values[0]
        return candidate in self.values


@dataclass(frozen=True)
class AnalysisInclusionDecision:
    included: bool
    policy_id: str
    policy_version: int
    policy_hash: str
    matched_rule_ids: tuple[str, ...]
    exclusion_reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "included": self.included,
            "policy_id": self.policy_id,
            "policy_version": self.policy_version,
            "policy_hash": self.policy_hash,
            "matched_rule_ids": list(self.matched_rule_ids),
            "exclusion_reasons": list(self.exclusion_reasons),
        }


@dataclass(frozen=True)
class AnalysisInclusionPolicy:
    policy_id: str
    version: int
    rules: tuple[AnalysisInclusionRule, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "policy_id", _required_text("policy_id", self.policy_id, maximum=128))
        if isinstance(self.version, bool) or not isinstance(self.version, int) or self.version < 1:
            raise ValueError("Inclusion policy version must be a positive integer.")
        rules = tuple(self.rules)
        if any(not isinstance(rule, AnalysisInclusionRule) for rule in rules):
            raise ValueError("Inclusion policy rules must be AnalysisInclusionRule values.")
        if len({rule.rule_id for rule in rules}) != len(rules):
            raise ValueError("Inclusion policy rule IDs must be unique.")
        object.__setattr__(self, "rules", tuple(sorted(rules, key=lambda rule: rule.rule_id)))

    def _content(self) -> dict[str, object]:
        return {
            "schema_version": ANALYSIS_INCLUSION_POLICY_SCHEMA_VERSION,
            "policy_id": self.policy_id,
            "version": self.version,
            "default_included": True,
            "rules": [rule.to_dict() for rule in self.rules],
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
    def from_dict(cls, value: object) -> "AnalysisInclusionPolicy":
        expected = {"schema_version", "policy_id", "version", "default_included", "rules", "policy_hash"}
        if not isinstance(value, dict) or set(value) != expected:
            raise ValueError("Inclusion policy contains unknown or missing fields.")
        if value["schema_version"] != ANALYSIS_INCLUSION_POLICY_SCHEMA_VERSION:
            raise ValueError("Inclusion policy has an unsupported schema version.")
        if value["default_included"] is not True:
            raise ValueError("Inclusion policy must default to including records.")
        rules = value["rules"]
        if not isinstance(rules, list):
            raise ValueError("Inclusion policy rules must be a list.")
        policy = cls(
            policy_id=value["policy_id"],
            version=value["version"],
            rules=tuple(AnalysisInclusionRule.from_dict(rule) for rule in rules),
        )
        if value["policy_hash"] != policy.policy_hash:
            raise ValueError("Inclusion policy hash does not match its content.")
        return policy

    def evaluate(
        self,
        entity: AnalysisPolicyEntity,
        facts: Mapping[str, object],
    ) -> AnalysisInclusionDecision:
        try:
            normalized_entity = AnalysisPolicyEntity(entity)
        except (TypeError, ValueError) as exc:
            raise ValueError("Analysis policy evaluation requires a supported entity.") from exc
        if not isinstance(facts, Mapping):
            raise ValueError("Analysis policy facts must be a mapping.")
        matched = tuple(
            rule
            for rule in self.rules
            if rule.entity is normalized_entity and rule.matches(facts.get(rule.field.value))
        )
        return AnalysisInclusionDecision(
            included=not matched,
            policy_id=self.policy_id,
            policy_version=self.version,
            policy_hash=self.policy_hash,
            matched_rule_ids=tuple(rule.rule_id for rule in matched),
            exclusion_reasons=tuple(rule.exclusion_reason for rule in matched),
        )


@dataclass(frozen=True)
class InclusionFactIssue:
    code: str
    message: str
    source: InclusionFactSource

    def to_dict(self) -> dict[str, str]:
        return {"code": self.code, "message": self.message, "source": self.source.value}


@dataclass(frozen=True)
class ResolvedInclusionFact:
    field: AnalysisPolicyField
    value: str | None
    source: InclusionFactSource
    issues: tuple[InclusionFactIssue, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "field": self.field.value,
            "value": self.value,
            "source": self.source.value,
            "issues": [issue.to_dict() for issue in self.issues],
        }


def _config_mapping(value: object, issues: list[InclusionFactIssue]) -> Mapping[str, Any] | None:
    if value is None:
        return None
    if isinstance(value, Mapping):
        return value
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
        except json.JSONDecodeError:
            issues.append(
                InclusionFactIssue(
                    "invalid_run_config",
                    "Serialized run config is not valid JSON.",
                    InclusionFactSource.RUN_CONFIG,
                )
            )
            return None
        if isinstance(decoded, dict):
            return decoded
    issues.append(
        InclusionFactIssue(
            "invalid_run_config",
            "Run config must be a mapping or serialized JSON object.",
            InclusionFactSource.RUN_CONFIG,
        )
    )
    return None


def _candidate(
    field: AnalysisPolicyField,
    source: InclusionFactSource,
    values: Mapping[str, object] | None,
    issues: list[InclusionFactIssue],
) -> tuple[InclusionFactSource, str] | None:
    if values is None or field.value not in values:
        return None
    value = values[field.value]
    if not isinstance(value, str):
        issues.append(
            InclusionFactIssue(
                "invalid_inclusion_fact",
                f"{field.value} from {source.value} is not text.",
                source,
            )
        )
        return None
    if not value.strip():
        issues.append(
            InclusionFactIssue(
                "blank_inclusion_fact",
                f"{field.value} from {source.value} is blank.",
                source,
            )
        )
        return None
    return source, value


def resolve_inclusion_fact(
    field: AnalysisPolicyField,
    *,
    run_tags: Mapping[str, object] | None = None,
    run_config: Mapping[str, object] | str | None = None,
    manifest_template: Mapping[str, object] | None = None,
    manifest_overrides: Mapping[str, object] | None = None,
) -> ResolvedInclusionFact:
    try:
        normalized_field = AnalysisPolicyField(field)
    except (TypeError, ValueError) as exc:
        raise ValueError("Inclusion fact resolver requires a supported field.") from exc
    for name, value in (
        ("run_tags", run_tags),
        ("manifest_template", manifest_template),
        ("manifest_overrides", manifest_overrides),
    ):
        if value is not None and not isinstance(value, Mapping):
            raise ValueError(f"{name} must be a mapping when provided.")

    issues: list[InclusionFactIssue] = []
    config = _config_mapping(run_config, issues)
    manifest = dict(manifest_template or {})
    manifest.update(manifest_overrides or {})
    candidates = tuple(
        candidate
        for candidate in (
            _candidate(normalized_field, InclusionFactSource.RUN_TAG, run_tags, issues),
            _candidate(normalized_field, InclusionFactSource.RUN_CONFIG, config, issues),
            _candidate(normalized_field, InclusionFactSource.MANIFEST, manifest, issues),
        )
        if candidate is not None
    )
    if not candidates:
        issues.append(
            InclusionFactIssue(
                "unknown_inclusion_fact",
                f"No usable {normalized_field.value} value is available.",
                InclusionFactSource.UNKNOWN,
            )
        )
        return ResolvedInclusionFact(normalized_field, None, InclusionFactSource.UNKNOWN, tuple(issues))

    selected_source, selected_value = candidates[0]
    selected_normalized = normalize_policy_text(selected_value)
    for source, value in candidates[1:]:
        if normalize_policy_text(value) != selected_normalized:
            issues.append(
                InclusionFactIssue(
                    "conflicting_inclusion_fact",
                    (
                        f"Selected {normalized_field.value}={selected_value!r} from {selected_source.value}, "
                        f"but {source.value} contains {value!r}."
                    ),
                    source,
                )
            )
    return ResolvedInclusionFact(normalized_field, selected_value, selected_source, tuple(issues))


DEFAULT_ANALYSIS_INCLUSION_POLICY = AnalysisInclusionPolicy(
    policy_id=DEFAULT_ANALYSIS_INCLUSION_POLICY_ID,
    version=1,
    rules=(
        AnalysisInclusionRule(
            rule_id="exclude-test-sample-type",
            entity=AnalysisPolicyEntity.RUN,
            field=AnalysisPolicyField.SAMPLE_TYPE,
            operator=AnalysisPolicyOperator.NORMALIZED_EQUALS,
            values=("TEST",),
            exclusion_reason="Run sample type is TEST.",
        ),
    ),
)