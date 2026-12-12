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

import json
import math
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Mapping

from .rescan_coverage import (
    CoverageThresholds,
    RescanCoverageDiff,
    RescanCoverageReport,
    ScanObservation,
    compare_rescan_coverage,
    evaluate_rescan_coverage,
)

CHECKPOINT_SCHEMA_VERSION = "guided-rescan-checkpoint-v1"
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
    observations: tuple[ScanObservation, ...] = ()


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



def _scope_to_dict(scope: TenantScope) -> dict[str, str]:
    return {"organization_id": scope.organization_id, "project_id": scope.project_id}


def _scope_from_dict(data: Mapping[str, Any]) -> TenantScope:
    try:
        return TenantScope(organization_id=str(data["organization_id"]), project_id=str(data["project_id"]))
    except (KeyError, TypeError) as exc:
        raise AlignmentGateError("Corrupt checkpoint: missing tenant scope fields") from exc


def _reference_to_dict(ref: ReferenceAssetDescriptor) -> dict[str, Any]:
    return {
        "asset_id": ref.asset_id,
        "scope": _scope_to_dict(ref.scope),
        "model_revision": ref.model_revision,
        "axis_convention": ref.axis_convention,
        "unit_scale_m": ref.unit_scale_m,
        "has_world_map": ref.has_world_map,
    }


