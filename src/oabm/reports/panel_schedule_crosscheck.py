"""Compare separately supplied panel-schedule facts with canonical circuits."""
from __future__ import annotations

from collections import defaultdict
from fractions import Fraction
import hashlib
import json
import math
import re

from oabm.model import BuildingModel, ContractError
from oabm.reports.panel_schedules import generate_panel_schedule_report
from oabm.reports.physical_routes import _snapshot
from oabm.reports.source_coverage_cli import _source_hash
from oabm.routing.physical_capture import CANDIDATE_BYTES, capture
from oabm.routing.physical_verify_types import VerificationStop

VERSION = "panel-source-crosscheck-v1"
FACTS = ("poles", "phase", "voltage_v", "load_va")
NUMERIC_FACTS = ("voltage_v", "load_va")
LIMITATIONS = (
    "The schedule inventory and panel identity are supplied by the caller; their completeness and independence are not verified.",
    "The source is hashed, not parsed; the digest identifies bytes read, not later path contents.",
    "Circuit labels and phase labels are opaque exact strings, not inferred slot positions or normalized circuit membership.",
    "This compares supplied facts only; it does not authenticate evidence, calculate demand, size conductors or approve electrical design.",
    "Only one explicitly selected canonical panel is compared; other panels and unsupported circuit owners are outside this report.",
)


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _hash(value):
    return hashlib.sha256(_json(value).encode("utf-8")).hexdigest()


def _capture(value, label):
    try:
        return capture(value, byte_limit=CANDIDATE_BYTES)
    except VerificationStop as exc:
        raise ContractError(f"invalid or oversized {label}") from exc


def _text(value, label, *, nullable=False):
    if nullable and value is None:
        return None
    if type(value) is not str or not value.strip():
        raise ContractError(f"{label} must be nonempty text or explicit null where supported")
    return value


def _number(value, label, *, positive=False, nullable=False):
    if nullable and value is None:
        return None
    try:
        valid = (type(value) in (int, float) and math.isfinite(value)
                 and (value > 0 if positive else value >= 0))
    except OverflowError:
        valid = False
    if not valid:
        raise ContractError(f"{label} requires a finite {'positive' if positive else 'nonnegative'} number")
    return value


def _request(value):
    request = _capture(value, "schedule request")
    fields = {"version", "model_sha256", "source_sha256", "panel_id", "rows", "absolute_tolerances"}
    if type(request) is not dict or set(request) != fields or request["version"] != VERSION:
        raise ContractError("invalid panel source crosscheck request")
    for key in ("model_sha256", "source_sha256"):
        if type(request[key]) is not str or re.fullmatch(r"[a-f0-9]{64}", request[key]) is None:
            raise ContractError(f"invalid {key}")
    _text(request["panel_id"], "panel id")
    tolerances = request["absolute_tolerances"]
    if type(tolerances) is not dict or set(tolerances) != set(NUMERIC_FACTS):
        raise ContractError("explicit voltage and connected-VA tolerances are required")
    for field in NUMERIC_FACTS:
        _number(tolerances[field], f"{field} tolerance")
    rows = request["rows"]
    if type(rows) is not list or not rows:
        raise ContractError("a nonempty separately supplied schedule inventory is required")
    ids = set()
    for row in rows:
        if type(row) is not dict or set(row) != {"source_item_id", "page", "circuit_number", *FACTS}:
            raise ContractError("invalid source schedule row fields")
        identity = _text(row["source_item_id"], "source item id")
        if identity in ids:
            raise ContractError("duplicate source schedule item")
        ids.add(identity)
        if row["page"] is not None and (type(row["page"]) is not int or row["page"] < 1):
            raise ContractError("source page must be positive integer or null")
        _text(row["circuit_number"], "source circuit label", nullable=True)
        _text(row["phase"], "source phase", nullable=True)
        if row["poles"] is not None and (type(row["poles"]) is not int or row["poles"] < 1):
            raise ContractError("source poles must be positive integer or null")
        _number(row["voltage_v"], "source voltage", positive=True, nullable=True)
        _number(row["load_va"], "source connected VA", nullable=True)
    rows.sort(key=lambda row: row["source_item_id"])
    return request


def _label(value):
    # Model facts can carry a blank legacy label; blank is unknown, not a slot.
    return value if isinstance(value, str) and value.strip() else None


def _model_row(row):
    entity = row.circuit.entity
    return {
        "circuit_id": row.circuit.id,
        "source_port_id": row.source_port.id,
        "circuit_number": entity["circuit_number"],
        **{field: entity[field] for field in FACTS},
        "confidence": entity["confidence"],
        "provenance": entity["provenance"],
    }


