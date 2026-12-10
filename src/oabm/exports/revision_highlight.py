"""3D GLB highlight adapter for revision diffs (#235).

Highlights added, changed, or removed canonical entities from a
:class:`RevisionDiff` in a 3D glTF/GLB export and optionally dims unchanged
entities so revision deltas stand out immediately in the 3D viewer without
mutating either canonical snapshot.
"""
from __future__ import annotations

from collections.abc import Sequence
import math
from pathlib import Path
from typing import Any

from oabm.exports.gltf import to_glb
from oabm.model import BuildingModel, ContractError
from oabm.qa.revision_diff import (
    RevisionDiff,
    _entity_collections,
    build_revision_diff,
)

_ALLOWED_SNAPSHOTS = frozenset({"target", "base"})
_ALLOWED_CHANGES_BY_SNAPSHOT = {
    "target": frozenset({"added", "changed"}),
    "base": frozenset({"removed", "changed"}),
}


def _validated_dimmed_params(
    dim_unchanged: bool,
    dimmed_alpha: float,
    dimmed_color: tuple[float, float, float],
) -> tuple[bool, float, tuple[float, float, float]]:
    if type(dim_unchanged) is not bool:
        raise ContractError("dim_unchanged must be a boolean")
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
    return dim_unchanged, float(dimmed_alpha), (channels[0], channels[1], channels[2])


def build_revision_highlight_glb_options(
    model: BuildingModel,
    diff: RevisionDiff,
    *,
    snapshot: str = "target",
    change_kinds: Sequence[str] | None = None,
    dim_unchanged: bool = True,
    dimmed_alpha: float = 0.25,
    dimmed_color: tuple[float, float, float] = (0.62, 0.62, 0.62),
) -> dict[str, Any]:
    """Derive deterministic ``to_glb`` highlight options from a revision diff.

    - ``snapshot="target"`` highlights ``added`` and ``changed`` entities in the
      revised model (and requires ``diff.target_model_id == model.model_id``).
    - ``snapshot="base"`` highlights ``removed`` and ``changed`` entities in the
      prior model (and requires ``diff.base_model_id == model.model_id``).
    - Optional ``change_kinds`` narrows the highlighted set within the snapshot's
      supported change kinds.
    - When ``dim_unchanged=True`` and at least one entity is emphasized, dims
      all unchanged canonical entities; when nothing changed, dims nothing so
      an unchanged model renders at full opacity.
    """
    if not isinstance(model, BuildingModel):
        raise ContractError("model must be a BuildingModel")
    if not isinstance(diff, RevisionDiff):
        raise ContractError("diff must be a RevisionDiff")
    if snapshot not in _ALLOWED_SNAPSHOTS:
        raise ContractError(f"snapshot must be one of {sorted(_ALLOWED_SNAPSHOTS)}")
    expected_model_id = diff.target_model_id if snapshot == "target" else diff.base_model_id
    if expected_model_id != model.model_id:
        raise ContractError(
            f"revision diff {snapshot}_model_id does not match canonical model"
        )
    allowed_kinds = _ALLOWED_CHANGES_BY_SNAPSHOT[snapshot]
    if change_kinds is None:
        selected_kinds = allowed_kinds
    else:
        if isinstance(change_kinds, (str, bytes)) or not isinstance(change_kinds, Sequence) or not change_kinds:
            raise ContractError("change_kinds must be a non-empty sequence of change kind names")
        selected = frozenset(change_kinds)
        invalid = selected - allowed_kinds
        if invalid:
            raise ContractError(
                f"unsupported change_kinds for {snapshot!r} snapshot: {sorted(invalid)}"
            )
        selected_kinds = selected

    dim_flag, alpha_val, color_val = _validated_dimmed_params(
        dim_unchanged, dimmed_alpha, dimmed_color
    )

    all_entity_ids = sorted(
        {entity_id for mapping in _entity_collections(model).values() for entity_id in mapping}
    )
    known = set(all_entity_ids)

    highlighted: set[str] = set()
    for entry in diff.changes:
        if entry.change in selected_kinds and entry.entity_id in known:
            highlighted.add(entry.entity_id)

    emphasized_ids = tuple(sorted(highlighted))
    if dim_flag and emphasized_ids:
        dimmed_ids = tuple(entity_id for entity_id in all_entity_ids if entity_id not in highlighted)
    else:
        dimmed_ids = ()

    return {
        "emphasized_ids": emphasized_ids,
        "dimmed_ids": dimmed_ids,
        "dimmed_alpha": alpha_val,
        "dimmed_color": color_val,
    }


def export_revision_highlighted_glb(
    base: BuildingModel,
    target: BuildingModel,
    path: str | Path,
    *,
    snapshot: str = "target",
    change_kinds: Sequence[str] | None = None,
    dim_unchanged: bool = True,
    dimmed_alpha: float = 0.25,
    dimmed_color: tuple[float, float, float] = (0.62, 0.62, 0.62),
) -> tuple[Path, RevisionDiff, dict[str, Any]]:
    """Export a 3D GLB with revision diff changes highlighted and return its binding."""
    diff = build_revision_diff(base, target)
    chosen_model = target if snapshot == "target" else base
    gltf_options = build_revision_highlight_glb_options(
        chosen_model,
        diff,
        snapshot=snapshot,
        change_kinds=change_kinds,
        dim_unchanged=dim_unchanged,
        dimmed_alpha=dimmed_alpha,
        dimmed_color=dimmed_color,
    )
    out_path = Path(path)
    to_glb(chosen_model, out_path, **gltf_options)
    return out_path, diff, gltf_options
