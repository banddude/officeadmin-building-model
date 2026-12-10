"""Tests for plain-English policy rule sentences and route explanations (#229)."""
from __future__ import annotations

import pytest

from oabm.electrical.policy import POLICY_VERSION, RacewayPolicy, RacewayPolicyRule
from oabm.electrical.policy_sentences import (
    POLICY_SENTENCE_VERSION,
    explain_route_policy,
    render_policy_rule_sentence,
)
from oabm.model import CatalogProduct, ContractError, Provenance, RuleReference

EMT_34 = CatalogProduct(catalog_id="cat:trade", catalog_revision="1", product_id="emt-3-4")
EMT_12 = CatalogProduct(catalog_id="cat:trade", catalog_revision="1", product_id="emt-1-2")
PVC_80 = CatalogProduct(catalog_id="cat:trade", catalog_revision="1", product_id="pvc-sch80")

LABELS = {
    EMT_34: '3/4" EMT',
    EMT_12: '1/2" EMT',
    PVC_80: 'PVC Schedule 80',
}


def _prov(source_id: str) -> tuple[Provenance, ...]:
    return (
        Provenance(
            source_kind="spec",
            source_id=source_id,
            method="owner-rule",
            confidence=1.0,
            derivation="observed",
        ),
    )


def _policy(*rules: RacewayPolicyRule) -> RacewayPolicy:
    return RacewayPolicy(
        policy_id="policy:demo",
        version=POLICY_VERSION,
        catalog_products=(EMT_34, EMT_12, PVC_80),
        rules=tuple(rules),
    )


def test_render_policy_rule_sentence_active_disabled_and_prohibition() -> None:
    company_rule = RacewayPolicyRule(
        reference=RuleReference(authority="COMPANY", rule_id="rule:co-emt", revision="1"),
        layer="company",
        enabled=True,
        explanation="Commercial home runs use 3/4 inch EMT minimum.",
        actor_id="user:owner",
        route_type="emt",
        permitted_products=(EMT_34,),
        provenance=_prov("spec:co"),
    )
    rendered = render_policy_rule_sentence(company_rule, product_labels=LABELS)
    assert rendered["version"] == POLICY_SENTENCE_VERSION
    assert rendered["layer_label"] == "Company standard"
    assert rendered["sentence"] == (
        'Company standard (COMPANY rule:co-emt): For emt runs, permit 3/4" EMT.'
    )
    assert [slot["kind"] for slot in rendered["slots"]] == [
        "layer",
        "route_type",
        "permitted_products",
        "enabled",
    ]

    disabled_rule = RacewayPolicyRule(
        reference=RuleReference(authority="JOB", rule_id="rule:job-ban", revision="1"),
        layer="job",
        enabled=False,
        explanation="Temporarily turned off.",
        actor_id="user:pm",
        route_type="emt",
        permitted_products=(),
        provenance=_prov("spec:job"),
    )
    disabled_rendered = render_policy_rule_sentence(disabled_rule, product_labels=LABELS)
    assert disabled_rendered["sentence"].startswith("[Disabled] Job override")
    assert "prohibit all listed products" in disabled_rendered["sentence"]


def test_explain_route_policy_allowed_blocked_and_widening_failure() -> None:
    baseline = RacewayPolicyRule(
        reference=RuleReference(authority="NEC", rule_id="rule:nec-358", revision="2023"),
        layer="baseline",
        enabled=True,
        explanation="NEC allows EMT and PVC for emt runs.",
        actor_id="system:code",
        route_type="emt",
        permitted_products=(EMT_34, EMT_12, PVC_80),
        provenance=_prov("nec:2023"),
    )
    company = RacewayPolicyRule(
        reference=RuleReference(authority="COMPANY", rule_id="rule:co-min-34", revision="1"),
        layer="company",
        enabled=True,
        explanation="We standardize on 3/4 inch EMT.",
        actor_id="user:owner",
        route_type="emt",
        permitted_products=(EMT_34,),
        provenance=_prov("spec:co"),
    )
    policy = _policy(baseline, company)

    allowed = explain_route_policy(
        policy, route_type="emt", product=EMT_34, product_labels=LABELS
    )
    assert allowed["status"] == "effective"
    assert allowed["allowed"] is True
    assert allowed["blocking_rules"] == []
    assert len(allowed["driving_rules"]) == 2
    assert '3/4" EMT is allowed for emt runs' in allowed["summary"]

    blocked = explain_route_policy(
        policy, route_type="emt", product=EMT_12, product_labels=LABELS
    )
    assert blocked["status"] == "effective"
    assert blocked["allowed"] is False
    assert len(blocked["blocking_rules"]) == 1
    assert blocked["blocking_rules"][0]["reference"]["rule_id"] == "rule:co-min-34"
    assert "blocked for emt runs by Company standard" in blocked["summary"]

    widening_job = RacewayPolicyRule(
        reference=RuleReference(authority="JOB", rule_id="rule:job-widen", revision="1"),
        layer="job",
        enabled=True,
        explanation="Attempt to allow 1/2 inch EMT below company standard.",
        actor_id="user:pm",
        route_type="emt",
        permitted_products=(EMT_34, EMT_12),
        provenance=_prov("spec:job"),
    )
    invalid_policy = _policy(baseline, company, widening_job)
    failed = explain_route_policy(
        invalid_policy, route_type="emt", product=EMT_12, product_labels=LABELS
    )
    assert failed["status"] != "effective"
    assert failed["allowed"] is False
    assert any(d["code"] == "permission_widening" for d in failed["diagnostics"])
    assert "failed validation" in failed["summary"]


def test_invalid_inputs_fail_closed() -> None:
    with pytest.raises(ContractError):
        render_policy_rule_sentence("not-a-rule")  # type: ignore[arg-type]
    with pytest.raises(ContractError):
        explain_route_policy("not-a-policy", route_type="emt")  # type: ignore[arg-type]
