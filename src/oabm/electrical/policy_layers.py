"""Three-tier editable electrical policy cascade with code-floor safety guards.

Merges non-code-editable rules across three explicit layers:
1. ``code_baseline`` — mandatory NEC/CEC safety floors (cannot be weakened)
2. ``company_standard`` — contractor house standards (e.g. min #12 AWG commercial)
3. ``job_override`` — per-project overrides (e.g. specs requiring EMT everywhere)

Any override that attempts to weaken a locked code-floor rule is rejected with
a clear plain-English explanation, and every resolved rule records which layer
set its active value.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence


@dataclass(frozen=True)
class PolicyRuleSpec:
    """One policy rule entry in a layer."""

    rule_key: str
    value: Any
    locked_code_floor: bool = False
    floor_direction: str | None = None  # "min" (higher is stricter) | "max" (lower is stricter) | "exact"
    description: str = ""


@dataclass(frozen=True)
class ResolvedPolicyRule:
    """Effective rule value plus provenance of which layer set it."""

    rule_key: str
    value: Any
    active_layer: str
    baseline_value: Any
    overridden: bool
    description: str


@dataclass(frozen=True)
class RejectedOverride:
    """Record of a company/job override rejected because it weakened a code floor."""

    rule_key: str
    layer: str
    attempted_value: Any
    code_floor_value: Any
    reason: str


@dataclass(frozen=True)
class EffectivePolicySet:
    """Final merged policy set with full layer trace and rejected overrides."""

    rules: dict[str, ResolvedPolicyRule]
    rejected_overrides: tuple[RejectedOverride, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "rules": {
                k: {
                    "value": r.value,
                    "active_layer": r.active_layer,
                    "baseline_value": r.baseline_value,
                    "overridden": r.overridden,
                    "description": r.description,
                }
                for k, r in sorted(self.rules.items())
            },
            "rejected_overrides": [
                {
                    "rule_key": x.rule_key,
                    "layer": x.layer,
                    "attempted_value": x.attempted_value,
                    "code_floor_value": x.code_floor_value,
                    "reason": x.reason,
                }
                for x in self.rejected_overrides
            ],
        }


def _violates_code_floor(base: PolicyRuleSpec, candidate: Any) -> str | None:
    if not base.locked_code_floor:
        return None
    direction = base.floor_direction
    if direction == "exact" and candidate != base.value:
        return f"cannot change locked code rule {base.rule_key!r} from {base.value!r} to {candidate!r}"
    if direction == "max" and isinstance(candidate, (int, float)) and isinstance(base.value, (int, float)):
        if candidate > base.value:
            return f"cannot raise {base.rule_key!r} above code maximum {base.value} (attempted {candidate})"
    if direction == "min" and isinstance(candidate, (int, float)) and isinstance(base.value, (int, float)):
        if candidate < base.value:
            return f"cannot lower {base.rule_key!r} below code minimum {base.value} (attempted {candidate})"
    return None


def merge_policy_layers(
    code_baseline: Sequence[PolicyRuleSpec],
    company_standard: Mapping[str, Any] = (),
    job_override: Mapping[str, Any] = (),
) -> EffectivePolicySet:
    """Merge code_baseline -> company_standard -> job_override with safety checks."""
    baseline_map = {r.rule_key: r for r in code_baseline}
    resolved: dict[str, ResolvedPolicyRule] = {}
    rejected: list[RejectedOverride] = []

    for key, spec in baseline_map.items():
        resolved[key] = ResolvedPolicyRule(
            rule_key=key,
            value=spec.value,
            active_layer="code_baseline",
            baseline_value=spec.value,
            overridden=False,
            description=spec.description,
        )

    for layer_name, overrides in (("company_standard", dict(company_standard)), ("job_override", dict(job_override))):
        for key, val in sorted(overrides.items()):
            base = baseline_map.get(key)
            if base is not None:
                violation = _violates_code_floor(base, val)
                if violation is not None:
                    rejected.append(
                        RejectedOverride(
                            rule_key=key,
                            layer=layer_name,
                            attempted_value=val,
                            code_floor_value=base.value,
                            reason=violation,
                        )
                    )
                    continue
                resolved[key] = ResolvedPolicyRule(
                    rule_key=key,
                    value=val,
                    active_layer=layer_name,
                    baseline_value=base.value,
                    overridden=(val != base.value),
                    description=base.description,
                )
            else:
                resolved[key] = ResolvedPolicyRule(
                    rule_key=key,
                    value=val,
                    active_layer=layer_name,
                    baseline_value=None,
                    overridden=True,
                    description="",
                )

    return EffectivePolicySet(rules=resolved, rejected_overrides=tuple(rejected))
