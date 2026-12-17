"""Register electrical sheets into resolved architectural drawing frames (#104).

An electrical sheet is drawn over the same building as the architectural set,
but its page coordinates are not the building frame. For every electrical page
this module proposes the transform into the canonical frame of one resolved
architectural drawing region (#103), from deterministic evidence only:

- shared wall vectors: visible wall-layer segments on both sheets, otherwise
  paired wall faces on both sheets;
- shared grid or column bubbles: the same short label inside a drawn circle.

Matching uses the printed scale ratio between the two sheets and no rotation.
A page is registered only when its evidence is sufficient, spread out,
consistent, and unique. Otherwise the page stays ``registration_pending`` with
stable reason codes, and that page stays unplaced, which Gate D convergence
refuses for its entities. Registered pages still place per page via
``registered_page_transforms()``; one pending page no longer zeroes the set.
The result never mutates either model. It returns proposals and the
``PdfPageTransform`` mapping the electrical importer accepts. Transforms carry ``inferred``
registration evidence; the electrical source positions stay observed facts.

An optional phase-correlation cross-check
(:mod:`oabm.importers.pdf_convergence.mask_registration`, the ``registration``
extra) runs the whole wall mask as an independent, global translation
estimate. It never proposes a placement of its own: it breaks a
``competing_transforms`` near-tie when it agrees with exactly one contested
candidate, refuses an accepted candidate it confidently disagrees with, and
otherwise only records diagnostics.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from pathlib import Path
from statistics import median
from typing import Any, Mapping

from oabm.importers.pdf_architecture import (
    SheetWallEvidence,
    drawing_level_names,
    printed_sheet_scale,
    region_wall_evidence,
    sheet_wall_evidence,
)
from oabm.importers.pdf_architecture.extract import extract_pdf as extract_sheet_observations
from oabm.importers.pdf_architecture.grid_rings import grid_ring_labels
from oabm.importers.pdf_architecture.types import (
    PdfDocumentObservation,
    PdfPageObservation,
)
from oabm.importers.pdf_architecture.wall_registration import (
    ALTERNATIVE_ORIENTATIONS,
    MatchSegment,
    WallMatch,
    WallMatchOptions,
    composed_frame,
    map_segments,
    match_walls,
    register_walls,
    segments_from_evidence,
)
from oabm.importers.pdf_convergence.mask_registration import (
    MaskRegistration,
    register_by_phase_correlation,
)
from oabm.importers.pdf_electrical import DrawingRegionTransform, PdfPageTransform
from oabm.model import DERIVATION_INFERRED, BuildingModel

REGISTERED = "registered"
REGISTRATION_PENDING = "registration_pending"

_METHOD_CONFIDENCE = {
    "wall_vectors_and_grid_labels": 0.95,
    "wall_vectors": 0.85,
    "grid_labels": 0.8,
    "wall_vectors_phase_correlation_tiebreak": 0.75,
}


_ORDINALS = {
    "first": "1", "second": "2", "third": "3", "fourth": "4", "fifth": "5", "sixth": "6",
}


def _level_key(name: str) -> str:
    """Compare level names across disciplines: "Second Floor" == "2nd Floor" == "2"."""

    words = []
    for word in name.lower().replace("-", " ").split():
        if word in {"floor", "level", "plan"}:
            continue
        word = _ORDINALS.get(word, word)
        if word[:-2].isdigit() and word[-2:] in {"st", "nd", "rd", "th"}:
            word = word[:-2]
        words.append(word)
    return " ".join(words)


class SheetRegistrationError(ValueError):
    """The inputs cannot be compared, for example mismatched source documents."""


@dataclass(frozen=True, slots=True)
class SheetRegistrationOptions:
    """Declared tolerances; every refusal names the threshold it failed."""

    tolerance_m: float = 0.05
    min_inliers: int = 8
    min_coverage: float = 0.30
    min_span_m: float = 3.0
    min_span_fraction: float = 0.25
    max_residual_m: float = 0.05
    competing_ratio: float = 0.8
    min_grid_labels: int = 2
    electrical_scale_overrides: tuple[tuple[int, float], ...] = ()
    diagnostic_scale_ratios: tuple[float, ...] = (0.25, 1 / 3, 0.5, 2 / 3, 1.5, 2.0, 3.0, 4.0)
    # Optional whole-mask phase-correlation cross-check. Off by default: with
    # the default options, records and decisions are byte-identical to a run
    # without it.
    phase_correlation: bool = False
    phase_correlation_min_peak: float = 0.10
    phase_correlation_agree_tol_m: float = 0.10

    def __post_init__(self) -> None:
        if self.tolerance_m <= 0 or self.max_residual_m <= 0 or self.min_span_m <= 0:
            raise ValueError("registration tolerances must be positive")
        if self.min_inliers < 2 or self.min_grid_labels < 2:
            raise ValueError("registration needs at least two matched features")
        if not 0 < self.min_coverage <= 1 or not 0 <= self.min_span_fraction <= 1:
            raise ValueError("coverage and span fractions must lie in (0, 1]")
        if not 0 < self.competing_ratio <= 1:
            raise ValueError("competing_ratio must lie in (0, 1]")
        for page, meters_per_point in self.electrical_scale_overrides:
            if page < 1 or not math.isfinite(meters_per_point) or meters_per_point <= 0:
                raise ValueError("electrical scale overrides need a 1-based page and a positive scale")
        if not math.isfinite(self.phase_correlation_min_peak) or self.phase_correlation_min_peak < 0:
            raise ValueError("phase_correlation_min_peak must be a non-negative number")
        if not math.isfinite(self.phase_correlation_agree_tol_m) or self.phase_correlation_agree_tol_m <= 0:
            raise ValueError("phase_correlation_agree_tol_m must be positive")

    @property
    def wall_options(self) -> WallMatchOptions:
        """The shared wall matcher's thresholds, as declared here."""

        return WallMatchOptions(
            tolerance_m=self.tolerance_m,
            min_inliers=self.min_inliers,
            min_coverage=self.min_coverage,
            min_span_m=self.min_span_m,
            min_span_fraction=self.min_span_fraction,
            max_residual_m=self.max_residual_m,
            competing_ratio=self.competing_ratio,
        )


