from __future__ import annotations

from oabm.model import BuildingModel, ElectricalDevice, ElectricalEquipment, Level, Point3, Pose
from oabm.reports.change_order_summary import build_change_order_scope


def test_change_order_scope_tracks_adds_removes_and_relocations():
    lvl = (Level(id="L1", name="Level 1", elevation_m=0.0),)
    base = BuildingModel(
        model_id="rev-0",
        levels=lvl,
        electrical_equipment=(
            ElectricalEquipment(id="eq:p1", name="Panel A", equipment_type="panelboard", level_id="L1", pose=Pose(position=Point3(x=0.0, y=0.0, z=1.5))),
        ),
        electrical_devices=(
            ElectricalDevice(id="dev:1", name="Rec 1", device_type="receptacle", level_id="L1", pose=Pose(position=Point3(x=2.0, y=0.0, z=0.45))),
            ElectricalDevice(id="dev:2", name="Rec 2", device_type="receptacle", level_id="L1", pose=Pose(position=Point3(x=4.0, y=0.0, z=0.45))),
        ),
    )
    rev = BuildingModel(
        model_id="rev-1",
        levels=lvl,
        electrical_equipment=(
            ElectricalEquipment(id="eq:p1", name="Panel A", equipment_type="panelboard", level_id="L1", pose=Pose(position=Point3(x=0.0, y=0.0, z=1.5))),
        ),
        electrical_devices=(
            # dev:1 moved by 1.0m, dev:2 removed, dev:3 and dev:4 added.
            ElectricalDevice(id="dev:1", name="Rec 1", device_type="receptacle", level_id="L1", pose=Pose(position=Point3(x=3.0, y=0.0, z=0.45))),
            ElectricalDevice(id="dev:3", name="Rec 3", device_type="receptacle", level_id="L1", pose=Pose(position=Point3(x=6.0, y=0.0, z=0.45))),
            ElectricalDevice(id="dev:4", name="Troffer 1", device_type="luminaire", level_id="L1", pose=Pose(position=Point3(x=5.0, y=2.0, z=2.7))),
        ),
    )

    summary = build_change_order_scope(base, rev)
    payload = summary.to_dict()
    assert payload["added_count"] == 2
    assert payload["removed_count"] == 1
    assert payload["relocated_count"] == 1
    assert payload["net_counts_by_category"] == {"luminaire": 1, "receptacle": 0}
    md = summary.to_markdown()
    assert "relocate" in md and "dev:1" in md
