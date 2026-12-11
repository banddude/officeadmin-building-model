from oabm.electrical.design_engine import (
    EngineeredCircuitInput,
    run_electrical_design_engine,
)
from oabm.electrical.wiring_method_selector import RunEnvironment


def test_electrical_design_engine_bundles_sizes_and_explains() -> None:
    env_comm = RunEnvironment(
        run_id="CORR-NORTH",
        occupancy="commercial",
        location="interior_exposed",
        moisture="dry",
    )
    env_underground = RunEnvironment(
        run_id="SITE-FEED",
        occupancy="commercial",
        location="underground",
        moisture="wet",
    )
    circuits = [
        EngineeredCircuitInput(
            circuit_id="LP-1", panel_id="LP", corridor_zone="NORTH",
            system_voltage="120/208V", nominal_voltage_v=120.0,
            load_amps=16.0, ocpd_amps=20, base_awg="12",
            routed_length_ft=140.0, total_bends_deg=450.0, environment=env_comm,
        ),
        EngineeredCircuitInput(
            circuit_id="LP-3", panel_id="LP", corridor_zone="NORTH",
            system_voltage="120/208V", nominal_voltage_v=120.0,
            load_amps=14.0, ocpd_amps=20, base_awg="12",
            routed_length_ft=65.0, total_bends_deg=180.0, environment=env_comm,
        ),
        EngineeredCircuitInput(
            circuit_id="SITE-1", panel_id="MDP", corridor_zone="YARD",
            system_voltage="120/208V", nominal_voltage_v=208.0,
            load_amps=40.0, ocpd_amps=50, base_awg="6",
            routed_length_ft=90.0, total_bends_deg=180.0, environment=env_underground,
            three_phase=True, current_carrying_conductors=3,
        ),
    ]
    pkg = run_electrical_design_engine(circuits)
    assert pkg.jurisdiction == "California"
    assert len(pkg.runs) == 2

    north = next(r for r in pkg.runs if r.corridor_zone == "NORTH")
    assert set(north.circuit_conductor_awg.keys()) == {"LP-1", "LP-3"}
    assert north.circuit_conductor_awg["LP-1"] in {"10", "8"}
    assert north.circuit_vdrop_pct["LP-1"] <= 3.0
    assert north.pull_boxes_required == 1
    assert north.egc_awg == "12"
    assert north.fill_pct <= 40.0
    assert north.support_count >= 2
    assert any("NEC 314.16" in d for d in north.decisions)

    yard = next(r for r in pkg.runs if r.corridor_zone == "YARD")
    assert yard.egc_awg == "10"
    assert yard.wiring_method in {"PVC-40", "PVC-80", "RMC", "IMC"}
    assert pkg.to_dict()["run_count"] == 2
