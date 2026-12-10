from __future__ import annotations

import math

from oabm.labor.phasing_multipliers import PhaseTaskInput, compute_phasing_labor_plan


def test_phasing_multipliers_and_shift_equivalence():
    tasks = [
        PhaseTaskInput(
            phase_id="p1",
            phase_name="Rough-in Warehouse",
            base_hours=40.0,
            conditions=("high_elevation_lift",),
            shift_class="straight_time",
            prevailing_wage=False,
            mobilizations=1,
            lift_days_required=3.0,
        ),
        PhaseTaskInput(
            phase_id="p2",
            phase_name="Occupied Lobby Cutover",
            base_hours=16.0,
            conditions=("occupied_space", "after_hours"),
            shift_class="overtime_1_5x",
            prevailing_wage=True,
            mobilizations=2,
            lift_days_required=0.0,
        ),
    ]
    plan = compute_phasing_labor_plan(tasks)
    assert math.isclose(plan.phases[0].adjusted_hours, 48.0, rel_tol=1e-6)
    assert math.isclose(plan.phases[1].adjusted_hours, 16.0 * 1.25 * 1.15, rel_tol=1e-6)
    assert math.isclose(plan.phases[1].equivalent_straight_time_hours, 16.0 * 1.25 * 1.15 * 1.5, rel_tol=1e-6)
    assert plan.total_mobilizations == 3
    assert plan.total_lift_days == 3.0
    assert plan.has_prevailing_wage is True
    payload = plan.to_dict()
    assert len(payload["phases"]) == 2
