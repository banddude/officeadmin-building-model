"""Explicit net-quantity pricing of comparable canonical revision snapshots."""
from __future__ import annotations

from fractions import Fraction
import hashlib
import json
import math
import re

from oabm.model import BuildingModel, ContractError
from oabm.qa.revision_diff import build_revision_diff
from oabm.reports.physical_routes import _snapshot
from oabm.routing.physical_capture import CANDIDATE_BYTES, Capture, capture
from oabm.routing.physical_verify_types import VerificationStop

VERSION = "revision-net-pricing-v1"
MAX_CENTS = 2**63 - 1
LIMITATIONS = (
    "Net measured quantity deltas only; this is not a complete change order.",
    "Equal-quantity replacements, relocations, labor, demolition, tax, markup and other scope are not priced automatically.",
    "Alternative measurement bases, bid scope, credits and externally supplied rates require independent review.",
    "Explicit exclusions are caller decisions, not a finding that omitted scope costs nothing.",
    "Model/source authenticity, rate authenticity, engineering and code compliance are not verified.",
)


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(value):
    return hashlib.sha256(_json(value).encode("utf-8")).hexdigest()


def _hash_text(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _bounded(value, label):
    try:
        return capture(value, byte_limit=CANDIDATE_BYTES)
    except VerificationStop as exc:
        raise ContractError(f"invalid or oversized {label}") from exc


def _text(value, label):
    if type(value) is not str or not value.strip():
        raise ContractError(f"{label} must be nonempty text")
    return value


def _money(value, label):
    if type(value) is not int or not 0 <= value <= MAX_CENTS:
        raise ContractError(f"{label} must be nonnegative integer cents")
    return value


def _amount(quantity, unit_cents):
    """Round signed line amount once, half away from zero, using exact rationals."""
    exact = quantity * _money(unit_cents, "unit price")
    magnitude = abs(exact)
    rounded = (2 * magnitude.numerator + magnitude.denominator) // (2 * magnitude.denominator)
    if rounded > MAX_CENTS:
        raise ContractError("line amount exceeds supported cents range")
    return -rounded if exact < 0 else rounded


def _signed_quantity(delta):
    if delta.status == "added":
        number = delta.after
    elif delta.status == "removed":
        number = -delta.before
    elif delta.status == "changed":
        number = delta.delta
    else:
        raise ContractError("unsupported quantity delta status")
    if type(number) not in (int, float) or not math.isfinite(number) or number == 0:
        raise ContractError("quantity delta must be finite and nonzero")
    return Fraction(str(number))


def _prepared(before, after):
    left, left_json = _snapshot(before)
    right, right_json = _snapshot(after)
    diff = build_revision_diff(left, right)
    budget = Capture(CANDIDATE_BYTES)
    rows = []
    seen = set()
    for delta in diff.quantity_deltas:
        if delta.delta_id in seen:
            raise ContractError("ambiguous revision quantity identity")
        seen.add(delta.delta_id)
        basis = delta.to_dict()
        signed = _signed_quantity(delta)
        row = {
            "delta": basis,
            "delta_sha256": _digest(basis),
            "signed_quantity": str(signed),
            "direction": "addition" if signed > 0 else "deduction",
        }
        try:
            budget.copy(row)
        except VerificationStop as exc:
            raise ContractError("revision pricing inventory exceeds output budget") from exc
        rows.append(row)
    document = diff.to_dict()
    binding = {
        "before_model_sha256": _hash_text(left_json),
        "after_model_sha256": _hash_text(right_json),
        "revision_diff_sha256": _digest(document),
    }
    # Even when every net delta is priced, changes such as moved devices can
    # require work. Keep their identities, rather than calling a zero total complete.
    changes = [{"change_id": entry.change_id, "entity_id": entry.entity_id,
                "collection": entry.collection, "change": entry.change,
                "change_classes": list(entry.change_classes)} for entry in diff.changes]
    return _bounded({"version": VERSION, "binding": binding, "quantity_deltas": rows,
                     "object_changes": changes}, "revision pricing inventory")


def prepare_revision_pricing(before: BuildingModel, after: BuildingModel) -> dict:
    """Inventory exact net deltas for independent selection and external pricing."""
    return _prepared(before, after)


def price_revision_net_quantities(before, after, *, request, strict=False):
    """Evaluate explicit price/exclusion decisions; never create a change order.

    A decision is bound to the exact delta as well as both model snapshots.
    Missing rows remain unresolved. An explicit exclusion is never called free.
    """
    if type(strict) is not bool:
        raise ContractError("strict must be boolean")
    request = _bounded(request, "revision pricing request")
    if type(request) is not dict or set(request) != {"version", "binding", "currency", "entries"}:
        raise ContractError("invalid revision pricing request fields")
    if request["version"] != VERSION:
        raise ContractError("unsupported revision pricing request version")
    currency = request["currency"]
    if type(currency) is not str or re.fullmatch(r"[A-Z]{3}", currency) is None:
        raise ContractError("currency must be an explicit three-letter uppercase code")
    if type(request["entries"]) is not list:
        raise ContractError("pricing entries must be a list")

    prepared = _prepared(before, after)
    if _json(request["binding"]) != _json(prepared["binding"]):
        raise ContractError("stale revision pricing snapshot binding")
    inventory = {row["delta"]["delta_id"]: row for row in prepared["quantity_deltas"]}
    decisions = {}
    common = {"delta_id", "delta_sha256", "disposition"}
    for entry in request["entries"]:
        if type(entry) is not dict or not common.issubset(entry):
            raise ContractError("invalid pricing decision fields")
        identity = _text(entry["delta_id"], "delta id")
        if identity not in inventory or identity in decisions:
            raise ContractError("unknown or duplicate revision pricing identity")
        basis = inventory[identity]
        if entry["delta_sha256"] != basis["delta_sha256"]:
            raise ContractError("stale revision pricing delta binding")
        if entry["disposition"] == "price":
            if set(entry) != common | {"unit", "direction", "unit_price_cents", "rate_reference", "rate_revision"}:
                raise ContractError("invalid price decision fields")
            if entry["unit"] != basis["delta"]["unit"] or entry["direction"] != basis["direction"]:
                raise ContractError("price decision has conflicting unit or direction")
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

    rows = []
    additions = deductions = 0
    unresolved = []
    for identity, basis in sorted(inventory.items()):
        decision = decisions.get(identity)
        amount = None
        status = "unresolved"
        if decision is None:
            unresolved.append(identity)
        elif decision["disposition"] == "exclude":
            status = "excluded"
        else:
            status = "priced"
            amount = _amount(Fraction(basis["signed_quantity"]), decision["unit_price_cents"])
            if basis["direction"] == "addition":
                additions += amount
            else:
                deductions += -amount
            _money(additions, "addition subtotal")
            _money(deductions, "deduction subtotal")
        rows.append({**basis, "status": status, "decision": decision, "amount_cents": amount})
    if strict and unresolved:
        raise ContractError("unresolved revision quantity pricing decisions")

    report = {
        "version": VERSION,
        "binding": prepared["binding"],
        "currency": currency,
        "strict": strict,
        "rows": rows,
        "object_changes": prepared["object_changes"],
        "unresolved_delta_ids": unresolved,
        "priced_additions_cents": additions,
        "priced_deductions_cents": deductions,
        "priced_net_subtotal_cents": additions - deductions,
        "all_net_deltas_dispositioned": not unresolved,
        "change_order_complete": False,
        "limitations": list(LIMITATIONS),
    }
    return _bounded(report, "revision pricing report")


def validate_revision_net_pricing(before, after, *, request, report):
    """Recompute every binding, decision and cent amount from current inputs."""
    actual = _bounded(report, "revision pricing report")
    if type(actual) is not dict or type(actual.get("strict")) is not bool:
        raise ContractError("invalid revision pricing report")
    expected = price_revision_net_quantities(before, after, request=request, strict=actual["strict"])
    if _json(actual) != _json(expected):
        raise ContractError("revision pricing report does not match current inputs")
    return expected