@dataclass(frozen=True, slots=True)
class PageRegistration:
    page: int
    status: str
    reason_codes: tuple[str, ...]
    transform: PdfPageTransform | None
    record: Mapping[str, Any]
    # A registered page with several drawings has one transform per drawing
    # instead of one page transform.
    drawing_transforms: tuple[DrawingRegionTransform, ...] = ()

    @property
    def placement(self) -> PdfPageTransform | tuple[DrawingRegionTransform, ...] | None:
        """What the electrical importer accepts for this page, if registered."""

        if self.status != REGISTERED:
            return None
        return self.drawing_transforms or self.transform


@dataclass(frozen=True, slots=True)
class ElectricalSheetRegistration:
    electrical_source_id: str
    architecture_model_id: str
    frame_id: str
    pages: tuple[PageRegistration, ...]

    @property
    def all_registered(self) -> bool:
        return bool(self.pages) and all(page.status == REGISTERED for page in self.pages)

    def page_transforms(
        self,
    ) -> dict[int, PdfPageTransform | tuple[DrawingRegionTransform, ...]] | None:
        """Every page's placement, or None unless every page is registered.

        A page with one drawing maps to its ``PdfPageTransform``; a page whose
        drawings registered separately maps to its ``DrawingRegionTransform``
        tuple. One page's transform is never offered for another page or for a
        partial document; the electrical importer then keeps the whole document
        pending.
        """

        if not self.all_registered:
            return None
        return self.registered_page_transforms()

    def registered_page_transforms(
        self,
    ) -> dict[int, PdfPageTransform | tuple[DrawingRegionTransform, ...]]:
        """Placements for registered pages only, keyed by original page.

        A pending page (cover, schedule, detail, single-line) no longer
        zeroes placement for the whole set: callers import exactly these
        pages (``selected_pages``) and exclude the rest with
        :meth:`pending_page_reasons`, so registered plan pages place their
        devices while pending pages stay unplaced. Gate D safety is
        unchanged: a pending page contributes no transform, and convergence
        accepts a target level only for a page this result registered.
        """

        placements = {
            page.page: page.placement
            for page in self.pages
            if page.status == REGISTERED
        }
        return {page: value for page, value in placements.items() if value is not None}

    def pending_page_reasons(self) -> dict[int, str]:
        """Why each pending page stayed unplaced, for excluded-page records."""

        return {
            page.page: "registration_pending: " + ",".join(page.reason_codes or ("unknown",))
            for page in self.pages
            if page.status != REGISTERED
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "electrical_source_id": self.electrical_source_id,
            "architecture_model_id": self.architecture_model_id,
            "frame_id": self.frame_id,
            "all_registered": self.all_registered,
            "pages": [dict(page.record) for page in self.pages],
        }


@dataclass(frozen=True, slots=True)
class _Target:
    region_id: str
    page: int
    frame_id: str
    level_id: str
    level_name: str
    level_elevation_m: float
    meters_per_point: float
    rotation_radians: float
    translation_m: tuple[float, float]
    confidence: float
    source_page: PdfPageObservation
    bbox_pt: tuple[float, float, float, float]
    grid_labels: Mapping[str, tuple[float, float]]


def _grid_labels_against(
    translation: tuple[float, float],
    electrical: Mapping[str, tuple[float, float]],
    target: _Target,
    scale: float,
    tolerance_pt: float,
) -> tuple[list[str], list[str]]:
    """Shared grid labels that do and do not land on their architectural bubble."""

    agreeing: list[str] = []
    disagreeing: list[str] = []
    for label in sorted(set(electrical) & set(target.grid_labels)):
        x, y = electrical[label]
        mapped = (x * scale + translation[0], y * scale + translation[1])
        if math.dist(mapped, target.grid_labels[label]) <= 2.0 * tolerance_pt:
            agreeing.append(label)
        else:
            disagreeing.append(label)
    return agreeing, disagreeing


def _grid_bubbles(
    page: PdfPageObservation,
    scope: tuple[float, float, float, float] | None = None,
) -> dict[str, tuple[float, float]]:
    """Source ring centers, independent of the label font's box offset."""
    return grid_ring_labels(page, scope)


def _match_grid(
    electrical: Mapping[str, tuple[float, float]],
    target: _Target,
    scale: float,
    options: SheetRegistrationOptions,
) -> tuple[tuple[float, float] | None, tuple[str, ...], float, list[str]]:
    """Translation from shared grid labels; every shared label must agree."""

    shared = sorted(set(electrical) & set(target.grid_labels))
    if not electrical or not target.grid_labels:
        return None, (), math.inf, ["missing_grid_evidence"]
    if len(shared) < options.min_grid_labels:
        return None, tuple(shared), math.inf, ["insufficient_grid_labels"]
    tolerance_pt = options.tolerance_m / target.meters_per_point
    shifts = {
        label: (
            target.grid_labels[label][0] - electrical[label][0] * scale,
            target.grid_labels[label][1] - electrical[label][1] * scale,
        )
        for label in shared
    }
    center = (median(value[0] for value in shifts.values()), median(value[1] for value in shifts.values()))
    if any(math.dist(value, center) > tolerance_pt for value in shifts.values()):
        return None, tuple(shared), math.inf, ["grid_labels_inconsistent"]
    translation = (
        sum(value[0] for value in shifts.values()) / len(shifts),
        sum(value[1] for value in shifts.values()) / len(shifts),
    )
    residual = math.sqrt(sum(math.dist(value, translation) ** 2 for value in shifts.values()) / len(shifts))
    points = [target.grid_labels[label] for label in shared]
    spread = max(
        max(p[0] for p in points) - min(p[0] for p in points),
        max(p[1] for p in points) - min(p[1] for p in points),
    )
    if spread * target.meters_per_point < options.min_span_m:
        return None, tuple(shared), residual, ["evidence_clustered"]
    return translation, tuple(shared), residual, []


