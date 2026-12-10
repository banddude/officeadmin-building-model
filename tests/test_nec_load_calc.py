from __future__ import annotations

import math

from oabm.reports.nec_load_calc import LoadCalcInput, compute_nec_load_calc


def test_commercial_office_load_calc_demand_and_service_size():
    inp = LoadCalcInput(
        project_label="Suite 200 Office",
        occupancy="office",
        area_sqft=4000.0,
        voltage_v=208,
        phases=3,
        receptacle_count=80,  # 14,400 VA -> 10,000 + 2,200 = 12,200 VA
        continuous_lighting=True,  # 4000 * 1.3 = 5,200 * 1.25 = 6,500 VA
        cooling_va=18000.0,
        heating_va=10000.0,  # non-coincident -> 18,000 VA
        motor_loads_va=(4000.0, 2000.0),  # 6,000 + 1,000 = 7,000 VA
    )
    rep = compute_nec_load_calc(inp)
    expected_dem = 6500.0 + 12200.0 + 18000.0 + 7000.0
    assert math.isclose(rep.total_demand_va, expected_dem, rel_tol=1e-6)
    expected_amps = expected_dem / (208.0 * math.sqrt(3.0))
    assert math.isclose(rep.calculated_amps, expected_amps, rel_tol=1e-4)
    assert rep.recommended_service_amps == 125
    md = rep.to_markdown()
    assert "NEC 220.60" in md
    assert "125 A" in md


def test_dwelling_lighting_demand_tiers():
    inp = LoadCalcInput(
        project_label="Sample Residence",
        occupancy="dwelling",
        area_sqft=3000.0,  # 9,000 VA -> 3,000 + 6,000*0.35 = 5,100 VA
        voltage_v=240,
        phases=1,
        ev_charger_va=9600.0,  # 125% = 12,000 VA
    )
    rep = compute_nec_load_calc(inp)
    assert math.isclose(rep.total_demand_va, 5100.0 + 12000.0, rel_tol=1e-6)
    assert rep.recommended_service_amps == 80
    payload = rep.to_dict()
    assert payload["recommended_service_amps"] == 80
