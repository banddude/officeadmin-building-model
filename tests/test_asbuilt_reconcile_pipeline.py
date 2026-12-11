"""Tests for end-to-end as-built reconciliation pipeline (#238)."""
from oabm.model import BuildingModel, ElectricalDevice, ElectricalEquipment, Point3, Pose
from oabm.reports.asbuilt_approval_log import FieldRedlineRecord
from oabm.reports.asbuilt_deltas import FieldDelta
from oabm.reports.asbuilt_reconcile_pipeline import reconcile_asbuilt_model


def test_reconcile_asbuilt_model_regenerates_outputs_and_diff():
    design = BuildingModel(
        model_id="asbuilt-demo",
        electrical_equipment=[
            ElectricalEquipment(
                id="pnl-1",
                name="Panel A",
                equipment_type="panelboard",
                pose=Pose(position=Point3(x=0.0, y=0.0, z=1.5)),
            )
        ],
        electrical_devices=[
            ElectricalDevice(
                id="dev-1",
                device_type="duplex_receptacle",
                pose=Pose(position=Point3(x=2.0, y=0.0, z=0.45)),
            )
        ],
    )
    deltas = [
        FieldDelta(
            delta_id="d-1",
            kind="move_device",
            target_id="dev-1",
            source_ref="photo-014.jpg",
            new_position=Point3(x=2.2, y=0.0, z=0.45),
            evidence_kind="photo",
        )
    ]
    redlines = [
        FieldRedlineRecord(
            redline_id="rl-1",
            entity_id="dev-1",
            change_kind="relocate",
            displacement_m=0.20,
            field_note="Shifted 8 in around stud",
        )
    ]
    rec = reconcile_asbuilt_model(design, deltas, redlines=redlines)
    assert len(rec.apply_result.applied) == 1
    assert rec.approval_register.ready_for_closeout is True
    assert rec.design_vs_asbuilt_diff.changed_count == 1
    assert len(rec.asbuilt_quantities.items) >= 1
    assert "# As-Built Model Reconciliation" in rec.to_markdown()
