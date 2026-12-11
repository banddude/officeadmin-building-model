"""Tests for unified labor reality and equipment rental package (#234)."""
from oabm.labor.labor_reality_bundle import LaborRealityStandards, build_labor_reality_package
from oabm.labor.phasing_multipliers import PhaseTaskInput
from oabm.model import BuildingModel, ElectricalDevice, Point3, Pose


def test_labor_reality_package_lifts_conditions_and_rentals():
    model = BuildingModel(
        model_id="labor-demo",
        electrical_devices=[
            ElectricalDevice(id="hi-1", device_type="high_bay_light", pose=Pose(position=Point3(x=1.0, y=1.0, z=5.5))),
            ElectricalDevice(id="hi-2", device_type="high_bay_light", pose=Pose(position=Point3(x=4.0, y=1.0, z=9.2))),
        ],
    )
    phases = [
        PhaseTaskInput("P1", "Rough-in", 40.0, ("occupied_space", "high_elevation_lift"), "straight_time", True, 2, 3.0),
        PhaseTaskInput("P2", "Cutover", 16.0, ("active_shutdown_window",), "overtime_1_5x", True, 1, 1.0),
    ]
    pkg = build_labor_reality_package(
        model,
        phases,
        site_conditions=["hillside_site", "no_truck_access", "prevailing_wage", "overtime_required"],
        standards=LaborRealityStandards(),
    )
    assert pkg.prevailing_wage is True
    assert pkg.overtime_required is True
    assert pkg.site_access_multiplier > 1.3
    assert pkg.net_field_hours > pkg.phasing_plan.total_adjusted_hours
    rental_types = {r.equipment_type for r in pkg.rental_line_items}
    assert "scissor_lift" in rental_types and "boom_lift" in rental_types
    assert all(r.rental_days >= 1 for r in pkg.rental_line_items)
    assert "# Labor Reality & Equipment Rentals" in pkg.to_markdown()
