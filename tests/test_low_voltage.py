"""Unit tests for low-voltage, security, and fire-alarm planning."""
from __future__ import annotations

from oabm.electrical.low_voltage import (
    LOW_VOLTAGE_VERSION,
    derive_low_voltage_plan,
)
from oabm.model import (
    BuildingModel,
    ElectricalDevice,
    ElectricalEquipment,
    Level,
    Point3,
    Pose,
)


def _pt(x: float, y: float, z: float) -> Point3:
    return Point3(x=x, y=y, z=z)


def test_low_voltage_plan_fire_alarm_data_stub_and_head_ends():
    model = BuildingModel(
        model_id="lv-demo",
        levels=(Level(id="lvl:1", name="Level 1", elevation_m=0.0),),
        electrical_equipment=(
            ElectricalEquipment(
                id="eq:facp-1",
                name="FACP-1",
                equipment_type="facp",
                pose=Pose(position=_pt(0.0, 0.0, 1.5)),
                level_id="lvl:1",
            ),
            ElectricalEquipment(
                id="eq:idf-1",
                name="IDF Rack",
                equipment_type="idf_rack",
                pose=Pose(position=_pt(2.0, 0.0, 1.5)),
                level_id="lvl:1",
            ),
            ElectricalEquipment(
                id="eq:lp-1",
                name="Panel LP-1",
                equipment_type="panelboard",
                pose=Pose(position=_pt(4.0, 0.0, 1.5)),
                level_id="lvl:1",
            ),
        ),
        electrical_devices=(
            ElectricalDevice(
                id="dev:fa-1",
                device_type="horn_strobe",
                pose=Pose(position=_pt(1.0, 2.0, 2.4)),
                level_id="lvl:1",
                attributes={"in_plenum": True, "fire_rated_penetration": True},
            ),
            ElectricalDevice(
                id="dev:data-1",
                device_type="data_jack",
                pose=Pose(position=_pt(3.0, 2.0, 0.45)),
                level_id="lvl:1",
            ),
            ElectricalDevice(
                id="dev:cam-1",
                device_type="camera",
                pose=Pose(position=_pt(5.0, 2.0, 2.8)),
                level_id="lvl:1",
                attributes={"cabling_in_scope": True, "plenum_rated": True},
            ),
        ),
    )

    plan = derive_low_voltage_plan(model)
    assert plan.version == LOW_VOLTAGE_VERSION
    assert plan.counts_by_domain == {"cctv": 1, "data": 1, "fire_alarm": 1}
    assert plan.firestop_penetration_count == 1
    assert len(plan.head_ends) == 2

    by_id = {d.device_id: d for d in plan.devices}
    assert by_id["dev:fa-1"].cable_type == "FPLP"
    assert by_id["dev:fa-1"].nfpa72_applicable is True
    assert by_id["dev:fa-1"].firestop_required is True

    assert by_id["dev:data-1"].scope_mode == "stub_up_only"
    assert by_id["dev:data-1"].pathway == "conduit_stub_up_to_ceiling"
    assert by_id["dev:data-1"].cable_type is None

    assert by_id["dev:cam-1"].scope_mode == "full_cabling"
    assert by_id["dev:cam-1"].cable_type == "Cat6_CMP_PoE"
    assert plan.to_dict()["firestop_penetration_count"] == 1
