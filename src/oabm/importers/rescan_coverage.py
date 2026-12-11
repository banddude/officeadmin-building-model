"""Multi-pass scan coverage grid and guided rescan gap planner (Part of #335).

Combines prior site-scan passes with incremental rescan passes onto a uniform
metric cell grid, separating photo and depth coverage, excluding occluded,
unregistered, and inferred-only observations, emitting actionable capture
prompts, and comparing prior vs updated coverage across passes.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Sequence

STATUS_COVERED = "covered"
STATUS_WEAK = "weak"
STATUS_GAP = "gap"

DEFAULT_CELL_SIZE_M = 1.0
DEFAULT_MIN_OBSERVATIONS = 2
DEFAULT_MIN_ANGLE_SPREAD_DEG = 25.0
DEFAULT_MAX_DISTANCE_M = 4.5
DEFAULT_MIN_SHARPNESS = 0.55
DEFAULT_MIN_PHOTO_OBSERVATIONS = 1
DEFAULT_MIN_DEPTH_OBSERVATIONS = 1

PROMPT_CAPTURE_UNOBSERVED = "capture unobserved area"
PROMPT_CAPTURE_MORE_VIEWS = "capture additional views"
PROMPT_VIEW_ANOTHER_ANGLE = "view from another angle"
PROMPT_MOVE_CLOSER = "move closer"
PROMPT_REVISIT_SHARPER = "revisit for sharper capture"
PROMPT_CAPTURE_PHOTO = "capture clear photo coverage"
PROMPT_CAPTURE_DEPTH = "capture measured depth coverage"
PROMPT_VERIFY_INFERRED = "verify inferred geometry with direct measurement"
PROMPT_RECOVER_ALIGNMENT = "recover alignment before re-capturing"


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
    has_photo: bool = True
    has_depth: bool = True
    registered: bool = True
    inferred: bool = False
    reconstruction_confidence: float | None = None


@dataclass(frozen=True)
class CoverageThresholds:
    """Acceptance thresholds for marking a spatial cell sufficiently covered."""

    cell_size_m: float = DEFAULT_CELL_SIZE_M
    min_observations: int = DEFAULT_MIN_OBSERVATIONS
    min_angle_spread_deg: float = DEFAULT_MIN_ANGLE_SPREAD_DEG
    max_distance_m: float = DEFAULT_MAX_DISTANCE_M
    min_sharpness: float = DEFAULT_MIN_SHARPNESS
    min_photo_observations: int = DEFAULT_MIN_PHOTO_OBSERVATIONS
    min_depth_observations: int = DEFAULT_MIN_DEPTH_OBSERVATIONS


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
    photo_observations: int = 0
    depth_observations: int = 0
    unregistered_observations: int = 0
    inferred_observations: int = 0
    has_inferred_only: bool = False
    reconstruction_confidence: float | None = None
    actionable_prompts: tuple[str, ...] = ()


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
    bounded_region_xy_m: tuple[float, float, float, float] | None = None

    def rescan_targets(self) -> tuple[CellCoverage, ...]:
        """Return cells that still need additional capture, gaps first."""
        return tuple(
            sorted(
                (c for c in self.cells if c.status != STATUS_COVERED),
                key=lambda c: (0 if c.status == STATUS_GAP else 1, c.cell),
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
            "bounded_region_xy_m": list(self.bounded_region_xy_m) if self.bounded_region_xy_m else None,
            "passes_included": list(self.passes_included),
            "rescan_targets": [
                {
                    "cell": list(c.cell),
                    "center_xy_m": list(c.center_xy_m),
                    "status": c.status,
                    "reasons": list(c.gap_reasons),
                    "photo_observations": c.photo_observations,
                    "depth_observations": c.depth_observations,
                    "has_inferred_only": c.has_inferred_only,
                    "reconstruction_confidence": c.reconstruction_confidence,
                    "actionable_prompts": list(c.actionable_prompts),
                }
                for c in self.rescan_targets()
            ],
        }


@dataclass(frozen=True)
class RescanCoverageDiff:
    """Old-versus-new coverage comparison showing the benefit of an additional pass."""

    prior_passes: tuple[str, ...]
    updated_passes: tuple[str, ...]
    newly_covered_cells: tuple[tuple[int, int], ...]
    improved_from_gap_cells: tuple[tuple[int, int], ...]
    still_weak_cells: tuple[tuple[int, int], ...]
    still_gap_cells: tuple[tuple[int, int], ...]
    regressed_cells: tuple[tuple[int, int], ...]
    coverage_delta: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "prior_passes": list(self.prior_passes),
            "updated_passes": list(self.updated_passes),
            "newly_covered_cells": [list(c) for c in self.newly_covered_cells],
            "improved_from_gap_cells": [list(c) for c in self.improved_from_gap_cells],
            "still_weak_cells": [list(c) for c in self.still_weak_cells],
            "still_gap_cells": [list(c) for c in self.still_gap_cells],
            "regressed_cells": [list(c) for c in self.regressed_cells],
            "coverage_delta": round(self.coverage_delta, 4),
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


def _dedupe_prompts(prompts: Sequence[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    ordered: list[str] = []
    for prompt in prompts:
        if prompt not in seen:
            seen.add(prompt)
            ordered.append(prompt)
    return tuple(ordered)


def _evaluate_gap_cell(
    cell: tuple[int, int],
    center: tuple[float, float],
    pass_ids: tuple[str, ...],
    obs_list: Sequence[ScanObservation],
) -> CellCoverage:
    unregistered_n = sum(1 for o in obs_list if not o.registered)
    inferred_n = sum(1 for o in obs_list if o.inferred)
    occluded_n = sum(1 for o in obs_list if o.occluded)
    has_inferred_only = inferred_n > 0 and unregistered_n == 0 and occluded_n == 0

    reasons: list[str] = []
    prompts: list[str] = []
    if not obs_list:
        reasons.append("no observations")
        prompts.append(PROMPT_CAPTURE_UNOBSERVED)
    else:
        if inferred_n > 0:
            reasons.append("inferred geometry only")
            prompts.append(PROMPT_VERIFY_INFERRED)
        if unregistered_n > 0:
            reasons.append("unregistered observations excluded")
            prompts.append(PROMPT_RECOVER_ALIGNMENT)
        if occluded_n > 0 and not reasons:
            reasons.append("all observations occluded")
            prompts.append(PROMPT_VIEW_ANOTHER_ANGLE)
        elif occluded_n > 0:
            reasons.append("occluded observations excluded")
            prompts.append(PROMPT_VIEW_ANOTHER_ANGLE)

    return CellCoverage(
        cell=cell,
        center_xy_m=center,
        pass_ids=pass_ids,
        valid_observations=0,
        angle_spread_deg=0.0,
        min_distance_m=None,
        max_sharpness=0.0,
        status=STATUS_GAP,
        gap_reasons=tuple(reasons),
        photo_observations=0,
        depth_observations=0,
        unregistered_observations=unregistered_n,
        inferred_observations=inferred_n,
        has_inferred_only=has_inferred_only,
        reconstruction_confidence=None,
        actionable_prompts=_dedupe_prompts(prompts),
    )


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
        bounded_region: tuple[float, float, float, float] | None = bounds_xy_m
    elif all_cells:
        min_ix = min(c[0] for c in all_cells)
        min_iy = min(c[1] for c in all_cells)
        max_ix = max(c[0] for c in all_cells)
        max_iy = max(c[1] for c in all_cells)
        bounded_region = (
            round(min_ix * cs, 3),
            round(min_iy * cs, 3),
            round((max_ix + 1) * cs, 3),
            round((max_iy + 1) * cs, 3),
        )
    else:
        bounded_region = None

    cell_reports: list[CellCoverage] = []
    covered_n = weak_n = gap_n = 0

    for cell in sorted(all_cells):
        obs_list = grouped.get(cell, [])
        valid = [o for o in obs_list if not o.occluded and o.registered and not o.inferred]
        center = (round((cell[0] + 0.5) * cs, 3), round((cell[1] + 0.5) * cs, 3))
        pass_ids = tuple(sorted({o.pass_id for o in obs_list}))

        if not valid:
            gap_n += 1
            cell_reports.append(_evaluate_gap_cell(cell, center, pass_ids, obs_list))
            continue

        photo_n = sum(1 for o in valid if o.has_photo)
        depth_n = sum(1 for o in valid if o.has_depth)
        unregistered_n = sum(1 for o in obs_list if not o.registered)
        inferred_n = sum(1 for o in obs_list if o.inferred)
        conf_values = [o.reconstruction_confidence for o in valid if o.reconstruction_confidence is not None]
        mean_conf = round(sum(conf_values) / len(conf_values), 3) if conf_values else None

        spread = _angular_spread_deg([o.view_yaw_deg for o in valid])
        min_dist = min(o.distance_m for o in valid)
        max_sharp = max(o.sharpness for o in valid)
        reasons: list[str] = []
        prompts: list[str] = []

        if len(valid) < thresholds.min_observations:
            reasons.append(f"observations {len(valid)} < {thresholds.min_observations}")
            prompts.append(PROMPT_CAPTURE_MORE_VIEWS)
        if photo_n < thresholds.min_photo_observations:
            reasons.append(f"photo observations {photo_n} < {thresholds.min_photo_observations}")
            prompts.append(PROMPT_CAPTURE_PHOTO)
        if depth_n < thresholds.min_depth_observations:
            reasons.append(f"depth observations {depth_n} < {thresholds.min_depth_observations}")
            prompts.append(PROMPT_CAPTURE_DEPTH)
        if spread < thresholds.min_angle_spread_deg:
            reasons.append(f"angle spread {spread:.1f}deg < {thresholds.min_angle_spread_deg:.1f}deg")
            prompts.append(PROMPT_VIEW_ANOTHER_ANGLE)
        if min_dist > thresholds.max_distance_m:
            reasons.append(f"nearest standoff {min_dist:.2f}m > {thresholds.max_distance_m:.2f}m")
            prompts.append(PROMPT_MOVE_CLOSER)
        if max_sharp < thresholds.min_sharpness:
            reasons.append(f"sharpness {max_sharp:.2f} < {thresholds.min_sharpness:.2f}")
            prompts.append(PROMPT_REVISIT_SHARPER)

        if not reasons:
            status = STATUS_COVERED
            covered_n += 1
        else:
            status = STATUS_WEAK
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
                photo_observations=photo_n,
                depth_observations=depth_n,
                unregistered_observations=unregistered_n,
                inferred_observations=inferred_n,
                has_inferred_only=False,
                reconstruction_confidence=mean_conf,
                actionable_prompts=_dedupe_prompts(prompts),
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
        bounded_region_xy_m=bounded_region,
    )


def compare_rescan_coverage(
    prior: RescanCoverageReport,
    updated: RescanCoverageReport,
) -> RescanCoverageDiff:
    """Compare prior and updated coverage reports to preserve old-vs-new pass evidence."""
    prior_by_cell = {c.cell: c.status for c in prior.cells}
    updated_by_cell = {c.cell: c.status for c in updated.cells}
    all_cells = sorted(set(prior_by_cell) | set(updated_by_cell))

    newly_covered: list[tuple[int, int]] = []
    improved_from_gap: list[tuple[int, int]] = []
    still_weak: list[tuple[int, int]] = []
    still_gap: list[tuple[int, int]] = []
    regressed: list[tuple[int, int]] = []

    rank = {STATUS_GAP: 0, STATUS_WEAK: 1, STATUS_COVERED: 2}
    for cell in all_cells:
        before = prior_by_cell.get(cell, STATUS_GAP)
        after = updated_by_cell.get(cell, STATUS_GAP)
        if after == STATUS_COVERED and before != STATUS_COVERED:
            newly_covered.append(cell)
        if before == STATUS_GAP and after in (STATUS_WEAK, STATUS_COVERED):
            improved_from_gap.append(cell)
        if before == STATUS_WEAK and after == STATUS_WEAK:
            still_weak.append(cell)
        if before == STATUS_GAP and after == STATUS_GAP:
            still_gap.append(cell)
        if rank[after] < rank[before]:
            regressed.append(cell)

    return RescanCoverageDiff(
        prior_passes=prior.passes_included,
        updated_passes=updated.passes_included,
        newly_covered_cells=tuple(newly_covered),
        improved_from_gap_cells=tuple(improved_from_gap),
        still_weak_cells=tuple(still_weak),
        still_gap_cells=tuple(still_gap),
        regressed_cells=tuple(regressed),
        coverage_delta=updated.coverage_ratio - prior.coverage_ratio,
    )
