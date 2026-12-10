from __future__ import annotations

from oabm.electrical.policy_layers import PolicyRuleSpec, merge_policy_layers


def test_policy_layers_apply_stricter_overrides_and_block_code_weakening():
    baseline = [
        PolicyRuleSpec("max_branch_voltage_drop_pct", 3.0, locked_code_floor=True, floor_direction="max", description="Max branch voltage drop"),
        PolicyRuleSpec("min_working_clearance_in", 36.0, locked_code_floor=True, floor_direction="min", description="NEC 110.26 depth"),
        PolicyRuleSpec("default_commercial_wiring", "MC", locked_code_floor=False, description="Default commercial branch method"),
    ]
    company = {
        "max_branch_voltage_drop_pct": 2.5,  # stricter than 3.0 -> allowed
        "default_commercial_wiring": "EMT",
    }
    job = {
        "min_working_clearance_in": 24.0,  # weaker than 36.0 -> rejected!
        "job_require_compression_fittings": True,
    }
    eff = merge_policy_layers(baseline, company, job)
    assert eff.rules["max_branch_voltage_drop_pct"].value == 2.5
    assert eff.rules["max_branch_voltage_drop_pct"].active_layer == "company_standard"
    assert eff.rules["default_commercial_wiring"].value == "EMT"
    assert eff.rules["min_working_clearance_in"].value == 36.0
    assert eff.rules["min_working_clearance_in"].active_layer == "code_baseline"
    assert eff.rules["job_require_compression_fittings"].value is True
    assert len(eff.rejected_overrides) == 1
    assert eff.rejected_overrides[0].rule_key == "min_working_clearance_in"
    payload = eff.to_dict()
    assert len(payload["rejected_overrides"]) == 1
