"""Unified model-derived labor reality & equipment rental package (Closes #234).

Combines install-height lift/access analysis, multi-phase productivity/shift
multipliers, site access conditions (occupied space, hillside, no truck access,
shutdown windows, prevailing wage, overtime), editable company standards, and
equipment rental duration line items. Outputs hours, factors, and rental days
only — zero dollar rates or prices in this public repo.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from math import ceil
from typing import Any, Sequence

from oabm.labor.elevation_access import DEFAULT_HEIGHT_BANDS, analyze_install_heights
from oabm.labor.phasing_multipliers import (
    CONDITION_MULTIPLIERS,
    PhaseTaskInput,
    PhasingLaborPlan,
    compute_phasing_labor_plan,
)
from oabm.model import BuildingModel

__all__ = [
    "LaborRealityStandards",
    "EquipmentRentalLineItem",
    "LaborRealityPackage",
    "build_labor_reality_package",
]

_EXTRA_ACCESS_FACTORS: dict[str, float] = {
    "hillside_site": 1.20,
    "no_truck_access": 1.15,
    "off_hours_shutdown": 1.35,
}


@dataclass(frozen=True)
class LaborRealityStandards:
    """Editable company/job productivity and rental-duration standards (zero rates)."""

    hours_per_workday: float = 8.0
    entities_per_lift_day: float = 12.0
    route_m_per_lift_day: float = 35.0
    min_rental_days: int = 1
    access_condition_multipliers: dict[str, float] = field(
        default_factory=lambda: {**CONDITION_MULTIPLIERS, **_EXTRA_ACCESS_FACTORS}
    )


@dataclass(frozen=True)
class EquipmentRentalLineItem:
    """Quantity/duration-only equipment rental line item for downstream pricing."""

    equipment_type: str
    rental_days: int
    delivery_mobilizations: int
    trigger_entity_count: int
    trigger_route_length_m: float
    max_height_m: float | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "equipment_type": self.equipment_type,
            "rental_days": self.rental_days,
            "delivery_mobilizations": self.delivery_mobilizations,
            "trigger_entity_count": self.trigger_entity_count,
            "trigger_route_length_m": round(self.trigger_route_length_m, 2),
            "max_height_m": self.max_height_m,
        }


@dataclass(frozen=True)
class LaborRealityPackage:
    """Complete model-derived labor reality and equipment rental package (hours/days only)."""

    model_id: str
    elevation_analysis: dict[str, Any]
    phasing_plan: PhasingLaborPlan
    site_conditions: tuple[str, ...]
    site_access_multiplier: float
    net_field_hours: float
    net_equivalent_straight_time_hours: float
    rental_line_items: tuple[EquipmentRentalLineItem, ...]
    prevailing_wage: bool
    overtime_required: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "model_id": self.model_id,
            "site_conditions": list(self.site_conditions),
            "site_access_multiplier": round(self.site_access_multiplier, 3),
            "net_field_hours": round(self.net_field_hours, 2),
            "net_equivalent_straight_time_hours": round(self.net_equivalent_straight_time_hours, 2),
            "total_mobilizations": self.phasing_plan.total_mobilizations,
            "prevailing_wage": self.prevailing_wage,
            "overtime_required": self.overtime_required,
            "rental_line_items": [r.to_dict() for r in self.rental_line_items],
            "phasing_plan": self.phasing_plan.to_dict(),
        }

    def to_markdown(self) -> str:
        lines = [
            f"# Labor Reality & Equipment Rentals ({self.model_id})",
            f"- Base hours: `{self.phasing_plan.total_base_hours:.1f} hr` | Net field hours: `{self.net_field_hours:.1f} hr` | Equiv. ST hours: `{self.net_equivalent_straight_time_hours:.1f} hr`",
            f"- Site conditions: `{', '.join(self.site_conditions) or 'standard'}` (access factor `{self.site_access_multiplier:.2f}x`)",
            f"- Mobilizations: `{self.phasing_plan.total_mobilizations}` | Prevailing wage: `{self.prevailing_wage}` | Overtime: `{self.overtime_required}`",
        ]
        for item in self.rental_line_items:
            lines.append(
                f"- Rental: `{item.equipment_type}` — `{item.rental_days} day(s)`, `{item.delivery_mobilizations}` delivery/pickup"
            )
        return "\n".join(lines)


def build_labor_reality_package(
    model: BuildingModel,
    phases: Sequence[PhaseTaskInput],
    *,
    site_conditions: Sequence[str] = (),
    standards: LaborRealityStandards = LaborRealityStandards(),
    height_bands: Sequence[dict[str, Any]] = DEFAULT_HEIGHT_BANDS,
) -> LaborRealityPackage:
    """Derive elevation access, rentals, and condition-adjusted labor hours from a model."""
    total_mobs = max(1, sum(p.mobilizations for p in phases)) if phases else 1
    elev = analyze_install_heights(
        model,
        height_bands=height_bands,
        mobilizations=total_mobs,
        site_conditions=list(site_conditions),
    )
    phasing = compute_phasing_labor_plan(phases)

    norm_conds = tuple(elev["site_conditions"])
    access_mult = 1.0
    for cond in norm_conds:
        if cond in _EXTRA_ACCESS_FACTORS:
            access_mult *= standards.access_condition_multipliers.get(cond, _EXTRA_ACCESS_FACTORS[cond])

    rentals: list[EquipmentRentalLineItem] = []
    for eq in elev["required_equipment"]:
        eq_type = str(eq["equipment"])
        if eq_type == "step_ladder":
            continue
        ent_days = eq["entity_count"] / max(1.0, standards.entities_per_lift_day)
        route_days = eq["route_length_m"] / max(1.0, standards.route_m_per_lift_day)
        days = max(standards.min_rental_days, ceil(ent_days + route_days))
        rentals.append(
            EquipmentRentalLineItem(
                equipment_type=eq_type,
                rental_days=days,
                delivery_mobilizations=total_mobs,
                trigger_entity_count=int(eq["entity_count"]),
                trigger_route_length_m=float(eq["route_length_m"]),
                max_height_m=eq["max_observed_height_m"],
            )
        )

    net_field = phasing.total_adjusted_hours * access_mult
    net_st = phasing.total_equivalent_straight_time_hours * access_mult
    prevailing = phasing.has_prevailing_wage or ("prevailing_wage" in norm_conds)
    overtime = ("overtime_required" in norm_conds) or any(
        p.shift_class != "straight_time" for p in phases
    )

    return LaborRealityPackage(
        model_id=model.model_id,
        elevation_analysis=elev,
        phasing_plan=phasing,
        site_conditions=norm_conds,
        site_access_multiplier=access_mult,
        net_field_hours=net_field,
        net_equivalent_straight_time_hours=net_st,
        rental_line_items=tuple(rentals),
        prevailing_wage=prevailing,
        overtime_required=overtime,
    )
