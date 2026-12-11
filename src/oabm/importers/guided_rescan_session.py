"""Guided rescanning session, alignment gating, checkpointing, and tenant isolation (Part of #335).

Provides reusable BIM-side contracts for simultaneous reference-overlay capture:
- Organization- and project-scoped access checks (tenant isolation)
- Rigid transform round-trip & stale model-revision / scale / axis rejection
- Tracking-loss freeze (no smeared/duplicated updates during lost tracking)
- Idempotent pass acceptance preserving original bundles and revision history
- Independent layer visibility (prior_scan, reconstructed_model, new_capture)
- Coverage persistence without awarding coverage to occluded or inferred surfaces
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Sequence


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
    axis_convention: str  # e.g. "Z_UP_RIGHT_HANDED"
    unit_scale_m: float = 1.0
    has_world_map: bool = True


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
            round(self.scale * (c * x - s * y) + self.tx_m, 6),
            round(self.scale * (s * x + c * y) + self.ty_m, 6),
            round(self.scale * z + self.tz_m, 6),
        )

    def inverse_apply(self, pt: tuple[float, float, float]) -> tuple[float, float, float]:
        x = (pt[0] - self.tx_m) / self.scale
        y = (pt[1] - self.ty_m) / self.scale
        z = (pt[2] - self.tz_m) / self.scale
        c, s = math.cos(-self.yaw_rad), math.sin(-self.yaw_rad)
        return (round(c * x - s * y, 6), round(s * x + c * y, 6), round(z, 6))


@dataclass(frozen=True)
class RescanPassBundle:
    pass_id: str
    scope: TenantScope
    model_revision: str
    transform: RigidTransform3D
    landmark_rmse_m: float
    landmark_count: int
    tracking_ok: bool
    axis_convention: str = "Z_UP_RIGHT_HANDED"
    measured_cell_ids: tuple[str, ...] = ()
    inferred_cell_ids: tuple[str, ...] = ()
    occluded_cell_ids: tuple[str, ...] = ()
    used_legacy_fallback: bool = False


@dataclass
class GuidedRescanSession:
    """Stateful guided-rescanning session enforcing alignment gates and idempotent history."""

    session_id: str
    scope: TenantScope
    reference: ReferenceAssetDescriptor
    expected_axis_convention: str = "Z_UP_RIGHT_HANDED"
    max_rmse_m: float = 0.05
    min_landmarks: int = 3
    layer_visibility: dict[str, bool] = field(
        default_factory=lambda: {"prior_scan": True, "reconstructed_model": True, "new_capture": True}
    )
    accepted_passes: list[RescanPassBundle] = field(default_factory=list)
    covered_cells: set[str] = field(default_factory=set)
    frozen_due_to_tracking_loss: bool = False

    def __post_init__(self) -> None:
        self._assert_scope(self.reference.scope)
        if self.reference.axis_convention != self.expected_axis_convention:
            raise AlignmentGateError(
                f"Incompatible axis convention: {self.reference.axis_convention} != {self.expected_axis_convention}"
            )
        if not math.isclose(self.reference.unit_scale_m, 1.0, rel_tol=1e-4):
            raise AlignmentGateError(f"Non-unit reference scale rejected: {self.reference.unit_scale_m}")

    def _assert_scope(self, scope: TenantScope) -> None:
        if scope.organization_id != self.scope.organization_id or scope.project_id != self.scope.project_id:
            raise TenantAccessError("Cross-tenant or cross-project asset access denied")

    def toggle_layer(self, layer_name: str, visible: bool) -> None:
        if layer_name not in self.layer_visibility:
            raise KeyError(f"Unknown layer: {layer_name}")
        self.layer_visibility[layer_name] = visible

    def can_claim_alignment_from_checkpoint(self, checkpoint_has_map: bool, verified_landmarks: int) -> bool:
        """Never claim alignment from a missing map alone without landmark verification."""
        if checkpoint_has_map and self.reference.has_world_map:
            return True
        return verified_landmarks >= self.min_landmarks

    def submit_pass(self, bundle: RescanPassBundle) -> bool:
        """Validate and idempotently accept a rescan pass; return False if frozen or duplicate."""
        self._assert_scope(bundle.scope)
        if not bundle.tracking_ok:
            self.frozen_due_to_tracking_loss = True
            return False
        self.frozen_due_to_tracking_loss = False

        if bundle.model_revision != self.reference.model_revision:
            raise AlignmentGateError(
                f"Stale model revision: pass={bundle.model_revision}, current={self.reference.model_revision}"
            )
        if bundle.axis_convention != self.expected_axis_convention:
            raise AlignmentGateError(f"Axis mismatch: {bundle.axis_convention}")
        if not math.isclose(bundle.transform.scale, 1.0, rel_tol=1e-4):
            raise AlignmentGateError(f"Non-rigid scale rejected: {bundle.transform.scale}")
        if bundle.landmark_count < self.min_landmarks or bundle.landmark_rmse_m > self.max_rmse_m:
            raise AlignmentGateError(
                f"Alignment gate failed: landmarks={bundle.landmark_count}, rmse={bundle.landmark_rmse_m:.4f}m"
            )
        if any(p.pass_id == bundle.pass_id for p in self.accepted_passes):
            return False  # Idempotent: already accepted, preserve original bundle without duplicating

        self.accepted_passes.append(bundle)
        # Award coverage ONLY to direct registered measurements (never occluded or inferred fills)
        excluded = set(bundle.inferred_cell_ids) | set(bundle.occluded_cell_ids)
        for cid in bundle.measured_cell_ids:
            if cid not in excluded:
                self.covered_cells.add(cid)
        return True

    def to_checkpoint(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "organization_id": self.scope.organization_id,
            "project_id": self.scope.project_id,
            "model_revision": self.reference.model_revision,
            "accepted_pass_ids": [p.pass_id for p in self.accepted_passes],
            "covered_cells": sorted(self.covered_cells),
            "layer_visibility": dict(self.layer_visibility),
            "frozen_due_to_tracking_loss": self.frozen_due_to_tracking_loss,
        }
