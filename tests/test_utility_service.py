from __future__ import annotations

from oabm.model import BuildingModel, Point2D
from oabm.model.site import (
    PlanServiceLateral,
    ServiceConnection,
    ServiceNode,
    SiteFeature,
    SitePlanGeometry,
    SiteSourceEvidence,
)
from oabm.reports.utility_service import build_utility_service_report


def _service_model(*, lateral_len_m: float = 20.0, dia_m: float = 0.1016, meter_h: float = 60.0) -> BuildingModel:
    ev = (
        SiteSourceEvidence(
            source_id="src:site1",
            sha256="a" * 64,
            page=1,
            sheet_id="E0.1",
            model_frame_id='model',
            source_units="m",
            drawing_units="m",
            scale_denominator=1.0,
            region=(-10.0, -100.0, 100.0, 10.0),
            source_to_model=(1.0, 0.0, 0.0, -1.0, 0.0, 0.0),
        ),
    )
    prop = SiteFeature(
        id="site:prop",
        kind="property_boundary",
        status="existing",
        evidence=ev,
        geometry=SitePlanGeometry(
            kind="polygon",
            points=(
                Point2D(x=0.0, y=0.0),
                Point2D(x=lateral_len_m, y=0.0),
                Point2D(x=lateral_len_m, y=40.0),
                Point2D(x=0.0, y=40.0),
            ),
        ),
    )
    intercept = SiteFeature(
        id="site:intercept",
        kind="utility_intercept",
        status="proposed",
        evidence=ev,
        geometry=SitePlanGeometry(kind="point", points=(Point2D(x=lateral_len_m, y=10.0),)),
    )
    src = ServiceNode(
        id="svc:xfmr",
        name="Utility Padmount",
        equipment_type="source",
        location_basis="plan_only",
        plan_position=Point2D(x=0.0, y=10.0),
        unresolved_reason="plan-only XY",
        evidence=ev,
    )
    meter = ServiceNode(
        id="svc:meter",
        name="400A Meter Main",
        equipment_type="meter_main",
        location_basis="plan_only",
        plan_position=Point2D(x=lateral_len_m, y=10.0),
        unresolved_reason="plan-only XY",
        evidence=ev,
        attributes={"meter_centerline_in": meter_h},
    )
    conn = ServiceConnection(
        id="sconn:1",
        source_node_id="svc:xfmr",
        target_node_id="svc:meter",
        specification_status="unresolved",
    )
    lat = PlanServiceLateral(
        id="lat:1",
        source_node_id="svc:xfmr",
        intercept_id="site:intercept",
        property_boundary_id="site:prop",
        geometry=SitePlanGeometry(
            kind="polyline",
            points=(Point2D(x=0.0, y=10.0), Point2D(x=lateral_len_m, y=10.0)),
        ),
        nominal_diameter_m=dia_m,
        raceway_description="4 in PVC Sch 40",
        attributes={"sweep_radius_in": 36.0},
    )
    return BuildingModel(
        model_id="util-test",
        schema_version="1.8.0",
        site_features=(prop, intercept),
        service_nodes=(src, meter),
        service_connections=(conn,),
        plan_service_laterals=(lat,),
    )


def test_utility_scope_split_and_compliant_sce_run():
    model = _service_model(lateral_len_m=20.0, dia_m=0.1016, meter_h=60.0)
    report = build_utility_service_report(model, utility_profile="sce")

    assert report.utility_code == "sce"
    assert report.is_complete is True
    assert {i.category for i in report.utility_scope} == {"utility_source", "service_lateral_conductors"}
    assert {i.category for i in report.contractor_scope} == {"meter_main", "service_lateral_conduit"}
    assert any(f.code == "UNRESOLVED_SERVICE_CONNECTION" for f in report.findings)
    assert not any(f.severity == "error" for f in report.findings)


def test_ladwp_rule_violations_flagged():
    model = _service_model(lateral_len_m=40.0, dia_m=0.0508, meter_h=80.0)
    report = build_utility_service_report(model, utility_profile="ladwp")

    codes = {f.code for f in report.findings}
    assert "LATERAL_CONDUIT_UNDERSIZED" in codes
    assert "PULL_BOX_REQUIRED" in codes
    assert "METER_HEIGHT_OUT_OF_RANGE" in codes
    assert report.is_complete is False
