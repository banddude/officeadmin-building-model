"""Multi-pass scan coverage grid and guided rescan gap planner.

Combines prior site-scan passes with incremental rescan passes onto a uniform
metric cell grid, scoring observation density, viewing-angle diversity, camera
standoff distance, and frame sharpness so guided AR rescanning targets only
unobserved or low-quality zones.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Sequence


@dataclass(frozen=True)
class ScanObservation:
    """Single localized depth/RGB observation from a scan pass."""

    pass_id: str
    x_m: float
    y_m: float
    z_m: float
    view_yaw_deg: float
    distance_m: float
    sharpness: float  # 0.0..1.0
    occluded: bool = False


@dataclass(frozen=True)
class CoverageThresholds:
    """Acceptance thresholds for marking a spatial cell sufficiently covered."""

    cell_size_m: float = 1.0
    min_observations: int = 2
    min_angle_spread_deg: float = 25.0
    max_distance_m: float = 4.5
    min_sharpness: float = 0.55


@dataclass(frozen=True)
class CellCoverage:
    """Aggregated coverage metrics for one grid cell."""

    cell: tuple[int, int]
    center_xy_m: tuple[float, float]
    pass_ids: tuple[str, ...]
    valid_observations: int
    angle_spread_deg: float
    min_distance_m: float | None
    max_sharpness: float
    status: str  # "covered" | "weak" | "gap"
    gap_reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class RescanCoverageReport:
    """Summary of multi-pass coverage and remaining rescan targets."""

    cell_size_m: float
    total_cells: int
    covered_cells: int
    weak_cells: int
    gap_cells: int
    coverage_ratio: float
    passes_included: tuple[str, ...]
    cells: tuple[CellCoverage, ...]

    def rescan_targets(self) -> tuple[CellCoverage, ...]:
        """Return cells that still need additional capture, gaps first."""
        return tuple(
            sorted(
                (c for c in self.cells if c.status != "covered"),
                key=lambda c: (0 if c.status == "gap" else 1, c.cell),
            )
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "cell_size_m": self.cell_size_m,
            "total_cells": self.total_cells,
            "covered_cells": self.covered_cells,
            "weak_cells": self.weak_cells,
            "gap_cells": self.gap_cells,
            "coverage_ratio": round(self.coverage_ratio, 4),
            "passes_included": list(self.passes_included),
            "rescan_targets": [
                {
                    "cell": list(c.cell),
                    "center_xy_m": list(c.center_xy_m),
                    "status": c.status,
                    "reasons": list(c.gap_reasons),
                }
                for c in self.rescan_targets()
            ],
        }


def _angular_spread_deg(angles_deg: Sequence[float]) -> float:
    """Return max pairwise angular separation in [0, 180] degrees."""
    if len(angles_deg) < 2:
        return 0.0
    norm = [a % 360.0 for a in angles_deg]
    best = 0.0
    for i in range(len(norm)):
        for j in range(i + 1, len(norm)):
            diff = abs(norm[i] - norm[j]) % 360.0
            sep = min(diff, 360.0 - diff)
            if sep > best:
                best = sep
    return best


def evaluate_rescan_coverage(
    observations: Sequence[ScanObservation],
    *,
    bounds_xy_m: tuple[float, float, float, float] | None = None,
    thresholds: CoverageThresholds = CoverageThresholds(),
) -> RescanCoverageReport:
    """Evaluate multi-pass spatial coverage and identify remaining capture gaps."""
    cs = thresholds.cell_size_m
    if cs <= 0:
        raise ValueError("cell_size_m must be positive")

    grouped: dict[tuple[int, int], list[ScanObservation]] = {}
    passes_seen: set[str] = set()
    for obs in observations:
        passes_seen.add(obs.pass_id)
        cx = math.floor(obs.x_m / cs)
        cy = math.floor(obs.y_m / cs)
        grouped.setdefault((cx, cy), []).append(obs)

    all_cells: set[tuple[int, int]] = set(grouped.keys())
    if bounds_xy_m is not None:
        min_x, min_y, max_x, max_y = bounds_xy_m
        ix0, iy0 = math.floor(min_x / cs), math.floor(min_y / cs)
        ix1, iy1 = math.ceil(max_x / cs), math.ceil(max_y / cs)
        for ix in range(ix0, max(ix0 + 1, ix1)):
            for iy in range(iy0, max(iy0 + 1, iy1)):
                all_cells.add((ix, iy))

    cell_reports: list[CellCoverage] = []
    covered_n = weak_n = gap_n = 0

    for cell in sorted(all_cells):
        obs_list = grouped.get(cell, [])
        valid = [o for o in obs_list if not o.occluded]
        center = (round((cell[0] + 0.5) * cs, 3), round((cell[1] + 0.5) * cs, 3))
        pass_ids = tuple(sorted({o.pass_id for o in obs_list}))

        if not valid:
            gap_n += 1
            reason = "all observations occluded" if obs_list else "no observations"
            cell_reports.append(
                CellCoverage(
                    cell=cell,
                    center_xy_m=center,
                    pass_ids=pass_ids,
                    valid_observations=0,
                    angle_spread_deg=0.0,
                    min_distance_m=None,
                    max_sharpness=0.0,
                    status="gap",
                    gap_reasons=(reason,),
                )
            )
            continue

        spread = _angular_spread_deg([o.view_yaw_deg for o in valid])
        min_dist = min(o.distance_m for o in valid)
        max_sharp = max(o.sharpness for o in valid)
        reasons: list[str] = []
        if len(valid) < thresholds.min_observations:
            reasons.append(f"observations {len(valid)} < {thresholds.min_observations}")
        if spread < thresholds.min_angle_spread_deg:
            reasons.append(f"angle spread {spread:.1f}deg < {thresholds.min_angle_spread_deg:.1f}deg")
        if min_dist > thresholds.max_distance_m:
            reasons.append(f"nearest standoff {min_dist:.2f}m > {thresholds.max_distance_m:.2f}m")
        if max_sharp < thresholds.min_sharpness:
            reasons.append(f"sharpness {max_sharp:.2f} < {thresholds.min_sharpness:.2f}")

        if not reasons:
            status = "covered"
            covered_n += 1
        else:
            status = "weak"
            weak_n += 1

        cell_reports.append(
            CellCoverage(
                cell=cell,
                center_xy_m=center,
                pass_ids=pass_ids,
                valid_observations=len(valid),
                angle_spread_deg=round(spread, 2),
                min_distance_m=round(min_dist, 3),
                max_sharpness=round(max_sharp, 3),
                status=status,
                gap_reasons=tuple(reasons),
            )
        )

    total = len(cell_reports)
    ratio = (covered_n / total) if total else 0.0
    return RescanCoverageReport(
        cell_size_m=cs,
        total_cells=total,
        covered_cells=covered_n,
        weak_cells=weak_n,
        gap_cells=gap_n,
        coverage_ratio=ratio,
        passes_included=tuple(sorted(passes_seen)),
        cells=tuple(cell_reports),
    )
