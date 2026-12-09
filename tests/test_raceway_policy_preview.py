"""Policy edit previews use actual compiled rules and actual model selections."""
from copy import deepcopy
from dataclasses import replace

import pytest

from oabm.electrical import (
    RacewayCatalogEntry, RacewayIntent, compile_raceway_policy, select_raceways,
)
from oabm.electrical.policy_preview import (
    preview_raceway_policy_edit, validate_raceway_policy_preview,
)
from oabm.model import BuildingModel, ContractError, Provenance, upgrade_to_v1_2
from test_layered_raceway_policy import PRODUCTS, policy, record, imported_route


def revise(rule, **changes):
    return replace(rule, reference=replace(rule.reference, revision="2"), **changes)


def preview(model, before, after):
    return preview_raceway_policy_edit(model, current=before, proposed=after)


def test_rule_change_preview_tracks_actual_selected_route(imported_route):
    a, b, c = PRODUCTS
    baseline = record("rule:baseline", "baseline", PRODUCTS)
    company = record("rule:company", "company", (a, b))
    current = policy(baseline, company)
    proposed = policy(baseline, revise(company, permitted_products=(b,)))
    compiled = compile_raceway_policy(current, route_types=("emt",))
    route = imported_route.routes[0]
    basis = next(rule.reference for rule in compiled.rules if rule.product == a)
    catalog = RacewayCatalogEntry(
        product=a, route_type="emt", wiring_method="raceway",
        designation_kind="trade_size", designation="Synthetic A",
        nominal_diameter_m=route.nominal_diameter_m,
        provenance=(Provenance(source_kind="synthetic", source_id="catalog:fixture", derivation="user"),),
    )
    model = select_raceways(
        upgrade_to_v1_2(imported_route),
        intents=(RacewayIntent(intent_id="intent:fixture", route_id=route.id,
                               actor_id="tester", product=a, basis=basis),),
        catalog=(catalog,), rules=compiled.rules,
    )
    before = model.to_json()
    assert len(model.raceway_selections) == 1
    report = preview(model, current, proposed)
    [row] = report["routes"]
    assert row["route_id"] == route.id
    assert row["before"]["status"] == "permitted"
    assert row["after"]["status"] == "blocked"
    assert row["needs_review"] and row["affected_by_edit"]
    assert row["basis_matches_proposed"] is None
    assert report["rule_changes"][0]["after"]["reference"]["revision"] == "2"
    assert report["unresolved_proposed_route_types"] == []
    assert report["applied_to_model"] is report["code_verification_performed"] is False
    assert model.to_json() == before
    assert validate_raceway_policy_preview(
        model, current=current, proposed=proposed, report=report
    ) == report
    bad = deepcopy(report)
    bad["routes"][0]["after"]["status"] = "permitted"
    with pytest.raises(ContractError, match="does not match"):
        validate_raceway_policy_preview(model, current=current, proposed=proposed, report=bad)


def test_permitted_product_without_matching_compiled_basis_requires_review(imported_route):
    a, b, c = PRODUCTS
    baseline = record("rule:baseline", "baseline", PRODUCTS)
    current = policy(baseline)
    compiled = compile_raceway_policy(current, route_types=("emt",))
    route = imported_route.routes[0]
    basis = next(rule.reference for rule in compiled.rules if rule.product == a)
    catalog = RacewayCatalogEntry(
        product=a, route_type="emt", wiring_method="raceway",
        designation_kind="trade_size", designation="Synthetic A",
        nominal_diameter_m=route.nominal_diameter_m,
        provenance=(Provenance(source_kind="synthetic", source_id="catalog:fixture", derivation="user"),),
    )
    model = select_raceways(
        upgrade_to_v1_2(imported_route),
        intents=(RacewayIntent(intent_id="intent:fixture", route_id=route.id,
                               actor_id="tester", product=a, basis=basis),),
        catalog=(catalog,), rules=compiled.rules,
    )
    unchanged = preview(model, current, current)["routes"][0]
    assert unchanged["basis_matches_proposed"] is True and not unchanged["needs_review"]
    proposed = policy(baseline, record("rule:company", "company", (a, b)))
    changed = preview(model, current, proposed)["routes"][0]
    assert changed["after"]["status"] == "permitted"
    assert changed["basis_matches_proposed"] is False and changed["needs_review"]


def test_no_current_routes_does_not_hide_widening():
    a, b, c = PRODUCTS
    model = BuildingModel(model_id="model:empty")
    baseline = record("rule:baseline", "baseline", (a, b))
    proposed = policy(baseline, record("rule:company", "company", (a, c)))
    report = preview(model, policy(baseline), proposed)
    assert report["routes"] == []
    assert report["unresolved_proposed_route_types"] == ["emt"]
    [diagnostic] = report["route_type_evaluations"][0]["after"]["diagnostics"]
    assert diagnostic["code"] == "permission_widening"
    assert diagnostic["blocked_products"][0]["product"]["product_id"] == c.product_id
    assert diagnostic["blocked_products"][0]["blocking_references"][0]["rule_id"] == "rule:baseline"


@pytest.mark.parametrize("edit", ["remove", "replace", "add", "relayer", "catalog"])
def test_baseline_cannot_be_changed_even_when_proposed_compilation_would_be_valid(edit):
    a, b, c = PRODUCTS
    baseline = record("rule:baseline", "baseline", (a, b))
    current = policy(baseline)
    if edit == "remove":
        proposed = policy()
    elif edit == "replace":
        proposed = policy(revise(baseline, permitted_products=PRODUCTS))
    elif edit == "add":
        proposed = policy(baseline, record("rule:other", "baseline", (a,)))
    elif edit == "relayer":
        proposed = policy(revise(baseline, layer="company"))
    else:
        proposed = replace(current, catalog_products=(a,b))
    with pytest.raises(ContractError, match="baseline|catalog"):
        preview(BuildingModel(model_id="model:empty"), current, proposed)


def test_changed_rule_requires_revision_and_cannot_change_layer():
    baseline = record("rule:baseline", "baseline", PRODUCTS)
    company = record("rule:company", "company", PRODUCTS)
    model = BuildingModel(model_id="model:empty")
    current = policy(baseline, company)
    with pytest.raises(ContractError, match="new revision"):
        preview(model, current, policy(baseline, replace(company, enabled=False)))
    with pytest.raises(ContractError, match="change layers"):
        preview(model, current, policy(baseline, revise(company, layer="job")))


def test_unselected_routes_are_not_implicitly_approved_and_order_is_stable(imported_route):
    baseline = record("rule:baseline", "baseline", PRODUCTS)
    company = record("rule:company", "company", PRODUCTS[:2])
    before, after = policy(baseline), policy(baseline, company)
    report = preview(imported_route, before, after)
    assert report["routes"][0]["after"]["status"] == "not_selected"
    assert report["routes"][0]["needs_review"]
    assert report == preview(imported_route, before, policy(company, baseline))
    changed_model = replace(imported_route, name="changed")
    with pytest.raises(ContractError, match="does not match"):
        validate_raceway_policy_preview(changed_model, current=before, proposed=after, report=report)