def _reference_from_dict(data: Mapping[str, Any]) -> ReferenceAssetDescriptor:
    try:
        return ReferenceAssetDescriptor(
            asset_id=str(data["asset_id"]),
            scope=_scope_from_dict(data["scope"]),
            model_revision=str(data["model_revision"]),
            axis_convention=str(data["axis_convention"]),
            unit_scale_m=float(data.get("unit_scale_m", 1.0)),
            has_world_map=bool(data.get("has_world_map", True)),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise AlignmentGateError("Corrupt checkpoint: invalid reference descriptor") from exc


def _transform_to_dict(t: RigidTransform3D) -> dict[str, float]:
    return {"yaw_rad": t.yaw_rad, "tx_m": t.tx_m, "ty_m": t.ty_m, "tz_m": t.tz_m, "scale": t.scale}


def _transform_from_dict(data: Mapping[str, Any]) -> RigidTransform3D:
    try:
        return RigidTransform3D(
            yaw_rad=float(data["yaw_rad"]),
            tx_m=float(data["tx_m"]),
            ty_m=float(data["ty_m"]),
            tz_m=float(data["tz_m"]),
            scale=float(data.get("scale", 1.0)),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise AlignmentGateError("Corrupt checkpoint: invalid rigid transform") from exc


def _observation_to_dict(obs: ScanObservation) -> dict[str, Any]:
    return {
        "pass_id": obs.pass_id,
        "x_m": obs.x_m,
        "y_m": obs.y_m,
        "z_m": obs.z_m,
        "view_yaw_deg": obs.view_yaw_deg,
        "distance_m": obs.distance_m,
        "sharpness": obs.sharpness,
        "occluded": obs.occluded,
        "has_photo": obs.has_photo,
        "has_depth": obs.has_depth,
        "registered": obs.registered,
        "inferred": obs.inferred,
        "reconstruction_confidence": obs.reconstruction_confidence,
    }


def _observation_from_dict(data: Mapping[str, Any]) -> ScanObservation:
    try:
        conf = data.get("reconstruction_confidence")
        return ScanObservation(
            pass_id=str(data["pass_id"]),
            x_m=float(data["x_m"]),
            y_m=float(data["y_m"]),
            z_m=float(data["z_m"]),
            view_yaw_deg=float(data["view_yaw_deg"]),
            distance_m=float(data["distance_m"]),
            sharpness=float(data["sharpness"]),
            occluded=bool(data.get("occluded", False)),
            has_photo=bool(data.get("has_photo", True)),
            has_depth=bool(data.get("has_depth", True)),
            registered=bool(data.get("registered", True)),
            inferred=bool(data.get("inferred", False)),
            reconstruction_confidence=None if conf is None else float(conf),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise AlignmentGateError("Corrupt checkpoint: invalid scan observation") from exc


def _bundle_to_dict(bundle: RescanPassBundle) -> dict[str, Any]:
    return {
        "pass_id": bundle.pass_id,
        "scope": _scope_to_dict(bundle.scope),
        "model_revision": bundle.model_revision,
        "transform": _transform_to_dict(bundle.transform),
        "landmark_rmse_m": bundle.landmark_rmse_m,
        "landmark_count": bundle.landmark_count,
        "tracking_ok": bundle.tracking_ok,
        "axis_convention": bundle.axis_convention,
        "measured_cell_ids": list(bundle.measured_cell_ids),
        "inferred_cell_ids": list(bundle.inferred_cell_ids),
        "occluded_cell_ids": list(bundle.occluded_cell_ids),
        "used_legacy_fallback": bundle.used_legacy_fallback,
        "observations": [_observation_to_dict(obs) for obs in bundle.observations],
    }


def _bundle_from_dict(data: Mapping[str, Any]) -> RescanPassBundle:
    try:
        return RescanPassBundle(
            pass_id=str(data["pass_id"]),
            scope=_scope_from_dict(data["scope"]),
            model_revision=str(data["model_revision"]),
            transform=_transform_from_dict(data["transform"]),
            landmark_rmse_m=float(data["landmark_rmse_m"]),
            landmark_count=int(data["landmark_count"]),
            tracking_ok=bool(data["tracking_ok"]),
            axis_convention=str(data.get("axis_convention", DEFAULT_AXIS_CONVENTION)),
            measured_cell_ids=tuple(str(c) for c in data.get("measured_cell_ids", ())),
            inferred_cell_ids=tuple(str(c) for c in data.get("inferred_cell_ids", ())),
            occluded_cell_ids=tuple(str(c) for c in data.get("occluded_cell_ids", ())),
            used_legacy_fallback=bool(data.get("used_legacy_fallback", False)),
            observations=tuple(_observation_from_dict(o) for o in data.get("observations", ())),
        )
    except AlignmentGateError:
        raise
    except (KeyError, TypeError, ValueError) as exc:
        raise AlignmentGateError("Corrupt checkpoint: invalid rescan pass bundle") from exc


def pass_bundle_from_registration_report(
    report: Mapping[str, Any],
    *,
    pass_id: str,
    scope: TenantScope,
    model_revision: str,
    tracking_ok: bool,
    axis_convention: str = DEFAULT_AXIS_CONVENTION,
    measured_cell_ids: tuple[str, ...] = (),
    inferred_cell_ids: tuple[str, ...] = (),
    occluded_cell_ids: tuple[str, ...] = (),
    observations: tuple[ScanObservation, ...] = (),
) -> RescanPassBundle:
    """Build a gated RescanPassBundle from a verified scan_registration report."""
    status = report.get("status")
    transform_block = report.get("transform")
    if status != "candidate_passes_landmark_checks" or not isinstance(transform_block, Mapping):
        reasons = tuple(report.get("reason_codes") or ())
        raise AlignmentGateError(
            f"Registration report did not pass landmark checks (status={status!r}, reasons={reasons})"
        )
    matrix = transform_block.get("source_to_project")
    if (
        not isinstance(matrix, (list, tuple))
        or len(matrix) != 4
        or any(not isinstance(row, (list, tuple)) or len(row) != 4 for row in matrix)
    ):
        raise AlignmentGateError("Registration report missing valid 4x4 source_to_project matrix")

    scale = float(transform_block.get("scale", 1.0))
    if not math.isclose(scale, 1.0, rel_tol=UNIT_SCALE_REL_TOL):
        raise AlignmentGateError(f"Non-unit registration scale rejected: {scale}")

    yaw_rad = math.atan2(float(matrix[1][0]), float(matrix[0][0]))
    tx_m, ty_m, tz_m = float(matrix[0][3]), float(matrix[1][3]), float(matrix[2][3])

    metrics = report.get("metrics") or {}
    landmark_rmse_m = max(float(metrics.get("fit_rms_m", 0.0)), float(metrics.get("holdout_rms_m", 0.0)))
    landmark_count = len(report.get("fit_landmarks") or ()) + len(report.get("holdout_landmarks") or ())

    return RescanPassBundle(
        pass_id=pass_id,
        scope=scope,
        model_revision=model_revision,
        transform=RigidTransform3D(yaw_rad=yaw_rad, tx_m=tx_m, ty_m=ty_m, tz_m=tz_m, scale=scale),
        landmark_rmse_m=landmark_rmse_m,
        landmark_count=landmark_count,
        tracking_ok=tracking_ok,
        axis_convention=axis_convention,
        measured_cell_ids=measured_cell_ids,
        inferred_cell_ids=inferred_cell_ids,
        occluded_cell_ids=occluded_cell_ids,
        used_legacy_fallback=True,
        observations=observations,
    )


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

    def evaluate_coverage(
        self,
        *,
        bounds_xy_m: tuple[float, float, float, float] | None = None,
        thresholds: CoverageThresholds = CoverageThresholds(),
    ) -> RescanCoverageReport:
        """Evaluate persistent photo and depth coverage across accepted passes only."""
        limits = thresholds
        observations: list[ScanObservation] = []
        for accepted in self.accepted_passes:
            observations.extend(accepted.observations)
        return evaluate_rescan_coverage(
            observations,
            bounds_xy_m=bounds_xy_m,
            thresholds=limits,
        )

    def preview_coverage_diff(
        self,
        bundle: RescanPassBundle,
        *,
        bounds_xy_m: tuple[float, float, float, float] | None = None,
        thresholds: CoverageThresholds = CoverageThresholds(),
    ) -> RescanCoverageDiff:
        """Compare current accepted coverage against adding a candidate pass bundle."""
        self._assert_scope(bundle.scope)
        limits = thresholds
        prior_observations: list[ScanObservation] = []
        for accepted in self.accepted_passes:
            prior_observations.extend(accepted.observations)
        prior = evaluate_rescan_coverage(
            prior_observations,
            bounds_xy_m=bounds_xy_m,
            thresholds=limits,
        )
        if any(p.pass_id == bundle.pass_id for p in self.accepted_passes):
            updated = prior
        else:
            bundle_eligible = (
                bundle.tracking_ok
                and bundle.model_revision == self.reference.model_revision
                and bundle.axis_convention == self.expected_axis_convention
                and math.isclose(bundle.transform.scale, 1.0, rel_tol=UNIT_SCALE_REL_TOL)
                and bundle.landmark_count >= self.min_landmarks
                and bundle.landmark_rmse_m <= self.max_rmse_m
            )
            candidate_obs = [
                obs if bundle_eligible else replace(obs, registered=False)
                for obs in bundle.observations
            ]
            updated = evaluate_rescan_coverage(
                [*prior_observations, *candidate_obs],
                bounds_xy_m=bounds_xy_m,
                thresholds=limits,
            )
        return compare_rescan_coverage(prior, updated)

    def to_checkpoint_bundle(self) -> dict[str, Any]:
        """Serialize full session state, bundles, dispositions, and layer settings for durable resume."""
        return {
            "schema_version": CHECKPOINT_SCHEMA_VERSION,
            "session_id": self.session_id,
            "scope": _scope_to_dict(self.scope),
            "reference": _reference_to_dict(self.reference),
            "expected_axis_convention": self.expected_axis_convention,
            "max_rmse_m": self.max_rmse_m,
            "min_landmarks": self.min_landmarks,
            "alignment_state": self.alignment_state,
            "frozen_due_to_tracking_loss": self.frozen_due_to_tracking_loss,
            "layer_visibility": dict(self.layer_visibility),
            "layer_styles": {name: style.to_dict() for name, style in self.layer_styles.items()},
            "revision_history": list(self.revision_history),
            "accepted_passes": [_bundle_to_dict(p) for p in self.accepted_passes],
            "unregistered_segments": [
                {"bundle": _bundle_to_dict(seg.bundle), "reason": seg.reason}
                for seg in self.unregistered_segments
            ],
            "invalidated_passes": [
                {"bundle": _bundle_to_dict(entry.bundle), "reason": entry.reason}
                for entry in self.invalidated_passes
            ],
            "rejected_passes": [
                {"bundle": _bundle_to_dict(entry.bundle), "reason": entry.reason}
                for entry in self.rejected_passes
            ],
            "rolled_back_passes": [
                {"bundle": _bundle_to_dict(entry.bundle), "reason": entry.reason}
                for entry in self.rolled_back_passes
            ],
        }

    @classmethod
    def from_checkpoint_bundle(
        cls,
        payload: Mapping[str, Any],
        *,
        expected_scope: TenantScope,
        current_reference: ReferenceAssetDescriptor | None = None,
        checkpoint_has_map: bool = False,
        checkpoint_corrupt: bool = False,
        checkpoint_stale: bool = False,
        verified_landmarks: int = 0,
    ) -> GuidedRescanSession:
        """Restore a session from a serialized checkpoint bundle with strict scope and alignment gating."""
        if not isinstance(payload, Mapping):
            raise AlignmentGateError("Corrupt checkpoint: payload must be a mapping")
        if payload.get("schema_version") != CHECKPOINT_SCHEMA_VERSION:
            raise AlignmentGateError(
                f"Incompatible checkpoint schema version: {payload.get('schema_version')!r}"
            )
        scope = _scope_from_dict(payload.get("scope", {}))
        if (
            scope.organization_id != expected_scope.organization_id
            or scope.project_id != expected_scope.project_id
        ):
            raise TenantAccessError("Cross-tenant or cross-project checkpoint access denied")

        reference = _reference_from_dict(payload.get("reference", {}))
        try:
            raw_styles = payload.get("layer_styles") or {}
            layer_styles: dict[str, LayerOverlayState] = {}
            if not isinstance(raw_styles, Mapping):
                raise AlignmentGateError("Corrupt checkpoint: layer_styles must be a mapping")
            for name, style_data in raw_styles.items():
                if not isinstance(style_data, Mapping):
                    raise AlignmentGateError(f"Corrupt checkpoint: invalid layer style for {name}")
                layer_styles[str(name)] = LayerOverlayState(
                    visible=bool(style_data.get("visible", True)),
                    opacity=float(style_data.get("opacity", DEFAULT_LAYER_OPACITY)),
                    wireframe=bool(style_data.get("wireframe", False)),
                )
            raw_vis = payload.get("layer_visibility")
            layer_visibility = (
                {str(k): bool(v) for k, v in raw_vis.items()}
                if isinstance(raw_vis, Mapping)
                else _default_layer_visibility()
            )
            accepted_passes = [_bundle_from_dict(item) for item in payload.get("accepted_passes", ())]
            unregistered_segments = [
                UnregisteredCaptureSegment(
                    bundle=_bundle_from_dict(item["bundle"]),
                    reason=str(item.get("reason", "tracking_lost")),
                )
                for item in payload.get("unregistered_segments", ())
            ]
            invalidated_passes = [
                PassDisposition(
                    bundle=_bundle_from_dict(item["bundle"]),
                    reason=str(item.get("reason", "invalidated")),
                )
                for item in payload.get("invalidated_passes", ())
            ]
            rejected_passes = [
                PassDisposition(
                    bundle=_bundle_from_dict(item["bundle"]),
                    reason=str(item.get("reason", "rejected")),
                )
                for item in payload.get("rejected_passes", ())
            ]
            rolled_back_passes = [
                PassDisposition(
                    bundle=_bundle_from_dict(item["bundle"]),
                    reason=str(item.get("reason", "rolled_back")),
                )
                for item in payload.get("rolled_back_passes", ())
            ]
            session_id = str(payload["session_id"])
        except (KeyError, TypeError, ValueError) as exc:
            if isinstance(exc, AlignmentGateError):
                raise
            raise AlignmentGateError(f"Corrupt checkpoint payload: {exc}") from exc

        for restored_bundle in (
            *accepted_passes,
            *(seg.bundle for seg in unregistered_segments),
            *(entry.bundle for entry in invalidated_passes),
            *(entry.bundle for entry in rejected_passes),
            *(entry.bundle for entry in rolled_back_passes),
        ):
            if (
                restored_bundle.scope.organization_id != scope.organization_id
                or restored_bundle.scope.project_id != scope.project_id
            ):
                raise TenantAccessError("Cross-tenant or cross-project pass bundle in checkpoint denied")

        session = cls(
            session_id=session_id,
            scope=scope,
            reference=reference,
            expected_axis_convention=str(
                payload.get("expected_axis_convention", DEFAULT_AXIS_CONVENTION)
            ),
            max_rmse_m=float(payload.get("max_rmse_m", DEFAULT_MAX_RMSE_M)),
            min_landmarks=int(payload.get("min_landmarks", DEFAULT_MIN_LANDMARKS)),
            layer_visibility=layer_visibility,
            layer_styles=layer_styles,
            accepted_passes=accepted_passes,
            frozen_due_to_tracking_loss=bool(payload.get("frozen_due_to_tracking_loss", False)),
            alignment_state=ALIGNMENT_STATE_NEEDS_ALIGNMENT,
            unregistered_segments=unregistered_segments,
            invalidated_passes=invalidated_passes,
            rejected_passes=rejected_passes,
            rolled_back_passes=rolled_back_passes,
            revision_history=[str(r) for r in payload.get("revision_history", ())],
        )
        session._recompute_covered_cells()

        revision_changed = False
        if current_reference is not None:
            if current_reference.model_revision != session.reference.model_revision:
                session.update_model_revision(current_reference)
                revision_changed = True
            else:
                session._validate_reference(current_reference)
                session.reference = current_reference

        session.restore_checkpoint_alignment(
            checkpoint_has_map=checkpoint_has_map and not revision_changed,
            checkpoint_corrupt=checkpoint_corrupt,
            checkpoint_stale=checkpoint_stale or revision_changed,
            verified_landmarks=verified_landmarks,
        )
        return session

    def save_checkpoint(self, path: str | Path) -> Path:
        """Write a deterministic JSON checkpoint bundle to disk."""
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(self.to_checkpoint_bundle(), sort_keys=True, indent=2) + "\n",
            encoding="utf-8",
        )
        return target

    @classmethod
    def load_checkpoint(
        cls,
        path: str | Path,
        *,
        expected_scope: TenantScope,
        current_reference: ReferenceAssetDescriptor | None = None,
        checkpoint_has_map: bool = False,
        checkpoint_corrupt: bool = False,
        checkpoint_stale: bool = False,
        verified_landmarks: int = 0,
    ) -> GuidedRescanSession:
        """Load a durable checkpoint JSON file with strict corruption, scope, and alignment gating."""
        source = Path(path)
        if not source.exists():
            raise AlignmentGateError(f"Checkpoint file not found: {source}")
        try:
            payload = json.loads(source.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise AlignmentGateError(f"Corrupt checkpoint file: {source}") from exc
        return cls.from_checkpoint_bundle(
            payload,
            expected_scope=expected_scope,
            current_reference=current_reference,
            checkpoint_has_map=checkpoint_has_map,
            checkpoint_corrupt=checkpoint_corrupt,
            checkpoint_stale=checkpoint_stale,
            verified_landmarks=verified_landmarks,
        )