def _compose(target: _Target, scale: float, translation_pt: tuple[float, float]) -> dict[str, float]:
    """Electrical displayed point -> architecture sheet point -> canonical frame."""

    mpp, rotation, tx_m, ty_m = composed_frame(
        target.meters_per_point,
        target.rotation_radians,
        target.translation_m,
        scale,
        translation_pt,
    )
    c, s = math.cos(rotation), math.sin(rotation)
    return {
        "m11_m_per_pt": mpp * c,
        "m12_m_per_pt": -mpp * s,
        "m21_m_per_pt": mpp * s,
        "m22_m_per_pt": mpp * c,
        "tx_m": tx_m,
        "ty_m": ty_m,
        "z_m": target.level_elevation_m,
    }


def _apply(coefficients: Mapping[str, float], point: tuple[float, float]) -> tuple[float, float]:
    x, y = point
    return (
        coefficients["m11_m_per_pt"] * x + coefficients["m12_m_per_pt"] * y + coefficients["tx_m"],
        coefficients["m21_m_per_pt"] * x + coefficients["m22_m_per_pt"] * y + coefficients["ty_m"],
    )


def _nearest_region_labels(
    page: PdfPageObservation,
    record: Mapping[str, Any],
    page_records: list[Mapping[str, Any]],
    meters_per_point: float,
) -> dict[str, tuple[float, float]]:
    labels = _grid_bubbles(page)
    if record.get("scope") == "sheet":
        return labels
    reach = max(72.0, 3.0 / meters_per_point)

    def distance(bbox: list[float], point: tuple[float, float]) -> float:
        dx = max(bbox[0] - point[0], 0.0, point[0] - bbox[2])
        dy = max(bbox[1] - point[1], 0.0, point[1] - bbox[3])
        return math.hypot(dx, dy)

    result: dict[str, tuple[float, float]] = {}
    for label, point in labels.items():
        ranked = sorted(
            (distance(item["source_bbox_pt"], point), item["region_id"])
            for item in page_records
            if item.get("source_bbox_pt")
        )
        if not ranked or ranked[0][1] != record["region_id"] or ranked[0][0] > reach:
            continue
        if len(ranked) > 1 and ranked[1][0] < 2.0 * ranked[0][0] + 18.0:
            continue
        result[label] = point
    return result


def _targets(
    architecture: BuildingModel,
    architecture_source: PdfDocumentObservation,
) -> tuple[_Target, ...]:
    lane = architecture.attributes.get("pdf_architecture")
    if not isinstance(lane, Mapping) or "drawing_regions" not in lane:
        raise SheetRegistrationError(
            "architecture model carries no pdf_architecture drawing regions (#103)"
        )
    if lane.get("content_sha256") != architecture_source.content_sha256:
        raise SheetRegistrationError(
            "architecture source observations are not from the PDF that produced the model"
        )
    pages = {page.page_number: page for page in architecture_source.pages}
    levels = {level.id: level for level in architecture.levels}
    records = [item for item in lane["drawing_regions"] if isinstance(item, Mapping)]
    targets: list[_Target] = []
    for record in records:
        frame = record.get("frame")
        if record.get("status") != "resolved" or not isinstance(frame, Mapping):
            continue
        if frame.get("frame_id") != architecture.coordinate_system.frame_id:
            raise SheetRegistrationError(
                f"drawing region {record['region_id']} targets a frame other than the model frame"
            )
        level = levels.get(record["level"]["level_id"])
        if level is None:
            raise SheetRegistrationError(
                f"drawing region {record['region_id']} references a level missing from the model"
            )
        page = pages[int(record["page"])]
        mpp = float(frame["meters_per_point"])
        targets.append(
            _Target(
                region_id=str(record["region_id"]),
                page=int(record["page"]),
                frame_id=str(frame["frame_id"]),
                level_id=level.id,
                level_name=level.name,
                level_elevation_m=level.elevation_m,
                meters_per_point=mpp,
                rotation_radians=float(frame["rotation_radians"]),
                translation_m=(float(frame["translation_m"][0]), float(frame["translation_m"][1])),
                confidence=float(record.get("confidence") or frame.get("confidence") or 0.0),
                source_page=page,
                bbox_pt=(
                    tuple(record["source_bbox_pt"])  # type: ignore[arg-type]
                    if record.get("source_bbox_pt")
                    else (0.0, 0.0, page.width_pt, page.height_pt)
                ),
                grid_labels=_nearest_region_labels(
                    page,
                    record,
                    [item for item in records if int(item["page"]) == page.page_number],
                    mpp,
                ),
            )
        )
    return tuple(sorted(targets, key=lambda item: item.region_id))


class _EvidenceCache:
    """Compute each sheet's wall evidence once per layer mode."""

    def __init__(self, electrical_page: PdfPageObservation, electrical_mpp: float) -> None:
        self.electrical_page = electrical_page
        self.electrical_mpp = electrical_mpp
        self._electrical: dict[bool, tuple[str, tuple[tuple[tuple[float, float, float, float], tuple[MatchSegment, ...]], ...]]] = {}
        self._views: dict[bool, SheetWallEvidence] = {}
        self._architecture: dict[tuple[str, bool], tuple[str, tuple[MatchSegment, ...]]] = {}

    def view(self, use_layers: bool) -> SheetWallEvidence:
        if use_layers not in self._views:
            self._views[use_layers] = sheet_wall_evidence(
                self.electrical_page,
                meters_per_point=self.electrical_mpp,
                use_wall_layers=use_layers,
            )
        return self._views[use_layers]

    def electrical(self, use_layers: bool) -> tuple[str, tuple[tuple[tuple[float, float, float, float], tuple[MatchSegment, ...]], ...]]:
        if use_layers not in self._electrical:
            view = self.view(use_layers)
            self._electrical[use_layers] = (
                view.evidence_kind,
                tuple((bbox, segments_from_evidence(items)) for bbox, items in view.drawings),
            )
        return self._electrical[use_layers]

    def drawing_walls(
        self,
        use_layers: bool,
        drawing_bbox: tuple[float, float, float, float],
    ) -> tuple[MatchSegment, ...]:
        """The walls of the one drawing in this mode whose centre lies in ``drawing_bbox``."""

        _, drawings = self.electrical(use_layers)
        found = [
            segments
            for bbox, segments in drawings
            if drawing_bbox[0] <= (bbox[0] + bbox[2]) / 2.0 <= drawing_bbox[2]
            and drawing_bbox[1] <= (bbox[1] + bbox[3]) / 2.0 <= drawing_bbox[3]
        ]
        return found[0] if len(found) == 1 else ()

    def architecture(self, target: _Target, use_layers: bool) -> tuple[str, tuple[MatchSegment, ...]]:
        key = (target.region_id, use_layers)
        if key not in self._architecture:
            kind, evidence = region_wall_evidence(
                target.source_page, target.bbox_pt, target.meters_per_point, use_wall_layers=use_layers,
            )
            self._architecture[key] = (kind, segments_from_evidence(evidence))
        return self._architecture[key]


