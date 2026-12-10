from __future__ import annotations

from oabm.model import (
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
    Vector3,
)
from oabm.reports.single_line import build_single_line_diagram


def _pt(x: float, y: float, z: float) -> Point3:
    return Point3(x=x, y=y, z=z)


def test_single_line_diagram_hierarchy_and_mermaid():
    lvl = Level(id="lvl:1", name="L1", elevation_m=0.0)
    mdp = ElectricalEquipment(
        id="eq:mdp", name="MDP", equipment_type="switchboard", level_id="lvl:1",
        pose=Pose(position=_pt(0.0, 0.0, 1.5)),
        attributes={"voltage": 208, "phases": 3, "bus_amps": 400},
    )
    lp1 = ElectricalEquipment(
        id="eq:lp1", name="LP-1", equipment_type="panelboard", level_id="lvl:1",
        pose=Pose(position=_pt(10.0, 0.0, 1.5)),
        attributes={"voltage": 208, "phases": 3, "bus_amps": 200},
    )
    orphan = ElectricalEquipment(
        id="eq:spare", name="SPARE", equipment_type="panelboard", level_id="lvl:1",
        pose=Pose(position=_pt(15.0, 0.0, 1.5)),
    )
    dev = ElectricalDevice(
        id="dev:r1", name="R1", device_type="receptacle", level_id="lvl:1",
        pose=Pose(position=_pt(12.0, 2.0, 0.45)),
    )
    p_mdp = Port(
        id="port:mdp", owner_id="eq:mdp", domain="electrical", role="source",
        direction=Vector3(x=1.0, y=0.0, z=0.0), pose=Pose(position=_pt(0.0, 0.0, 1.5)),
    )
    p_lp1_in = Port(
        id="port:lp1_in", owner_id="eq:lp1", domain="electrical", role="load",
        direction=Vector3(x=-1.0, y=0.0, z=0.0), pose=Pose(position=_pt(10.0, 0.0, 1.5)),
    )
    p_lp1_out = Port(
        id="port:lp1_out", owner_id="eq:lp1", domain="electrical", role="source",
        direction=Vector3(x=1.0, y=0.0, z=0.0), pose=Pose(position=_pt(10.0, 0.0, 1.5)),
    )
    p_r1 = Port(
        id="port:r1", owner_id="dev:r1", domain="electrical", role="load",
        direction=Vector3(x=-1.0, y=0.0, z=0.0), pose=Pose(position=_pt(12.0, 2.0, 0.45)),
    )
    feeder_route = Route(
        id="route:f1", route_type="emt",
        start_port_id="port:mdp", end_port_id="port:lp1_in",
        centerline=Polyline3D(points=(_pt(0.0, 0.0, 1.5), _pt(10.0, 0.0, 1.5))),
    )
    feeder_ckt = Circuit(
        id="ckt:f1", name="Feeder LP-1",
        source_port_id="port:mdp", load_port_ids=("port:lp1_in",),
        voltage_v=208.0, poles=3, route_ids=("route:f1",),
        attributes={"breaker_amps": 200, "wire_spec": "3#3/0 Cu + #6G", "conduit_spec": "2 in EMT"},
    )
    branch_ckt = Circuit(
        id="ckt:b1", name="Receptacles 1",
        source_port_id="port:lp1_out", load_port_ids=("port:r1",),
        voltage_v=120.0, poles=1, load_va=1800.0,
    )
    model = BuildingModel(
        model_id="sld-test",
        levels=(lvl,),
        electrical_equipment=(mdp, lp1, orphan),
        electrical_devices=(dev,),
        ports=(p_mdp, p_lp1_in, p_lp1_out, p_r1),
        routes=(feeder_route,),
        circuits=(feeder_ckt, branch_ckt),
    )

    sld = build_single_line_diagram(model)
    assert sld.root_node_ids == ("eq:mdp",)
    assert sld.orphan_equipment_ids == ("eq:spare",)
    assert len(sld.edges) == 1
    assert sld.edges[0].ampacity_a == 200.0
    assert sld.edges[0].length_ft is not None and sld.edges[0].length_ft > 30.0
    by_id = {n.node_id: n for n in sld.nodes}
    assert by_id["eq:lp1"].connected_va == 1800.0
    assert by_id["eq:lp1"].branch_circuit_count == 1
    mmd = sld.to_mermaid()
    assert "flowchart TD" in mmd
    assert "3#3/0 Cu + #6G" in mmd
