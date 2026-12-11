"""Guided rescanning session, alignment gating, checkpointing, and tenant isolation (Part of #335).

Provides reusable BIM-side contracts for simultaneous reference-overlay capture:
- Organization- and project-scoped access checks (tenant isolation)
- Rigid transform round-trip & stale model-revision / scale / axis rejection
- Explicit alignment states and corrupt/stale checkpoint rejection
- Tracking-loss freeze with safe unregistered capture segment retention & gated recovery
- Model-revision invalidation preserving original bundles and revision history
- Reversible pass review (preview, reject, rollback) with idempotent acceptance
- Independent layer visibility, opacity, and wireframe/solid controls
- Coverage persistence without awarding coverage to occluded or inferred surfaces
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from typing import Any

DEFAULT_AXIS_CONVENTION = "Z_UP_RIGHT_HANDED"
DEFAULT_MAX_RMSE_M = 0.05
DEFAULT_MIN_LANDMARKS = 3
UNIT_SCALE_REL_TOL = 1e-4
COORD_ROUND_DIGITS = 6

LAYER_PRIOR_SCAN = "prior_scan"
LAYER_RECONSTRUCTED_MODEL = "reconstructed_model"
LAYER_NEW_CAPTURE = "new_capture"
DEFAULT_LAYER_NAMES: tuple[str, ...] = (
    LAYER_PRIOR_SCAN,
    LAYER_RECONSTRUCTED_MODEL,
    LAYER_NEW_CAPTURE,
)
DEFAULT_LAYER_OPACITY = 1.0
MIN_LAYER_OPACITY = 0.0
MAX_LAYER_OPACITY = 1.0

ALIGNMENT_STATE_SEARCHING = "searching"
ALIGNMENT_STATE_NEEDS_ALIGNMENT = "needs_alignment"
ALIGNMENT_STATE_ALIGNED = "aligned"
ALIGNMENT_STATE_TRACKING_UNCERTAIN = "tracking_uncertain"
VALID_ALIGNMENT_STATES: frozenset[str] = frozenset(
    {
        ALIGNMENT_STATE_SEARCHING,
        ALIGNMENT_STATE_NEEDS_ALIGNMENT,
        ALIGNMENT_STATE_ALIGNED,
        ALIGNMENT_STATE_TRACKING_UNCERTAIN,
    }
)


class TenantAccessError(PermissionError):
    """Raised when a session requests assets outside its organization/project scope."""


class AlignmentGateError(ValueError):
    """Raised when scale, axis convention, model revision, or registration fails gating."""


@dataclass(frozen=True)
class TenantScope:
    organization_id: str
    project_id: str


@dataclass(frozen=True)
class ReferenceAssetDescriptor:
    asset_id: str
    scope: TenantScope
    model_revision: str
    axis_convention: str
    unit_scale_m: float = 1.0
    has_world_map: bool = True


@dataclass(frozen=True)
class LayerOverlayState:
    """Display settings for one reference or live capture overlay layer."""

    visible: bool = True
    opacity: float = DEFAULT_LAYER_OPACITY
    wireframe: bool = False

    def __post_init__(self) -> None:
        if not (MIN_LAYER_OPACITY <= self.opacity <= MAX_LAYER_OPACITY):
            raise ValueError(
                f"Layer opacity must be between {MIN_LAYER_OPACITY} and {MAX_LAYER_OPACITY}: {self.opacity}"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "visible": self.visible,
            "opacity": round(self.opacity, 4),
            "wireframe": self.wireframe,
        }


@dataclass(frozen=True)
class RigidTransform3D:
    """Rigid 3D transform (yaw_rad about Z + translation in meters)."""

    yaw_rad: float
    tx_m: float
    ty_m: float
    tz_m: float
    scale: float = 1.0

    def apply(self, pt: tuple[float, float, float]) -> tuple[float, float, float]:
        x, y, z = pt
        c, s = math.cos(self.yaw_rad), math.sin(self.yaw_rad)
        return (
            round(self.scale * (c * x - s * y) + self.tx_m, COORD_ROUND_DIGITS),
            round(self.scale * (s * x + c * y) + self.ty_m, COORD_ROUND_DIGITS),
            round(self.scale * z + self.tz_m, COORD_ROUND_DIGITS),
        )

    def inverse_apply(self, pt: tuple[float, float, float]) -> tuple[float, float, float]:
        x = (pt[0] - self.tx_m) / self.scale
        y = (pt[1] - self.ty_m) / self.scale
        z = (pt[2] - self.tz_m) / self.scale
        c, s = math.cos(-self.yaw_rad), math.sin(-self.yaw_rad)
        return (
            round(c * x - s * y, COORD_ROUND_DIGITS),
            round(s * x + c * y, COORD_ROUND_DIGITS),
            round(z, COORD_ROUND_DIGITS),
        )


@dataclass(frozen=True)
class RescanPassBundle:
    pass_id: str
    scope: TenantScope
    model_revision: str
    transform: RigidTransform3D
    landmark_rmse_m: float
    landmark_count: int
    tracking_ok: bool
    axis_convention: str = DEFAULT_AXIS_CONVENTION
    measured_cell_ids: tuple[str, ...] = ()
    inferred_cell_ids: tuple[str, ...] = ()
    occluded_cell_ids: tuple[str, ...] = ()
    used_legacy_fallback: bool = False


@dataclass(frozen=True)
class UnregisteredCaptureSegment:
    """Raw pass retained safely after tracking loss until alignment is recovered."""

    bundle: RescanPassBundle
    reason: str = "tracking_lost"


@dataclass(frozen=True)
class PassDisposition:
    """Archived pass preserved during rejection, rollback, or model-revision invalidation."""

    bundle: RescanPassBundle
    reason: str


@dataclass(frozen=True)
class PassMergePreview:
    """Read-only preview of additions and conflicts before accepting a rescan pass."""

    pass_id: str
    model_revision: str
    eligible: bool
    newly_covered_cells: tuple[str, ...]
    already_covered_cells: tuple[str, ...]
    excluded_inferred_cells: tuple[str, ...]
    excluded_occluded_cells: tuple[str, ...]
    conflicts: tuple[str, ...] = ()


def _default_layer_visibility() -> dict[str, bool]:
    return {name: True for name in DEFAULT_LAYER_NAMES}


def _eligible_measured_cells(bundle: RescanPassBundle) -> set[str]:
    excluded = set(bundle.inferred_cell_ids) | set(bundle.occluded_cell_ids)
    return {cid for cid in bundle.measured_cell_ids if cid not in excluded}


@dataclass
class GuidedRescanSession:
    """Stateful guided-rescanning session enforcing alignment gates and idempotent history."""

    session_id: str
    scope: TenantScope
    reference: ReferenceAssetDescriptor
    expected_axis_convention: str = DEFAULT_AXIS_CONVENTION
    max_rmse_m: float = DEFAULT_MAX_RMSE_M
    min_landmarks: int = DEFAULT_MIN_LANDMARKS
    layer_visibility: dict[str, bool] = field(default_factory=_default_layer_visibility)
    accepted_passes: list[RescanPassBundle] = field(default_factory=list)
    covered_cells: set[str] = field(default_factory=set)
    frozen_due_to_tracking_loss: bool = False
    alignment_state: str = ALIGNMENT_STATE_SEARCHING
    layer_styles: dict[str, LayerOverlayState] = field(default_factory=dict)
    unregistered_segments: list[UnregisteredCaptureSegment] = field(default_factory=list)
    invalidated_passes: list[PassDisposition] = field(default_factory=list)
    rejected_passes: list[PassDisposition] = field(default_factory=list)
    rolled_back_passes: list[PassDisposition] = field(default_factory=list)
    revision_history: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self._validate_reference(self.reference)
        if self.alignment_state not in VALID_ALIGNMENT_STATES:
            raise ValueError(f"Unknown alignment state: {self.alignment_state}")
        if not self.layer_styles:
            self.layer_styles = {
                name: LayerOverlayState(visible=visible)
                for name, visible in self.layer_visibility.items()
            }
        else:
            for name, style in self.layer_styles.items():
                self.layer_visibility[name] = style.visible
        if not self.revision_history:
            self.revision_history.append(self.reference.model_revision)

    def _assert_scope(self, scope: TenantScope) -> None:
        if scope.organization_id != self.scope.organization_id or scope.project_id != self.scope.project_id:
            raise TenantAccessError("Cross-tenant or cross-project asset access denied")

    def _validate_reference(self, reference: ReferenceAssetDescriptor) -> None:
        self._assert_scope(reference.scope)
        if reference.axis_convention != self.expected_axis_convention:
            raise AlignmentGateError(
                f"Incompatible axis convention: {reference.axis_convention} != {self.expected_axis_convention}"
            )
        if not math.isclose(reference.unit_scale_m, 1.0, rel_tol=UNIT_SCALE_REL_TOL):
            raise AlignmentGateError(f"Non-unit reference scale rejected: {reference.unit_scale_m}")

    def _recompute_covered_cells(self) -> None:
        rebuilt: set[str] = set()
        for accepted in self.accepted_passes:
            rebuilt.update(_eligible_measured_cells(accepted))
        self.covered_cells = rebuilt

    def toggle_layer(self, layer_name: str, visible: bool) -> None:
        if layer_name not in self.layer_visibility:
            raise KeyError(f"Unknown layer: {layer_name}")
        self.layer_visibility[layer_name] = visible
        current = self.layer_styles.get(layer_name, LayerOverlayState(visible=visible))
        self.layer_styles[layer_name] = replace(current, visible=visible)

    def set_layer_style(
        self,
        layer_name: str,
        *,
        visible: bool | None = None,
        opacity: float | None = None,
        wireframe: bool | None = None,
    ) -> LayerOverlayState:
        if layer_name not in self.layer_visibility:
            raise KeyError(f"Unknown layer: {layer_name}")
        current = self.layer_styles.get(layer_name, LayerOverlayState(visible=self.layer_visibility[layer_name]))
        updated = LayerOverlayState(
            visible=current.visible if visible is None else visible,
            opacity=current.opacity if opacity is None else opacity,
            wireframe=current.wireframe if wireframe is None else wireframe,
        )
        self.layer_styles[layer_name] = updated
        self.layer_visibility[layer_name] = updated.visible
        return updated

    def can_claim_alignment_from_checkpoint(
        self,
        checkpoint_has_map: bool,
        verified_landmarks: int,
        *,
        checkpoint_corrupt: bool = False,
        checkpoint_stale: bool = False,
    ) -> bool:
        """Never claim alignment from a missing, corrupt, or stale map without landmark verification."""
        if (
            checkpoint_has_map
            and self.reference.has_world_map
            and not checkpoint_corrupt
            and not checkpoint_stale
        ):
            return True
        return verified_landmarks >= self.min_landmarks

    def restore_checkpoint_alignment(
        self,
        *,
        checkpoint_has_map: bool,
        checkpoint_corrupt: bool = False,
        checkpoint_stale: bool = False,
        verified_landmarks: int = 0,
    ) -> str:
        """Update and return alignment state after attempting checkpoint restoration."""
        if self.can_claim_alignment_from_checkpoint(
            checkpoint_has_map=checkpoint_has_map,
            verified_landmarks=verified_landmarks,
            checkpoint_corrupt=checkpoint_corrupt,
            checkpoint_stale=checkpoint_stale,
        ):
            self.alignment_state = ALIGNMENT_STATE_ALIGNED
        else:
            self.alignment_state = ALIGNMENT_STATE_NEEDS_ALIGNMENT
        return self.alignment_state

    def update_model_revision(self, new_reference: ReferenceAssetDescriptor) -> tuple[str, ...]:
        """Switch to a new model revision, invalidating prior-revision passes while preserving bundles."""
        self._validate_reference(new_reference)
        if new_reference.model_revision == self.reference.model_revision:
            self.reference = new_reference
            return ()

        retained: list[RescanPassBundle] = []
        invalidated_ids: list[str] = []
        reason = f"superseded_by_{new_reference.model_revision}"
        for accepted in self.accepted_passes:
            if accepted.model_revision == new_reference.model_revision:
                retained.append(accepted)
            else:
                self.invalidated_passes.append(PassDisposition(bundle=accepted, reason=reason))
                invalidated_ids.append(accepted.pass_id)

        self.reference = new_reference
        self.accepted_passes = retained
        self._recompute_covered_cells()
        self.alignment_state = ALIGNMENT_STATE_NEEDS_ALIGNMENT
        if not self.revision_history or self.revision_history[-1] != new_reference.model_revision:
            self.revision_history.append(new_reference.model_revision)
        return tuple(invalidated_ids)

    def preview_pass(self, bundle: RescanPassBundle) -> PassMergePreview:
        """Inspect additions and alignment/revision conflicts without mutating session state."""
        self._assert_scope(bundle.scope)
        conflicts: list[str] = []
        if not bundle.tracking_ok:
            conflicts.append("tracking_lost")
        if bundle.model_revision != self.reference.model_revision:
            conflicts.append(
                f"stale_model_revision:{bundle.model_revision}!={self.reference.model_revision}"
            )
        if bundle.axis_convention != self.expected_axis_convention:
            conflicts.append(f"axis_mismatch:{bundle.axis_convention}")
        if not math.isclose(bundle.transform.scale, 1.0, rel_tol=UNIT_SCALE_REL_TOL):
            conflicts.append(f"non_rigid_scale:{bundle.transform.scale}")
        if bundle.landmark_count < self.min_landmarks or bundle.landmark_rmse_m > self.max_rmse_m:
            conflicts.append(
                f"alignment_gate_failed:landmarks={bundle.landmark_count},rmse={bundle.landmark_rmse_m:.4f}m"
            )
        if any(p.pass_id == bundle.pass_id for p in self.accepted_passes):
            conflicts.append(f"duplicate_pass_id:{bundle.pass_id}")

        eligible_cells = _eligible_measured_cells(bundle)
        newly_covered = tuple(sorted(eligible_cells - self.covered_cells))
        already_covered = tuple(sorted(eligible_cells & self.covered_cells))
        excluded_inferred = tuple(sorted(set(bundle.measured_cell_ids) & set(bundle.inferred_cell_ids)))
        excluded_occluded = tuple(sorted(set(bundle.measured_cell_ids) & set(bundle.occluded_cell_ids)))
        return PassMergePreview(
            pass_id=bundle.pass_id,
            model_revision=bundle.model_revision,
            eligible=not conflicts,
            newly_covered_cells=newly_covered,
            already_covered_cells=already_covered,
            excluded_inferred_cells=excluded_inferred,
            excluded_occluded_cells=excluded_occluded,
            conflicts=tuple(conflicts),
        )

    def submit_pass(self, bundle: RescanPassBundle) -> bool:
        """Validate and idempotently accept a rescan pass; return False if frozen or duplicate."""
        self._assert_scope(bundle.scope)
        if not bundle.tracking_ok:
            self.frozen_due_to_tracking_loss = True
            self.alignment_state = ALIGNMENT_STATE_TRACKING_UNCERTAIN
            if not any(seg.bundle.pass_id == bundle.pass_id for seg in self.unregistered_segments):
                self.unregistered_segments.append(UnregisteredCaptureSegment(bundle=bundle))
            return False
        self.frozen_due_to_tracking_loss = False

        if bundle.model_revision != self.reference.model_revision:
            raise AlignmentGateError(
                f"Stale model revision: pass={bundle.model_revision}, current={self.reference.model_revision}"
            )
        if bundle.axis_convention != self.expected_axis_convention:
            raise AlignmentGateError(f"Axis mismatch: {bundle.axis_convention}")
        if not math.isclose(bundle.transform.scale, 1.0, rel_tol=UNIT_SCALE_REL_TOL):
            raise AlignmentGateError(f"Non-rigid scale rejected: {bundle.transform.scale}")
        if bundle.landmark_count < self.min_landmarks or bundle.landmark_rmse_m > self.max_rmse_m:
            raise AlignmentGateError(
                f"Alignment gate failed: landmarks={bundle.landmark_count}, rmse={bundle.landmark_rmse_m:.4f}m"
            )
        self.alignment_state = ALIGNMENT_STATE_ALIGNED
        if any(p.pass_id == bundle.pass_id for p in self.accepted_passes):
            return False

        self.accepted_passes.append(bundle)
        self.covered_cells.update(_eligible_measured_cells(bundle))
        return True

    def recover_unregistered_segment(
        self,
        pass_id: str,
        *,
        transform: RigidTransform3D,
        landmark_rmse_m: float,
        landmark_count: int,
        model_revision: str | None = None,
    ) -> bool:
        """Promote a retained unregistered segment after verified alignment recovery."""
        match_index = next(
            (i for i, seg in enumerate(self.unregistered_segments) if seg.bundle.pass_id == pass_id),
            None,
        )
        if match_index is None:
            raise KeyError(f"Unknown unregistered segment: {pass_id}")

        segment = self.unregistered_segments[match_index]
        recovered_bundle = replace(
            segment.bundle,
            transform=transform,
            landmark_rmse_m=landmark_rmse_m,
            landmark_count=landmark_count,
            tracking_ok=True,
            model_revision=segment.bundle.model_revision if model_revision is None else model_revision,
        )
        accepted = self.submit_pass(recovered_bundle)
        if accepted:
            self.unregistered_segments.pop(match_index)
        return accepted

    def reject_pass(self, bundle: RescanPassBundle, reason: str) -> bool:
        """Explicitly reject a candidate pass while preserving its original bundle."""
        self._assert_scope(bundle.scope)
        if any(entry.bundle.pass_id == bundle.pass_id for entry in self.rejected_passes):
            return False
        self.rejected_passes.append(PassDisposition(bundle=bundle, reason=reason))
        return True

    def rollback_pass(self, pass_id: str, reason: str = "rolled_back") -> bool:
        """Roll back an accepted pass without losing its bundle and recompute coverage."""
        match_index = next(
            (i for i, accepted in enumerate(self.accepted_passes) if accepted.pass_id == pass_id),
            None,
        )
        if match_index is None:
            return False
        removed = self.accepted_passes.pop(match_index)
        self.rolled_back_passes.append(PassDisposition(bundle=removed, reason=reason))
        self._recompute_covered_cells()
        return True

    def to_checkpoint(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "organization_id": self.scope.organization_id,
            "project_id": self.scope.project_id,
            "model_revision": self.reference.model_revision,
            "alignment_state": self.alignment_state,
            "accepted_pass_ids": [p.pass_id for p in self.accepted_passes],
            "covered_cells": sorted(self.covered_cells),
            "layer_visibility": dict(self.layer_visibility),
            "layer_styles": {name: style.to_dict() for name, style in self.layer_styles.items()},
            "frozen_due_to_tracking_loss": self.frozen_due_to_tracking_loss,
            "unregistered_segment_ids": [seg.bundle.pass_id for seg in self.unregistered_segments],
            "invalidated_pass_ids": [entry.bundle.pass_id for entry in self.invalidated_passes],
            "rejected_pass_ids": [entry.bundle.pass_id for entry in self.rejected_passes],
            "rolled_back_pass_ids": [entry.bundle.pass_id for entry in self.rolled_back_passes],
            "revision_history": list(self.revision_history),
        }
