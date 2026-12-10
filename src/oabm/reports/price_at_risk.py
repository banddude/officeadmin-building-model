"""Explicit takeoff pricing that reports how much rests on unsure items (#241).

A bid must never be sent on hidden guesses. This boundary prices the actual
takeoff lines of one canonical model with caller-supplied unit rates and
reports, beside the priced total, how much of that total rests on lines with
at least one contributing entity on the confidence review list (#273).

- The review threshold, every rate and every exclusion are explicit caller
  input. Nothing is priced from model facts and no default is stored.
- A line is at risk when any entity that contributes to it, or that
  supplies its product or rule basis (a support assembly, its interfaces and
  selection outcome; a fitting selection, its interfaces and outcome; a
  raceway or box selection outcome), is named by a review item, or when the
  line's own confidence or provenance falls below the threshold. The whole
  line counts: the share is never prorated, because a partially unsure line
  is not partially sendable.
- Review items that name no takeoff entity (model-wide quantity warnings, or
  unsure entities that contribute to no priced line) are listed separately so
  they are never hidden behind a zero at-risk amount.
- Unpriced lines stay unresolved and exclusions are never called free, so an
  at-risk amount of zero is only reported alongside its open lines.
- Inventory, request and report are bound to the exact normalized model, the
  review manifest and the takeoff, so a stale request is refused.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from fractions import Fraction
import math
import re
from typing import Any

from oabm.model import BuildingModel, ContractError
from oabm.qa.confidence_review import ReviewConfig, build_confidence_review
from oabm.qa.review_threshold_policy import ResolvedThreshold
from oabm.quantities import extract_quantities
from oabm.reports.physical_routes import _snapshot
from oabm.reports.revision_pricing import (
    _amount, _bounded, _digest, _hash_text, _json, _money, _text,
)

VERSION = "takeoff-price-at-risk-v1"
LIMITATIONS = (
    "Only takeoff lines the canonical takeoff measures are priced; labor, demolition, tax, markup and unmeasured scope are not.",
    "A line is at risk when any contributing entity is on the review list; the whole line amount counts and is never prorated.",
    "The review list detects only the uncertainty the canonical signals carry; a line not at risk is not verified correct.",
    "Explicit exclusions are caller decisions, not a finding that omitted scope costs nothing.",
    "Rates, model/source authenticity, engineering and code compliance are not verified.",
)

_LINE_KEY_FIELDS = (
    "category", "item_type", "unit", "variant", "assembly_key", "group",
    "design_status", "geometry_status", "placement_status", "quantity_derivation",
)
_LINE_LOW_CONFIDENCE = "line_confidence_below_threshold"
_LINE_LOW_PROVENANCE = "line_provenance_below_threshold"
_LINE_MISSING_PROVENANCE = "line_missing_provenance"
_FLAGGED_ENTITY = "review_listed_entity"


def _review_config(config):
    if isinstance(config, ResolvedThreshold):
        return config.config, config.to_dict()
    if isinstance(config, ReviewConfig):
        return config, None
    raise ContractError(
        "price at risk requires an explicit ReviewConfig or ResolvedThreshold"
    )


def _line_quantity(value):
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise ContractError("takeoff line quantity must be finite and nonnegative")
    return Fraction(str(value))


def _supporting_entities(model):
    supporting = {}

    def link(source_id, target_id):
        if source_id is not None and target_id is not None:
            supporting.setdefault(source_id, set()).add(target_id)

    outcomes_by_assembly = {}
    for outcome in model.support_selection_outcomes:
        if outcome.selected_assembly_id is not None:
            outcomes_by_assembly.setdefault(outcome.selected_assembly_id, set()).add(outcome.id)
        else:
            for supported_id in outcome.supported_object_ids:
                link(supported_id, outcome.id)
    assembly_level = {
        assembly.id: assembly.level_id for assembly in model.support_assemblies
    }
    for component in model.support_components:
        linked = supporting.setdefault(component.id, set())
        linked.add(component.assembly_id)
        linked.update(outcomes_by_assembly.get(component.assembly_id, ()))
        link(component.id, component.level_id)
        link(component.id, assembly_level.get(component.assembly_id))
    for interface in model.support_interfaces:
        for component_id in interface.component_ids:
            link(component_id, interface.id)
    interfaces_by_selection = {}
    for interface in model.fitting_interfaces:
        interfaces_by_selection.setdefault(interface.selection_id, set()).add(interface.id)
    for selection in model.fitting_selections:
        linked = supporting.setdefault(selection.fitting_id, set())
        linked.add(selection.id)
        linked.update(interfaces_by_selection.get(selection.id, ()))
    for outcome in model.fitting_selection_outcomes:
        link(outcome.fitting_id, outcome.id)
        if outcome.fitting_id is None:
            link(outcome.route_id, outcome.id)
    for outcome in model.raceway_selection_outcomes:
        link(outcome.selected_selection_id, outcome.id)
        link(outcome.route_id, outcome.id)
    for outcome in model.box_selection_outcomes:
        link(outcome.selected_box_id, outcome.id)
        if outcome.selected_box_id is None:
            for occupant_id in outcome.occupant_ids:
                link(occupant_id, outcome.id)
    for collection in (
        model.electrical_devices,
        model.electrical_equipment,
        model.electrical_boxes,
    ):
        for entity in collection:
            link(entity.id, entity.level_id)
            link(entity.id, entity.host_id)
    for collection in (model.walls, model.spaces, model.slabs, model.ceilings):
        for entity in collection:
            link(entity.id, entity.level_id)
    for opening in model.openings:
        link(opening.id, opening.host_id)
    port_owner = {}
    for port in model.ports:
        port_owner[port.id] = port.owner_id
        link(port.owner_id, port.id)
    circuit_by_id = {circuit.id: circuit for circuit in model.circuits}
    for circuit in model.circuits:
        for route_id in circuit.route_ids:
            link(route_id, circuit.id)
        for port_id in (circuit.source_port_id, *circuit.load_port_ids):
            if port_id is not None:
                link(port_owner.get(port_id), circuit.id)
    for route in model.routes:
        link(route.id, getattr(route, "start_port_id", None))
        link(route.id, getattr(route, "end_port_id", None))
    for conductor in model.conductors:
        if conductor.circuit_id is not None:
            link(conductor.id, conductor.circuit_id)
            circuit = circuit_by_id.get(conductor.circuit_id)
            if circuit is not None:
                link(conductor.id, circuit.source_port_id)
                for port_id in circuit.load_port_ids:
                    link(conductor.id, port_id)
    return supporting


def _line_reasons(basis, threshold, flagged_entities):
    reasons = []
    if flagged_entities:
        reasons.append(_FLAGGED_ENTITY)
    if basis["confidence"] < threshold:
        reasons.append(_LINE_LOW_CONFIDENCE)
    records = basis["provenance"]
    if not records:
        reasons.append(_LINE_MISSING_PROVENANCE)
    elif any(record["confidence"] < threshold for record in records):
        reasons.append(_LINE_LOW_PROVENANCE)
    return reasons


def _prepared(model, config, panel_schedule_crosschecks=None, schedule_count_crosschecks=None, assembly_quantity_crosschecks=None):
    config, threshold_policy = _review_config(config)
    canonical, text = _snapshot(model)
    review_kwargs = {}
    if panel_schedule_crosschecks is not None:
        review_kwargs["panel_schedule_crosschecks"] = panel_schedule_crosschecks
    if schedule_count_crosschecks is not None:
        review_kwargs["schedule_count_crosschecks"] = schedule_count_crosschecks
    if assembly_quantity_crosschecks is not None:
        review_kwargs["assembly_quantity_crosschecks"] = assembly_quantity_crosschecks
    manifest = build_confidence_review(canonical, config, **review_kwargs)
    takeoff = extract_quantities(canonical)

    flagged_direct = {}
    flagged_supporting = {}
    model_wide = []
    for item in manifest.items:
        if not item.entity_ids:
            model_wide.append(item.item_id)
        unmeasured_only = item.reasons == ("quantity_warning_unmeasured_entities",)
        for entity_id in item.entity_ids:
            flagged_direct.setdefault(entity_id, set()).add(item.item_id)
            if not unmeasured_only:
                flagged_supporting.setdefault(entity_id, set()).add(item.item_id)

    supporting = _supporting_entities(canonical)
    threshold = config.confidence_threshold
    budget_rows = []
    seen = set()
    covered = set()
    for item in takeoff.items:
        basis = item.to_dict()
        key = {name: basis.get(name) for name in _LINE_KEY_FIELDS}
        line_id = f"line:{_digest(key)[:32]}"
        if line_id in seen:
            raise ContractError("ambiguous takeoff line identity")
        seen.add(line_id)
        quantity = _line_quantity(item.quantity)
        direct_sources = set(item.source_entity_ids)
        supporting_sources = set()
        for source in direct_sources:
            supporting_sources.update(supporting.get(source, ()))
        supporting_sources.difference_update(direct_sources)
        flagged_entities_set = set()
        review_ids_set = set()
        for entity in direct_sources:
            if entity in flagged_direct:
                flagged_entities_set.add(entity)
                review_ids_set.update(flagged_direct[entity])
        for entity in supporting_sources:
            if entity in flagged_supporting:
                flagged_entities_set.add(entity)
                review_ids_set.update(flagged_supporting[entity])
        flagged_entities = sorted(flagged_entities_set)
        review_ids = sorted(review_ids_set)
        covered.update(review_ids)
        reasons = _line_reasons(basis, threshold, flagged_entities)
        budget_rows.append({
            "line_id": line_id,
            "line": basis,
            "line_sha256": _digest(basis),
            "quantity": str(quantity),
            "at_risk": bool(reasons),
            "risk_reasons": reasons,
            "flagged_entity_ids": flagged_entities,
            "review_item_ids": review_ids,
        })
    budget_rows.sort(key=lambda row: row["line_id"])

    review_document = manifest.to_dict()
    unattached = sorted(
        item.item_id for item in manifest.items
        if item.entity_ids and item.item_id not in covered
    )
    binding = {
        "model_sha256": _hash_text(text),
        "review_manifest_sha256": _digest(review_document),
        "takeoff_sha256": _digest(takeoff.to_dict()),
        "confidence_threshold": config.confidence_threshold,
    }
    if threshold_policy is not None:
        binding["threshold_policy"] = threshold_policy
    return _bounded({
        "version": VERSION,
        "binding": binding,
        "lines": budget_rows,
        "model_wide_review_item_ids": sorted(model_wide),
        "unattached_review_item_ids": unattached,
    }, "price at risk inventory")


def prepare_price_at_risk(
    model: BuildingModel,
    *,
    config: ReviewConfig | ResolvedThreshold,
    panel_schedule_crosschecks: Sequence[Mapping[str, Any]] | None = None,
    schedule_count_crosschecks: Sequence[Mapping[str, Any]] | None = None,
    assembly_quantity_crosschecks: Sequence[Mapping[str, Any]] | None = None,
) -> dict:
    """Inventory takeoff lines with their review exposure for external pricing."""
    return _prepared(
        model,
        config,
        panel_schedule_crosschecks=panel_schedule_crosschecks,
        schedule_count_crosschecks=schedule_count_crosschecks,
        assembly_quantity_crosschecks=assembly_quantity_crosschecks,
    )


def _validated_entries(request, inventory):
    decisions = {}
    common = {"line_id", "line_sha256", "disposition"}
    for entry in request["entries"]:
        if type(entry) is not dict or not common.issubset(entry):
            raise ContractError("invalid pricing decision fields")
        identity = _text(entry["line_id"], "line id")
        if identity not in inventory or identity in decisions:
            raise ContractError("unknown or duplicate takeoff line identity")
        basis = inventory[identity]
        if entry["line_sha256"] != basis["line_sha256"]:
            raise ContractError("stale takeoff line binding")
        if entry["disposition"] == "price":
            if set(entry) != common | {"unit", "unit_price_cents", "rate_reference", "rate_revision"}:
                raise ContractError("invalid price decision fields")
            if entry["unit"] != basis["line"]["unit"]:
                raise ContractError("price decision has a conflicting unit")
            _money(entry["unit_price_cents"], "unit price")
            _text(entry["rate_reference"], "rate reference")
            _text(entry["rate_revision"], "rate revision")
        elif entry["disposition"] == "exclude":
            if set(entry) != common | {"reason"}:
                raise ContractError("invalid exclusion decision fields")
            _text(entry["reason"], "exclusion reason")
        else:
            raise ContractError("unsupported pricing disposition")
        decisions[identity] = entry
    return decisions


def _share(part, whole):
    if whole == 0:
        return None
    exact = Fraction(part, whole)
    return {"numerator": exact.numerator, "denominator": exact.denominator}


def price_takeoff_at_risk(
    model,
    *,
    config,
    request,
    strict=False,
    panel_schedule_crosschecks: Sequence[Mapping[str, Any]] | None = None,
    schedule_count_crosschecks: Sequence[Mapping[str, Any]] | None = None,
    assembly_quantity_crosschecks: Sequence[Mapping[str, Any]] | None = None,
):
    """Price explicit takeoff decisions and report the amount resting on unsure lines.

    Missing lines stay unresolved and strict mode refuses them. The report
    never calls a bid complete or sendable.
    """
    if type(strict) is not bool:
        raise ContractError("strict must be boolean")
    request = _bounded(request, "price at risk request")
    if type(request) is not dict or set(request) != {"version", "binding", "currency", "entries"}:
        raise ContractError("invalid price at risk request fields")
    if request["version"] != VERSION:
        raise ContractError("unsupported price at risk request version")
    currency = request["currency"]
    if type(currency) is not str or re.fullmatch(r"[A-Z]{3}", currency) is None:
        raise ContractError("currency must be an explicit three-letter uppercase code")
    if type(request["entries"]) is not list:
        raise ContractError("pricing entries must be a list")

    prepared = _prepared(
        model,
        config,
        panel_schedule_crosschecks=panel_schedule_crosschecks,
        schedule_count_crosschecks=schedule_count_crosschecks,
        assembly_quantity_crosschecks=assembly_quantity_crosschecks,
    )
    if _json(request["binding"]) != _json(prepared["binding"]):
        raise ContractError("stale price at risk snapshot binding")
    inventory = {row["line_id"]: row for row in prepared["lines"]}
    decisions = _validated_entries(request, inventory)

    rows = []
    total = at_risk = 0
    at_risk_lines = []
    priced_at_risk = []
    unresolved = []
    unresolved_at_risk = []
    excluded_at_risk = []
    for identity, basis in sorted(inventory.items()):
        decision = decisions.get(identity)
        amount = None
        if basis["at_risk"]:
            at_risk_lines.append(identity)
        if decision is None:
            status = "unresolved"
            unresolved.append(identity)
            if basis["at_risk"]:
                unresolved_at_risk.append(identity)
        elif decision["disposition"] == "exclude":
            status = "excluded"
            if basis["at_risk"]:
                excluded_at_risk.append(identity)
        else:
            status = "priced"
            amount = _amount(Fraction(basis["quantity"]), decision["unit_price_cents"])
            total = _money(total + amount, "priced total")
            if basis["at_risk"]:
                priced_at_risk.append(identity)
                at_risk = _money(at_risk + amount, "at-risk subtotal")
        rows.append({**basis, "status": status, "decision": decision, "amount_cents": amount})
    if strict and unresolved:
        raise ContractError("unresolved takeoff line pricing decisions")

    report = {
        "version": VERSION,
        "binding": prepared["binding"],
        "currency": currency,
        "strict": strict,
        "rows": rows,
        "priced_total_cents": total,
        "priced_at_risk_cents": at_risk,
        "priced_not_at_risk_cents": total - at_risk,
        "at_risk_share_of_priced_total": _share(at_risk, total),
        "at_risk_line_ids": at_risk_lines,
        "priced_at_risk_line_ids": priced_at_risk,
        "unresolved_line_ids": unresolved,
        "unresolved_at_risk_line_ids": unresolved_at_risk,
        "excluded_at_risk_line_ids": excluded_at_risk,
        "model_wide_review_item_ids": prepared["model_wide_review_item_ids"],
        "unattached_review_item_ids": prepared["unattached_review_item_ids"],
        "all_lines_dispositioned": not unresolved,
        "bid_complete": False,
        "limitations": list(LIMITATIONS),
    }
    return _bounded(report, "price at risk report")


def validate_price_at_risk(
    model,
    *,
    config,
    request,
    report,
    panel_schedule_crosschecks: Sequence[Mapping[str, Any]] | None = None,
    schedule_count_crosschecks: Sequence[Mapping[str, Any]] | None = None,
    assembly_quantity_crosschecks: Sequence[Mapping[str, Any]] | None = None,
):
    """Recompute every binding, decision and cent amount from current inputs."""
    actual = _bounded(report, "price at risk report")
    if type(actual) is not dict or type(actual.get("strict")) is not bool:
        raise ContractError("invalid price at risk report")
    expected = price_takeoff_at_risk(
        model,
        config=config,
        request=request,
        strict=actual["strict"],
        panel_schedule_crosschecks=panel_schedule_crosschecks,
        schedule_count_crosschecks=schedule_count_crosschecks,
        assembly_quantity_crosschecks=assembly_quantity_crosschecks,
    )
    if _json(actual) != _json(expected):
        raise ContractError("price at risk report does not match current inputs")
    return expected
