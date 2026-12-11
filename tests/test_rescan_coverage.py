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


def test_modality_separation_inferred_unregistered_exclusion_and_diff() -> None:
    from oabm.importers.rescan_coverage import (
        PROMPT_CAPTURE_DEPTH,
        PROMPT_CAPTURE_PHOTO,
        PROMPT_RECOVER_ALIGNMENT,
        PROMPT_VERIFY_INFERRED,
        compare_rescan_coverage,
    )

    bounds = (0.0, 0.0, 4.0, 1.0)
    # Cell (0,0): photo-only (no depth) -> weak with depth prompt
    # Cell (1,0): depth-only (no photo) -> weak with photo prompt
    # Cell (2,0): inferred-only geometry -> stays gap (never awarded coverage)
    # Cell (3,0): unregistered observations -> stays gap (never awarded coverage)
    pass1 = [
        ScanObservation(
            pass_id="p1", x_m=0.3, y_m=0.5, z_m=1.0, view_yaw_deg=10.0,
            distance_m=2.0, sharpness=0.85, has_photo=True, has_depth=False,
        ),
        ScanObservation(
            pass_id="p1", x_m=0.7, y_m=0.5, z_m=1.0, view_yaw_deg=70.0,
            distance_m=2.0, sharpness=0.85, has_photo=True, has_depth=False,
        ),
        ScanObservation(
            pass_id="p1", x_m=1.3, y_m=0.5, z_m=1.0, view_yaw_deg=10.0,
            distance_m=2.0, sharpness=0.85, has_photo=False, has_depth=True,
        ),
        ScanObservation(
            pass_id="p1", x_m=1.7, y_m=0.5, z_m=1.0, view_yaw_deg=70.0,
            distance_m=2.0, sharpness=0.85, has_photo=False, has_depth=True,
        ),
        ScanObservation(
            pass_id="p1", x_m=2.5, y_m=0.5, z_m=1.0, view_yaw_deg=20.0,
            distance_m=2.0, sharpness=0.9, inferred=True,
        ),
        ScanObservation(
            pass_id="p1", x_m=3.5, y_m=0.5, z_m=1.0, view_yaw_deg=20.0,
            distance_m=2.0, sharpness=0.9, registered=False,
        ),
    ]
    r1 = evaluate_rescan_coverage(pass1, bounds_xy_m=bounds)
    assert r1.bounded_region_xy_m == bounds
    assert r1.covered_cells == 0
    assert r1.weak_cells == 2
    assert r1.gap_cells == 2

    by_cell_1 = {c.cell: c for c in r1.cells}
    assert by_cell_1[(0, 0)].photo_observations == 2
    assert by_cell_1[(0, 0)].depth_observations == 0
    assert by_cell_1[(0, 0)].reconstruction_confidence is None
    assert PROMPT_CAPTURE_DEPTH in by_cell_1[(0, 0)].actionable_prompts

    assert by_cell_1[(1, 0)].photo_observations == 0
    assert by_cell_1[(1, 0)].depth_observations == 2
    assert PROMPT_CAPTURE_PHOTO in by_cell_1[(1, 0)].actionable_prompts

    assert by_cell_1[(2, 0)].status == "gap"
    assert by_cell_1[(2, 0)].has_inferred_only is True
    assert PROMPT_VERIFY_INFERRED in by_cell_1[(2, 0)].actionable_prompts

    assert by_cell_1[(3, 0)].status == "gap"
    assert by_cell_1[(3, 0)].unregistered_observations == 1
    assert PROMPT_RECOVER_ALIGNMENT in by_cell_1[(3, 0)].actionable_prompts

    # Targeted second pass adds measured depth to (0,0) and direct registered photo+depth to (2,0)
    pass2 = [
        ScanObservation(
            pass_id="p2", x_m=0.5, y_m=0.5, z_m=1.0, view_yaw_deg=45.0,
            distance_m=2.0, sharpness=0.9, has_photo=False, has_depth=True,
            reconstruction_confidence=0.92,
        ),
        ScanObservation(
            pass_id="p2", x_m=2.4, y_m=0.5, z_m=1.0, view_yaw_deg=15.0,
            distance_m=2.2, sharpness=0.88, has_photo=True, has_depth=True,
            reconstruction_confidence=0.86,
        ),
        ScanObservation(
            pass_id="p2", x_m=2.6, y_m=0.5, z_m=1.0, view_yaw_deg=85.0,
            distance_m=2.1, sharpness=0.9, has_photo=True, has_depth=True,
            reconstruction_confidence=0.9,
        ),
    ]
    r2 = evaluate_rescan_coverage([*pass1, *pass2], bounds_xy_m=bounds)
    by_cell_2 = {c.cell: c for c in r2.cells}
    assert by_cell_2[(0, 0)].status == "covered"
    assert by_cell_2[(0, 0)].reconstruction_confidence == 0.92
    assert by_cell_2[(2, 0)].status == "covered"
    assert by_cell_2[(2, 0)].has_inferred_only is False
    assert by_cell_2[(2, 0)].reconstruction_confidence == 0.88

    diff = compare_rescan_coverage(r1, r2)
    assert diff.newly_covered_cells == ((0, 0), (2, 0))
    assert diff.improved_from_gap_cells == ((2, 0),)
    assert diff.still_weak_cells == ((1, 0),)
    assert diff.still_gap_cells == ((3, 0),)
    assert diff.regressed_cells == ()
    assert diff.coverage_delta == 0.5
    assert diff.to_dict()["coverage_delta"] == 0.5
