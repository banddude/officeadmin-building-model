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


def test_checkpoint_states_layer_styles_and_unregistered_recovery() -> None:
    from oabm.importers.guided_rescan_session import (
        ALIGNMENT_STATE_ALIGNED,
        ALIGNMENT_STATE_NEEDS_ALIGNMENT,
        ALIGNMENT_STATE_SEARCHING,
        ALIGNMENT_STATE_TRACKING_UNCERTAIN,
    )

    scope = TenantScope(organization_id="org-alpha", project_id="proj-202")
    ref = ReferenceAssetDescriptor(
        asset_id="scan-ref-2",
        scope=scope,
        model_revision="rev-1",
        axis_convention="Z_UP_RIGHT_HANDED",
        has_world_map=True,
    )
    session = GuidedRescanSession(session_id="sess-2", scope=scope, reference=ref)
    assert session.alignment_state == ALIGNMENT_STATE_SEARCHING

    # Corrupt or stale checkpoint map cannot claim aligned without verified landmarks
    assert (
        session.restore_checkpoint_alignment(checkpoint_has_map=True, checkpoint_corrupt=True, verified_landmarks=2)
        == ALIGNMENT_STATE_NEEDS_ALIGNMENT
    )
    assert (
        session.restore_checkpoint_alignment(checkpoint_has_map=True, checkpoint_stale=True, verified_landmarks=0)
        == ALIGNMENT_STATE_NEEDS_ALIGNMENT
    )
    assert (
        session.restore_checkpoint_alignment(checkpoint_has_map=True, checkpoint_stale=True, verified_landmarks=3)
        == ALIGNMENT_STATE_ALIGNED
    )

    # Layer opacity and wireframe controls stay synced with layer_visibility
    style = session.set_layer_style("reconstructed_model", visible=True, opacity=0.45, wireframe=True)
    assert style.opacity == 0.45
    assert style.wireframe is True
    assert session.layer_visibility["reconstructed_model"] is True
    with pytest.raises(ValueError):
        session.set_layer_style("reconstructed_model", opacity=1.5)

    # Tracking loss retains raw capture safely in unregistered_segments and requires alignment gate on recovery
    tf = RigidTransform3D(yaw_rad=0.2, tx_m=1.0, ty_m=0.5, tz_m=0.0)
    lost = RescanPassBundle(
        pass_id="p-unreg",
        scope=scope,
        model_revision="rev-1",
        transform=tf,
        landmark_rmse_m=0.2,
        landmark_count=1,
        tracking_ok=False,
        measured_cell_ids=("A1", "A2"),
    )
    assert session.submit_pass(lost) is False
    assert session.alignment_state == ALIGNMENT_STATE_TRACKING_UNCERTAIN
    assert [seg.bundle.pass_id for seg in session.unregistered_segments] == ["p-unreg"]
    assert session.covered_cells == set()

    # Recovery with poor alignment fails gate and preserves unregistered segment
    with pytest.raises(AlignmentGateError):
        session.recover_unregistered_segment("p-unreg", transform=tf, landmark_rmse_m=0.12, landmark_count=4)
    assert len(session.unregistered_segments) == 1

    # Verified recovery promotes the segment and updates coverage
    assert session.recover_unregistered_segment("p-unreg", transform=tf, landmark_rmse_m=0.02, landmark_count=4) is True
    assert session.unregistered_segments == []
    assert session.alignment_state == ALIGNMENT_STATE_ALIGNED
    assert session.covered_cells == {"A1", "A2"}


def test_model_revision_invalidation_preview_reject_and_rollback() -> None:
    from oabm.importers.guided_rescan_session import ALIGNMENT_STATE_NEEDS_ALIGNMENT

    scope = TenantScope(organization_id="org-alpha", project_id="proj-303")
    ref_v1 = ReferenceAssetDescriptor(
        asset_id="scan-ref-3", scope=scope, model_revision="rev-1", axis_convention="Z_UP_RIGHT_HANDED"
    )
    session = GuidedRescanSession(session_id="sess-3", scope=scope, reference=ref_v1)
    tf = RigidTransform3D(yaw_rad=0.0, tx_m=0.0, ty_m=0.0, tz_m=0.0)

    p1 = RescanPassBundle(
        pass_id="p-1", scope=scope, model_revision="rev-1", transform=tf,
        landmark_rmse_m=0.01, landmark_count=4, tracking_ok=True, measured_cell_ids=("C1", "C2"),
    )
    p2 = RescanPassBundle(
        pass_id="p-2", scope=scope, model_revision="rev-1", transform=tf,
        landmark_rmse_m=0.02, landmark_count=4, tracking_ok=True,
        measured_cell_ids=("C2", "C3", "C4"), inferred_cell_ids=("C4",),
    )
    assert session.submit_pass(p1) is True

    # Preview is read-only and reports additions, overlaps, and exclusions
    preview = session.preview_pass(p2)
    assert preview.eligible is True
    assert preview.newly_covered_cells == ("C3",)
    assert preview.already_covered_cells == ("C2",)
    assert preview.excluded_inferred_cells == ("C4",)
    assert len(session.accepted_passes) == 1

    # Accept p2, then roll it back without losing original bundle
    assert session.submit_pass(p2) is True
    assert session.covered_cells == {"C1", "C2", "C3"}
    assert session.rollback_pass("p-2", reason="operator_review") is True
    assert session.covered_cells == {"C1", "C2"}
    assert [d.bundle.pass_id for d in session.rolled_back_passes] == ["p-2"]

    # Reject a candidate pass without losing it
    p_bad = RescanPassBundle(
        pass_id="p-bad", scope=scope, model_revision="rev-1", transform=tf,
        landmark_rmse_m=0.03, landmark_count=3, tracking_ok=True, measured_cell_ids=("C9",),
    )
    assert session.reject_pass(p_bad, reason="lighting_glare") is True
    assert "C9" not in session.covered_cells

    # Model revision update invalidates prior-revision passes while preserving bundles & revision history
    ref_v2 = ReferenceAssetDescriptor(
        asset_id="scan-ref-3", scope=scope, model_revision="rev-2", axis_convention="Z_UP_RIGHT_HANDED"
    )
    invalidated = session.update_model_revision(ref_v2)
    assert invalidated == ("p-1",)
    assert session.accepted_passes == []
    assert session.covered_cells == set()
    assert session.alignment_state == ALIGNMENT_STATE_NEEDS_ALIGNMENT
    assert [d.bundle.pass_id for d in session.invalidated_passes] == ["p-1"]
    assert session.revision_history == ["rev-1", "rev-2"]

    checkpoint = session.to_checkpoint()
    assert checkpoint["invalidated_pass_ids"] == ["p-1"]
    assert checkpoint["rolled_back_pass_ids"] == ["p-2"]
    assert checkpoint["rejected_pass_ids"] == ["p-bad"]
    assert checkpoint["revision_history"] == ["rev-1", "rev-2"]
