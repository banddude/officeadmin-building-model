from __future__ import annotations

from oabm.model import (
    BuildingModel,
    Circuit,
    ElectricalDevice,
    ElectricalEquipment,
    Level,
    Point3,
    Polygon3D,
    Port,
    Pose,
    Space,
    Vector3,
)
from oabm.reports.permit_packet import generate_permit_packet


def _rect(w: float, d: float, z: float = 0.0) -> Polygon3D:
    return Polygon3D(
        points=(
            Point3(x=0.0, y=0.0, z=z),
            Point3(x=w, y=0.0, z=z),
            Point3(x=w, y=d, z=z),
            Point3(x=0.0, y=d, z=z),
        )
    )


def _sample_model(extra_receptacles: int = 0) -> BuildingModel:
    devices = [
        ElectricalDevice(
            id="dev:lt-1",
            device_type="luminaire",
            level_id="lvl:1",
            space_id="space:office-1",
            pose=Pose(position=Point3(x=2.0, y=2.0, z=2.8)),
            attributes={"wattage_w": 40.0, "fixture_mark": "A1"},
        ),
        ElectricalDevice(
            id="dev:rec-1",
            device_type="duplex_receptacle",
            level_id="lvl:1",
            space_id="space:office-1",
            pose=Pose(position=Point3(x=1.0, y=0.2, z=0.45)),
        ),
    ]
    for i in range(extra_receptacles):
        devices.append(
            ElectricalDevice(
                id=f"dev:rec-extra-{i}",
                device_type="duplex_receptacle",
                level_id="lvl:1",
                space_id="space:office-1",
                pose=Pose(position=Point3(x=2.0 + i * 0.5, y=0.2, z=0.45)),
            )
        )
    return BuildingModel(
        model_id="permit-packet-demo",
        levels=(Level(id="lvl:1", name="Level 1", elevation_m=0.0),),
        spaces=(
            Space(
                id="space:office-1",
                name="Open Office",
                level_id="lvl:1",
                footprint=_rect(10.0, 10.0),
                height_m=3.0,
                usage="office",
            ),
        ),
        electrical_equipment=(
            ElectricalEquipment(
                id="eq:lp-1",
                name="LP-1",
                equipment_type="panelboard",
                level_id="lvl:1",
                space_id="space:office-1",
                pose=Pose(position=Point3(x=0.5, y=0.5, z=1.5)),
            ),
        ),
        electrical_devices=tuple(devices),
        ports=(
            Port(id="port:lp1-out-1", owner_id="eq:lp-1", domain="electrical", role="source", direction=Vector3(x=1.0, y=0.0, z=0.0), pose=Pose(position=Point3(x=0.5, y=0.5, z=1.5))),
            Port(id="port:lt1-in", owner_id="dev:lt-1", domain="electrical", role="load", direction=Vector3(x=-1.0, y=0.0, z=0.0), pose=Pose(position=Point3(x=2.0, y=2.0, z=2.8))),
        ),
        circuits=(
            Circuit(
                id="ckt:1",
                name="Office Lighting",
                source_port_id="port:lp1-out-1",
                load_port_ids=("port:lt1-in",),
                circuit_number="1",
                voltage_v=120,
                poles=1,
                load_va=400.0,
            ),
        ),
    )


def test_permit_packet_bundles_all_five_documents_and_tracks_model_changes() -> None:
    base = generate_permit_packet(_sample_model(extra_receptacles=0))
    updated = generate_permit_packet(_sample_model(extra_receptacles=100))

    assert base.load_calc.total_demand_va > 0
    assert len(base.single_line.nodes) >= 1
    assert len(base.voltage_drop_fault.voltage_drop_results) == 1
    assert len(base.voltage_drop_fault.fault_current_results) == 1
    assert base.title24_lighting is not None

    assert updated.load_calc.total_demand_va > base.load_calc.total_demand_va
    md = updated.to_markdown()
    assert "## 1. NEC Load Calculation" in md
    assert "## 2. Panel Schedules" in md
    assert "## 3. Single-Line / Riser Diagram" in md
    assert "## 4. Voltage Drop & Available Fault Current" in md
    assert "## 5. Title 24 Lighting Summary" in md
    assert updated.to_dict()["model_id"] == "permit-packet-demo"