def _evaluate_target(
    target: _Target,
    drawing_index: int | None,
    cache: _EvidenceCache,
    electrical_labels: Mapping[str, tuple[float, float]],
    options: SheetRegistrationOptions,
    electrical_level_names: tuple[str, ...] = (),
    drawing_bbox: tuple[float, float, float, float] | None = None,
) -> dict[str, Any]:
    """Match one electrical drawing against one architectural region.

    ``drawing_bbox`` selects one drawing of a multi-drawing page by position in
    each evidence mode (the two modes may split a sheet differently);
    otherwise ``drawing_index`` selects it.
    """

    scale = cache.electrical_mpp / target.meters_per_point
    walls: tuple[MatchSegment, ...] = ()
    architecture_walls: tuple[MatchSegment, ...] = ()
    evidence_kind = None
    if drawing_index is not None:
        # Compare like with like: wall-layer faces on both sheets when both have
        # them, otherwise paired wall faces on both sheets.
        for use_layers in (True, False):
            electrical_kind, drawings = cache.electrical(use_layers)
            architecture_kind, architecture_segments = cache.architecture(target, use_layers)
            if drawing_bbox is not None:
                drawing_walls = cache.drawing_walls(use_layers, drawing_bbox)
            else:
                drawing_walls = drawings[drawing_index][1] if drawing_index < len(drawings) else ()
            if electrical_kind == architecture_kind and drawing_walls and architecture_segments:
                walls = drawing_walls
                architecture_walls = architecture_segments
                evidence_kind = architecture_kind
                break
    wall_match: WallMatch | None = None
    wall_reasons = ["missing_wall_evidence"]
    runner_up: WallMatch | None = None
    orientation_alternative: dict[str, Any] | None = None
    if walls and architecture_walls:
        compared = register_walls(
            walls,
            architecture_walls,
            scale=scale,
            target_meters_per_point=target.meters_per_point,
            options=options.wall_options,
        )
        wall_match, wall_reasons = compared.match, list(compared.reason_codes)
        runner_up, orientation_alternative = compared.runner_up, compared.orientation_alternative
    grid_translation, grid_shared, grid_residual, grid_reasons = _match_grid(
        electrical_labels, target, scale, options,
    )
    tolerance_pt = options.tolerance_m / target.meters_per_point
    wall_ok = wall_match is not None and not wall_reasons
    wall_tied = wall_match is not None and wall_reasons == ["ambiguous_orientation"]
    grid_ok = grid_translation is not None and not grid_reasons
    method = None
    translation = None
    reasons: list[str] = []
    grid_outliers: list[str] = []
    if wall_ok or wall_tied:
        # Explicit grid labels must agree with the wall placement. One stray
        # label (a keynote tag that happens to share a grid label) is tolerated
        # when at least two others agree; any larger contradiction refuses.
        assert wall_match is not None
        agreeing, disagreeing = _grid_labels_against(
            wall_match.translation_pt, electrical_labels, target, scale, tolerance_pt,
        )
        if len(agreeing) + len(disagreeing) >= options.min_grid_labels:
            if len(disagreeing) >= 2 or (disagreeing and len(agreeing) < 2):
                reasons = (
                    ["grid_labels_inconsistent"]
                    if "grid_labels_inconsistent" in grid_reasons
                    else ["registration_methods_disagree"]
                )
            else:
                method, translation = "wall_vectors_and_grid_labels", wall_match.translation_pt
                grid_outliers = disagreeing
        elif wall_ok:
            method, translation = "wall_vectors", wall_match.translation_pt
        else:
            reasons = ["ambiguous_orientation"]
    elif wall_match is not None and wall_reasons == ["orientation_incompatible"]:
        # A better mirrored or turned wall placement is itself a contradiction;
        # grid labels do not override it.
        reasons = ["orientation_incompatible"]
    elif grid_ok:
        method, translation = "grid_labels", grid_translation
    if (
        method is not None
        and len(electrical_level_names) == 1
        and target.level_name != "Unlabeled Level"
        and _level_key(electrical_level_names[0]) != _level_key(target.level_name)
    ):
        # The sheets themselves name different levels; do not place one on the other.
        method, translation, reasons = None, None, ["level_name_mismatch"]
    if method is None and not reasons:
        reasons = sorted(set(wall_reasons) | set(grid_reasons))
        if {"missing_wall_evidence", "missing_grid_evidence"} <= set(reasons):
            reasons = ["missing_registration_evidence"]
        else:
            reasons = [code for code in reasons if code not in {"missing_wall_evidence", "missing_grid_evidence"}]
    result: dict[str, Any] = {
        "target_region_id": target.region_id,
        "target_page": target.page,
        "level_id": target.level_id,
        "scale_ratio": scale,
        "accepted": method is not None,
        "method": method,
        "reason_codes": reasons,
        "wall_evidence_kind": evidence_kind,
        "electrical_wall_segment_count": len(walls),
        "architecture_wall_segment_count": len(architecture_walls),
        "wall_inlier_count": len(wall_match.inliers) if wall_match else 0,
        "wall_coverage": round(wall_match.coverage, 6) if wall_match else 0.0,
        "wall_residual_rms_m": (
            round(wall_match.residual_rms_pt * target.meters_per_point, 9)
            if wall_match and math.isfinite(wall_match.residual_rms_pt) else None
        ),
        "wall_inlier_span_m": (
            [round(value * target.meters_per_point, 6) for value in wall_match.span_pt]
            if wall_match else None
        ),
        "competing_translation_pt": (
            [round(value, 6) for value in runner_up.translation_pt] if runner_up else None
        ),
        "competing_inlier_count": len(runner_up.inliers) if runner_up else 0,
        "_runner_up": runner_up,
        "grid_labels_shared": list(grid_shared),
        "grid_label_outliers": grid_outliers,
        "electrical_level_names": list(electrical_level_names),
        "target_level_name": target.level_name,
        "orientation_alternative": orientation_alternative,
        "grid_residual_rms_m": (
            round(grid_residual * target.meters_per_point, 9) if math.isfinite(grid_residual) else None
        ),
        "_translation_pt": translation,
        "_wall_match": wall_match,
        "_target": target,
        "_walls": walls,
        "_architecture_walls": architecture_walls,
    }
    return result


