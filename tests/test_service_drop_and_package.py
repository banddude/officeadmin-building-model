from __future__ import annotations

from oabm.electrical.service_drop_and_package import (
    OverheadServiceDropSpec,
    build_utility_service_package,
    plan_overhead_service_drop,
)
from oabm.electrical.service_lateral import ServiceLateralSpec
from oabm.model import BuildingModel, Level


def test_overhead_service_drop_clearance_and_mast_bracing() -> None:
    plan = plan_overhead_service_drop(
        OverheadServiceDropSpec(
            service_amps=200,
            voltage_v=240,
            phases=1,
            crossing_surface="public_roadway_or_truck_yard",
            eave_height_ft=15.0,
            proposed_attachment_height_ft=18.5,
            span_length_ft=60.0,
            utility="SCE",
        )
    )
    assert plan.clearance_ok is True
    assert plan.min_clearance_ft == 18.0
    assert plan.requires_roof_mast is True
    assert plan.mast_trade_size == '2"'
    assert plan.guy_wire_or_brace_required is True


def test_utility_service_package_combines_scope_split_and_lateral_trench_handoff() -> None:
    model = BuildingModel(
        model_id="svc-pkg-demo",
        levels=(Level(id="lvl:1", name="Level 1", elevation_m=0.0),),
    )
    pkg = build_utility_service_package(
        model,
        utility_profile="SCE",
        lateral_spec=ServiceLateralSpec(
            utility="SCE",
            service_amps=400,
            voltage=480,
            phase_count=3,
            length_ft=120.0,
        ),
    )
    assert pkg.utility_report is not None
    assert pkg.lateral_plan is not None
    assert pkg.trench_handoff is not None
    assert pkg.trench_handoff.length_ft == 120.0
    assert pkg.to_dict()["trench_handoff"] is not None
