"""Utility service summary, scope ownership split, and utility rule checks."""
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any, Mapping, Sequence

from oabm.model import BuildingModel, Point2D, validate_model

METERS_TO_FEET = 3.280839895013123
METERS_TO_INCHES = 39.37007874015748
SCOPE_OWNERS = ("utility", "contractor", "shared", "unresolved")


@dataclass(frozen=True, slots=True, kw_only=True)
class UtilityRuleProfile:
    utility_code: str
    utility_name: str
    min_lateral_conduit_in: float = 3.0
    max_lateral_run_without_pullbox_ft: float = 150.0
    min_sweep_radius_in: float = 36.0
    meter_centerline_min_in: float = 48.0
    meter_centerline_max_in: float = 75.0
    utility_owns_transformer: bool = True
    utility_owns_service_conductors: bool = True
    contractor_owns_trench_and_conduit: bool = True


DEFAULT_UTILITY_PROFILES: Mapping[str, UtilityRuleProfile] = {
    "sce": UtilityRuleProfile(
        utility_code="sce",
        utility_name="Southern California Edison",
        min_lateral_conduit_in=3.0,
        max_lateral_run_without_pullbox_ft=150.0,
        min_sweep_radius_in=36.0,
        meter_centerline_min_in=48.0,
        meter_centerline_max_in=75.0,
    ),
    "ladwp": UtilityRuleProfile(
        utility_code="ladwp",
        utility_name="Los Angeles Department of Water and Power",
        min_lateral_conduit_in=3.0,
        max_lateral_run_without_pullbox_ft=100.0,
        min_sweep_radius_in=36.0,
        meter_centerline_min_in=48.0,
        meter_centerline_max_in=72.0,
    ),
    "pge": UtilityRuleProfile(
        utility_code="pge",
        utility_name="Pacific Gas and Electric",
        min_lateral_conduit_in=3.0,
        max_lateral_run_without_pullbox_ft=150.0,
        min_sweep_radius_in=36.0,
        meter_centerline_min_in=48.0,
        meter_centerline_max_in=75.0,
    ),
}


@dataclass(frozen=True, slots=True, kw_only=True)
class ScopeSplitItem:
    item_id: str
    category: str
    description: str
    owner: str
    quantity: float
    unit: str
    basis: str


@dataclass(frozen=True, slots=True, kw_only=True)
class UtilityRuleFinding:
    code: str
    severity: str
    subject_id: str
    message: str


@dataclass(frozen=True, slots=True, kw_only=True)
class UtilityServiceReport:
    model_id: str
    utility_code: str
    utility_name: str
    service_node_count: int
    service_connection_count: int
    lateral_count: int
    total_lateral_ft: float
    utility_scope: tuple[ScopeSplitItem, ...]
    contractor_scope: tuple[ScopeSplitItem, ...]
    unresolved_scope: tuple[ScopeSplitItem, ...]
    findings: tuple[UtilityRuleFinding, ...]
    is_complete: bool

    def to_dict(self) -> dict[str, Any]:
        def _ser(items: tuple[ScopeSplitItem, ...]) -> list[dict[str, Any]]:
            return [
                {
                    "item_id": i.item_id,
                    "category": i.category,
                    "description": i.description,
                    "owner": i.owner,
                    "quantity": round(i.quantity, 2),
                    "unit": i.unit,
                    "basis": i.basis,
                }
                for i in items
            ]

        return {
            "model_id": self.model_id,
            "utility_code": self.utility_code,
            "utility_name": self.utility_name,
            "service_node_count": self.service_node_count,
            "service_connection_count": self.service_connection_count,
            "lateral_count": self.lateral_count,
            "total_lateral_ft": round(self.total_lateral_ft, 2),
            "utility_scope": _ser(self.utility_scope),
            "contractor_scope": _ser(self.contractor_scope),
            "unresolved_scope": _ser(self.unresolved_scope),
            "findings": [
                {
                    "code": f.code,
                    "severity": f.severity,
                    "subject_id": f.subject_id,
                    "message": f.message,
                }
                for f in self.findings
            ],
            "is_complete": self.is_complete,
        }


