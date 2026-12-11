"""Overhead service drop clearance/mast sizing and unified utility-service package (#232)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from oabm.electrical.service_lateral import (
    ServiceLateralPlan,
    ServiceLateralSpec,
    TrenchFeedRequest,
    plan_service_lateral,
)
from oabm.model import BuildingModel
from oabm.reports.utility_service import (
    UtilityRuleProfile,
    UtilityServiceReport,
    build_utility_service_report,
)

# NEC 230.24(B) minimum vertical clearances (feet)
NEC_230_24_CLEARANCE_FT: dict[str, float] = {
    "pedestrian": 10.0,
    "residential_driveway": 12.0,
    "commercial_driveway": 15.0,
    "public_roadway_or_truck_yard": 18.0,
}


@dataclass(frozen=True)
class OverheadServiceDropSpec:
    """Inputs for an overhead service drop and mast assembly."""

    service_amps: int
    voltage_v: int
    phases: int
    crossing_surface: str  # key in NEC_230_24_CLEARANCE_FT
    eave_height_ft: float
    proposed_attachment_height_ft: float
    span_length_ft: float
    utility: str = "SCE"


@dataclass(frozen=True)
class OverheadServiceDropPlan:
    """Deterministic NEC 230.24 / 230.28 overhead drop and mast plan."""

    min_clearance_ft: float
    attachment_height_ft: float
    clearance_ok: bool
    requires_roof_mast: bool
    mast_conduit_type: str
    mast_trade_size: str
    weatherhead_required: bool
    guy_wire_or_brace_required: bool
    notes: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "min_clearance_ft": self.min_clearance_ft,
            "attachment_height_ft": self.attachment_height_ft,
            "clearance_ok": self.clearance_ok,
            "requires_roof_mast": self.requires_roof_mast,
            "mast_conduit_type": self.mast_conduit_type,
            "mast_trade_size": self.mast_trade_size,
            "weatherhead_required": self.weatherhead_required,
            "guy_wire_or_brace_required": self.guy_wire_or_brace_required,
            "notes": list(self.notes),
        }


def plan_overhead_service_drop(spec: OverheadServiceDropSpec) -> OverheadServiceDropPlan:
    """Evaluate NEC 230.24 clearances and NEC 230.28 service mast sizing."""
    if spec.crossing_surface not in NEC_230_24_CLEARANCE_FT:
        raise ValueError(f"Unsupported crossing_surface: {spec.crossing_surface!r}")
    min_clr = NEC_230_24_CLEARANCE_FT[spec.crossing_surface]
    clearance_ok = spec.proposed_attachment_height_ft >= min_clr
    requires_mast = spec.proposed_attachment_height_ft > spec.eave_height_ft
    mast_size = '2"' if spec.service_amps <= 200 else '2-1/2"'
    brace_req = requires_mast and (
        (spec.proposed_attachment_height_ft - spec.eave_height_ft) > 2.5 or spec.span_length_ft > 50.0
    )
    notes: list[str] = []
    if not clearance_ok:
        notes.append(
            f"Proposed attachment {spec.proposed_attachment_height_ft:.1f} ft is below NEC 230.24 minimum {min_clr:.1f} ft for {spec.crossing_surface}."
        )
    if brace_req:
        notes.append("Provide rigid strut brace or guy wire per NEC 230.28 and serving utility service standards.")
    return OverheadServiceDropPlan(
        min_clearance_ft=min_clr,
        attachment_height_ft=spec.proposed_attachment_height_ft,
        clearance_ok=clearance_ok,
        requires_roof_mast=requires_mast,
        mast_conduit_type="RMC",
        mast_trade_size=mast_size,
        weatherhead_required=True,
        guy_wire_or_brace_required=brace_req,
        notes=tuple(notes),
    )


@dataclass(frozen=True)
class UtilityServicePackage:
    """Unified service-side model output combining utility scope split, lateral/drop plan, and trench handoff."""

    utility_report: UtilityServiceReport
    lateral_plan: ServiceLateralPlan | None
    overhead_drop_plan: OverheadServiceDropPlan | None
    trench_handoff: TrenchFeedRequest | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "utility_report": self.utility_report.to_dict(),
            "lateral_plan": self.lateral_plan.__dict__ if self.lateral_plan else None,
            "overhead_drop_plan": self.overhead_drop_plan.to_dict() if self.overhead_drop_plan else None,
            "trench_handoff": self.trench_handoff.__dict__ if self.trench_handoff else None,
        }


def build_utility_service_package(
    model: BuildingModel,
    *,
    utility_profile: UtilityRuleProfile | str | None = None,
    lateral_spec: ServiceLateralSpec | None = None,
    overhead_spec: OverheadServiceDropSpec | None = None,
) -> UtilityServicePackage:
    """Build complete utility-service scope split plus underground lateral or overhead drop plan."""
    report = build_utility_service_report(model, utility_profile=utility_profile)
    lat_plan = plan_service_lateral(lateral_spec) if lateral_spec is not None else None
    drop_plan = plan_overhead_service_drop(overhead_spec) if overhead_spec is not None else None
    trench = lat_plan.trench_feed if lat_plan is not None else None
    return UtilityServicePackage(
        utility_report=report,
        lateral_plan=lat_plan,
        overhead_drop_plan=drop_plan,
        trench_handoff=trench,
    )
