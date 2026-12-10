from __future__ import annotations

from oabm.importers.rescan_coverage import (
    CoverageThresholds,
    ScanObservation,
    evaluate_rescan_coverage,
)


def test_multi_pass_rescan_fills_gaps_and_tracks_weak_cells():
    # 2m x 1m site -> two 1m cells: (0,0) and (1,0).
    pass1 = [
        ScanObservation(pass_id="pass-1", x_m=0.4, y_m=0.5, z_m=1.2, view_yaw_deg=10.0, distance_m=2.0, sharpness=0.8),
        ScanObservation(pass_id="pass-1", x_m=1.4, y_m=0.5, z_m=1.2, view_yaw_deg=15.0, distance_m=5.5, sharpness=0.4),
    ]
    r1 = evaluate_rescan_coverage(pass1, bounds_xy_m=(0.0, 0.0, 2.0, 1.0))
    assert r1.total_cells == 2
    assert r1.covered_cells == 0
    assert r1.weak_cells == 2

    # Second guided pass adds second angle to (0,0) and sharp close view to (1,0), plus (2,0) stays unobserved if bounds expand.
    pass2 = [
        ScanObservation(pass_id="pass-2", x_m=0.6, y_m=0.5, z_m=1.3, view_yaw_deg=70.0, distance_m=2.1, sharpness=0.85),
    ]
    r2 = evaluate_rescan_coverage(
        [*pass1, *pass2],
        bounds_xy_m=(0.0, 0.0, 3.0, 1.0),
        thresholds=CoverageThresholds(cell_size_m=1.0),
    )
    assert r2.passes_included == ("pass-1", "pass-2")
    assert r2.total_cells == 3
    assert r2.covered_cells == 1
    assert r2.weak_cells == 1
    assert r2.gap_cells == 1
    targets = r2.rescan_targets()
    # Gap cell (2,0) prioritized before weak cell (1,0).
    assert [t.cell for t in targets] == [(2, 0), (1, 0)]
    payload = r2.to_dict()
    assert payload["gap_cells"] == 1
    assert len(payload["rescan_targets"]) == 2