def _polyline_length_m(points: Sequence[Point2D]) -> float:
    return sum(math.hypot(b.x - a.x, b.y - a.y) for a, b in zip(points, points[1:]))


def _resolve_profile(
    model: BuildingModel,
    utility_profile: UtilityRuleProfile | str | None,
) -> UtilityRuleProfile:
    if isinstance(utility_profile, UtilityRuleProfile):
        return utility_profile
    code = utility_profile or str(model.attributes.get("serving_utility", "sce"))
    key = code.strip().lower()
    if key in DEFAULT_UTILITY_PROFILES:
        return DEFAULT_UTILITY_PROFILES[key]
    return UtilityRuleProfile(utility_code=key or "custom", utility_name=code or "Custom Utility")


def build_utility_service_report(
    model: BuildingModel,
    *,
    utility_profile: UtilityRuleProfile | str | None = None,
) -> UtilityServiceReport:
    """Derive utility-vs-contractor scope split and rule checks from BuildingModel."""
    validate_model(model)
    profile = _resolve_profile(model, utility_profile)

    utility_items: list[ScopeSplitItem] = []
    contractor_items: list[ScopeSplitItem] = []
    unresolved_items: list[ScopeSplitItem] = []
    findings: list[UtilityRuleFinding] = []

    def _bucket(item: ScopeSplitItem) -> None:
        if item.owner == "utility":
            utility_items.append(item)
        elif item.owner == "contractor":
            contractor_items.append(item)
        else:
            unresolved_items.append(item)

    for node in model.service_nodes:
        explicit_owner = str(node.attributes.get("scope_owner", "")).strip().lower()
        if node.location_basis == "unresolved":
            findings.append(
                UtilityRuleFinding(
                    code="UNRESOLVED_SERVICE_NODE",
                    severity="warning",
                    subject_id=node.id,
                    message=f"Service node {node.id} has unresolved location: {node.unresolved_reason or 'unknown'}.",
                )
            )
        if node.equipment_type == "source":
            owner = explicit_owner if explicit_owner in SCOPE_OWNERS else ("utility" if profile.utility_owns_transformer else "contractor")
            _bucket(ScopeSplitItem(
                item_id=node.id,
                category="utility_source",
                description=node.name or "Utility source / transformer",
                owner=owner,
                quantity=1.0,
                unit="each",
                basis="explicit_attribute" if explicit_owner in SCOPE_OWNERS else f"{profile.utility_code}_default",
            ))
        elif node.equipment_type == "meter_main":
            owner = explicit_owner if explicit_owner in SCOPE_OWNERS else "contractor"
            _bucket(ScopeSplitItem(
                item_id=node.id,
                category="meter_main",
                description=node.name or "Meter / main service equipment",
                owner=owner,
                quantity=1.0,
                unit="each",
                basis="explicit_attribute" if explicit_owner in SCOPE_OWNERS else f"{profile.utility_code}_default",
            ))
            meter_h = node.attributes.get("meter_centerline_in")
            if isinstance(meter_h, (int, float)):
                if meter_h < profile.meter_centerline_min_in or meter_h > profile.meter_centerline_max_in:
                    findings.append(
                        UtilityRuleFinding(
                            code="METER_HEIGHT_OUT_OF_RANGE",
                            severity="error",
                            subject_id=node.id,
                            message=(
                                f"Meter centerline {meter_h:.1f} in outside {profile.utility_code.upper()} "
                                f"range ({profile.meter_centerline_min_in:.0f}-{profile.meter_centerline_max_in:.0f} in)."
                            ),
                        )
                    )
        else:
            owner = explicit_owner if explicit_owner in SCOPE_OWNERS else "contractor"
            _bucket(ScopeSplitItem(
                item_id=node.id,
                category="service_panelboard",
                description=node.name or "Service distribution panelboard",
                owner=owner,
                quantity=1.0,
                unit="each",
                basis="explicit_attribute" if explicit_owner in SCOPE_OWNERS else "default",
            ))

    total_lateral_ft = 0.0
    for lat in model.plan_service_laterals:
        length_ft = _polyline_length_m(lat.geometry.points) * METERS_TO_FEET
        total_lateral_ft += length_ft
        diameter_in = lat.nominal_diameter_m * METERS_TO_INCHES
        explicit_owner = str(lat.attributes.get("scope_owner", "")).strip().lower()
        conduit_owner = (
            explicit_owner
            if explicit_owner in SCOPE_OWNERS
            else ("contractor" if profile.contractor_owns_trench_and_conduit else "utility")
        )
        _bucket(ScopeSplitItem(
            item_id=f"{lat.id}:conduit",
            category="service_lateral_conduit",
            description=f"{lat.raceway_description} ({diameter_in:.1f} in)",
            owner=conduit_owner,
            quantity=length_ft,
            unit="ft",
            basis="explicit_attribute" if explicit_owner in SCOPE_OWNERS else f"{profile.utility_code}_default",
        ))
        conductor_owner = "utility" if profile.utility_owns_service_conductors else "contractor"
        _bucket(ScopeSplitItem(
            item_id=f"{lat.id}:conductors",
            category="service_lateral_conductors",
            description=f"Service lateral conductors for {lat.id}",
            owner=conductor_owner,
            quantity=length_ft,
            unit="ft",
            basis=f"{profile.utility_code}_default",
        ))
        if diameter_in + 1e-6 < profile.min_lateral_conduit_in:
            findings.append(
                UtilityRuleFinding(
                    code="LATERAL_CONDUIT_UNDERSIZED",
                    severity="error",
                    subject_id=lat.id,
                    message=f"Lateral {lat.id} diameter {diameter_in:.2f} in < {profile.min_lateral_conduit_in:.1f} in minimum.",
                )
            )
        if length_ft > profile.max_lateral_run_without_pullbox_ft and not lat.attributes.get("has_pull_box"):
            findings.append(
                UtilityRuleFinding(
                    code="PULL_BOX_REQUIRED",
                    severity="warning",
                    subject_id=lat.id,
                    message=f"Lateral {lat.id} is {length_ft:.1f} ft (> {profile.max_lateral_run_without_pullbox_ft:.0f} ft limit) without pull box.",
                )
            )
        sweep_in = lat.attributes.get("sweep_radius_in")
        if isinstance(sweep_in, (int, float)) and sweep_in + 1e-6 < profile.min_sweep_radius_in:
            findings.append(
                UtilityRuleFinding(
                    code="SWEEP_RADIUS_TOO_TIGHT",
                    severity="error",
                    subject_id=lat.id,
                    message=f"Lateral {lat.id} sweep {sweep_in:.1f} in < {profile.min_sweep_radius_in:.0f} in minimum.",
                )
            )

    for conn in model.service_connections:
        if conn.specification_status == "unresolved":
            findings.append(
                UtilityRuleFinding(
                    code="UNRESOLVED_SERVICE_CONNECTION",
                    severity="warning",
                    subject_id=conn.id,
                    message=f"Service connection {conn.id} has unresolved feeder spec.",
                )
            )

    has_blocking = any(f.severity == "error" for f in findings) or bool(unresolved_items)
    return UtilityServiceReport(
        model_id=model.model_id,
        utility_code=profile.utility_code,
        utility_name=profile.utility_name,
        service_node_count=len(model.service_nodes),
        service_connection_count=len(model.service_connections),
        lateral_count=len(model.plan_service_laterals),
        total_lateral_ft=total_lateral_ft,
        utility_scope=tuple(utility_items),
        contractor_scope=tuple(contractor_items),
        unresolved_scope=tuple(unresolved_items),
        findings=tuple(findings),
        is_complete=not has_blocking and len(model.service_nodes) > 0,
    )
