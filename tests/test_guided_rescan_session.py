import pytest

from oabm.importers.guided_rescan_session import (
    AlignmentGateError,
    GuidedRescanSession,
    ReferenceAssetDescriptor,
    RescanPassBundle,
    RigidTransform3D,
    TenantAccessError,
    TenantScope,
)


def test_guided_rescan_session_gates_roundtrip_and_isolation() -> None:
    scope = TenantScope(organization_id="org-alpha", project_id="proj-101")
    ref = ReferenceAssetDescriptor(
        asset_id="scan-ref-1", scope=scope, model_revision="rev-4",
        axis_convention="Z_UP_RIGHT_HANDED", has_world_map=False,
    )
    session = GuidedRescanSession(session_id="sess-1", scope=scope, reference=ref)

    # Transform round-trip
    tf = RigidTransform3D(yaw_rad=0.5, tx_m=2.0, ty_m=-1.5, tz_m=0.25)
    pt = (3.0, 4.0, 1.0)
    back = tf.inverse_apply(tf.apply(pt))
    assert all(abs(a - b) < 1e-4 for a, b in zip(pt, back))

    # Missing map alone cannot claim alignment; legacy fallback with >=3 landmarks can
    assert not session.can_claim_alignment_from_checkpoint(checkpoint_has_map=False, verified_landmarks=1)
    assert session.can_claim_alignment_from_checkpoint(checkpoint_has_map=False, verified_landmarks=4)

    # Independent layer toggles
    session.toggle_layer("reconstructed_model", False)
    assert session.layer_visibility["prior_scan"] is True
    assert session.layer_visibility["reconstructed_model"] is False

    # Tracking loss freezes updates without corrupting coverage
    lost = RescanPassBundle(
        pass_id="p-lost", scope=scope, model_revision="rev-4", transform=tf,
        landmark_rmse_m=0.01, landmark_count=4, tracking_ok=False, measured_cell_ids=("C1",),
    )
    assert session.submit_pass(lost) is False
    assert session.frozen_due_to_tracking_loss is True
    assert "C1" not in session.covered_cells

    # Valid pass awards coverage only to measured non-occluded non-inferred cells & is idempotent
    good = RescanPassBundle(
        pass_id="p-1", scope=scope, model_revision="rev-4", transform=tf,
        landmark_rmse_m=0.02, landmark_count=4, tracking_ok=True,
        measured_cell_ids=("C1", "C2", "C3"), inferred_cell_ids=("C2",), occluded_cell_ids=("C3",),
        used_legacy_fallback=True,
    )
    assert session.submit_pass(good) is True
    assert session.submit_pass(good) is False  # idempotent
    assert session.covered_cells == {"C1"}

    # Stale revision and cross-tenant isolation rejected
    stale = RescanPassBundle(
        pass_id="p-stale", scope=scope, model_revision="rev-3", transform=tf,
        landmark_rmse_m=0.01, landmark_count=4, tracking_ok=True,
    )
    with pytest.raises(AlignmentGateError):
        session.submit_pass(stale)

    other_scope = TenantScope(organization_id="org-beta", project_id="proj-101")
    intruder = RescanPassBundle(
        pass_id="p-other", scope=other_scope, model_revision="rev-4", transform=tf,
        landmark_rmse_m=0.01, landmark_count=4, tracking_ok=True,
    )
    with pytest.raises(TenantAccessError):
        session.submit_pass(intruder)