def _diagnose(
    best: Mapping[str, Any],
    options: SheetRegistrationOptions,
) -> tuple[list[str], dict[str, Any]]:
    """Would the walls match under a rotation or another scale? Diagnostics only."""

    target: _Target = best["_target"]
    walls: tuple[MatchSegment, ...] = best["_walls"]
    architecture_walls: tuple[MatchSegment, ...] = best["_architecture_walls"]
    scale = float(best["scale_ratio"])
    if not walls or not architecture_walls:
        return [], {}
    rotations = []
    for mirrored, quarter_turns in ALTERNATIVE_ORIENTATIONS:
        match, failures, _ = match_walls(
            walls,
            architecture_walls,
            scale=scale,
            target_meters_per_point=target.meters_per_point,
            options=options.wall_options,
            quarter_turns=quarter_turns,
            mirrored=mirrored,
        )
        if match is not None and not failures:
            rotations.append((-len(match.inliers), mirrored, quarter_turns))
    if rotations:
        _, mirrored, quarter_turns = min(rotations)
        return ["orientation_incompatible"], {
            "matching_rotation_degrees": 90 * quarter_turns,
            "matching_mirrored": mirrored,
        }
    ratios = []
    for ratio in options.diagnostic_scale_ratios:
        match, failures, _ = match_walls(
            walls,
            architecture_walls,
            scale=scale * ratio,
            target_meters_per_point=target.meters_per_point,
            options=options.wall_options,
        )
        if match is not None and not failures:
            ratios.append((-len(match.inliers), ratio))
    if ratios:
        return ["scale_incompatible"], {"matching_scale_ratio_to_printed": min(ratios)[1]}
    return [], {}


_PHASE_MARGIN_PT = 8.0


def _phase_correlation_mask(
    candidate: Mapping[str, Any],
    options: SheetRegistrationOptions,
) -> MaskRegistration | None:
    """The whole-mask translation estimate for one candidate, or ``None``.

    Runs only when the option is on and both sides carried wall segments. The
    electrical walls are scaled by the same printed-scale ratio the wall
    candidates use, so the only remaining unknown is the translation, which
    the correlation returns in architecture sheet points against the
    architecture region's walls. Both masks rasterize onto one canvas spanning
    their union; the equal offset applied to both leaves the measured shift
    unchanged. A missing ``registration`` extra raises its ImportError.
    """

    walls: tuple[MatchSegment, ...] = candidate["_walls"]
    architecture_walls: tuple[MatchSegment, ...] = candidate["_architecture_walls"]
    if not walls or not architecture_walls:
        return None
    scale = float(candidate["scale_ratio"])
    scaled = map_segments(walls, scale, 0, False)
    points = [
        point
        for segments in (scaled, architecture_walls)
        for item in segments
        for point in (item.start, item.end)
    ]
    origin = (
        math.floor(min(point[0] for point in points)) - _PHASE_MARGIN_PT,
        math.floor(min(point[1] for point in points)) - _PHASE_MARGIN_PT,
    )
    size = (
        math.ceil(max(point[0] for point in points)) + _PHASE_MARGIN_PT - origin[0],
        math.ceil(max(point[1] for point in points)) + _PHASE_MARGIN_PT - origin[1],
    )

    def local(segments: tuple[MatchSegment, ...]) -> list[tuple[tuple[float, float], tuple[float, float]]]:
        return [
            (
                (item.start[0] - origin[0], item.start[1] - origin[1]),
                (item.end[0] - origin[0], item.end[1] - origin[1]),
            )
            for item in segments
        ]

    return register_by_phase_correlation(
        local(scaled),
        local(architecture_walls),
        page_size_pt=size,
        min_peak=options.phase_correlation_min_peak,
    )


def _phase_agrees(
    mask: MaskRegistration,
    translation_pt: tuple[float, float],
    target: _Target,
    options: SheetRegistrationOptions,
) -> bool:
    """Does the correlation shift land within tolerance of one translation?

    Both are architecture-sheet point translations; separating them by d
    points displaces each mapped model point by d * meters_per_point, so
    agreement is judged in metres via that scale.
    """

    shift_m = math.dist((mask.dx_pt, mask.dy_pt), translation_pt) * target.meters_per_point
    return shift_m <= options.phase_correlation_agree_tol_m


def _phase_correlation_record(mask: MaskRegistration, agreeing_index: int | None) -> dict[str, Any]:
    """The recorded cross-check diagnostics for one decision.

    ``agrees_with`` is the candidates-list index of the candidate whose
    translation the shift agreed with (for a ``competing_transforms`` tie, the
    contested translation belongs to that one candidate), or ``None``.
    """

    return {
        "dx_pt": round(mask.dx_pt, 6),
        "dy_pt": round(mask.dy_pt, 6),
        "peak": round(mask.peak, 9),
        "converged": mask.converged,
        "agrees_with": agreeing_index,
    }


