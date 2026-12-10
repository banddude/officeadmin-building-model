from __future__ import annotations

from oabm.electrical.wiring_method_selector import (
    RunEnvironment,
    select_wiring_method,
    select_wiring_methods_batch,
)


def test_wiring_method_selection_matrix():
    runs = [
        RunEnvironment(run_id="r-res-dry", occupancy="residential_1_2_family", construction_type="type_v", moisture="dry", location="interior_concealed"),
        RunEnvironment(run_id="r-comm-concealed", occupancy="commercial", construction_type="type_ii", moisture="dry", location="interior_concealed"),
        RunEnvironment(run_id="r-comm-exposed", occupancy="commercial", construction_type="type_ii", moisture="dry", location="interior_exposed"),
        RunEnvironment(run_id="r-plenum", occupancy="commercial", location="plenum"),
        RunEnvironment(run_id="r-ug", occupancy="commercial", location="underground"),
        RunEnvironment(run_id="r-ug-severe", occupancy="industrial", location="underground", heavy_impact_risk=True),
        RunEnvironment(run_id="r-corrosive", occupancy="industrial", location="interior_exposed", corrosive=True, impact_risk=True),
        RunEnvironment(run_id="r-dock", occupancy="industrial", location="interior_exposed", heavy_impact_risk=True),
        RunEnvironment(run_id="r-health", occupancy="healthcare", location="interior_concealed"),
        RunEnvironment(run_id="r-whip-wet", occupancy="commercial", location="exterior", moisture="wet", flexible_connection=True),
    ]
    decisions = {d.run_id: d for d in select_wiring_methods_batch(runs)}

    assert decisions["r-res-dry"].selected_method == "NM-B"
    assert decisions["r-comm-concealed"].selected_method == "MC"
    assert decisions["r-comm-exposed"].selected_method == "EMT"
    assert decisions["r-plenum"].selected_method == "EMT"
    assert "NEC 300.22(C)" in decisions["r-plenum"].nec_articles
    assert decisions["r-ug"].selected_method == "PVC-40"
    assert decisions["r-ug-severe"].selected_method == "RMC"
    assert decisions["r-corrosive"].selected_method == "PVC-80"
    assert decisions["r-dock"].selected_method == "RMC"
    assert decisions["r-health"].selected_method == "EMT"
    assert "NEC 517.13" in decisions["r-health"].nec_articles
    assert decisions["r-whip-wet"].selected_method == "LFMC"

    payload = decisions["r-dock"].to_dict()
    assert payload["selected_method"] == "RMC"
    assert any(item["method"] == "EMT" for item in payload["rejected"])


def test_residential_mc_preference_override():
    env = RunEnvironment(
        run_id="r-res-pref",
        occupancy="residential_1_2_family",
        construction_type="type_v",
        moisture="dry",
        location="interior_concealed",
        preferred_methods=("MC",),
    )
    decision = select_wiring_method(env)
    assert decision.selected_method == "MC"
    assert "NEC 330.10" in decision.nec_articles
