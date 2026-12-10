"""Read-only preview of edits to finite raceway permissions, not code approval."""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict

from oabm.electrical.policy import RacewayPolicy, compile_raceway_policy
from oabm.model import BuildingModel, ContractError
from oabm.model.raceway import wiring_method_for_route_type
from oabm.reports.physical_routes import _snapshot
from oabm.reports.source_coverage import model_fingerprint
from oabm.routing.physical_capture import CANDIDATE_BYTES, Capture, capture
from oabm.routing.physical_verify_types import VerificationStop

VERSION = "raceway-policy-preview-v1"
LIMITATIONS = (
    "The baseline is caller supplied; its electrical-code accuracy is not verified.",
    "This checks finite product permissions, not product fit, sizing, installation or field clearance.",
    "No route, catalog choice, quantity, labor or price is changed or calculated.",
    "The preview is not a policy save, authenticated edit history or engineering approval.",
)


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _sha(value):
    return hashlib.sha256(_json(value).encode("utf-8")).hexdigest()


def _portable(value):
    return json.loads(_json(asdict(value)))


def _capture_policy(policy):
    if type(policy) is not RacewayPolicy:
        raise ContractError("preview requires typed raceway policies")
    # The policy is not a canonical model dataclass. Capture its JSON contract
    # after canonical policy normalization, and bound the resulting payload.
    try:
        document = capture(policy.to_dict(), byte_limit=CANDIDATE_BYTES)
        return RacewayPolicy.from_dict(document), document
    except (VerificationStop, RecursionError, OverflowError, TypeError) as exc:
        raise ContractError("invalid or oversized policy preview input") from exc


def _rule_index(document):
    return {(row["reference"]["authority"], row["reference"]["rule_id"]): row
            for row in document["rules"]}


def _check_edit(before, after):
    for key in ("policy_id", "version", "catalog_products"):
        if before[key] != after[key]:
            raise ContractError("policy identity, version and catalog must remain unchanged")
    old = _rule_index(before)
    new = _rule_index(after)
    old_baseline = {key: row for key, row in old.items() if row["layer"] == "baseline"}
    new_baseline = {key: row for key, row in new.items() if row["layer"] == "baseline"}
    if _json(list(old_baseline.values())) != _json(list(new_baseline.values())):
        raise ContractError("baseline rules are immutable in an edit preview")
    changes = []
    for identity in sorted(set(old) | set(new)):
        prior, proposed = old.get(identity), new.get(identity)
        if _json(prior) == _json(proposed):
            continue
        if prior is not None and proposed is not None:
            if prior["layer"] != proposed["layer"]:
                raise ContractError("an existing rule cannot change layers")
            if prior["reference"]["revision"] == proposed["reference"]["revision"]:
                raise ContractError("changed rule content requires a new revision")
        changes.append({
            "authority": identity[0],
            "rule_id": identity[1],
            "before": prior,
            "after": proposed,
        })
    return changes


def _charge(budget, row):
    try:
        budget.copy(row)
    except VerificationStop as exc:
        raise ContractError("policy preview exceeds output budget") from exc


def _evaluation(evaluation):
    return {
        "status": evaluation.status,
        "effective_products": [_portable(product) for product in evaluation.effective_products],
        "contributing_references": [_portable(ref) for ref in evaluation.contributing_references],
        "diagnostics": [_portable(diagnostic) for diagnostic in evaluation.diagnostics],
        "compiled_references": [
            {"product": _portable(rule.product), "reference": _portable(rule.reference)}
            for rule in evaluation.rules
        ],
    }


def _selection_status(selection, evaluation):
    if evaluation is None or evaluation.status != "effective":
        return {"status": "unresolved_policy", "compiled_reference": None}
    if selection is None:
        return {"status": "not_selected", "compiled_reference": None}
    match = next((rule for rule in evaluation.rules if rule.product == selection.product), None)
    if match is None:
        return {"status": "blocked", "compiled_reference": None}
    return {"status": "permitted", "compiled_reference": _portable(match.reference)}


def preview_raceway_policy_edit(
    model: BuildingModel, *, current: RacewayPolicy, proposed: RacewayPolicy
) -> dict:
    """Compare exact policy revisions without mutating or selecting any product.

    Evaluate all policy predicates, even types with no current route, so an
    invalid widening cannot hide outside the active project inventory.
    """
    model, _ = _snapshot(model)
    current, before_doc = _capture_policy(current)
    proposed, after_doc = _capture_policy(proposed)
    changes = _check_edit(before_doc, after_doc)
    types = {rule.route_type for policy in (current, proposed) for rule in policy.rules}
    unsupported = {route.id for route in model.routes
                   if route.route_type != route.route_type.lower()
                   or wiring_method_for_route_type(route.route_type) is None}
    types.update(route.route_type for route in model.routes if route.id not in unsupported)
    old = {row.route_type: row for row in compile_raceway_policy(current, route_types=sorted(types)).evaluations}
    new = {row.route_type: row for row in compile_raceway_policy(proposed, route_types=sorted(types)).evaluations}
    budget = Capture(CANDIDATE_BYTES)
    evaluations = []
    for route_type in sorted(types):
        before, after = _evaluation(old[route_type]), _evaluation(new[route_type])
        row = {"route_type": route_type, "before": before, "after": after,
               "changed": before != after}
        _charge(budget, row)
        evaluations.append(row)
    selections = {row.route_id: row for row in model.raceway_selections}
    routes = []
    for route in sorted(model.routes, key=lambda row: row.id):
        selection = selections.get(route.id)
        before = _selection_status(selection, old.get(route.route_type))
        after = _selection_status(selection, new.get(route.route_type))
        basis = _portable(selection.basis) if selection is not None else None
        row = {
            "route_id": route.id,
            "route_type": route.route_type,
            "selection_id": selection.id if selection is not None else None,
            "selected_product": _portable(selection.product) if selection is not None else None,
            "selected_basis": basis,
            "before": before,
            "after": after,
            "basis_matches_proposed": (
                basis == after["compiled_reference"]
                if after["status"] == "permitted" else None
            ),
            "affected_by_edit": old.get(route.route_type) != new.get(route.route_type),
            "needs_review": after["status"] != "permitted" or basis != after["compiled_reference"],
        }
        _charge(budget, row)
        routes.append(row)
    report = {
        "version": VERSION,
        "model_sha256": model_fingerprint(model),
        "current_policy_sha256": _sha(before_doc),
        "proposed_policy_sha256": _sha(after_doc),
        "rule_changes": changes,
        "route_type_evaluations": evaluations,
        "routes": routes,
        "unsupported_route_ids": sorted(unsupported),
        "unresolved_proposed_route_types": sorted(key for key, value in new.items()
                                                   if value.status != "effective"),
        "code_verification_performed": False,
        "applied_to_model": False,
        "limitations": list(LIMITATIONS),
    }
    try:
        return capture(report, byte_limit=CANDIDATE_BYTES)
    except VerificationStop as exc:
        raise ContractError("policy preview exceeds output budget") from exc


def validate_raceway_policy_preview(model, *, current, proposed, report):
    """Recompute the preview; supplied report flags never authorize an edit."""
    try:
        actual = capture(report, byte_limit=CANDIDATE_BYTES)
    except VerificationStop as exc:
        raise ContractError("invalid policy preview report") from exc
    expected = preview_raceway_policy_edit(model, current=current, proposed=proposed)
    if _json(actual) != _json(expected):
        raise ContractError("policy preview does not match current model and policy inputs")
    return expected
