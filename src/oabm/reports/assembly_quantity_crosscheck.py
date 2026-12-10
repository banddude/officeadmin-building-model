"""Self-check canonical takeoff quantities against assembly expectations (#241).

Compares extracted takeoff quantities from :func:`oabm.quantities.extract_quantities`
against an explicit caller-supplied assembly quantity table and returns a
model-bound crosscheck document whose disagreements identify exact canonical
source entity IDs (or an empty list when an expected assembly item is absent
from the takeoff).

Fail-closed rules:
- Never edits the canonical model or guesses missing quantities.
- Binds every output to ``model_id`` and ``model_sha256``.
- Distinguishes unit mismatches from quantity mismatches when an item type
  exists in the takeoff under a different unit.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import hashlib
import math
from typing import Any

from oabm.model import BuildingModel, ContractError
from oabm.quantities import extract_quantities

ASSEMBLY_QUANTITY_CROSSCHECK_VERSION = "assembly-quantity-crosscheck-v1"
_ALLOWED_ROW_KEYS = frozenset({
    "item_type",
    "unit",
    "expected_quantity",
    "category",
    "assembly_id",
})


def _model_sha256(model: BuildingModel) -> str:
    return hashlib.sha256(model.to_json(indent=None).encode("utf-8")).hexdigest()


def _nonnegative_number(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        raise ContractError(f"{label} must be a finite nonnegative number")
    return float(value)


def _optional_text(value: Any, label: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ContractError(f"{label} must be non-empty text or null")
    return value.strip()


def crosscheck_assembly_quantities(
    model: BuildingModel,
    *,
    source_id: str,
    expected_quantities: Sequence[Mapping[str, Any]],
    absolute_tolerance: float = 0.0,
    relative_tolerance: float = 0.0,
) -> dict[str, Any]:
    """Compare canonical takeoff quantities against an assembly quantity table.

    Parameters
    ----------
    model:
        Canonical ``BuildingModel`` (read-only).
    source_id:
        Non-empty identifier for the assembly specification or BOM source.
    expected_quantities:
        Non-empty sequence of mappings with required keys ``item_type``,
        ``unit``, and ``expected_quantity``, plus optional ``category`` and
        ``assembly_id``.
    absolute_tolerance:
        Finite nonnegative absolute quantity tolerance (default ``0.0``).
    relative_tolerance:
        Finite nonnegative fractional tolerance relative to
        ``expected_quantity`` (default ``0.0``).
    """
    if not isinstance(model, BuildingModel):
        raise ContractError("assembly quantity crosscheck requires a BuildingModel")
    if not isinstance(source_id, str) or not source_id.strip():
        raise ContractError("assembly quantity crosscheck requires a non-empty source_id")
    abs_tol = _nonnegative_number(absolute_tolerance, "absolute_tolerance")
    rel_tol = _nonnegative_number(relative_tolerance, "relative_tolerance")
    if (
        isinstance(expected_quantities, (str, bytes, Mapping))
        or not isinstance(expected_quantities, Sequence)
        or not expected_quantities
    ):
        raise ContractError("expected_quantities must be a non-empty sequence of mappings")

    normalized_requests: list[dict[str, Any]] = []
    seen_keys: set[tuple[str | None, str | None, str, str]] = set()
    for index, raw in enumerate(expected_quantities):
        if not isinstance(raw, Mapping):
            raise ContractError(f"expected_quantities[{index}] must be a mapping")
        extra = set(raw) - _ALLOWED_ROW_KEYS
        if extra:
            raise ContractError(f"unsupported keys in expected_quantities[{index}]: {sorted(extra)}")
        item_type = raw.get("item_type")
        if not isinstance(item_type, str) or not item_type.strip():
            raise ContractError(f"expected_quantities[{index}].item_type must be non-empty text")
        unit = raw.get("unit")
        if not isinstance(unit, str) or not unit.strip():
            raise ContractError(f"expected_quantities[{index}].unit must be non-empty text")
        expected_qty = _nonnegative_number(
            raw.get("expected_quantity"),
            f"expected_quantities[{index}].expected_quantity",
        )
        category = _optional_text(raw.get("category"), f"expected_quantities[{index}].category")
        assembly_id = _optional_text(raw.get("assembly_id"), f"expected_quantities[{index}].assembly_id")
        dedupe_key = (assembly_id, category, item_type.strip(), unit.strip())
        if dedupe_key in seen_keys:
            raise ContractError(f"duplicate assembly expectation row for {dedupe_key!r}")
        seen_keys.add(dedupe_key)
        normalized_requests.append({
            "assembly_id": assembly_id,
            "category": category,
            "item_type": item_type.strip(),
            "unit": unit.strip(),
            "expected_quantity": expected_qty,
        })

    takeoff = extract_quantities(model)
    source = source_id.strip()

    rows: list[dict[str, Any]] = []
    disagreements: list[dict[str, Any]] = []
    sorted_requests = sorted(
        normalized_requests,
        key=lambda r: (
            r["assembly_id"] or "",
            r["category"] or "",
            r["item_type"],
            r["unit"],
        ),
    )
    for req in sorted_requests:
        item_type = req["item_type"]
        unit = req["unit"]
        category = req["category"]
        assembly_id = req["assembly_id"]
        expected_qty = req["expected_quantity"]

        same_type_items = [
            item
            for item in takeoff.items
            if item.item_type == item_type
            and (category is None or item.category == category)
        ]
        matched_items = [item for item in same_type_items if item.unit == unit]
        other_units = sorted({item.unit for item in same_type_items if item.unit != unit})

        model_qty = math.fsum(float(item.quantity) for item in matched_items)
        entity_ids = sorted({
            eid
            for item in matched_items
            for eid in item.source_entity_ids
        })
        delta = model_qty - expected_qty
        allowed_diff = max(abs_tol, rel_tol * abs(expected_qty))
        within_tolerance = abs(delta) <= allowed_diff and not (not matched_items and other_units)

        row = {
            "assembly_id": assembly_id,
            "category": category,
            "item_type": item_type,
            "unit": unit,
            "expected_quantity": expected_qty,
            "model_quantity": model_qty,
            "delta": delta,
            "entity_ids": entity_ids,
            "within_tolerance": within_tolerance,
        }
        rows.append(row)

        if not within_tolerance:
            prefix = f"assembly {assembly_id} ({source})" if assembly_id else f"assembly ({source})"
            if not matched_items and other_units:
                kind = "unit_mismatch"
                mismatch_entity_ids = sorted({
                    eid
                    for item in same_type_items
                    for eid in item.source_entity_ids
                })
                detail = (
                    f"{prefix}: {item_type} unit mismatch "
                    f"(expected {unit}, takeoff reports {', '.join(other_units)})"
                )
            else:
                kind = "quantity_mismatch"
                mismatch_entity_ids = entity_ids
                detail = (
                    f"{prefix}: {item_type} quantity mismatch "
                    f"(takeoff has {model_qty:g} {unit}, assembly expects {expected_qty:g} {unit}, "
                    f"delta {delta:+g})"
                )
            disagreements.append({
                "kind": kind,
                "assembly_id": assembly_id,
                "category": category,
                "item_type": item_type,
                "unit": unit,
                "expected_quantity": expected_qty,
                "model_quantity": model_qty,
                "delta": delta,
                "entity_ids": mismatch_entity_ids,
                "detail": detail,
            })

    return {
        "version": ASSEMBLY_QUANTITY_CROSSCHECK_VERSION,
        "model_id": model.model_id,
        "model_sha256": _model_sha256(model),
        "source_id": source,
        "absolute_tolerance": abs_tol,
        "relative_tolerance": rel_tol,
        "rows": rows,
        "disagreements": disagreements,
        "exact_match": not disagreements,
    }
