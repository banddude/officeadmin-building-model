"""Unit tests for applying field as-built deltas back into BuildingModel."""
from __future__ import annotations

from oabm.model import (
    BuildingModel,
    ElectricalDevice,
    ElectricalEquipment,
    Level,
    Point3,
    Polyline3D,
    Port,
    Pose,
    Route,
    Vector3,
)
from oabm.reports.asbuilt_deltas import (
    ASBUILT_DELTAS_VERSION,
    FieldDelta,
    apply_asbuilt_deltas,
)


def _pt(x: float, y: float, z: float) -> Point3:
    return Point3(x=x, y=y, z=z)


def _base_model() -> BuildingModel:
    return BuildingModel(
        model_id="job-design-v1",
        levels=(Level(id="lvl:1", name="Level 1", elevation_m=0.0),),
        electrical_equipment=(
            ElectricalEquipment(
                id="eq:p1",
                name="Panel A",
                equipment_type="panelboard",
                pose=Pose(position=_pt(0.0, 0.0, 1.5)),
                level_id="lvl:1",
            ),
        ),
        electrical_devices=(
            ElectricalDevice(
                id="dev:r1",
                name="Outlet 1",
                device_type="receptacle",
                pose=Pose(position=_pt(3.0, 0.0, 0.45)),
                level_id="lvl:1",
            ),
        ),
        ports=(
            Port(id="port:p1-out", owner_id="eq:p1", domain="electrical", role="source", direction=Vector3(x=1.0, y=0.0, z=0.0), pose=Pose(position=_pt(0.0, 0.0, 1.5))),
            Port(id="port:r1-in", owner_id="dev:r1", domain="electrical", role="load", direction=Vector3(x=-1.0, y=0.0, z=0.0), pose=Pose(position=_pt(3.0, 0.0, 0.45))),
        ),
        routes=(
            Route(
                id="route:r1",
                name="Run 1",
                route_type="emt",
                start_port_id="port:p1-out",
                end_port_id="port:r1-in",
                centerline=Polyline3D(points=(_pt(0.0, 0.0, 1.5), _pt(3.0, 0.0, 0.45))),
            ),
        ),
    )


def test_apply_asbuilt_move_reroute_and_method_change():
    model = _base_model()
    new_pos = _pt(3.5, 1.0, 0.45)
    deltas = (
        FieldDelta(
            delta_id="fd:1",
            kind="move_device",
            target_id="dev:r1",
            source_ref="photo:field-001",
            note="Shifted past column",
            new_position=new_pos,
            evidence_kind="photo",
        ),
        FieldDelta(
            delta_id="fd:2",
            kind="reroute",
            target_id="route:r1",
            source_ref="scan:field-002",
            new_centerline=Polyline3D(points=(_pt(0.0, 0.0, 1.5), _pt(3.5, 0.0, 1.5), new_pos)),
            evidence_kind="lidar_scan",
        ),
        FieldDelta(
            delta_id="fd:3",
            kind="change_route_type",
            target_id="route:r1",
            source_ref="voice:field-003",
            new_route_type="mc",
            evidence_kind="voice_note",
        ),
        FieldDelta(
            delta_id="fd:4",
            kind="update_attribute",
            target_id="dev:r1",
            source_ref="note:field-004",
            attribute_key="added_pull_box",
            attribute_value=True,
        ),
        FieldDelta(
            delta_id="fd:missing",
            kind="move_device",
            target_id="dev:does-not-exist",
            source_ref="note:field-005",
            new_position=_pt(1.0, 1.0, 1.0),
        ),
    )
    res = apply_asbuilt_deltas(model, deltas)
    assert res.version == ASBUILT_DELTAS_VERSION
    assert res.asbuilt_model.model_id == "job-design-v1-asbuilt"
    assert len(res.applied) == 4
    assert res.unmatched_delta_ids == ("fd:missing",)
    dev = res.asbuilt_model.electrical_devices[0]
    assert dev.pose.position == new_pos
    assert dev.attributes["added_pull_box"] is True
    assert any(p.source_id == "photo:field-001" for p in dev.provenance)
    rt = res.asbuilt_model.routes[0]
    assert rt.route_type == "mc"
    assert len(rt.centerline.points) == 3
    assert res.to_dict()["asbuilt_model_id"] == "job-design-v1-asbuilt"
