from __future__ import annotations

from oabm.electrical.circuit_bundling import (
    HomerunCircuit,
    nec_ccc_derating_factor,
    plan_circuit_bundles,
)


def test_bundling_segregates_emergency_and_caps_ccc():
    circuits = [
        HomerunCircuit(circuit_id="LP1-1", panel_id="LP1", corridor_zone="north", system_voltage="120/208V", emergency=False, ocpd_amps=20, base_awg="12", current_carrying_conductors=2),
        HomerunCircuit(circuit_id="LP1-3", panel_id="LP1", corridor_zone="north", system_voltage="120/208V", emergency=False, ocpd_amps=20, base_awg="12", current_carrying_conductors=2),
        HomerunCircuit(circuit_id="LP1-5", panel_id="LP1", corridor_zone="north", system_voltage="120/208V", emergency=False, ocpd_amps=20, base_awg="12", current_carrying_conductors=2),
        HomerunCircuit(circuit_id="LP1-7", panel_id="LP1", corridor_zone="north", system_voltage="120/208V", emergency=False, ocpd_amps=20, base_awg="12", current_carrying_conductors=2),
        HomerunCircuit(circuit_id="LP1-9", panel_id="LP1", corridor_zone="north", system_voltage="120/208V", emergency=False, ocpd_amps=20, base_awg="12", current_carrying_conductors=2),
        HomerunCircuit(circuit_id="EM1-1", panel_id="LP1", corridor_zone="north", system_voltage="120/208V", emergency=True, ocpd_amps=20, base_awg="12", current_carrying_conductors=2),
    ]
    bundles = plan_circuit_bundles(circuits, max_ccc_per_raceway=9)
    # 5 normal 2-CCC circuits = 10 CCC -> splits into 8 CCC (4 ck) + 2 CCC (1 ck), plus 1 separate emergency bundle.
    assert len(bundles) == 3
    normal = [b for b in bundles if not b.emergency]
    emerg = [b for b in bundles if b.emergency]
    assert len(normal) == 2
    assert len(emerg) == 1
    assert normal[0].total_ccc == 8
    assert normal[0].derating_factor == 0.70
    # At 70%, #12 THHN (30A * 0.70 = 21A >= 20A) does not need upsizing.
    assert all(not c.upsized for c in normal[0].circuits)


def test_high_ccc_triggers_conductor_upsizing():
    circuits = [
        HomerunCircuit(circuit_id=f"P1-{i}", panel_id="P1", corridor_zone="core", system_voltage="120/208V", emergency=False, ocpd_amps=20, base_awg="12", current_carrying_conductors=2)
        for i in range(1, 7)
    ]
    # 6 circuits * 2 CCC = 12 CCC -> 50% derating -> #12 THHN derates to 15A (<20A), must upsize to #10 (40A * 0.50 = 20A).
    bundles = plan_circuit_bundles(circuits, max_ccc_per_raceway=12)
    assert len(bundles) == 1
    assert bundles[0].derating_factor == nec_ccc_derating_factor(12) == 0.50
    assert all(c.selected_awg == "10" and c.upsized for c in bundles[0].circuits)
    payload = bundles[0].to_dict()
    assert payload["total_ccc"] == 12
