from __future__ import annotations

from oabm.electrical.tiein_feasibility import (
    ExistingPanelState,
    ProposedTieInLoad,
    evaluate_panel_tiein,
)


def test_feasible_tiein_within_spaces_and_capacity():
    panel = ExistingPanelState(
        panel_id="LP-1",
        name="Existing Panel LP-1",
        voltage_v=208,
        phases=3,
        bus_rating_a=200,
        main_ocpd_a=200,
        total_spaces=42,
        used_spaces=34,
        existing_demand_va=32000.0,
    )
    loads = [
        ProposedTieInLoad("L1", "New Reception Outlets", 120, 1, 1, 1440.0),
        ProposedTieInLoad("L2", "New Coffee Brewer", 208, 1, 2, 3600.0, continuous=True),
    ]
    rep = evaluate_panel_tiein(panel, loads)
    assert rep.feasible is True
    assert rep.available_spaces_after == 5
    assert rep.blockers == ()


def test_overloaded_and_full_panel_flags_blockers():
    panel = ExistingPanelState(
        panel_id="LP-2",
        name="Small Existing Panel",
        voltage_v=240,
        phases=1,
        bus_rating_a=100,
        main_ocpd_a=100,
        total_spaces=20,
        used_spaces=19,
        existing_demand_va=16000.0,
    )
    loads = [
        ProposedTieInLoad("L-EV", "EV Charger", 240, 1, 2, 7200.0, continuous=True),
    ]
    rep = evaluate_panel_tiein(panel, loads)
    assert rep.feasible is False
    assert len(rep.blockers) == 2
    payload = rep.to_dict()
    assert payload["feasible"] is False
