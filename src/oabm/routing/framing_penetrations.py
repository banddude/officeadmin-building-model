"""Structural framing penetration checks and boring/nail-plate takeoff (#240).

Evaluates 3D electrical routes against confirmed StructuralMember solids
(joists, beams, rafters, studs, plates, headers) using IRC/NEC boring and
edge-distance limits and tallies required bore holes and nail plates.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from oabm.model import BuildingModel, Point3, Route, validate_model
from oabm.model.structural import StructuralMember

METERS_TO_INCHES = 39.37007874015748
NAIL_PLATE_THRESHOLD_IN = 1.25  # NEC 300.4(A)(1)
JOIST_EDGE_MIN_IN = 2.0  # IRC R502.8.1


@dataclass(frozen=True, slots=True, kw_only=True)
class FramingPenetration:
    route_id: str
    member_id: str
    member_kind: str
    bore_diameter_in: float
    member_depth_in: float
    min_edge_clearance_in: float
    compliant: bool
    needs_nail_plate: bool
    violation: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class FramingPenetrationReport:
    model_id: str
    penetrations: tuple[FramingPenetration, ...]
    total_bores: int
    total_nail_plates: int
    violation_count: int
    bores_by_kind: dict[str, int]

    def to_dict(self) -> dict[str, Any]:
        return {
            "model_id": self.model_id,
            "total_bores": self.total_bores,
            "total_nail_plates": self.total_nail_plates,
            "violation_count": self.violation_count,
            "bores_by_kind": dict(self.bores_by_kind),
            "penetrations": [
                {
                    "route_id": p.route_id,
                    "member_id": p.member_id,
                    "member_kind": p.member_kind,
                    "bore_diameter_in": round(p.bore_diameter_in, 3),
                    "member_depth_in": round(p.member_depth_in, 3),
                    "min_edge_clearance_in": round(p.min_edge_clearance_in, 3),
                    "compliant": p.compliant,
                    "needs_nail_plate": p.needs_nail_plate,
                    "violation": p.violation,
                }
                for p in self.penetrations
            ],
        }


def _segment_intersects_aabb(
    a: Point3,
    b: Point3,
    bounds: tuple[float, float, float, float, float, float],
) -> Point3 | None:
    """Slab test returning midpoint of overlap if segment AB crosses AABB."""
    min_x, min_y, min_z, max_x, max_y, max_z = bounds
    t_min, t_max = 0.0, 1.0
    for p0, p1, lo, hi in (
        (a.x, b.x, min_x, max_x),
        (a.y, b.y, min_y, max_y),
        (a.z, b.z, min_z, max_z),
    ):
        d = p1 - p0
        if abs(d) < 1e-12:
            if p0 < lo or p0 > hi:
                return None
        else:
            t1 = (lo - p0) / d
            t2 = (hi - p0) / d
            if t1 > t2:
                t1, t2 = t2, t1
            t_min = max(t_min, t1)
            t_max = min(t_max, t2)
            if t_min > t_max:
                return None
    t_mid = 0.5 * (t_min + t_max)
    return Point3(
        x=a.x + t_mid * (b.x - a.x),
        y=a.y + t_mid * (b.y - a.y),
        z=a.z + t_mid * (b.z - a.z),
    )


def _route_bore_diameter_in(route: Route) -> float:
    raw = route.attributes.get("bore_diameter_in")
    if isinstance(raw, (int, float)) and raw > 0:
        return float(raw)
    trade = route.attributes.get("trade_size_in")
    if isinstance(trade, (int, float)) and trade > 0:
        return float(trade) + 0.375
    return 0.75


def _evaluate_penetration(
    route: Route,
    member: StructuralMember,
    hit: Point3,
    bounds: tuple[float, float, float, float, float, float],
) -> FramingPenetration:
    min_x, min_y, min_z, max_x, max_y, max_z = bounds
    bore_in = _route_bore_diameter_in(route)
    radius_in = bore_in / 2.0

    if member.kind in ("joist", "rafter", "beam", "header"):
        depth_m = max_z - min_z
        depth_in = depth_m * METERS_TO_INCHES
        edge_m = min(hit.z - min_z, max_z - hit.z)
        edge_in = max(0.0, edge_m * METERS_TO_INCHES - radius_in)
        if member.kind in ("beam", "header"):
            return FramingPenetration(
                route_id=route.id,
                member_id=member.id,
                member_kind=member.kind,
                bore_diameter_in=bore_in,
                member_depth_in=depth_in,
                min_edge_clearance_in=edge_in,
                compliant=False,
                needs_nail_plate=False,
                violation=f"Boring through {member.kind} requires structural engineering approval.",
            )
        max_bore = depth_in / 3.0
        violation = None
        if bore_in > max_bore + 1e-6:
            violation = f"Bore {bore_in:.2f} in exceeds D/3 limit ({max_bore:.2f} in) for {member.kind}."
        elif edge_in + 1e-6 < JOIST_EDGE_MIN_IN:
            violation = f"Edge distance {edge_in:.2f} in is below {JOIST_EDGE_MIN_IN:.1f} in minimum for {member.kind}."
        return FramingPenetration(
            route_id=route.id,
            member_id=member.id,
            member_kind=member.kind,
            bore_diameter_in=bore_in,
            member_depth_in=depth_in,
            min_edge_clearance_in=edge_in,
            compliant=violation is None,
            needs_nail_plate=edge_in < NAIL_PLATE_THRESHOLD_IN,
            violation=violation,
        )

    # Stud or plate: depth is the larger horizontal thickness dimension
    dx_in = (max_x - min_x) * METERS_TO_INCHES
    dy_in = (max_y - min_y) * METERS_TO_INCHES
    if dx_in >= dy_in:
        depth_in = dx_in
        edge_m = min(hit.x - min_x, max_x - hit.x)
    else:
        depth_in = dy_in
        edge_m = min(hit.y - min_y, max_y - hit.y)
    edge_in = max(0.0, edge_m * METERS_TO_INCHES - radius_in)
    load_bearing = bool(member.attributes.get("load_bearing", False))
    max_ratio = 0.40 if load_bearing else 0.60
    max_bore = depth_in * max_ratio
    violation = None
    if bore_in > max_bore + 1e-6:
        label = "load-bearing" if load_bearing else "non-bearing"
        violation = f"Bore {bore_in:.2f} in exceeds {int(max_ratio * 100)}% limit ({max_bore:.2f} in) for {label} {member.kind}."
    return FramingPenetration(
        route_id=route.id,
        member_id=member.id,
        member_kind=member.kind,
        bore_diameter_in=bore_in,
        member_depth_in=depth_in,
        min_edge_clearance_in=edge_in,
        compliant=violation is None,
        needs_nail_plate=edge_in < NAIL_PLATE_THRESHOLD_IN,
        violation=violation,
    )


def analyze_framing_penetrations(model: BuildingModel) -> FramingPenetrationReport:
    """Check all model routes against confirmed StructuralMembers for boring code limits."""
    validate_model(model)
    member_boxes = [(m, m.axis_aligned_bounds()) for m in model.structural_members]
    penetrations: list[FramingPenetration] = []
    bores_by_kind: dict[str, int] = {}

    for route in model.routes:
        pts = route.centerline.points
        seen_members: set[str] = set()
        for a, b in zip(pts, pts[1:]):
            for member, bounds in member_boxes:
                if member.id in seen_members:
                    continue
                hit = _segment_intersects_aabb(a, b, bounds)
                if hit is not None:
                    seen_members.add(member.id)
                    pen = _evaluate_penetration(route, member, hit, bounds)
                    penetrations.append(pen)
                    bores_by_kind[member.kind] = bores_by_kind.get(member.kind, 0) + 1

    return FramingPenetrationReport(
        model_id=model.model_id,
        penetrations=tuple(penetrations),
        total_bores=len(penetrations),
        total_nail_plates=sum(1 for p in penetrations if p.needs_nail_plate),
        violation_count=sum(1 for p in penetrations if not p.compliant),
        bores_by_kind=bores_by_kind,
    )
