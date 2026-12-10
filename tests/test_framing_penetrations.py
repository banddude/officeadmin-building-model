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
    Size3,
    Vector3,
)
from oabm.model.structural import StructuralMember
from oabm.routing.framing_penetrations import analyze_framing_penetrations


def _pt(x: float, y: float, z: float) -> Point3:
    return Point3(x=x, y=y, z=z)


def test_framing_penetration_checks_and_nail_plate_counts():
    lvl = Level(id="lvl:1", name="L1", elevation_m=0.0)
    panel = ElectricalEquipment(
        id="eq:p1", name="P1", equipment_type="panelboard", level_id="lvl:1",
        pose=Pose(position=_pt(0.0, 0.0, 1.5)),
    )
    dev1 = ElectricalDevice(
        id="dev:d1", name="D1", device_type="receptacle", level_id="lvl:1",
        pose=Pose(position=_pt(4.0, 0.0, 1.5)),
    )
    dev2 = ElectricalDevice(
        id="dev:d2", name="D2", device_type="receptacle", level_id="lvl:1",
        pose=Pose(position=_pt(4.0, 2.0, 2.5)),
    )
    p_src = Port(
        id="port:p1", owner_id="eq:p1", domain="electrical", role="source",
        direction=Vector3(x=1.0, y=0.0, z=0.0), pose=Pose(position=_pt(0.0, 0.0, 1.5)),
    )
    p_d1 = Port(
        id="port:d1", owner_id="dev:d1", domain="electrical", role="load",
        direction=Vector3(x=-1.0, y=0.0, z=0.0), pose=Pose(position=_pt(4.0, 0.0, 1.5)),
    )
    p_d2 = Port(
        id="port:d2", owner_id="dev:d2", domain="electrical", role="load",
        direction=Vector3(x=-1.0, y=0.0, z=0.0), pose=Pose(position=_pt(4.0, 2.0, 2.5)),
    )
    # 2x4 stud (3.5 in = 0.0889 m deep in Y) centered at x=1.5, y=0.0, z=1.5
    stud = StructuralMember(
        id="str:stud1", kind="stud", level_id="lvl:1",
        pose=Pose(position=_pt(1.5, 0.0, 1.5)),
        size=Size3(x=0.0381, y=0.0889, z=2.7),
        attributes={"load_bearing": True},
    )
    # 2x10 joist (9.25 in = 0.235 m deep in Z) centered at x=2.0, y=2.0, z=2.5
    joist = StructuralMember(
        id="str:joist1", kind="joist", level_id="lvl:1",
        pose=Pose(position=_pt(2.0, 2.0, 2.5)),
        size=Size3(x=0.0381, y=3.0, z=0.235),
    )
    # Header at x=3.0, y=2.0, z=2.5 (boring prohibited)
    header = StructuralMember(
        id="str:hdr1", kind="header", level_id="lvl:1",
        pose=Pose(position=_pt(3.0, 2.0, 2.5)),
        size=Size3(x=0.0889, y=1.0, z=0.235),
    )
    # Route 1: 1.0 in bore through center of 3.5 in load-bearing stud (<= 1.4 in OK, edge = 1.25 -> needs nail plate at 1.25? 1.75-0.5=1.25; shift y slightly to trigger nail plate)
    r1 = Route(
        id="route:r1", route_type="nm",
        start_port_id="port:p1", end_port_id="port:d1",
        centerline=Polyline3D(points=(_pt(0.0, 0.0, 1.5), _pt(1.5, 0.02, 1.5), _pt(4.0, 0.0, 1.5))),
        attributes={"bore_diameter_in": 1.0},
    )
    # Route 2: 1.5 in bore through center of 9.25 in joist (OK) and through header (violation)
    r2 = Route(
        id="route:r2", route_type="emt",
        start_port_id="port:p1", end_port_id="port:d2",
        centerline=Polyline3D(points=(_pt(0.0, 0.0, 1.5), _pt(0.0, 2.0, 2.5), _pt(4.0, 2.0, 2.5))),
        attributes={"bore_diameter_in": 1.5},
    )

    model = BuildingModel(
        model_id="framing-test",
        schema_version="1.4.0",
        levels=(lvl,),
        electrical_equipment=(panel,),
        electrical_devices=(dev1, dev2),
        ports=(p_src, p_d1, p_d2),
        structural_members=(stud, joist, header),
        routes=(r1, r2),
    )

    report = analyze_framing_penetrations(model)
    assert report.total_bores == 3
    assert report.bores_by_kind == {"stud": 1, "joist": 1, "header": 1}
    assert report.violation_count == 1
    assert report.total_nail_plates == 1
    by_member = {p.member_id: p for p in report.penetrations}
    assert by_member["str:stud1"].compliant is True
    assert by_member["str:stud1"].needs_nail_plate is True
    assert by_member["str:joist1"].compliant is True
    assert by_member["str:hdr1"].compliant is False
