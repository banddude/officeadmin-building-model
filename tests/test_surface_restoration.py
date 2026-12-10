from __future__ import annotations

import math

from oabm.quantities.surface_restoration import (
    TrenchCrossingSegment,
    compute_surface_restoration,
)


def test_surface_restoration_asphalt_slurry_and_landscape_native():
    segs = [
        TrenchCrossingSegment(
            segment_id="t1",
            surface_type="asphalt",
            length_ft=54.0,
            trench_width_ft=2.0,
            trench_depth_ft=3.0,
            bedding_depth_ft=0.5,
            use_slurry_backfill=True,
        ),
        TrenchCrossingSegment(
            segment_id="t2",
            surface_type="landscape",
            length_ft=27.0,
            trench_width_ft=1.5,
            trench_depth_ft=2.0,
            bedding_depth_ft=0.5,
            use_slurry_backfill=False,
        ),
    ]
    res = compute_surface_restoration(segs)
    assert math.isclose(res.total_trench_lf, 81.0)
    assert math.isclose(res.total_sawcut_lf, 108.0)  # 54 * 2 edges for asphalt only
    # Asphalt patch width = 2 + 2*1 = 4 ft -> 54 * 4 = 216 sqft.
    assert math.isclose(res.restoration_sqft_by_surface["asphalt"], 216.0)
    assert math.isclose(res.restoration_sqft_by_surface["landscape"], 40.5)
    assert res.slurry_backfill_cy > 0 and res.native_backfill_cy > 0
    payload = res.to_dict()
    assert payload["warning_tape_lf"] == 81.0
