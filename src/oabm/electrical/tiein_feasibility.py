"""Existing panelboard spare-capacity and new-load tie-in feasibility checker.

Evaluates whether an existing panelboard or switchboard can safely accept new
branch or feeder tie-ins by checking voltage/phase match, available breaker
spaces, and existing peak demand + proposed load against rated bus capacity.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Sequence


@dataclass(frozen=True)
class ExistingPanelState:
    """Observed state of an existing distribution panel."""

    panel_id: str
    name: str
    voltage_v: int
    phases: int  # 1 or 3
    bus_rating_a: int
    main_ocpd_a: int
    total_spaces: int
    used_spaces: int
    existing_demand_va: float


@dataclass(frozen=True)
class ProposedTieInLoad:
    """New branch circuit or subfeeder proposed to tie into an existing panel."""

    load_id: str
    description: str
    voltage_v: int
    phases: int
    poles_required: int
    demand_va: float
    continuous: bool = False


@dataclass(frozen=True)
class TieInFeasibilityReport:
    """Feasibility verdict and remediation recommendation for a panel tie-in."""

    panel_id: str
    feasible: bool
    available_spaces_before: int
    spaces_needed: int
    available_spaces_after: int
    projected_load_a: float
    allowable_amps: float
    utilization_pct: float
    blockers: tuple[str, ...]
    recommendation: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "panel_id": self.panel_id,
            "feasible": self.feasible,
            "available_spaces_before": self.available_spaces_before,
            "spaces_needed": self.spaces_needed,
            "available_spaces_after": self.available_spaces_after,
            "projected_load_a": round(self.projected_load_a, 2),
            "allowable_amps": round(self.allowable_amps, 2),
            "utilization_pct": round(self.utilization_pct, 2),
            "blockers": list(self.blockers),
            "recommendation": self.recommendation,
        }


def evaluate_panel_tiein(
    panel: ExistingPanelState,
    proposed_loads: Sequence[ProposedTieInLoad],
    *,
    continuous_limit_ratio: float = 0.80,
) -> TieInFeasibilityReport:
    """Check whether proposed loads can tie into an existing panel."""
    blockers: list[str] = []
    avail_before = max(0, panel.total_spaces - panel.used_spaces)
    spaces_needed = sum(max(1, ld.poles_required) for ld in proposed_loads)
    avail_after = avail_before - spaces_needed

    added_va = 0.0
    for ld in proposed_loads:
        if ld.phases > panel.phases:
            blockers.append(f"{ld.load_id}: requires {ld.phases}-phase but panel is {panel.phases}-phase")
        if ld.voltage_v > panel.voltage_v:
            blockers.append(f"{ld.load_id}: requires {ld.voltage_v}V but panel is {panel.voltage_v}V")
        added_va += ld.demand_va * (1.25 if ld.continuous else 1.0)

    if spaces_needed > avail_before:
        blockers.append(f"insufficient breaker spaces: need {spaces_needed}, only {avail_before} open")

    total_va = panel.existing_demand_va + added_va
    denom = float(panel.voltage_v) * (math.sqrt(3.0) if panel.phases == 3 else 1.0)
    proj_amps = total_va / denom if denom > 0 else 0.0
    limiting_a = float(min(panel.bus_rating_a, panel.main_ocpd_a))
    allowable_a = limiting_a * continuous_limit_ratio
    util_pct = (proj_amps / limiting_a * 100.0) if limiting_a > 0 else 0.0

    if proj_amps > allowable_a:
        blockers.append(
            f"projected load {proj_amps:.1f}A exceeds {int(continuous_limit_ratio * 100)}% limit ({allowable_a:.1f}A)"
        )

    feasible = len(blockers) == 0
    if feasible:
        rec = "Tie-in feasible on existing panel with spare capacity."
    elif spaces_needed > avail_before and proj_amps <= allowable_a:
        rec = "Add subpanel fed from existing panel or use listed tandem breakers if permitted."
    else:
        rec = "Panel capacity or voltage exceeded — upgrade panel/service or feed from upstream gear."

    return TieInFeasibilityReport(
        panel_id=panel.panel_id,
        feasible=feasible,
        available_spaces_before=avail_before,
        spaces_needed=spaces_needed,
        available_spaces_after=avail_after,
        projected_load_a=proj_amps,
        allowable_amps=allowable_a,
        utilization_pct=util_pct,
        blockers=tuple(blockers),
        recommendation=rec,
    )
