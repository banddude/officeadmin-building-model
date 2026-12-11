from oabm.importers.cad_and_photo_inputs import (
    SitePhotoObservation,
    import_dxf_ascii,
    import_site_photo_observations,
    ingest_project_sources,
)
from oabm.importers.source_merge import SourceLayer
from oabm.model import BuildingModel, ElectricalEquipment, Point3, Pose, Provenance


SAMPLE_DXF = "\n".join([
    "0", "SECTION", "2", "ENTITIES",
    "0", "INSERT", "8", "E-POWR-PNL", "2", "PANEL_LA", "10", "10.0", "20", "20.0", "30", "4.0",
    "0", "INSERT", "8", "E-LITE", "2", "LT_2X4", "10", "12.0", "20", "18.0", "30", "9.0",
    "0", "ENDSEC", "0", "EOF",
])


def test_dxf_photo_and_multi_source_ingest_precedence() -> None:
    cad_model = import_dxf_ascii(SAMPLE_DXF, model_id="JOB-1", source_id="arch-cad", units="ft")
    assert len(cad_model.electrical_equipment) == 1
    assert len(cad_model.electrical_devices) == 1
    assert cad_model.electrical_equipment[0].name == "PANEL_LA"
    assert abs(cad_model.electrical_equipment[0].pose.position.x - 3.048) < 0.01

    photo_obs = [
        SitePhotoObservation(
            observation_id="obs-1",
            entity_id="panel-main",
            entity_kind="equipment",
            category="panelboard",
            name="Existing Panel M1",
            x_m=1.2,
            y_m=2.4,
            z_m=1.5,
            photo_uri="site://photos/panel_m1.jpg",
            captured_at="day-1",
            notes="200A existing enclosure",
            attributes={"bus_amps": 200},
        )
    ]
    photo_model = import_site_photo_observations(photo_obs, model_id="JOB-1", source_id="site-photos")
    assert len(photo_model.electrical_equipment) == 1
    assert photo_model.electrical_equipment[0].attributes["existing_condition"] is True

    revit_model = BuildingModel(
        model_id="JOB-1",
        electrical_equipment=(
            ElectricalEquipment(
                id="panel-main",
                equipment_type="panelboard",
                name="Panel M1 (Revit)",
                pose=Pose(position=Point3(x=1.25, y=2.45, z=1.5)),
                attributes={"bus_amps": 225, "voltage": "120/208V"},
                provenance=(Provenance(source_id="revit-mep", source_kind="revit"),),
            ),
        ),
    )
    merged = ingest_project_sources(
        model_id="JOB-1",
        layers=[SourceLayer(source_id="revit-mep", source_kind="revit", model=revit_model)],
        dxf_sources={"arch-cad": (SAMPLE_DXF, "ft")},
        photo_observations={"site-photos": photo_obs},
    )
    eq_by_id = {e.id: e for e in merged.merged_model.electrical_equipment}
    assert "panel-main" in eq_by_id
    assert eq_by_id["panel-main"].attributes["bus_amps"] == 225
    assert len(merged.conflicts) >= 1
    assert len(merged.merged_model.electrical_devices) == 1
