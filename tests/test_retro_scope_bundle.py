from __future__ import annotations

from oabm.electrical.tiein_feasibility import ExistingPanelState, ProposedTieInLoad
from oabm.model import BuildingModel, ElectricalEquipment, Level, Point3, Pose
from oabm.reports.retro_scope_bundle import (
    build_retro_scope_bundle,
    classify_callout_tag,
)


def test_classify_callout_tag_end_and_silent_default() -> None:
    assert classify_callout_tag("(D) Strip old feeder") == "demo"
    assert classify_callout_tag("(E) Main gear stays") == "existing_to_remain"
    assert classify_callout_tag("(R) Shift jbox 2m north") == "relocate"
    assert classify_callout_tag("(N) Subpanel SP-9") == "new"
    assert classify_callout_tag("Wall outlet at 450mm") == "new"


def test_build_retro_scope_bundle_combines_demo_and_tiein() -> None:
    model = BuildingModel(
        model_id="retro-ti-synth",
        levels=(Level(id="lvl:1", name="Level 1", elevation_m=0.0),),
        electrical_equipment=(
            ElectricalEquipment(
                id="eq:old-lp",
                name="OLD-LP",
                equipment_type="panelboard",
                level_id="lvl:1",
                pose=Pose(position=Point3(x=1.0, y=1.0, z=1.5)),
                attributes={"scope_status": "demo"},
            ),
        ),
    )
    panel = ExistingPanelState(
        panel_id="eq:main-gear",
        name="MG-1",
        voltage_v=480,
        phases=3,
        bus_rating_a=400,
        main_ocpd_a=400,
        total_spaces=42,
        used_spaces=30,
        existing_demand_va=120000.0,
    )
    loads = (
        ProposedTieInLoad(
            load_id="load-99",
            description="Added equipment feed",
            voltage_v=480,
            phases=3,
            poles_required=3,
            demand_va=14400.0,
            continuous=True,
        ),
    )
    bundle = build_retro_scope_bundle(
        model,
        callouts=("(E) MG-1", "(D) Retired feed", "Subpanel SP-9"),
        tiein_requests=((panel, loads),),
    )
    assert bundle.blocking_tiein_count == 0
    assert len(bundle.tiein_checks) == 1
    assert bundle.tiein_checks[0].feasible is True
    assert [s for _, s in bundle.classified_callouts] == ["existing_to_remain", "demo", "new"]
    assert bundle.to_dict()["model_id"] == "retro-ti-synth"
