"""3D other-trade obstacle clash and NEC 110.26(E) dedicated-space checker.

Evaluates electrical routes and equipment against drawn HVAC ducts, plumbing
pipes, and sprinkler mains, flagging direct 3D AABB clashes as well as
foreign piping entering the overhead panel clearance zone directly above panels
and switchboards per NEC 110.26(E)(1).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Sequence


@dataclass(frozen=True)
class Aabb3:
    """Axis-aligned 3D bounding box in model meters."""

    min_x: float
    min_y: float
    min_z: float
    max_x: float
    max_y: float
    max_z: float


@dataclass(frozen=True)
class TradeObstacle:
    """A drawn non-electrical obstacle (HVAC duct, plumbing pipe, sprinkler)."""

    obstacle_id: str
    trade: str  # "hvac" | "plumbing" | "sprinkler" | "structural"
    label: str
    bbox: Aabb3


@dataclass(frozen=True)
class ElectricalBoxElement:
    """An electrical panel/switchboard or route segment bounding box."""

    element_id: str
    kind: str  # "panelboard" | "switchboard" | "route_segment"
    label: str
    bbox: Aabb3


@dataclass(frozen=True)
class TradeClashFinding:
    element_id: str
    obstacle_id: str
    trade: str
    clash_kind: str  # "hard_clash" | "nec_110_26_e_dedicated_space"
    severity: str  # "error" | "warning"
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "element_id": self.element_id,
            "obstacle_id": self.obstacle_id,
            "trade": self.trade,
            "clash_kind": self.clash_kind,
            "severity": self.severity,
            "message": self.message,
        }


def _boxes_overlap(a: Aabb3, b: Aabb3, clearance_m: float = 0.0) -> bool:
    return (
        a.min_x - clearance_m < b.max_x
        and a.max_x + clearance_m > b.min_x
        and a.min_y - clearance_m < b.max_y
        and a.max_y + clearance_m > b.min_y
        and a.min_z - clearance_m < b.max_z
        and a.max_z + clearance_m > b.min_z
    )


def _xy_overlap(a: Aabb3, b: Aabb3) -> bool:
    return a.min_x < b.max_x and a.max_x > b.min_x and a.min_y < b.max_y and a.max_y > b.min_y


def check_other_trade_clashes(
    electrical_elements: Sequence[ElectricalBoxElement],
    obstacles: Sequence[TradeObstacle],
    *,
    route_clearance_m: float = 0.025,
    dedicated_space_height_m: float = 1.83,  # NEC 110.26(E)(1)(a): 6 ft above equipment
) -> list[TradeClashFinding]:
    """Detect direct 3D clashes and NEC 110.26(E) dedicated-space violations."""
    findings: list[TradeClashFinding] = []
    for el in electrical_elements:
        for obs in obstacles:
            clr = route_clearance_m if el.kind == "route_segment" else 0.0
            if _boxes_overlap(el.bbox, obs.bbox, clearance_m=clr):
                findings.append(
                    TradeClashFinding(
                        element_id=el.element_id,
                        obstacle_id=obs.obstacle_id,
                        trade=obs.trade,
                        clash_kind="hard_clash",
                        severity="error",
                        message=f"{el.label} clashes with {obs.trade} obstacle {obs.label}",
                    )
                )
                continue

            # NEC 110.26(E)(1): no foreign piping/ducts directly above panel/switchboard footprint up to 6 ft.
            if el.kind in {"panelboard", "switchboard"} and obs.trade in {"hvac", "plumbing", "sprinkler"}:
                if _xy_overlap(el.bbox, obs.bbox) and obs.bbox.min_z >= el.bbox.max_z and obs.bbox.min_z < el.bbox.max_z + dedicated_space_height_m:
                    findings.append(
                        TradeClashFinding(
                            element_id=el.element_id,
                            obstacle_id=obs.obstacle_id,
                            trade=obs.trade,
                            clash_kind="nec_110_26_e_dedicated_space",
                            severity="error",
                            message=(
                                f"NEC 110.26(E): {obs.trade} {obs.label} enters dedicated space "
                                f"within {dedicated_space_height_m:.2f}m above {el.label}"
                            ),
                        )
                    )
    return findings
