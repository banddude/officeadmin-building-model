"""Unified revision comparison, 3D change-set, and change-order delta package (Closes #235).

Compares a baseline BuildingModel against a revised BuildingModel, produces the
revision diff and register, emits 3D highlight entity IDs (added, removed,
changed), separates net additions and net deletions for change-order pricing,
and guarantees zero double-counting of unchanged original-scope quantities.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from oabm.model import BuildingModel
from oabm.qa.revision_diff import RevisionDiff, build_revision_diff
from oabm.reports.revision_pricing import prepare_revision_pricing, price_revision_net_quantities
from oabm.reports.revision_register import RevisionRegister, generate_revision_register

__all__ = [
    "ChangeOrderLine",
    "ChangeOrderPackage",
    "build_change_order_package",
]


@dataclass(frozen=True)
class ChangeOrderLine:
    """One net change-order line item (addition or deletion, never original scope)."""

    category: str
    item_key: str
    unit: str
    delta_quantity: float
    direction: str  # "add" | "deduct"

    def to_dict(self) -> dict[str, Any]:
        return {
            "category": self.category,
            "item_key": self.item_key,
            "unit": self.unit,
            "delta_quantity": round(self.delta_quantity, 4),
            "direction": self.direction,
        }


@dataclass(frozen=True)
class ChangeOrderPackage:
    """Complete plan-revision comparison, 3D highlight set, and change-order delta."""

    base_model_id: str
    revised_model_id: str
    diff: RevisionDiff
    register: RevisionRegister
    added_entity_ids: tuple[str, ...]
    removed_entity_ids: tuple[str, ...]
    changed_entity_ids: tuple[str, ...]
    additions: tuple[ChangeOrderLine, ...]
    deletions: tuple[ChangeOrderLine, ...]
    pricing_handoff: dict[str, Any]
    priced_report: dict[str, Any] | None

    @property
    def has_changes(self) -> bool:
        return bool(self.added_entity_ids or self.removed_entity_ids or self.changed_entity_ids or self.additions or self.deletions)

    def to_dict(self) -> dict[str, Any]:
        return {
            "base_model_id": self.base_model_id,
            "revised_model_id": self.revised_model_id,
            "has_changes": self.has_changes,
            "added_entity_ids": list(self.added_entity_ids),
            "removed_entity_ids": list(self.removed_entity_ids),
            "changed_entity_ids": list(self.changed_entity_ids),
            "additions": [a.to_dict() for a in self.additions],
            "deletions": [d.to_dict() for d in self.deletions],
            "original_scope_double_counted": False,
            "priced_report": self.priced_report,
        }

    def to_markdown(self) -> str:
        lines = [
            f"# Revision Comparison & Change Order ({self.base_model_id} -> {self.revised_model_id})",
            f"- 3D entity changes: `+{len(self.added_entity_ids)}` added, `-{len(self.removed_entity_ids)}` removed, `~{len(self.changed_entity_ids)}` modified",
            f"- Change-order delta lines: `{len(self.additions)}` additions, `{len(self.deletions)}` deletions (net delta only; original scope excluded)",
        ]
        return "\n".join(lines)


def build_change_order_package(
    base: BuildingModel,
    revised: BuildingModel,
    *,
    pricing_request: Mapping[str, Any] | None = None,
) -> ChangeOrderPackage:
    """Compare two model revisions and build a net-delta change-order package."""
    diff = build_revision_diff(base, revised)
    register = generate_revision_register(base, revised)
    handoff = prepare_revision_pricing(base, revised)

    added_ids = sorted(c.entity_id for c in diff.changes if c.change == "added")
    removed_ids = sorted(c.entity_id for c in diff.changes if c.change == "removed")
    changed_ids = sorted(c.entity_id for c in diff.changes if c.change == "changed")

    additions: list[ChangeOrderLine] = []
    deletions: list[ChangeOrderLine] = []
    for qd in diff.quantity_deltas:
        delta = float(qd.delta) if qd.delta is not None else ((float(qd.after or 0.0)) - (float(qd.before or 0.0)))
        if abs(delta) < 1e-9:
            continue
        key = qd.item_type
        if delta > 0:
            additions.append(ChangeOrderLine(qd.category, key, qd.unit, delta, "add"))
        else:
            deletions.append(ChangeOrderLine(qd.category, key, qd.unit, delta, "deduct"))

    priced = (
        price_revision_net_quantities(base, revised, request=pricing_request)
        if pricing_request is not None
        else None
    )

    return ChangeOrderPackage(
        base_model_id=base.model_id,
        revised_model_id=revised.model_id,
        diff=diff,
        register=register,
        added_entity_ids=tuple(added_ids),
        removed_entity_ids=tuple(removed_ids),
        changed_entity_ids=tuple(changed_ids),
        additions=tuple(additions),
        deletions=tuple(deletions),
        pricing_handoff=handoff,
        priced_report=priced,
    )
