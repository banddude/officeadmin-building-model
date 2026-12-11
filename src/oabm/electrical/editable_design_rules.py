"""Data-driven three-layer editable electrical design rules (Closes #229).

Implements:
1. Code baseline (read-only minimums; cannot be weakened by company or job rules)
2. Company standards (editable defaults for every job)
3. Job overrides (project-specific spec requirements)
Includes plain-English rendering and parsing, code-floor validation, rule
enable/disable + audit history, pre-save impact preview on runs, and per-run
explainability linking every choice to its driving rule.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
import re
from typing import Any, Sequence

from oabm.electrical.wiring_method_selector import RunEnvironment, select_wiring_method

__all__ = [
    "RuleChangeEntry",
    "DesignRule",
    "RuleValidationError",
    "RuleDrivenDecision",
    "RuleImpactDelta",
    "RuleImpactPreview",
    "DEFAULT_CODE_BASELINE",
    "validate_rule_against_code",
    "parse_plain_english_rule",
    "evaluate_run_with_rules",
    "preview_rule_impact",
]

_LAYER_PRIORITY: dict[str, int] = {
    "code_baseline": 1,
    "company_standard": 2,
    "job_override": 3,
}

# Strictness ranking (higher = stricter / heavier physical protection).
_METHOD_STRICTNESS: dict[str, int] = {
    "nm_b": 1,
    "mc": 2,
    "pvc_40": 3,
    "emt": 4,
    "pvc_80": 5,
    "imc": 6,
    "rmc": 7,
}

# Wire AWG strictness (larger copper cross-section = higher rank).
_AWG_RANK: dict[str, int] = {"14": 1, "12": 2, "10": 3, "8": 4, "6": 5, "4": 6}


@dataclass(frozen=True)
class RuleChangeEntry:
    changed_by: str
    changed_at: str
    summary: str


@dataclass(frozen=True)
class DesignRule:
    """One data-stored electrical design rule."""

    rule_id: str
    layer: str  # "code_baseline" | "company_standard" | "job_override"
    occupancy: str = "any"  # "any" | "residential" | "commercial" | "industrial"
    location_condition: str = "any"  # e.g. "above_drop_ceiling" | "garage" | "exposed_outdoors" | "home_run" | "any"
    action_kind: str = "require_wiring_method"  # "require_wiring_method" | "forbid_wiring_method" | "min_conduit_in" | "max_circuits_per_homerun" | "min_awg"
    target_value: str = "emt"
    enabled: bool = True
    note: str = ""
    code_section: str | None = None
    history: tuple[RuleChangeEntry, ...] = ()

    def to_plain_english(self) -> str:
        occ = "all" if self.occupancy == "any" else self.occupancy
        loc = self.location_condition.replace("_", " ")
        if self.action_kind == "require_wiring_method":
            return f"In {occ} jobs, runs {loc} use {self.target_value.upper()}."
        if self.action_kind == "forbid_wiring_method":
            return f"In {occ} jobs, never use {self.target_value.upper()} for runs {loc}."
        if self.action_kind == "min_conduit_in":
            return f"In {occ} jobs, runs {loc} require minimum {self.target_value} in conduit."
        if self.action_kind == "max_circuits_per_homerun":
            return f"In {occ} jobs, limit home runs to max {self.target_value} circuits."
        return f"In {occ} jobs, runs {loc} require minimum {self.target_value} AWG."


DEFAULT_CODE_BASELINE: tuple[DesignRule, ...] = (
    DesignRule(
        rule_id="NEC-334.12-COMM",
        layer="code_baseline",
        occupancy="commercial",
        location_condition="any",
        action_kind="forbid_wiring_method",
        target_value="nm_b",
        code_section="NEC 334.12",
        note="NM-B prohibited in commercial construction.",
    ),
    DesignRule(
        rule_id="NEC-300.22-PLENUM",
        layer="code_baseline",
        occupancy="any",
        location_condition="plenum",
        action_kind="require_wiring_method",
        target_value="emt",
        code_section="NEC 300.22(C)",
        note="Plenum air-handling spaces require metallic raceway.",
    ),
    DesignRule(
        rule_id="NEC-240.4D-20A",
        layer="code_baseline",
        occupancy="any",
        location_condition="20a_circuit",
        action_kind="min_awg",
        target_value="12",
        code_section="NEC 240.4(D)",
        note="Minimum #12 Cu gauge floor applies on 20-amp branch runs.",
    ),
)


class RuleValidationError(ValueError):
    """Raised when a company or job rule attempts to weaken a code-baseline rule."""

    def __init__(self, message: str, blocking_rule_id: str) -> None:
        super().__init__(message)
        self.blocking_rule_id = blocking_rule_id


def validate_rule_against_code(
    candidate: DesignRule,
    baseline: Sequence[DesignRule] = DEFAULT_CODE_BASELINE,
) -> None:
    """Refuse any company or job edit that would go below the read-only code baseline."""
    if candidate.layer == "code_baseline":
        raise RuleValidationError("Code baseline rules are read-only.", candidate.rule_id)

    for base in baseline:
        if not base.enabled:
            continue
        occ_overlap = base.occupancy == "any" or candidate.occupancy == "any" or base.occupancy == candidate.occupancy
        loc_overlap = base.location_condition == "any" or candidate.location_condition == "any" or base.location_condition == candidate.location_condition
        if not (occ_overlap and loc_overlap):
            continue

        if base.action_kind == "forbid_wiring_method" and candidate.action_kind == "require_wiring_method":
            if candidate.target_value.lower() == base.target_value.lower():
                raise RuleValidationError(
                    f"Blocked by {base.rule_id} ({base.code_section}): cannot allow {candidate.target_value.upper()}.",
                    base.rule_id,
                )
        if base.action_kind == "require_wiring_method" and candidate.action_kind == "require_wiring_method":
            if _METHOD_STRICTNESS.get(candidate.target_value.lower(), 0) < _METHOD_STRICTNESS.get(base.target_value.lower(), 0):
                raise RuleValidationError(
                    f"Blocked by {base.rule_id} ({base.code_section}): {candidate.target_value.upper()} is weaker than required {base.target_value.upper()}.",
                    base.rule_id,
                )
        if base.action_kind == "min_awg" and candidate.action_kind == "min_awg":
            if _AWG_RANK.get(candidate.target_value, 0) < _AWG_RANK.get(base.target_value, 0):
                raise RuleValidationError(
                    f"Blocked by {base.rule_id} ({base.code_section}): {candidate.target_value} AWG is smaller than minimum {base.target_value} AWG.",
                    base.rule_id,
                )


def parse_plain_english_rule(
    sentence: str,
    *,
    rule_id: str,
    layer: str = "company_standard",
    changed_by: str = "owner",
    changed_at: str = "2026-10-03",
) -> DesignRule:
    """Turn a plain-English rule sentence into a structured DesignRule."""
    s = sentence.strip().lower()
    occ = "commercial" if "commercial" in s else ("residential" if "residential" in s else "any")
    loc = "any"
    if "drop ceiling" in s:
        loc = "above_drop_ceiling"
    elif "garage" in s:
        loc = "garage"
    elif "outdoor" in s or "exposed outdoors" in s:
        loc = "exposed_outdoors"
    elif "plenum" in s:
        loc = "plenum"
    elif "home run" in s:
        loc = "home_run"

    if "never" in s and "nm" in s:
        action, val = "forbid_wiring_method", "nm_b"
    elif "all emt" in s or "use emt" in s:
        action, val = "require_wiring_method", "emt"
    elif "pvc schedule 80" in s or "pvc 80" in s:
        action, val = "require_wiring_method", "pvc_80"
    elif "mc" in s:
        action, val = "require_wiring_method", "mc"
    elif m := re.search(r"max\s+(\d+)\s+circuits", s):
        action, val = "max_circuits_per_homerun", m.group(1)
    elif m := re.search(r"(\d+)\s*awg", s):
        action, val = "min_awg", m.group(1)
    else:
        action, val = "require_wiring_method", "emt"

    return DesignRule(
        rule_id=rule_id,
        layer=layer,
        occupancy=occ,
        location_condition=loc,
        action_kind=action,
        target_value=val,
        enabled=True,
        note=sentence.strip(),
        history=(RuleChangeEntry(changed_by, changed_at, f"Parsed from: {sentence.strip()}"),),
    )


@dataclass(frozen=True)
class RuleDrivenDecision:
    run_id: str
    wiring_method: str
    driving_rule_id: str
    driving_layer: str
    explanation: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "wiring_method": self.wiring_method,
            "driving_rule_id": self.driving_rule_id,
            "driving_layer": self.driving_layer,
            "explanation": self.explanation,
        }


def _rule_matches_env(rule: DesignRule, env: RunEnvironment, tags: frozenset[str]) -> bool:
    if not rule.enabled:
        return False
    if rule.occupancy != "any" and rule.occupancy != env.occupancy.lower():
        return False
    if rule.location_condition != "any":
        if rule.location_condition == "plenum" and not (env.location.lower() == "plenum"):
            return False
        elif rule.location_condition != "plenum" and rule.location_condition not in tags:
            return False
    return True


def evaluate_run_with_rules(
    run_id: str,
    env: RunEnvironment,
    rules: Sequence[DesignRule],
    *,
    tags: frozenset[str] = frozenset(),
) -> RuleDrivenDecision:
    """Resolve the wiring method for a run using layered rules with full explainability."""
    base_dec = select_wiring_method(env)
    chosen = base_dec.selected_method.lower()
    driver_id = "CODE-DEFAULT"
    driver_layer = "code_baseline"
    explanation = "; ".join(base_dec.reasons)

    ordered = sorted(rules, key=lambda r: _LAYER_PRIORITY.get(r.layer, 0))
    for rule in ordered:
        if not _rule_matches_env(rule, env, tags):
            continue
        if rule.action_kind == "require_wiring_method":
            chosen = rule.target_value.lower()
            driver_id = rule.rule_id
            driver_layer = rule.layer
            explanation = f"{rule.to_plain_english()} ({rule.layer})"
        elif rule.action_kind == "forbid_wiring_method" and chosen == rule.target_value.lower():
            chosen = "mc" if env.occupancy.lower() == "commercial" else "emt"
            driver_id = rule.rule_id
            driver_layer = rule.layer
            explanation = f"{rule.to_plain_english()} -> upgraded to {chosen.upper()}"

    return RuleDrivenDecision(run_id, chosen, driver_id, driver_layer, explanation)


@dataclass(frozen=True)
class RuleImpactDelta:
    run_id: str
    before_method: str
    after_method: str
    driving_rule_id: str


@dataclass(frozen=True)
class RuleImpactPreview:
    candidate_rule_id: str
    affected_run_count: int
    deltas: tuple[RuleImpactDelta, ...]


def preview_rule_impact(
    runs: Sequence[tuple[str, RunEnvironment, frozenset[str]]],
    existing_rules: Sequence[DesignRule],
    candidate: DesignRule,
) -> RuleImpactPreview:
    """Show what a candidate rule would change on a job before saving it."""
    validate_rule_against_code(candidate)
    deltas: list[RuleImpactDelta] = []
    combined = [*existing_rules, candidate]
    for run_id, env, tags in runs:
        before = evaluate_run_with_rules(run_id, env, existing_rules, tags=tags)
        after = evaluate_run_with_rules(run_id, env, combined, tags=tags)
        if before.wiring_method != after.wiring_method:
            deltas.append(RuleImpactDelta(run_id, before.wiring_method, after.wiring_method, after.driving_rule_id))
    return RuleImpactPreview(candidate.rule_id, len(deltas), tuple(deltas))