def _tie_break_registration(
    best: Mapping[str, Any],
    winning: WallMatch,
    options: SheetRegistrationOptions,
) -> dict[str, Any]:
    """Accept the one contested translation the phase correlation agreed with."""

    target: _Target = best["_target"]
    scale = float(best["scale_ratio"])
    method = "wall_vectors_phase_correlation_tiebreak"
    registration = {
        "method": "sheet registration by wall vectors with a phase-correlation tie-break",
        "derivation": DERIVATION_INFERRED,
        "evidence_method": method,
        "tie_break": True,
        "target_region_id": target.region_id,
        "agreeing_region_ids": [target.region_id],
        "target_page": target.page,
        "level_id": target.level_id,
        "level_elevation_m": target.level_elevation_m,
        "scale_ratio": scale,
        "rotation_degrees": 0,
        "translation_pt": [round(value, 9) for value in winning.translation_pt],
        "wall_inlier_count": len(winning.inliers),
        "wall_coverage": round(winning.coverage, 6),
        "wall_residual_rms_m": (
            round(winning.residual_rms_pt * target.meters_per_point, 9)
            if math.isfinite(winning.residual_rms_pt) else None
        ),
        "wall_inlier_span_m": [
            round(value * target.meters_per_point, 6) for value in winning.span_pt
        ],
        "grid_labels_shared": best["grid_labels_shared"],
        "matched_evidence_sample": [list(pair) for pair in winning.inliers[:20]],
        "tolerance_m": options.tolerance_m,
        "confidence": round(min(target.confidence, _METHOD_CONFIDENCE[method]), 6),
    }
    coefficients = {key: round(value, 12) for key, value in _compose(target, scale, winning.translation_pt).items()}
    transform = PdfPageTransform(frame_id=target.frame_id, registration=registration, **coefficients)
    return {
        "registration": registration,
        "page_transform": transform.to_attributes(),
        "transform": transform,
    }


def _page_record_base(page: PdfPageObservation) -> dict[str, Any]:
    return {"page": page.page_number, "status": REGISTRATION_PENDING, "reason_codes": []}


