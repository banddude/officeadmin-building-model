"""Revision-to-revision change-order scope delta summary (quantities only).

Compares two canonical BuildingModel revisions and emits a clean, priced-free
scope-delta ledger grouping added, removed, and relocated equipment, devices,
and circuit runs so downstream estimating systems can price change orders
without embedding proprietary rates in the public model package.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from oabm.model import BuildingModel, Point3


@dataclass(frozen=True)
class ChangeOrderItem:
    """Single added, removed, or moved model element between revisions."""

    action: str  # "add" | "remove" | "relocate"
    entity_kind: str  # "equipment" | "device" | "circuit"
    entity_id: str
    category: str
    label: str
    displacement_m: float = 0.0


@dataclass(frozen=True)
class ChangeOrderScopeSummary:
    """Structured quantity-only change-order scope package."""

    baseline_model_id: str
    revised_model_id: str
    items: tuple[ChangeOrderItem, ...]
    net_counts_by_category: dict[str, int]

    def to_dict(self) -> dict[str, Any]:
        return {
            "baseline_model_id": self.baseline_model_id,
            "revised_model_id": self.revised_model_id,
            "added_count": sum(1 for i in self.items if i.action == "add"),
            "removed_count": sum(1 for i in self.items if i.action == "remove"),
            "relocated_count": sum(1 for i in self.items if i.action == "relocate"),
            "net_counts_by_category": dict(sorted(self.net_counts_by_category.items())),
            "items": [
                {
                    "action": i.action,
                    "entity_kind": i.entity_kind,
                    "entity_id": i.entity_id,
                    "category": i.category,
                    "label": i.label,
                    "displacement_m": round(i.displacement_m, 3),
                }
                for i in self.items
            ],
        }

    def to_markdown(self) -> str:
        lines = [
            f"# Change-Order Scope Delta: {self.baseline_model_id} -> {self.revised_model_id}",
            "",
            "| Action | Kind | Category | Entity | Displacement (m) |",
            "|---|---|---|---|---:|",
        ]
        for i in self.items:
            lines.append(
                f"| {i.action} | {i.entity_kind} | {i.category} | {i.label} (`{i.entity_id}`) | {i.displacement_m:.2f} |"
            )
        return "\n".join(lines)


def _dist3(a: Point3, b: Point3) -> float:
    return math.sqrt((a.x - b.x) ** 2 + (a.y - b.y) ** 2 + (a.z - b.z) ** 2)


def build_change_order_scope(
    baseline: BuildingModel,
    revised: BuildingModel,
    *,
    relocation_threshold_m: float = 0.15,
) -> ChangeOrderScopeSummary:
    """Compute added, removed, and relocated scope items between two revisions."""
    items: list[ChangeOrderItem] = []
    net_counts: dict[str, int] = {}

    def _bump(cat: str, delta: int) -> None:
        net_counts[cat] = net_counts.get(cat, 0) + delta

    # Equipment
    b_eq = {e.id: e for e in baseline.electrical_equipment}
    r_eq = {e.id: e for e in revised.electrical_equipment}
    for eid in sorted(set(b_eq) | set(r_eq)):
        if eid not in b_eq:
            e = r_eq[eid]
            items.append(ChangeOrderItem("add", "equipment", eid, e.equipment_type, e.name or eid))
            _bump(e.equipment_type, 1)
        elif eid not in r_eq:
            e = b_eq[eid]
            items.append(ChangeOrderItem("remove", "equipment", eid, e.equipment_type, e.name or eid))
            _bump(e.equipment_type, -1)
        else:
            d = _dist3(b_eq[eid].pose.position, r_eq[eid].pose.position)
            if d >= relocation_threshold_m:
                e = r_eq[eid]
                items.append(ChangeOrderItem("relocate", "equipment", eid, e.equipment_type, e.name or eid, d))

    # Devices
    b_dev = {d.id: d for d in baseline.electrical_devices}
    r_dev = {d.id: d for d in revised.electrical_devices}
    for did in sorted(set(b_dev) | set(r_dev)):
        if did not in b_dev:
            d_obj = r_dev[did]
            items.append(ChangeOrderItem("add", "device", did, d_obj.device_type, d_obj.name or did))
            _bump(d_obj.device_type, 1)
        elif did not in r_dev:
            d_obj = b_dev[did]
            items.append(ChangeOrderItem("remove", "device", did, d_obj.device_type, d_obj.name or did))
            _bump(d_obj.device_type, -1)
        else:
            dist = _dist3(b_dev[did].pose.position, r_dev[did].pose.position)
            if dist >= relocation_threshold_m:
                d_obj = r_dev[did]
                items.append(ChangeOrderItem("relocate", "device", did, d_obj.device_type, d_obj.name or did, dist))

    # Circuits
    b_ckt = {c.id: c for c in baseline.circuits}
    r_ckt = {c.id: c for c in revised.circuits}
    for cid in sorted(set(b_ckt) | set(r_ckt)):
        if cid not in b_ckt:
            c = r_ckt[cid]
            items.append(ChangeOrderItem("add", "circuit", cid, "circuit", f"Circuit {c.circuit_number}"))
            _bump("circuit", 1)
        elif cid not in r_ckt:
            c = b_ckt[cid]
            items.append(ChangeOrderItem("remove", "circuit", cid, "circuit", f"Circuit {c.circuit_number}"))
            _bump("circuit", -1)

    return ChangeOrderScopeSummary(
        baseline_model_id=baseline.model_id,
        revised_model_id=revised.model_id,
        items=tuple(items),
        net_counts_by_category=net_counts,
    )
