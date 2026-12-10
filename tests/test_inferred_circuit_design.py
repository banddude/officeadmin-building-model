from __future__ import annotations

from oabm.electrical.inferred_circuit_design import (
    CandidatePanelZone,
    design_inferred_panel_and_circuits,
)
from oabm.model import BuildingModel, ElectricalDevice, Level, Point3, Pose, Provenance


def test_architectural_only_model_proposes_inferred_panel_and_circuits():
    obs_prov = (Provenance(source_id="pdf:A240", source_kind="pdf", derivation="observed"),)
    devices = tuple(
        ElectricalDevice(
            id=f"dev:rec-{i}",
            name=f"Receptacle {i}",
            device_type="receptacle",
            level_id="L1",
            pose=Pose(position=Point3(x=float(i), y=2.0, z=0.45)),
            provenance=obs_prov,
        )
        for i in range(1, 11)
    ) + (
        ElectricalDevice(
            id="dev:lt-1",
            name="Ceiling Troffer 1",
            device_type="luminaire",
            level_id="L1",
            pose=Pose(position=Point3(x=3.0, y=3.0, z=2.7)),
            provenance=obs_prov,
        ),
    )
    model = BuildingModel(
        model_id="arch-only",
        levels=(Level(id="L1", name="Level 1", elevation_m=0.0),),
        electrical_devices=devices,
    )

    zones = [
        CandidatePanelZone(
            zone_id="z:hall",
            label="Corridor Wall",
            level_id="L1",
            position=Point3(x=5.0, y=0.5, z=1.5),
            has_working_clearance=True,
            is_corridor_or_storage=True,
        ),
        CandidatePanelZone(
            zone_id="z:elec",
            label="Electrical Closet",
            level_id="L1",
            position=Point3(x=4.5, y=1.0, z=1.5),
            has_working_clearance=True,
            is_utility_or_electrical_room=True,
        ),
    ]
    res = design_inferred_panel_and_circuits(model, candidate_zones=zones, max_va_per_circuit=1440.0)

    assert not res.has_observed_panel
    assert res.proposed_panel_id == "eq:proposed-panel-1"
    assert res.panel_candidates[0].zone_id == "z:elec"
    assert len(res.proposed_circuit_ids) == 3
    panel = res.augmented_model.electrical_equipment[0]
    assert all(p.derivation == "inferred" for p in panel.provenance)
    assert all(c.provenance and c.provenance[0].derivation == "inferred" for c in res.augmented_model.circuits)
    payload = res.to_dict()
    assert payload["proposed_circuit_count"] == 3