def _comparison(field, source, model, tolerances):
    if field == "phase":
        model = _label(model)
    if source is None:
        status = "both_unknown" if model is None else "source_unknown"
    elif model is None:
        status = "model_unknown"
    elif field in NUMERIC_FACTS:
        # Compare decimal spellings of the admitted values, without float
        # cancellation or an implicit engineering tolerance.
        distance = abs(Fraction(str(source)) - Fraction(str(model)))
        status = "match" if distance <= Fraction(str(tolerances[field])) else "mismatch"
    else:
        status = "match" if source == model else "mismatch"
    return {"field": field, "source": source, "model": model, "status": status}


def crosscheck_panel_schedule(
    model: BuildingModel, *, source_path, request, strict=False
) -> dict:
    """Report unmatched, ambiguous, missing and mismatched listed facts.

    This never changes a circuit, allocates a slot or recognizes a schedule.
    Strict mode requires a one-to-one exact label match and all listed facts
    to match the explicit tolerances. It is not a permit or completeness gate.
    """
    if type(strict) is not bool:
        raise ContractError("strict must be boolean")
    request = _request(request)
    model, _ = _snapshot(model)
    facts = generate_panel_schedule_report(model)
    if facts.source_model_fingerprint != request["model_sha256"]:
        raise ContractError("stale panel crosscheck model binding")
    try:
        source_sha256 = _source_hash(source_path)
    except (OSError, ValueError, TypeError) as exc:
        raise ContractError("invalid or inaccessible schedule source") from exc
    if source_sha256 != request["source_sha256"]:
        raise ContractError("schedule source bytes differ from request")
    selected = next((group for group in facts.panels if group.panel.id == request["panel_id"]), None)
    if selected is None:
        raise ContractError("requested canonical panel is missing or not a panelboard")

    model_rows = [_model_row(row) for row in selected.circuits]
    source_by_label, model_by_label = defaultdict(list), defaultdict(list)
    for row in request["rows"]:
        if row["circuit_number"] is not None:
            source_by_label[row["circuit_number"]].append(row)
    for row in model_rows:
        label = _label(row["circuit_number"])
        if label is not None:
            model_by_label[label].append(row)
    ambiguous = sorted(
        label for label in set(source_by_label) | set(model_by_label)
        if len(source_by_label[label]) > 1 or len(model_by_label[label]) > 1
    )
    ambiguous_set = set(ambiguous)
    ambiguous_labels = [{
        "circuit_number": label,
        "source_item_ids": sorted(row["source_item_id"] for row in source_by_label[label]),
        "model_circuit_ids": sorted(row["circuit_id"] for row in model_by_label[label]),
    } for label in ambiguous]

    matched_ids = set()
    source_rows = []
    for row in request["rows"]:
        label = row["circuit_number"]
        target = None
        comparisons = []
        if label is None:
            status = "source_label_unknown"
        elif label in ambiguous_set:
            status = "ambiguous_label"
        elif not model_by_label[label]:
            status = "source_only"
        else:
            target = model_by_label[label][0]
            matched_ids.add(target["circuit_id"])
            comparisons = [_comparison(field, row[field], target[field], request["absolute_tolerances"])
                           for field in FACTS]
            statuses = {item["status"] for item in comparisons}
            status = ("mismatch" if "mismatch" in statuses else
                      "match" if statuses == {"match"} else "unknown_facts")
        source_rows.append({
            "source": row,
            "model": target,
            "status": status,
            "comparisons": comparisons,
        })
    unmatched = []
    for row in model_rows:
        if row["circuit_id"] in matched_ids:
            continue
        label = _label(row["circuit_number"])
        unmatched.append({
            "model": row,
            "status": ("model_label_unknown" if label is None else
                       "ambiguous_label" if label in ambiguous_set else "model_only"),
        })
    complete = not unmatched and all(row["status"] == "match" for row in source_rows)
    if strict and not complete:
        raise ContractError("unresolved, mismatched or unmatched schedule facts")

    return _capture({
        "version": VERSION,
        "model_sha256": facts.source_model_fingerprint,
        "source_sha256": source_sha256,
        "request_sha256": _hash(request),
        "panel_id": selected.panel.id,
        "strict": strict,
        "absolute_tolerances": request["absolute_tolerances"],
        "source_rows": source_rows,
        "unmatched_model_rows": unmatched,
        "ambiguous_labels": ambiguous_labels,
        "all_listed_facts_match": complete,
        "source_completeness_verified": False,
        "panel_identity_verified": False,
        "code_verification_performed": False,
        "applied_to_model": False,
        "limitations": list(LIMITATIONS),
    }, "panel crosscheck report")


def validate_panel_schedule_crosscheck(model, *, source_path, request, report):
    """Recompute the report against the supplied model, inventory and source."""
    actual = _capture(report, "panel crosscheck report")
    if type(actual) is not dict or type(actual.get("strict")) is not bool:
        raise ContractError("invalid panel crosscheck report")
    expected = crosscheck_panel_schedule(
        model, source_path=source_path, request=request, strict=actual["strict"]
    )
    if _json(actual) != _json(expected):
        raise ContractError("panel crosscheck report does not match current inputs")
    return expected
