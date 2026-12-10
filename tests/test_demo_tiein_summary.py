"""Unit tests for demo, relocation, and tie-in scope report."""
from __future__ import annotations

from oabm.model import (
    Vector3,
    BuildingModel,
    Circuit,
    ElectricalDevice,
    ElectricalEquipment,
    Level,
    Point3,
    Polyline3D,
    Port,
    Pose,
    Route,
)
from oabm.qa.takeoff_comparison import SCOPE_STATUSES
from oabm.reports.demo_tiein_summary import (
    DEMO_TIEIN_VERSION,
    derive_demo_tiein_summary,
)


def _pt(x: float, y: float, z: float) -> Point3:
    return Point3(x=x, y=y, z=z)


def _sample_model() -> BuildingModel:
    return BuildingModel(
        model_id="demo-tiein-sample",
        levels=(Level(id="lvl:1", name="Level 1", elevation_m=0.0),),
        electrical_equipment=(
            ElectricalEquipment(
                id="eq:panel-e",
                name="(E) Panel LP-1",
                equipment_type="panelboard",
                pose=Pose(position=_pt(0.0, 0.0, 1.5)),
                level_id="lvl:1",
            ),
            ElectricalEquipment(
                id="eq:disc-d",
                name="(D) Old Disconnect",
                equipment_type="disconnect",
                pose=Pose(position=_pt(2.0, 0.0, 1.5)),
                level_id="lvl:1",
                attributes={"scope_status": "removed"},
            ),
        ),
        electrical_devices=(
            ElectricalDevice(
                id="dev:new-rec",
                name="Receptacle R1",
                device_type="receptacle",
                pose=Pose(position=_pt(4.0, 0.0, 0.45)),
                level_id="lvl:1",
            ),
            ElectricalDevice(
                id="dev:reloc-sw",
                name="(R) Switch S1",
                device_type="switch",
                pose=Pose(position=_pt(3.0, 0.0, 1.2)),
                level_id="lvl:1",
            ),
        ),
        ports=(
            Port(id="port:panel-e-out", owner_id="eq:panel-e", domain="electrical", role="source", direction=Vector3(x=1.0, y=0.0, z=0.0), pose=Pose(position=_pt(0.0, 0.0, 1.5))),
            Port(id="port:rec-in", owner_id="dev:new-rec", domain="electrical", role="load", direction=Vector3(x=-1.0, y=0.0, z=0.0), pose=Pose(position=_pt(4.0, 0.0, 0.45))),
            Port(id="port:disc-in", owner_id="eq:disc-d", domain="electrical", role="load", direction=Vector3(x=-1.0, y=0.0, z=0.0), pose=Pose(position=_pt(2.0, 0.0, 1.5))),
        ),
        routes=(
            Route(
                id="route:new-feeder",
                name="New EMT Feed",
                route_type="emt",
                start_port_id="port:panel-e-out",
                end_port_id="port:rec-in",
                centerline=Polyline3D(points=(_pt(0.0, 0.0, 1.5), _pt(4.0, 0.0, 0.45))),
            ),
            Route(
                id="route:demo-run",
                name="(D) Old Conduit",
                route_type="emt",
                start_port_id="port:panel-e-out",
                end_port_id="port:disc-in",
                centerline=Polyline3D(points=(_pt(0.0, 0.0, 1.5), _pt(2.0, 0.0, 1.5))),
            ),
        ),
        circuits=(
            Circuit(
                id="ckt:1",
                name="Ckt 1",
                source_port_id="port:panel-e-out",
                load_port_ids=("port:rec-in",),
                voltage_v=120.0,
                poles=1,
                route_ids=("route:new-feeder",),
                attributes={"tie_in_constraints": ["after_hours_shutdown"]},
            ),
        ),
    )


def test_demo_and_tiein_classification_and_default_new():
    summary = derive_demo_tiein_summary(_sample_model())
    assert summary.version == DEMO_TIEIN_VERSION
    assert summary.status_counts[SCOPE_STATUSES[2]] == 1
    assert summary.status_counts["removed"] == 2
    assert summary.status_counts["relocated"] == 1
    assert summary.status_counts["new"] == 3
    assert summary.demo_raceway_length_m == 2.0

    demo_ids = {item.entity_id for item in summary.demo_items}
    assert demo_ids == {"eq:disc-d", "dev:reloc-sw", "route:demo-run"}
    reloc = next(i for i in summary.demo_items if i.entity_id == "dev:reloc-sw")
    assert reloc.requires_safe_off is True
    assert reloc.disposal_required is False

    tie_kinds = {(t.tie_in_kind, t.new_entity_id, t.existing_entity_id) for t in summary.tie_ins}
    assert ("circuit_to_existing", "ckt:1", "eq:panel-e") in tie_kinds
    assert ("route_to_existing", "route:new-feeder", "eq:panel-e") in tie_kinds
    ckt_tie = next(t for t in summary.tie_ins if t.new_entity_id == "ckt:1")
    assert "after_hours_shutdown" in ckt_tie.constraints
    assert summary.to_dict()["demo_raceway_length_m"] == 2.0


def test_demo_tiein_preserve_unresolved_default():
    summary = derive_demo_tiein_summary(_sample_model(), default_when_silent="unresolved")
    assert summary.status_counts["unresolved"] == 3
    assert summary.status_counts["new"] == 0
    assert summary.tie_ins == ()
