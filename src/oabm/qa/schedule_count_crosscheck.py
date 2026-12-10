"""Self-check canonical device/equipment counts against legends and schedules (#241).

Compares canonical device and gear counts from the model against an explicit
caller-supplied schedule or legend count table and returns a
model-bound crosscheck document whose disagreements can be fed directly into
:func:`oabm.qa.build_confidence_review` and :mod:`oabm.reports.price_at_risk`.

Fail-closed rules:
- Never guesses missing counts or edits the model.
- Binds to ``model_id`` and ``model_sha256`` so stale crosschecks are refused.
- Every mismatch names the exact canonical entity IDs of that type (or an empty
  tuple when the model has zero entities for a scheduled type, ensuring it
  surfaces as a model-wide review item instead of being silently hidden).
"""
from __future__ import annotations

from collections.abc import Mapping
import hashlib
from typing import Any

from oabm.model import BuildingModel, ContractError
from oabm.qa.takeoff_comparison import IN_SCOPE, SCOPE_STATUSES

SCHEDULE_COUNT_CROSSCHECK_VERSION = "schedule-count-crosscheck-v1"
ALLOWED_SCHEDULE_KINDS = frozenset({
    "fixture_schedule",
    "equipment_schedule",
    "symbol_legend",
    "device_schedule",
})


def _model_sha256(model: BuildingModel) -> str:
    return hashlib.sha256(model.to_json(indent=None).encode("utf-8")).hexdigest()


def _entity_scope_status(entity: Any) -> str:
    lane = entity.attributes.get("pdf_electrical")
    if isinstance(lane, Mapping):
        scope = lane.get("scope_status")
        if scope in SCOPE_STATUSES:
            return str(scope)
    return "unresolved"


def crosscheck_schedule_counts(
    model: BuildingModel,
    *,
    source_id: str,
    schedule_kind: str,
    expected_counts: Mapping[str, int],
    in_scope_only: bool = False,
) -> dict[str, Any]:
    """Compare canonical model counts against an explicit legend/schedule table.

    Parameters
    ----------
    model:
        Canonical ``BuildingModel`` (read-only).
    source_id:
        Non-empty identifier for the source schedule/legend (e.g. ``"E601"``).
    schedule_kind:
        Must be a member of :data:`ALLOWED_SCHEDULE_KINDS`.
    expected_counts:
        Mapping of canonical ``device_type`` / ``equipment_type`` to expected
        nonnegative integer count from the schedule or legend.
    in_scope_only:
        When ``True``, counts only entities whose ``pdf_electrical.scope_status``
        is in ``("new", "relocated")``; otherwise counts all canonical entities
        of each type.
    """
    if not isinstance(model, BuildingModel):
        raise ContractError("schedule count crosscheck requires a BuildingModel")
    if not isinstance(source_id, str) or not source_id.strip():
        raise ContractError("schedule count crosscheck requires a non-empty source_id")
    if schedule_kind not in ALLOWED_SCHEDULE_KINDS:
        raise ContractError(
            f"unsupported schedule_kind {schedule_kind!r}; expected one of {sorted(ALLOWED_SCHEDULE_KINDS)}"
        )
    if not isinstance(expected_counts, Mapping) or not expected_counts:
        raise ContractError("expected_counts must be a non-empty mapping of canonical type to count")
    if type(in_scope_only) is not bool:
        raise ContractError("in_scope_only must be boolean")

    normalized_expected: dict[str, int] = {}
    for raw_type, raw_count in expected_counts.items():
        if not isinstance(raw_type, str) or not raw_type.strip():
            raise ContractError("expected_counts keys must be non-empty strings")
        if type(raw_count) is not int or raw_count < 0:
            raise ContractError(f"expected count for {raw_type!r} must be a nonnegative integer")
        normalized_expected[raw_type.strip()] = raw_count

    entities_by_type: dict[str, list[str]] = {}
    for entity in (*model.electrical_devices, *model.electrical_equipment):
        if in_scope_only and _entity_scope_status(entity) not in IN_SCOPE:
            continue
        kind = getattr(entity, "device_type", None) or getattr(entity, "equipment_type")
        entities_by_type.setdefault(kind, []).append(entity.id)
    for kind in entities_by_type:
        entities_by_type[kind].sort()

    rows: list[dict[str, Any]] = []
    disagreements: list[dict[str, Any]] = []
    for item_type in sorted(normalized_expected):
        expected = normalized_expected[item_type]
        matched_ids = entities_by_type.get(item_type, [])
        got = len(matched_ids)
        delta = got - expected
        row = {
            "item_type": item_type,
            "expected_count": expected,
            "model_count": got,
            "delta": delta,
            "entity_ids": matched_ids,
        }
        rows.append(row)
        if delta != 0:
            disagreements.append({
                "kind": "count_mismatch",
                "item_type": item_type,
                "expected_count": expected,
                "model_count": got,
                "delta": delta,
                "entity_ids": matched_ids,
                "detail": (
                    f"{schedule_kind} ({source_id.strip()}): {item_type} count mismatch "
                    f"(model has {got}, schedule lists {expected}, delta {delta:+d})"
                ),
            })

    return {
        "version": SCHEDULE_COUNT_CROSSCHECK_VERSION,
        "model_id": model.model_id,
        "model_sha256": _model_sha256(model),
        "source_id": source_id.strip(),
        "schedule_kind": schedule_kind,
        "in_scope_only": in_scope_only,
        "rows": rows,
        "disagreements": disagreements,
        "exact_match": not disagreements,
    }
