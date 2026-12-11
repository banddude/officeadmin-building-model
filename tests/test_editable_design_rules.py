"""Tests for three-layer editable design rules (#229)."""
import pytest

from oabm.electrical.editable_design_rules import (
    DEFAULT_CODE_BASELINE,
    DesignRule,
    RuleValidationError,
    evaluate_run_with_rules,
    parse_plain_english_rule,
    preview_rule_impact,
    validate_rule_against_code,
)
from oabm.electrical.wiring_method_selector import RunEnvironment


def test_editable_rules_layers_code_floor_plain_english_and_preview():
    # Plain-English parsing
    comp_rule = parse_plain_english_rule(
        "In commercial jobs, runs above drop ceilings use MC cable.",
        rule_id="CO-01",
        layer="company_standard",
    )
    assert comp_rule.occupancy == "commercial"
    assert comp_rule.location_condition == "above_drop_ceiling"
    assert comp_rule.target_value == "mc"
    assert "MC" in comp_rule.to_plain_english()

    # Code-floor protection refuses weakening NEC baseline
    weak_rule = DesignRule(
        rule_id="BAD-01",
        layer="company_standard",
        occupancy="commercial",
        action_kind="require_wiring_method",
        target_value="nm_b",
    )
    with pytest.raises(RuleValidationError) as exc:
        validate_rule_against_code(weak_rule, DEFAULT_CODE_BASELINE)
    assert exc.value.blocking_rule_id == "NEC-334.12-COMM"

    # Job override beats company standard and shows impact preview
    env = RunEnvironment(run_id="RUN-1", occupancy="commercial", location="interior_concealed", moisture="dry")
    runs = [("RUN-1", env, frozenset({"above_drop_ceiling"}))]
    base_rules = [*DEFAULT_CODE_BASELINE, comp_rule]
    dec_company = evaluate_run_with_rules("RUN-1", env, base_rules, tags=frozenset({"above_drop_ceiling"}))
    assert dec_company.wiring_method == "mc"
    assert dec_company.driving_rule_id == "CO-01"

    job_override = parse_plain_english_rule(
        "In commercial jobs, all EMT.",
        rule_id="JOB-01",
        layer="job_override",
    )
    preview = preview_rule_impact(runs, base_rules, job_override)
    assert preview.affected_run_count == 1
    assert preview.deltas[0].before_method == "mc"
    assert preview.deltas[0].after_method == "emt"