def _public(candidate: Mapping[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in candidate.items() if not key.startswith("_")}


def _shared_page_frame(
    page: PdfPageObservation,
    targets: tuple[_Target, ...],
    options: SheetRegistrationOptions,
    content_sha256: str,
) -> PageRegistration | None:
    """Reuse a whole-sheet frame when both lanes observed the identical page.

    This is a source-coordinate identity, not a proposed geometric match.
    Bounded drawings, competing frames, changed observations and conflicting
    scale declarations still go through the ordinary registration checks.
    """

    same_page = [target for target in targets if target.page == page.page_number]
    if len(same_page) != 1:
        return None
    target = same_page[0]
    if target.source_page != page or target.bbox_pt != (0.0, 0.0, page.width_pt, page.height_pt):
        return None
    printed = printed_sheet_scale(page)
    electrical_mpp = dict(options.electrical_scale_overrides).get(
        page.page_number, printed[0] if printed else None,
    )
    if electrical_mpp is None or not math.isclose(
        electrical_mpp, target.meters_per_point, rel_tol=1e-9, abs_tol=1e-12,
    ):
        return None
    registration = {
        "method": "shared PDF page frame",
        "derivation": DERIVATION_INFERRED,
        "evidence_method": "shared_source_page",
        "source_content_sha256": content_sha256,
        "source_page": page.page_number,
        "target_region_id": target.region_id,
        "agreeing_region_ids": [target.region_id],
        "target_page": target.page,
        "level_id": target.level_id,
        "level_elevation_m": target.level_elevation_m,
        "scale_ratio": 1.0,
        "rotation_degrees": 0,
        "translation_pt": [0.0, 0.0],
        "confidence": round(target.confidence, 6),
    }
    coefficients = {key: round(value, 12) for key, value in _compose(target, 1.0, (0.0, 0.0)).items()}
    transform = PdfPageTransform(frame_id=target.frame_id, registration=registration, **coefficients)
    record = {
        "page": page.page_number, "status": REGISTERED, "reason_codes": [],
        "registration": registration, "page_transform": transform.to_attributes(),
    }
    return PageRegistration(page.page_number, REGISTERED, (), transform, record)


def _register_page(
    page: PdfPageObservation,
    targets: tuple[_Target, ...],
    options: SheetRegistrationOptions,
) -> PageRegistration:
    record = _page_record_base(page)
    overrides = dict(options.electrical_scale_overrides)
    if page.page_number in overrides:
        electrical_mpp = overrides[page.page_number]
        record["electrical_scale"] = {
            "meters_per_point": electrical_mpp,
            "method": "caller-supplied electrical sheet scale",
        }
    else:
        printed = printed_sheet_scale(page)
        if printed is None:
            record["reason_codes"] = ["scale_unresolved"]
            return PageRegistration(page.page_number, REGISTRATION_PENDING, ("scale_unresolved",), None, record)
        electrical_mpp = printed[0]
        record["electrical_scale"] = {
            "meters_per_point": printed[0],
            "method": "parsed printed scale annotation",
            "source_text": printed[1],
            "source_element_id": printed[2],
        }
    if not targets:
        record["reason_codes"] = ["no_resolved_architectural_region"]
        return PageRegistration(
            page.page_number, REGISTRATION_PENDING, ("no_resolved_architectural_region",), None, record,
        )

    cache = _EvidenceCache(page, electrical_mpp)
    wall_kind, drawings = cache.electrical(True)
    labels = _grid_bubbles(page)
    level_names = drawing_level_names(page)
    record["evidence"] = {
        "wall_kind": wall_kind,
        "drawing_count": len(drawings),
        "wall_segment_count": sum(len(items) for _, items in drawings),
        "grid_labels": sorted(labels),
    }
    if not drawings and not labels:
        record["reason_codes"] = ["missing_registration_evidence"]
        record["bounded_vision_question"] = (
            "No wall vectors or grid bubbles were found on this electrical page. A later "
            "#98 vision task may locate two or more control points it shares with one "
            "resolved architectural drawing region; nothing was inferred here."
        )
        return PageRegistration(
            page.page_number, REGISTRATION_PENDING, ("missing_registration_evidence",), None, record,
        )

    drawing_boxes: list[tuple[float, float, float, float] | None] = [bbox for bbox, _ in drawings] or [None]
    if len(drawing_boxes) == 1:
        candidates = [
            _evaluate_target(
                target,
                0 if drawing_boxes[0] is not None else None,
                cache,
                labels,
                options,
                level_names,
            )
            for target in targets
        ]
        decision = _decide(candidates, drawing_boxes[0], options)
        record.update(decision["record"])
        if decision["transform"] is None:
            record["reason_codes"] = decision["reason_codes"]
            return PageRegistration(
                page.page_number, REGISTRATION_PENDING, tuple(decision["reason_codes"]), None, record,
            )
        record.update({"status": REGISTERED, "reason_codes": []})
        return PageRegistration(page.page_number, REGISTERED, (), decision["transform"], record)

    # Several drawings: each is registered on its own evidence (walls inside
    # it, grid bubbles and level names printed with it). The page registers
    # only when every drawing does; each then places the points inside its
    # own extents.
    view = cache.view(True)
    drawing_records: list[dict[str, Any]] = []
    region_transforms: list[DrawingRegionTransform] = []
    reasons: set[str] = set()
    for index, bbox in enumerate(drawing_boxes):
        assert bbox is not None
        scope = view.drawing_scopes[index] if index < len(view.drawing_scopes) else bbox
        names = view.drawing_level_names[index] if index < len(view.drawing_level_names) else ()
        drawing_labels = _grid_bubbles(page, scope)
        candidates = [
            _evaluate_target(
                target, index, cache, drawing_labels, options, names, drawing_bbox=bbox,
            )
            for target in targets
        ]
        decision = _decide(candidates, bbox, options)
        drawing_record: dict[str, Any] = {
            "index": index + 1,
            "source_bbox_pt": list(bbox),
            "scope_bbox_pt": list(scope),
            "level_names": list(names),
            "grid_labels": sorted(drawing_labels),
            "status": REGISTERED if decision["transform"] is not None else REGISTRATION_PENDING,
            "reason_codes": decision["reason_codes"],
            **decision["record"],
        }
        drawing_records.append(drawing_record)
        if decision["transform"] is None:
            reasons.update(decision["reason_codes"])
        else:
            region_transforms.append(DrawingRegionTransform(tuple(scope), decision["transform"]))
    record["drawings"] = drawing_records
    record["registration_mode"] = "per_drawing"
    if reasons or len(region_transforms) != len(drawing_boxes):
        record["reason_codes"] = sorted(reasons)
        return PageRegistration(
            page.page_number, REGISTRATION_PENDING, tuple(record["reason_codes"]), None, record,
        )
    scopes = [item.source_bbox_pt for item in region_transforms]
    if any(
        first[0] <= second[2] and second[0] <= first[2] and first[1] <= second[3] and second[1] <= first[3]
        for position, first in enumerate(scopes)
        for second in scopes[position + 1:]
    ):
        # Overlapping drawing extents cannot say which drawing a point belongs to.
        record["reason_codes"] = ["drawing_regions_overlap"]
        return PageRegistration(
            page.page_number, REGISTRATION_PENDING, ("drawing_regions_overlap",), None, record,
        )
    record.update({"status": REGISTERED, "reason_codes": []})
    return PageRegistration(
        page.page_number, REGISTERED, (), None, record, drawing_transforms=tuple(region_transforms),
    )


def _decide(
    candidates: list[dict[str, Any]],
    probe_box: tuple[float, float, float, float] | None,
    options: SheetRegistrationOptions,
) -> dict[str, Any]:
    """Accept one drawing's placement, or say why not.

    With ``phase_correlation``, the whole-mask shift is an independent,
    global cross-check of every decision: it breaks a ``competing_transforms``
    near-tie whose contested translations exactly one of them agrees with,
    refuses an accepted placement it converged against, and otherwise only
    records diagnostics under ``phase_correlation``.

    Returns ``record`` (the public candidates plus diagnostics or the accepted
    registration), ``reason_codes``, and ``transform`` (``None`` unless
    registered).
    """

    record: dict[str, Any] = {"candidates": [_public(item) for item in candidates]}
    accepted = [item for item in candidates if item["accepted"]]
    if not accepted:
        best = sorted(
            candidates,
            key=lambda item: (-item["wall_inlier_count"], -len(item["grid_labels_shared"]), item["target_region_id"]),
        )[0]
        phase = _phase_correlation_mask(best, options) if options.phase_correlation else None
        winning: WallMatch | None = None
        tied = False
        if phase is not None:
            tied = phase.converged and set(best["reason_codes"]) == {"competing_transforms"}
            if tied:
                # The two contested translations are this candidate's best wall
                # match and its runner-up; a shift agreeing with exactly one
                # breaks the tie. Zero or several agreeing keep the refusal.
                contested = [
                    item for item in (best["_wall_match"], best["_runner_up"]) if item is not None
                ]
                agreeing = [
                    item
                    for item in contested
                    if _phase_agrees(phase, item.translation_pt, best["_target"], options)
                ]
                if len(agreeing) == 1:
                    winning = agreeing[0]
            record["phase_correlation"] = _phase_correlation_record(
                phase, candidates.index(best) if winning is not None else None
            )
        if winning is not None:
            tie = _tie_break_registration(best, winning, options)
            record.update({"registration": tie["registration"], "page_transform": tie["page_transform"]})
            return {"record": record, "reason_codes": [], "transform": tie["transform"]}
        reasons = list(best["reason_codes"])
        if tied:
            reasons.append("phase_correlation_inconclusive")
        diagnostic_codes, diagnostics = (
            _diagnose(best, options)
            if reasons == ["insufficient_matched_evidence"]
            else ([], {})
        )
        if diagnostic_codes:
            reasons = diagnostic_codes
            record["diagnostics"] = {"target_region_id": best["target_region_id"], **diagnostics}
        elif best.get("orientation_alternative") and set(reasons) & {
            "orientation_incompatible", "ambiguous_orientation",
        }:
            record["diagnostics"] = {
                "target_region_id": best["target_region_id"],
                "identity_wall_inlier_count": best["wall_inlier_count"],
                "alternative": best["orientation_alternative"],
            }
        return {
            "record": record,
            "reason_codes": sorted(set(reasons)) or ["insufficient_matched_evidence"],
            "transform": None,
        }

    composed = {
        item["target_region_id"]: _compose(item["_target"], item["scale_ratio"], item["_translation_pt"])
        for item in accepted
    }
    ranked = sorted(
        accepted,
        key=lambda item: (-item["wall_inlier_count"], -len(item["grid_labels_shared"]), item["target_region_id"]),
    )
    chosen = ranked[0]
    phase = _phase_correlation_mask(chosen, options) if options.phase_correlation else None
    phase_agrees: bool | None = None
    if phase is not None:
        # Not converged (weak peak) records diagnostics only: no verdict.
        phase_agrees = (
            _phase_agrees(phase, chosen["_translation_pt"], chosen["_target"], options)
            if phase.converged else None
        )
        record["phase_correlation"] = _phase_correlation_record(
            phase, candidates.index(chosen) if phase_agrees else None
        )
    probe_box = probe_box or (0.0, 0.0, 1.0, 1.0)
    corners = [
        (probe_box[0], probe_box[1]), (probe_box[2], probe_box[1]),
        (probe_box[2], probe_box[3]), (probe_box[0], probe_box[3]),
    ]
    chosen_coefficients = composed[chosen["target_region_id"]]
    agreeing = []
    disagreeing = []
    for item in ranked:
        coefficients = composed[item["target_region_id"]]
        same_level = item["level_id"] == chosen["level_id"]
        same_place = all(
            math.dist(_apply(coefficients, corner), _apply(chosen_coefficients, corner)) <= options.tolerance_m
            for corner in corners
        )
        (agreeing if same_level and same_place else disagreeing).append(item["target_region_id"])
    if disagreeing:
        record["competing_region_ids"] = sorted(agreeing + disagreeing)
        return {"record": record, "reason_codes": ["competing_targets"], "transform": None}
    if phase_agrees is False:
        # One accepted candidate, and the converged global mask places the
        # page confidently elsewhere: refuse instead of registering a wrong
        # accept.
        return {"record": record, "reason_codes": ["phase_correlation_disagrees"], "transform": None}

    target: _Target = chosen["_target"]
    wall_match: WallMatch | None = chosen["_wall_match"]
    confidence = round(min(target.confidence, _METHOD_CONFIDENCE[chosen["method"]]), 6)
    registration = {
        "method": f"sheet registration by {chosen['method'].replace('_', ' ')}",
        "derivation": DERIVATION_INFERRED,
        "evidence_method": chosen["method"],
        "target_region_id": target.region_id,
        "agreeing_region_ids": sorted(agreeing),
        "target_page": target.page,
        "level_id": target.level_id,
        "level_elevation_m": target.level_elevation_m,
        "scale_ratio": chosen["scale_ratio"],
        "rotation_degrees": 0,
        "translation_pt": [round(value, 9) for value in chosen["_translation_pt"]],
        "wall_inlier_count": chosen["wall_inlier_count"],
        "wall_coverage": chosen["wall_coverage"],
        "wall_residual_rms_m": chosen["wall_residual_rms_m"],
        "wall_inlier_span_m": chosen["wall_inlier_span_m"],
        "grid_labels_shared": chosen["grid_labels_shared"],
        "matched_evidence_sample": [list(pair) for pair in (wall_match.inliers[:20] if wall_match else ())],
        "tolerance_m": options.tolerance_m,
        "confidence": confidence,
    }
    coefficients = {key: round(value, 12) for key, value in chosen_coefficients.items()}
    transform = PdfPageTransform(frame_id=target.frame_id, registration=registration, **coefficients)
    record.update({"registration": registration, "page_transform": transform.to_attributes()})
    return {"record": record, "reason_codes": [], "transform": transform}


def register_electrical_sheets(
    architecture: BuildingModel,
    architecture_source: PdfDocumentObservation,
    electrical_source: PdfDocumentObservation,
    *,
    options: SheetRegistrationOptions | None = None,
) -> ElectricalSheetRegistration:
    """Propose each electrical page's transform into a resolved architectural frame.

    ``architecture_source`` must be the observation document that produced
    ``architecture``; ``electrical_source`` is the same extraction applied to the
    electrical PDF. Neither model is modified.
    """

    options = options or SheetRegistrationOptions()
    targets = _targets(architecture, architecture_source)
    digest = architecture_source.content_sha256
    shared_pdf = (
        len(digest) == 64
        and all(char in "0123456789abcdef" for char in digest)
        and digest == electrical_source.content_sha256
    )
    pages = tuple(
        (_shared_page_frame(page, targets, options, digest) if shared_pdf else None)
        or _register_page(page, targets, options)
        for page in sorted(electrical_source.pages, key=lambda item: item.page_number)
    )
    # Bind accepted evidence to the source/page and coefficients that actually
    # passed registration. Downstream attributes alone are not an acceptance
    # record: the electrical model must retain the matching provenance too.
    bound_pages = []
    for page in pages:
        if page.status != REGISTERED:
            bound_pages.append(page)
            continue

        def bind(transform: PdfPageTransform) -> PdfPageTransform:
            coefficients = transform.to_attributes()
            coefficients.pop("registration", None)
            return replace(transform, registration={
                **transform.registration,
                "source_binding": {
                    "producer": "oabm.pdf_sheet_registration.v1",
                    "architecture_model_id": architecture.model_id,
                    "electrical_source_id": electrical_source.source_id,
                    "source_page": page.page,
                    "page_transform": coefficients,
                },
            })

        record = dict(page.record)
        transform = bind(page.transform) if page.transform is not None else None
        drawings = tuple(replace(drawing, transform=bind(drawing.transform))
                         for drawing in page.drawing_transforms)
        if transform is not None:
            record.update(registration=transform.registration,
                          page_transform=transform.to_attributes())
        if drawings:
            record["drawings"] = [
                {**drawing_record, "registration": drawing.transform.registration,
                 "page_transform": drawing.transform.to_attributes()}
                for drawing_record, drawing in zip(record["drawings"], drawings)
            ]
        bound_pages.append(replace(page, transform=transform,
                                   drawing_transforms=drawings, record=record))
    return ElectricalSheetRegistration(
        electrical_source_id=electrical_source.source_id,
        architecture_model_id=architecture.model_id,
        frame_id=architecture.coordinate_system.frame_id,
        pages=tuple(bound_pages),
    )


def register_electrical_pdf(
    architecture: BuildingModel,
    architecture_pdf: str | Path,
    electrical_pdf: str | Path,
    *,
    options: SheetRegistrationOptions | None = None,
) -> ElectricalSheetRegistration:
    """Convenience wrapper that extracts both PDFs' sheet observations first."""

    return register_electrical_sheets(
        architecture,
        extract_sheet_observations(architecture_pdf),
        extract_sheet_observations(electrical_pdf),
        options=options,
    )
