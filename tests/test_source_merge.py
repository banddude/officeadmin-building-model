from __future__ import annotations

from oabm.importers.source_merge import SourceLayer, merge_source_models
from oabm.model import (
    BuildingModel,
    ElectricalDevice,
    ElectricalEquipment,
    Level,
    Point3,
    Pose,
    Provenance,
)


def _lvl() -> tuple[Level, ...]:
    return (Level(id="L1", name="Level 1", elevation_m=0.0),)


def test_multi_source_merge_field_precedence_and_provenance():
    pdf_model = BuildingModel(
        model_id="pdf-src",
        levels=_lvl(),
        electrical_equipment=(
            ElectricalEquipment(
                id="eq:p1",
                name="Panel A",
                equipment_type="panelboard",
                level_id="L1",
                pose=Pose(position=Point3(x=1.0, y=2.0, z=1.5)),
                attributes={"bus_amps": 200, "voltage_v": 208},
                provenance=(Provenance(source_id="pdf:E1.0", source_kind="pdf", derivation="observed"),),
            ),
        ),
        electrical_devices=(
            ElectricalDevice(
                id="dev:r1",
                name="Duplex 1",
                device_type="receptacle",
                level_id="L1",
                pose=Pose(position=Point3(x=4.0, y=1.0, z=0.45)),
                attributes={"circuit": "1"},
            ),
        ),
    )
    lidar_model = BuildingModel(
        model_id="lidar-src",
        levels=_lvl(),
        electrical_equipment=(
            ElectricalEquipment(
                id="eq:p1",
                name="Panel A (Scan)",
                equipment_type="panelboard",
                level_id="L1",
                pose=Pose(position=Point3(x=1.12, y=2.05, z=1.52)),
                attributes={"bus_amps": 100, "scan_confidence": 0.96},
                provenance=(Provenance(source_id="lidar:scan1", source_kind="lidar", derivation="observed"),),
            ),
        ),
        electrical_devices=(
            ElectricalDevice(
                id="dev:r2",
                name="Field Receptacle",
                device_type="receptacle",
                level_id="L1",
                pose=Pose(position=Point3(x=6.0, y=2.0, z=0.45)),
            ),
        ),
    )
    revit_model = BuildingModel(
        model_id="revit-src",
        levels=_lvl(),
        electrical_equipment=(
            ElectricalEquipment(
                id="eq:p1",
                name="Panel A",
                equipment_type="panelboard",
                level_id="L1",
                pose=Pose(position=Point3(x=1.02, y=2.0, z=1.5)),
                attributes={"bus_amps": 225, "aic_ka": 22},
            ),
        ),
    )

    res = merge_source_models(
        [
            SourceLayer(source_id="src:pdf", source_kind="pdf", model=pdf_model),
            SourceLayer(source_id="src:lidar", source_kind="lidar", model=lidar_model),
            SourceLayer(source_id="src:revit", source_kind="revit", model=revit_model),
        ],
        model_id="reconciled",
    )

    assert res.source_order == ("src:revit", "src:lidar", "src:pdf")
    panel = res.merged_model.electrical_equipment[0]
    # LiDAR wins spatial pose over Revit and PDF.
    assert panel.pose.position == Point3(x=1.12, y=2.05, z=1.52)
    # Revit wins electrical attributes (bus_amps=225), while non-conflicting
    # attributes from PDF (voltage_v) and LiDAR (scan_confidence) are preserved.
    assert panel.attributes["bus_amps"] == 225
    assert panel.attributes["voltage_v"] == 208
    assert panel.attributes["aic_ka"] == 22
    assert panel.attributes["scan_confidence"] == 0.96
    # All provenance sources retained.
    prov_ids = {p.source_id for p in panel.provenance}
    assert {"src:revit", "src:lidar", "src:pdf", "pdf:E1.0", "lidar:scan1"} <= prov_ids
    # Devices from both PDF and LiDAR are unioned.
    assert {d.id for d in res.merged_model.electrical_devices} == {"dev:r1", "dev:r2"}
    # Conflicts recorded for pose and bus_amps.
    fields = {(c.entity_id, c.field_name, c.winning_source_kind) for c in res.conflicts}
    assert ("eq:p1", "pose", "lidar") in fields
    assert ("eq:p1", "attributes.bus_amps", "revit") in fields
    payload = res.to_dict()
    assert payload["conflict_count"] >= 2
