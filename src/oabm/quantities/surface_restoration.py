"""Site trenching surface restoration, sawcut, and backfill quantity takeoff.

Computes quantities only (linear feet, square feet, cubic yards — zero dollar
rates) for asphalt, concrete, paver, and landscape trench crossings including
T-cut overwidth, sawcut length, sand bedding, warning tape, and slurry or
compacted native backfill.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Sequence

# Standard T-cut overwidth (ft per side) for hardscape patching.
TCUT_OVERWIDTH_FT_PER_SIDE: dict[str, float] = {
    "asphalt": 1.0,
    "concrete": 1.0,
    "pavers": 0.5,
    "landscape": 0.0,
    "dirt": 0.0,
}


@dataclass(frozen=True)
class TrenchCrossingSegment:
    """One trench run across a uniform surface cover type."""

    segment_id: str
    surface_type: str  # asphalt | concrete | pavers | landscape | dirt
    length_ft: float
    trench_width_ft: float
    trench_depth_ft: float
    bedding_depth_ft: float = 0.5
    use_slurry_backfill: bool = False
    conduit_displacement_cuft: float = 0.0


@dataclass(frozen=True)
class SurfaceRestorationSummary:
    """Aggregated site restoration and backfill quantities."""

    total_trench_lf: float
    total_sawcut_lf: float
    warning_tape_lf: float
    restoration_sqft_by_surface: dict[str, float]
    excavation_cy: float
    sand_bedding_cy: float
    slurry_backfill_cy: float
    native_backfill_cy: float
    spoil_hauloff_cy: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_trench_lf": round(self.total_trench_lf, 2),
            "total_sawcut_lf": round(self.total_sawcut_lf, 2),
            "warning_tape_lf": round(self.warning_tape_lf, 2),
            "restoration_sqft_by_surface": {
                k: round(v, 2) for k, v in sorted(self.restoration_sqft_by_surface.items())
            },
            "excavation_cy": round(self.excavation_cy, 3),
            "sand_bedding_cy": round(self.sand_bedding_cy, 3),
            "slurry_backfill_cy": round(self.slurry_backfill_cy, 3),
            "native_backfill_cy": round(self.native_backfill_cy, 3),
            "spoil_hauloff_cy": round(self.spoil_hauloff_cy, 3),
        }


def compute_surface_restoration(segments: Sequence[TrenchCrossingSegment]) -> SurfaceRestorationSummary:
    """Compute sawcut, hardscape/landscape restoration, and backfill volumes."""
    total_lf = 0.0
    sawcut_lf = 0.0
    restoration: dict[str, float] = {}
    excav_cuft = 0.0
    bedding_cuft = 0.0
    slurry_cuft = 0.0
    native_cuft = 0.0
    haul_cuft = 0.0

    for seg in segments:
        surf = seg.surface_type.strip().lower()
        if surf not in TCUT_OVERWIDTH_FT_PER_SIDE:
            raise ValueError(f"unsupported surface_type: {seg.surface_type!r}")
        if seg.length_ft < 0 or seg.trench_width_ft <= 0 or seg.trench_depth_ft <= 0:
            raise ValueError("trench dimensions must be positive")

        total_lf += seg.length_ft
        if surf in {"asphalt", "concrete"}:
            sawcut_lf += seg.length_ft * 2.0  # both edges of trench

        patch_width = seg.trench_width_ft + 2.0 * TCUT_OVERWIDTH_FT_PER_SIDE[surf]
        restoration[surf] = restoration.get(surf, 0.0) + seg.length_ft * patch_width

        vol = seg.length_ft * seg.trench_width_ft * seg.trench_depth_ft
        bed_h = min(seg.bedding_depth_ft, seg.trench_depth_ft)
        bed_vol = seg.length_ft * seg.trench_width_ft * bed_h
        rem_vol = max(0.0, vol - bed_vol - max(0.0, seg.conduit_displacement_cuft))

        excav_cuft += vol
        bedding_cuft += bed_vol
        if seg.use_slurry_backfill:
            slurry_cuft += rem_vol
            haul_cuft += vol  # 100% spoil hauloff when using imported bedding + slurry
        else:
            native_cuft += rem_vol
            haul_cuft += bed_vol + max(0.0, seg.conduit_displacement_cuft)

    return SurfaceRestorationSummary(
        total_trench_lf=total_lf,
        total_sawcut_lf=sawcut_lf,
        warning_tape_lf=total_lf,
        restoration_sqft_by_surface=restoration,
        excavation_cy=excav_cuft / 27.0,
        sand_bedding_cy=bedding_cuft / 27.0,
        slurry_backfill_cy=slurry_cuft / 27.0,
        native_backfill_cy=native_cuft / 27.0,
        spoil_hauloff_cy=haul_cuft / 27.0,
    )
