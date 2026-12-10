"""Plain-English rule sentences and route decision explanations (#229).

Turns structured :class:`RacewayPolicyRule` and :class:`RacewayPolicy` objects
into deterministic plain-English sentences with structured fill-in slots for UI
editing, and explains why any wiring product is allowed or blocked for a given
route type by naming the exact baseline, company, or job rules involved.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from oabm.electrical.policy import (
    LAYERS,
    RacewayPolicy,
    RacewayPolicyRule,
    _product_key,
    _reference_key,
    compile_raceway_policy,
)
from oabm.model import CatalogProduct, ContractError, RuleReference
from oabm.model.raceway import wiring_method_for_route_type

POLICY_SENTENCE_VERSION = "raceway-policy-sentence-v1"

LAYER_LABELS = {
    "baseline": "Code baseline",
    "company": "Company standard",
    "job": "Job override",
}


def _product_label(
    product: CatalogProduct,
    product_labels: Mapping[CatalogProduct, str] | None,
) -> str:
    if product_labels is not None and product in product_labels:
        label = product_labels[product]
        if not isinstance(label, str) or not label.strip():
            raise ContractError("product_labels values must be non-empty text")
        return label.strip()
    return f"{product.catalog_id}:{product.product_id}"


def _format_ref(ref: RuleReference) -> dict[str, str]:
    return {
        "authority": ref.authority,
        "rule_id": ref.rule_id,
        "revision": ref.revision,
    }


def _join_list(items: list[str]) -> str:
    if not items:
        return ""
    if len(items) == 1:
        return items[0]
    if len(items) == 2:
        return f"{items[0]} or {items[1]}"
    return ", ".join(items[:-1]) + f", or {items[-1]}"


def render_policy_rule_sentence(
    rule: RacewayPolicyRule,
    *,
    product_labels: Mapping[CatalogProduct, str] | None = None,
) -> dict[str, Any]:
    """Render one ``RacewayPolicyRule`` as a plain-English sentence and UI slots."""
    if not isinstance(rule, RacewayPolicyRule):
        raise ContractError("rule must be a RacewayPolicyRule")
    if product_labels is not None and not isinstance(product_labels, Mapping):
        raise ContractError("product_labels must be a mapping when provided")

    layer_label = LAYER_LABELS[rule.layer]
    wiring_method = wiring_method_for_route_type(rule.route_type)
    sorted_products = tuple(sorted(rule.permitted_products, key=_product_key))
    labels = [_product_label(p, product_labels) for p in sorted_products]

    if labels:
        action = f"permit {_join_list(labels)}"
    else:
        action = "prohibit all listed products"

    prefix = "" if rule.enabled else "[Disabled] "
    sentence = (
        f"{prefix}{layer_label} ({rule.reference.authority} {rule.reference.rule_id}): "
        f"For {rule.route_type} runs, {action}."
    )

    slots = [
        {"kind": "layer", "value": rule.layer, "label": layer_label},
        {"kind": "route_type", "value": rule.route_type, "label": rule.route_type},
        {
            "kind": "permitted_products",
            "values": [
                {
                    "catalog_id": p.catalog_id,
                    "catalog_revision": p.catalog_revision,
                    "product_id": p.product_id,
                    "label": lbl,
                }
                for p, lbl in zip(sorted_products, labels)
            ],
        },
        {"kind": "enabled", "value": rule.enabled, "label": "Active" if rule.enabled else "Disabled"},
    ]

    return {
        "version": POLICY_SENTENCE_VERSION,
        "layer": rule.layer,
        "layer_label": layer_label,
        "enabled": rule.enabled,
        "route_type": rule.route_type,
        "wiring_method": wiring_method,
        "reference": _format_ref(rule.reference),
        "actor_id": rule.actor_id,
        "explanation": rule.explanation,
        "sentence": sentence,
        "slots": slots,
    }


def explain_route_policy(
    policy: RacewayPolicy,
    *,
    route_type: str,
    product: CatalogProduct | None = None,
    product_labels: Mapping[CatalogProduct, str] | None = None,
) -> dict[str, Any]:
    """Explain the effective policy for ``route_type`` (and optionally one ``product``)."""
    if not isinstance(policy, RacewayPolicy):
        raise ContractError("policy must be a RacewayPolicy")
    if product is not None and not isinstance(product, CatalogProduct):
        raise ContractError("product must be a CatalogProduct or None")
    if product_labels is not None and not isinstance(product_labels, Mapping):
        raise ContractError("product_labels must be a mapping when provided")

    compilation = compile_raceway_policy(policy, route_types=(route_type,))
    evaluation = compilation.evaluations[0]
    wiring_method = wiring_method_for_route_type(route_type)

    layer_order = {name: idx for idx, name in enumerate(LAYERS)}
    active_rules = sorted(
        (r for r in compilation.source_rules if r.route_type == route_type and r.enabled),
        key=lambda r: (layer_order[r.layer], _reference_key(r.reference)),
    )
    disabled_rules = sorted(
        (r for r in compilation.source_rules if r.route_type == route_type and not r.enabled),
        key=lambda r: (layer_order[r.layer], _reference_key(r.reference)),
    )

    driving_rules = [
        render_policy_rule_sentence(rule, product_labels=product_labels)
        for rule in active_rules
    ]
    disabled_rendered = [
        render_policy_rule_sentence(rule, product_labels=product_labels)
        for rule in disabled_rules
    ]

    diagnostics_payload = [
        {
            "code": diag.code,
            "layer": diag.layer,
            "references": [_format_ref(ref) for ref in diag.references],
            "blocked_products": [
                {
                    "product_id": blk.product.product_id,
                    "label": _product_label(blk.product, product_labels),
                    "blocking_references": [_format_ref(ref) for ref in blk.blocking_references],
                }
                for blk in diag.blocked_products
            ],
        }
        for diag in evaluation.diagnostics
    ]

    effective_labels = [
        _product_label(p, product_labels) for p in evaluation.effective_products
    ]

    blocking_rules: list[dict[str, Any]] = []
    allowed: bool | None = None
    if product is not None:
        p_label = _product_label(product, product_labels)
        if evaluation.status != "effective":
            allowed = False
            summary = (
                f"{p_label} cannot be approved for {route_type} runs because the policy "
                f"failed validation ({', '.join(d.code for d in evaluation.diagnostics)})."
            )
        elif product in evaluation.effective_products:
            allowed = True
            rule_names = [
                f"{LAYER_LABELS[r.layer]} ({r.reference.authority} {r.reference.rule_id})"
                for r in active_rules
            ]
            summary = (
                f"{p_label} is allowed for {route_type} runs by {_join_list(rule_names)}."
            )
        else:
            allowed = False
            for rule in active_rules:
                if product not in rule.permitted_products:
                    blocking_rules.append(
                        render_policy_rule_sentence(rule, product_labels=product_labels)
                    )
            blocker_names = [
                f"{b['layer_label']} ({b['reference']['authority']} {b['reference']['rule_id']})"
                for b in blocking_rules
            ]
            summary = (
                f"{p_label} is blocked for {route_type} runs by {_join_list(blocker_names)}."
                if blocker_names
                else f"{p_label} is not permitted for {route_type} runs."
            )
    else:
        if evaluation.status != "effective":
            summary = (
                f"Policy for {route_type} runs failed validation "
                f"({', '.join(d.code for d in evaluation.diagnostics)})."
            )
        elif effective_labels:
            summary = (
                f"For {route_type} runs, effective permitted products are "
                f"{_join_list(effective_labels)}."
            )
        else:
            summary = f"For {route_type} runs, no products are currently permitted."

    return {
        "version": POLICY_SENTENCE_VERSION,
        "policy_id": policy.policy_id,
        "route_type": route_type,
        "wiring_method": wiring_method,
        "status": evaluation.status,
        "allowed": allowed,
        "effective_products": [
            {
                "catalog_id": p.catalog_id,
                "catalog_revision": p.catalog_revision,
                "product_id": p.product_id,
                "label": lbl,
            }
            for p, lbl in zip(evaluation.effective_products, effective_labels)
        ],
        "driving_rules": driving_rules,
        "blocking_rules": blocking_rules,
        "disabled_rules": disabled_rendered,
        "diagnostics": diagnostics_payload,
        "summary": summary,
    }
