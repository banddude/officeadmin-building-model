"""3D GLB highlight adapter for unsure items on a confidence review (#241).

Marks every entity flagged by a :class:`ConfidenceReviewManifest` (excluding
plain ``quantity_warning_unmeasured_entities`` notices) as emphasized in the 3D
glTF/GLB export, and optionally dims all confident entities so unsure items
stand out immediately in the 3D viewer without mutating the canonical model.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import math
from pathlib import Path
from typing import Any

from oabm.exports.gltf import to_glb
from oabm.model import BuildingModel, ContractError
from oabm.qa.confidence_review import (
    ConfidenceReviewManifest,
    EvidenceReference,
    ReviewConfig,
    _entity_collections,
    build_confidence_review,
)
from oabm.qa.review_threshold_policy import ResolvedThreshold


def _validated_dimmed_params(
    dim_confident: bool,
    dimmed_alpha: float,
    dimmed_color: tuple[float, float, float],
) -> tuple[bool, float, tuple[float, float, float]]:
    if type(dim_confident) is not bool:
        raise ContractError("dim_confident must be a boolean")
    if (
        isinstance(dimmed_alpha, bool)
        or not isinstance(dimmed_alpha, (int, float))
        or not math.isfinite(dimmed_alpha)
        or not 0.0 <= float(dimmed_alpha) <= 1.0
    ):
        raise ContractError("dimmed_alpha must be a finite number in [0, 1]")
    if not isinstance(dimmed_color, (tuple, list)) or len(dimmed_color) != 3:
        raise ContractError("dimmed_color must be a 3-channel RGB tuple in [0, 1]")
    channels: list[float] = []
    for channel in dimmed_color:
        if (
            isinstance(channel, bool)
            or not isinstance(channel, (int, float))
            or not math.isfinite(channel)
            or not 0.0 <= float(channel) <= 1.0
        ):
            raise ContractError("dimmed_color channels must be finite numbers in [0, 1]")
        channels.append(float(channel))
    return dim_confident, float(dimmed_alpha), (channels[0], channels[1], channels[2])


def build_confidence_highlight_glb_options(
    model: BuildingModel,
    manifest: ConfidenceReviewManifest,
    *,
    dim_confident: bool = True,
    dimmed_alpha: float = 0.25,
    dimmed_color: tuple[float, float, float] = (0.62, 0.62, 0.62),
) -> dict[str, Any]:
    """Derive deterministic ``to_glb`` highlight options from a review manifest.

    - Fails closed if ``manifest.model_id != model.model_id``.
    - Emphasizes every canonical entity flagged by a review item (skipping
      plain ``quantity_warning_unmeasured_entities`` notices so unmeasured
      reference entities do not flood the highlight set).
    - When ``dim_confident=True`` and at least one entity is emphasized, dims
      all other canonical entities; when nothing is unsure, dims nothing so a
      clean model renders at full opacity.
    """
    if not isinstance(manifest, ConfidenceReviewManifest):
        raise ContractError("manifest must be a ConfidenceReviewManifest")
    if manifest.model_id != model.model_id:
        raise ContractError("confidence review manifest model_id does not match canonical model")
    dim_flag, alpha_val, color_val = _validated_dimmed_params(
        dim_confident, dimmed_alpha, dimmed_color
    )

    all_entity_ids = sorted(
        {entity.id for entities in _entity_collections(model).values() for entity in entities}
    )
    known = set(all_entity_ids)

    unsure: set[str] = set()
    for item in manifest.items:
        if item.reasons == ("quantity_warning_unmeasured_entities",):
            continue
        for entity_id in item.entity_ids:
            if entity_id in known:
                unsure.add(entity_id)

    emphasized_ids = tuple(sorted(unsure))
    if dim_flag and emphasized_ids:
        dimmed_ids = tuple(entity_id for entity_id in all_entity_ids if entity_id not in unsure)
    else:
        dimmed_ids = ()

    return {
        "emphasized_ids": emphasized_ids,
        "dimmed_ids": dimmed_ids,
        "dimmed_alpha": alpha_val,
        "dimmed_color": color_val,
    }


def export_confidence_highlighted_glb(
    model: BuildingModel,
    path: str | Path,
    *,
    config: ReviewConfig | ResolvedThreshold,
    dim_confident: bool = True,
    dimmed_alpha: float = 0.25,
    dimmed_color: tuple[float, float, float] = (0.62, 0.62, 0.62),
    evidence: Sequence[EvidenceReference] = (),
    panel_schedule_crosschecks: Sequence[Mapping[str, Any]] | None = None,
    schedule_count_crosschecks: Sequence[Mapping[str, Any]] | None = None,
    assembly_quantity_crosschecks: Sequence[Mapping[str, Any]] | None = None,
) -> tuple[Path, ConfidenceReviewManifest, dict[str, Any]]:
    """Export a 3D GLB with unsure review items highlighted and return its binding."""
    manifest = build_confidence_review(
        model,
        config,
        evidence=evidence,
        panel_schedule_crosschecks=panel_schedule_crosschecks,
        schedule_count_crosschecks=schedule_count_crosschecks,
        assembly_quantity_crosschecks=assembly_quantity_crosschecks,
    )
    gltf_options = build_confidence_highlight_glb_options(
        model,
        manifest,
        dim_confident=dim_confident,
        dimmed_alpha=dimmed_alpha,
        dimmed_color=dimmed_color,
    )
    out_path = Path(path)
    to_glb(model, out_path, **gltf_options)
    return out_path, manifest, gltf_options
