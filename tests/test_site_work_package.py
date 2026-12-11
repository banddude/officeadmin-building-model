"""Tests for unified site and underground work package (#230)."""
from oabm.quantities.ev_lot_finishes import EvStallGroup
from oabm.quantities.site_work_package import SiteRunSpec, SiteStructureSpec, SiteWorkRules, build_site_work_package


def test_site_work_package_end_to_end():
    runs = [
        SiteRunSpec("FEED-A", "asphalt", 80.0, "pvc_40", 2, 2.0, "TRENCH-1", (("gas", 18.0), ("water", 8.0)), "machine", False, True, True),
        SiteRunSpec("LV-SHARE", "asphalt", 80.0, "pvc_40", 1, 1.0, "TRENCH-1", (), "machine", False, True, False),
        SiteRunSpec("YARD-HAND", "turf", 30.0, "pvc_40", 1, 1.5, None, (), "machine", True, False, False, 2),
        SiteRunSpec("DRIVE-BORE", "concrete", 40.0, "pvc_80", 2, 2.0, None, (), "bore"),
    ]
    pkg = build_site_work_package(
        runs,
        structures=[SiteStructureSpec("PB-1", "pull_box", 2), SiteStructureSpec("LP-1", "pole_base", 3)],
        ev_groups=[EvStallGroup("LOT-A", 4, 2, 1)],
        rules=SiteWorkRules(lift_thickness_in=6.0),
    )
    assert pkg.surface_restoration.total_trench_lf == 110.0
    assert pkg.surface_restoration.total_sawcut_lf == 160.0
    assert pkg.bore_lf == 40.0 and pkg.sleeve_count == 2
    assert pkg.has_separation_violations is True
    assert pkg.irrigation_repairs_ea == 2 and pkg.compaction_tests_ea == 1
    assert pkg.structure_counts == {"pull_box": 2, "pole_base": 3}
    assert pkg.ev_lot_finishes is not None and pkg.ev_lot_finishes.total_stalls == 4
    assert pkg.equipment_durations.excavator_hr > 0 and pkg.equipment_durations.hand_dig_crew_hr > 0
    assert pkg.equipment_durations.bore_rig_hr > 0 and pkg.equipment_durations.concrete_saw_hr > 0
    assert "# Site & Underground Work Takeoff" in pkg.to_markdown()
