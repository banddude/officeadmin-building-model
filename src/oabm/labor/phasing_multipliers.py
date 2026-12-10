"""Labor phasing, shift-condition, and productivity multiplier model (hours only).

Computes adjusted field labor hours and mobilization counts across project
phases (occupied space, after-hours/night shift, overtime, high-work lift
setup, and prevailing-wage classification tagging) without embedding any
dollar labor rates in the public model package.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Sequence

CONDITION_MULTIPLIERS: dict[str, float] = {
    "standard": 1.00,
    "occupied_space": 1.25,
    "after_hours": 1.15,
    "cleanroom_or_healthcare": 1.35,
    "high_elevation_lift": 1.20,
    "tight_crawlspace_or_attic": 1.30,
    "active_shutdown_window": 1.40,
}

SHIFT_HOURS_FACTORS: dict[str, float] = {
    "straight_time": 1.00,
    "overtime_1_5x": 1.50,
    "double_time_2_0x": 2.00,
}


@dataclass(frozen=True)
class PhaseTaskInput:
    """One labor phase item expressed strictly in base craft hours."""

    phase_id: str
    phase_name: str
    base_hours: float
    conditions: tuple[str, ...] = ("standard",)
    shift_class: str = "straight_time"
    prevailing_wage: bool = False
    mobilizations: int = 1
    lift_days_required: float = 0.0


@dataclass(frozen=True)
class PhaseLaborResult:
    """Adjusted hours and classification flags for a single phase."""

    phase_id: str
    phase_name: str
    base_hours: float
    productivity_multiplier: float
    adjusted_hours: float
    equivalent_straight_time_hours: float
    prevailing_wage: bool
    mobilizations: int
    lift_days_required: float


@dataclass(frozen=True)
class PhasingLaborPlan:
    """Rolled-up multi-phase labor-hour plan (zero currency values)."""

    phases: tuple[PhaseLaborResult, ...]
    total_base_hours: float
    total_adjusted_hours: float
    total_equivalent_straight_time_hours: float
    total_mobilizations: int
    total_lift_days: float
    has_prevailing_wage: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_base_hours": round(self.total_base_hours, 2),
            "total_adjusted_hours": round(self.total_adjusted_hours, 2),
            "total_equivalent_straight_time_hours": round(self.total_equivalent_straight_time_hours, 2),
            "total_mobilizations": self.total_mobilizations,
            "total_lift_days": round(self.total_lift_days, 2),
            "has_prevailing_wage": self.has_prevailing_wage,
            "phases": [
                {
                    "phase_id": p.phase_id,
                    "phase_name": p.phase_name,
                    "base_hours": round(p.base_hours, 2),
                    "productivity_multiplier": round(p.productivity_multiplier, 3),
                    "adjusted_hours": round(p.adjusted_hours, 2),
                    "equivalent_straight_time_hours": round(p.equivalent_straight_time_hours, 2),
                    "prevailing_wage": p.prevailing_wage,
                    "mobilizations": p.mobilizations,
                    "lift_days_required": round(p.lift_days_required, 2),
                }
                for p in self.phases
            ],
        }


def compute_phasing_labor_plan(tasks: Sequence[PhaseTaskInput]) -> PhasingLaborPlan:
    """Compute productivity-adjusted hours and equivalent straight-time hours."""
    results: list[PhaseLaborResult] = []
    for t in tasks:
        if t.base_hours < 0:
            raise ValueError("base_hours must be non-negative")
        mult = 1.0
        for cond in t.conditions:
            key = cond.strip().lower()
            if key not in CONDITION_MULTIPLIERS:
                raise ValueError(f"unknown condition: {cond!r}")
            mult *= CONDITION_MULTIPLIERS[key]
        shift_key = t.shift_class.strip().lower()
        if shift_key not in SHIFT_HOURS_FACTORS:
            raise ValueError(f"unknown shift_class: {t.shift_class!r}")
        adj_hrs = t.base_hours * mult
        eq_st_hrs = adj_hrs * SHIFT_HOURS_FACTORS[shift_key]
        results.append(
            PhaseLaborResult(
                phase_id=t.phase_id,
                phase_name=t.phase_name,
                base_hours=t.base_hours,
                productivity_multiplier=mult,
                adjusted_hours=adj_hrs,
                equivalent_straight_time_hours=eq_st_hrs,
                prevailing_wage=t.prevailing_wage,
                mobilizations=max(0, t.mobilizations),
                lift_days_required=max(0.0, t.lift_days_required),
            )
        )

    return PhasingLaborPlan(
        phases=tuple(results),
        total_base_hours=sum(r.base_hours for r in results),
        total_adjusted_hours=sum(r.adjusted_hours for r in results),
        total_equivalent_straight_time_hours=sum(r.equivalent_straight_time_hours for r in results),
        total_mobilizations=sum(r.mobilizations for r in results),
        total_lift_days=sum(r.lift_days_required for r in results),
        has_prevailing_wage=any(r.prevailing_wage for r in results),
    )
