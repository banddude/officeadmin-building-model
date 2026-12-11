"""Unified structural framing routing and drawn-only other-trade avoidance (Closes #240).

Evaluates 3D electrical routes against real structural framing members (joists,
beams, rafters, studs, plates, headers, slabs) for IRC/NEC boring and notching
compliance plus drilling/attachment takeoff quantities, and checks clashes
against other trades (HVAC, plumbing, sprinkler) strictly when drawn obstacles
are explicitly supplied (never inventing undrawn trade systems).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Sequence

from oabm.model import BuildingModel
from oabm.routing.framing_penetrations import (
    FramingPenetrationReport,
    analyze_framing_penetrations,
)
from oabm.routing.trade_clash import (
    Aabb3,
    ElectricalBoxElement,
    TradeClashFinding,
    TradeObstacle,
    check_other_trade_clashes,
)

__all__ = [
    "FramingDrillingTakeoff",
    "FramingTradeCoordinationReport",
    "coordinate_framing_and_drawn_trades",
]


@dataclass(frozen=True)
class FramingDrillingTakeoff:
    """Quantity-only drilling, nail-plate, and structural attachment counts."""

    total_bores: int
    total_nail_plates: int
    bores_by_member_kind: dict[str, int]
    structural_member_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_bores": self.total_bores,
            "total_nail_plates": self.total_nail_plates,
            "bores_by_member_kind": dict(sorted(self.bores_by_member_kind.items())),
            "structural_member_count": self.structural_member_count,
        }


@dataclass(frozen=True)
class FramingTradeCoordinationReport:
    """Combined structural framing boring report and drawn-only trade clash report."""

    model_id: str
    penetration_report: FramingPenetrationReport
    drilling_takeoff: FramingDrillingTakeoff
    drawn_obstacle_count: int
    trade_clashes: tuple[TradeClashFinding, ...]

    @property
    def is_compliant(self) -> bool:
        return self.penetration_report.violation_count == 0 and not any(
            c.severity == "error" for c in self.trade_clashes
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "model_id": self.model_id,
            "is_compliant": self.is_compliant,
            "drilling_takeoff": self.drilling_takeoff.to_dict(),
            "framing_violation_count": self.penetration_report.violation_count,
            "drawn_obstacle_count": self.drawn_obstacle_count,
            "invented_other_trades": False,
            "trade_clashes": [c.to_dict() for c in self.trade_clashes],
        }

    def to_markdown(self) -> str:
        return "\n".join([
            f"# Structural Framing & Drawn-Trade Coordination ({self.model_id})",
            f"- Framing members modeled: `{self.drilling_takeoff.structural_member_count}` | Bores: `{self.drilling_takeoff.total_bores}` | Nail plates: `{self.drilling_takeoff.total_nail_plates}`",
            f"- Framing boring/notching violations: `{self.penetration_report.violation_count}`",
            f"- Drawn other-trade obstacles checked: `{self.drawn_obstacle_count}` | Clashes found: `{len(self.trade_clashes)}`",
        ])


def _extract_electrical_boxes(model: BuildingModel) -> list[ElectricalBoxElement]:
    elements: list[ElectricalBoxElement] = []
    for eq in model.electrical_equipment:
        p = eq.pose.position
        kind = "switchboard" if "switchboard" in eq.equipment_type.lower() else "panelboard"
        elements.append(
            ElectricalBoxElement(
                element_id=eq.id,
                kind=kind,
                label=eq.name or eq.id,
                bbox=Aabb3(p.x - 0.25, p.y - 0.1, p.z - 0.4, p.x + 0.25, p.y + 0.1, p.z + 0.4),
            )
        )
    for route in model.routes:
        pts = getattr(getattr(route, "centerline", None), "points", ())
        for idx, (a, b) in enumerate(zip(pts, pts[1:])):
            elements.append(
                ElectricalBoxElement(
                    element_id=f"{route.id}:seg-{idx}",
                    kind="route_segment",
                    label=route.id,
                    bbox=Aabb3(
                        min(a.x, b.x) - 0.02,
                        min(a.y, b.y) - 0.02,
                        min(a.z, b.z) - 0.02,
                        max(a.x, b.x) + 0.02,
                        max(a.y, b.y) + 0.02,
                        max(a.z, b.z) + 0.02,
                    ),
                )
            )
    return elements


def coordinate_framing_and_drawn_trades(
    model: BuildingModel,
    *,
    drawn_obstacles: Sequence[TradeObstacle] = (),
    route_clearance_m: float = 0.025,
) -> FramingTradeCoordinationReport:
    """Run structural framing penetration checks and drawn-only other-trade avoidance."""
    pen_report = analyze_framing_penetrations(model)
    takeoff = FramingDrillingTakeoff(
        total_bores=pen_report.total_bores,
        total_nail_plates=pen_report.total_nail_plates,
        bores_by_member_kind=dict(pen_report.bores_by_kind),
        structural_member_count=len(getattr(model, "structural_members", ())),
    )

    clashes: list[TradeClashFinding] = []
    if drawn_obstacles:
        elements = _extract_electrical_boxes(model)
        clashes = check_other_trade_clashes(
            elements,
            drawn_obstacles,
            route_clearance_m=route_clearance_m,
        )

    return FramingTradeCoordinationReport(
        model_id=model.model_id,
        penetration_report=pen_report,
        drilling_takeoff=takeoff,
        drawn_obstacle_count=len(drawn_obstacles),
        trade_clashes=tuple(clashes),
    )
