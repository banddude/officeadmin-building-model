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


def test_registration_report_bridges_into_guided_rescan_session(tmp_path) -> None:
    import hashlib
    import math
    from oabm.importers.guided_rescan_session import (
        ALIGNMENT_STATE_ALIGNED,
        pass_bundle_from_registration_report,
    )
    from oabm.importers.scan_registration import VERSION, fit_guided_scan_registration
    from oabm.model import BuildingModel, CoordinateSystem
    from oabm.reports.source_coverage import model_fingerprint

    model = BuildingModel(
        model_id="model:synthetic-site",
        coordinate_system=CoordinateSystem(frame_id="project"),
    )
    source = tmp_path / "synthetic-scan-pass.dat"
    source.write_bytes(b"synthetic scan reference payload")
    fit_pts = [(0.0, 0.0, 0.0), (2.0, 0.0, 0.0), (0.0, 2.0, 0.0)]
    holdout_pts = [(0.0, 0.0, 2.0), (2.0, 2.0, 1.0), (3.0, 1.0, 2.0)]

    def _rows(points, prefix):
        return [
            {
                "source_landmark_id": f"{prefix}:src:{i}",
                "target_landmark_id": f"{prefix}:tgt:{i}",
                "source_xyz_m": list(pt),
                "target_xyz_m": [3.0 - pt[1], -2.0 + pt[0], 1.0 + pt[2]],
            }
            for i, pt in enumerate(points)
        ]

    request = {
        "version": VERSION,
        "source": {
            "source_id": "scan:synthetic-pass-1",
            "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
            "frame_id": "scan",
            "length_unit": "m",
            "handedness": "right",
            "up_axis": "+Z",
        },
        "target": {
            "model_id": model.model_id,
            "model_sha256": model_fingerprint(model),
            "frame_id": "project",
        },
        "fit": _rows(fit_pts, "fit"),
        "holdout": _rows(holdout_pts, "holdout"),
        "thresholds": {
            "min_pair_separation_m": 0.1,
            "min_axis_spread_m": 0.05,
            "max_pair_distance_error_m": 0.02,
            "max_relative_distance_error": 0.01,
            "max_fit_rms_m": 0.01,
            "max_fit_residual_m": 0.02,
            "max_holdout_rms_m": 0.01,
            "max_holdout_residual_m": 0.02,
            "max_up_deviation_rad": 0.01,
            "max_roundtrip_error_m": 0.001,
        },
    }

    report = fit_guided_scan_registration(model, source_path=source, request=request)
    assert report["status"] == "candidate_passes_landmark_checks"

    scope = TenantScope(organization_id="org-alpha", project_id="proj-bridge")
    ref = ReferenceAssetDescriptor(
        asset_id="ref-bridge",
        scope=scope,
        model_revision="rev-1",
        axis_convention="Z_UP_RIGHT_HANDED",
    )
    session = GuidedRescanSession(session_id="sess-bridge", scope=scope, reference=ref)

    bundle = pass_bundle_from_registration_report(
        report,
        pass_id="p-reg-1",
        scope=scope,
        model_revision="rev-1",
        tracking_ok=True,
        measured_cell_ids=("CELL-1", "CELL-2"),
    )
    assert bundle.landmark_count == 6
    assert bundle.landmark_rmse_m < 1e-6
    assert bundle.used_legacy_fallback is True
    assert math.isclose(bundle.transform.yaw_rad, math.pi / 2.0, abs_tol=1e-6)
    assert math.isclose(bundle.transform.tx_m, 3.0, abs_tol=1e-6)
    assert math.isclose(bundle.transform.ty_m, -2.0, abs_tol=1e-6)
    assert math.isclose(bundle.transform.tz_m, 1.0, abs_tol=1e-6)
    assert session.submit_pass(bundle) is True
    assert session.alignment_state == ALIGNMENT_STATE_ALIGNED
    assert session.covered_cells == {"CELL-1", "CELL-2"}

    # Failed registration report must be rejected before bundle creation
    bad_request = dict(request)
    bad_holdout = [dict(row) for row in request["holdout"]]
    bad_holdout[0] = dict(bad_holdout[0], target_xyz_m=[bad_holdout[0]["target_xyz_m"][0] + 0.5, 0.0, 1.0])
    bad_request["holdout"] = bad_holdout
    failed_report = fit_guided_scan_registration(model, source_path=source, request=bad_request)
    assert failed_report["status"] == "needs_alignment"
    with pytest.raises(AlignmentGateError):
        pass_bundle_from_registration_report(
            failed_report,
            pass_id="p-reg-bad",
            scope=scope,
            model_revision="rev-1",
            tracking_ok=True,
        )

    # Tampered non-unit scale in a report must be rejected
    tampered = dict(report, transform=dict(report["transform"], scale=1.05))
    with pytest.raises(AlignmentGateError):
        pass_bundle_from_registration_report(
            tampered,
            pass_id="p-reg-scaled",
            scope=scope,
            model_revision="rev-1",
            tracking_ok=True,
        )


def test_session_coverage_evaluation_preview_diff_and_rollback() -> None:
    from oabm.importers.rescan_coverage import CoverageThresholds, ScanObservation

    scope = TenantScope(organization_id="org-alpha", project_id="proj-cov")
    ref = ReferenceAssetDescriptor(
        asset_id="ref-cov",
        scope=scope,
        model_revision="rev-1",
        axis_convention="Z_UP_RIGHT_HANDED",
    )
    session = GuidedRescanSession(session_id="sess-cov", scope=scope, reference=ref)
    tf = RigidTransform3D(yaw_rad=0.0, tx_m=0.0, ty_m=0.0, tz_m=0.0)
    bounds = (0.0, 0.0, 2.0, 1.0)
    limits = CoverageThresholds(
        cell_size_m=1.0,
        min_observations=2,
        min_angle_spread_deg=20.0,
        max_distance_m=4.0,
        min_sharpness=0.5,
        min_photo_observations=1,
        min_depth_observations=1,
    )

    obs_cell0 = (
        ScanObservation(
            pass_id="p-1", x_m=0.4, y_m=0.5, z_m=1.2,
            view_yaw_deg=10.0, distance_m=1.8, sharpness=0.85,
            has_photo=True, has_depth=True, registered=True,
        ),
        ScanObservation(
            pass_id="p-1", x_m=0.6, y_m=0.5, z_m=1.2,
            view_yaw_deg=55.0, distance_m=1.9, sharpness=0.82,
            has_photo=True, has_depth=True, registered=True,
        ),
    )
    p1 = RescanPassBundle(
        pass_id="p-1",
        scope=scope,
        model_revision="rev-1",
        transform=tf,
        landmark_rmse_m=0.01,
        landmark_count=4,
        tracking_ok=True,
        measured_cell_ids=("0:0",),
        observations=obs_cell0,
    )
    assert session.submit_pass(p1) is True
    cov1 = session.evaluate_coverage(bounds_xy_m=bounds, thresholds=limits)
    assert cov1.covered_cells == 1
    assert cov1.gap_cells == 1

    # Candidate pass with valid tracking and measurements improves cell (1, 0)
    obs_cell1 = (
        ScanObservation(
            pass_id="p-2", x_m=1.4, y_m=0.5, z_m=1.2,
            view_yaw_deg=0.0, distance_m=2.0, sharpness=0.9,
            has_photo=True, has_depth=True, registered=True,
        ),
        ScanObservation(
            pass_id="p-2", x_m=1.6, y_m=0.5, z_m=1.2,
            view_yaw_deg=45.0, distance_m=2.1, sharpness=0.88,
            has_photo=True, has_depth=True, registered=True,
        ),
    )
    p2 = RescanPassBundle(
        pass_id="p-2",
        scope=scope,
        model_revision="rev-1",
        transform=tf,
        landmark_rmse_m=0.015,
        landmark_count=4,
        tracking_ok=True,
        measured_cell_ids=("1:0",),
        observations=obs_cell1,
    )
    diff_ok = session.preview_coverage_diff(p2, bounds_xy_m=bounds, thresholds=limits)
    assert diff_ok.newly_covered_cells == ((1, 0),)
    assert diff_ok.coverage_delta == pytest.approx(0.5)

    # Candidate pass with lost tracking must NOT falsely improve coverage in preview
    p_untracked = RescanPassBundle(
        pass_id="p-untracked",
        scope=scope,
        model_revision="rev-1",
        transform=tf,
        landmark_rmse_m=0.015,
        landmark_count=4,
        tracking_ok=False,
        measured_cell_ids=("1:0",),
        observations=obs_cell1,
    )
    diff_untracked = session.preview_coverage_diff(p_untracked, bounds_xy_m=bounds, thresholds=limits)
    assert diff_untracked.newly_covered_cells == ()
    assert diff_untracked.coverage_delta == pytest.approx(0.0)

    # Inferred observations do not improve coverage
    obs_inferred = (
        ScanObservation(
            pass_id="p-inf", x_m=1.4, y_m=0.5, z_m=1.2,
            view_yaw_deg=0.0, distance_m=2.0, sharpness=0.9,
            has_photo=True, has_depth=True, registered=True, inferred=True,
        ),
        ScanObservation(
            pass_id="p-inf", x_m=1.6, y_m=0.5, z_m=1.2,
            view_yaw_deg=50.0, distance_m=2.0, sharpness=0.9,
            has_photo=True, has_depth=True, registered=True, inferred=True,
        ),
    )
    p_inf = RescanPassBundle(
        pass_id="p-inf",
        scope=scope,
        model_revision="rev-1",
        transform=tf,
        landmark_rmse_m=0.01,
        landmark_count=4,
        tracking_ok=True,
        observations=obs_inferred,
    )
    diff_inf = session.preview_coverage_diff(p_inf, bounds_xy_m=bounds, thresholds=limits)
    assert diff_inf.newly_covered_cells == ()
    assert diff_inf.coverage_delta == pytest.approx(0.0)

    # Submitting p2 updates coverage; rolling p2 back restores prior coverage
    assert session.submit_pass(p2) is True
    assert session.evaluate_coverage(bounds_xy_m=bounds, thresholds=limits).covered_cells == 2
    assert session.rollback_pass("p-2", reason="operator_check") is True
    assert session.evaluate_coverage(bounds_xy_m=bounds, thresholds=limits).covered_cells == 1


def test_durable_checkpoint_save_load_gating_and_revision_invalidation(tmp_path) -> None:
    import json
    from oabm.importers.guided_rescan_session import (
        ALIGNMENT_STATE_ALIGNED,
        ALIGNMENT_STATE_NEEDS_ALIGNMENT,
        CHECKPOINT_SCHEMA_VERSION,
        LAYER_RECONSTRUCTED_MODEL,
    )
    from oabm.importers.rescan_coverage import CoverageThresholds, ScanObservation

    scope = TenantScope(organization_id="org-alpha", project_id="proj-persist")
    other_scope = TenantScope(organization_id="org-beta", project_id="proj-persist")
    ref_v1 = ReferenceAssetDescriptor(
        asset_id="ref-persist",
        scope=scope,
        model_revision="rev-1",
        axis_convention="Z_UP_RIGHT_HANDED",
    )
    session = GuidedRescanSession(session_id="sess-persist", scope=scope, reference=ref_v1)
    session.set_layer_style(LAYER_RECONSTRUCTED_MODEL, visible=True, opacity=0.4, wireframe=True)
    tf = RigidTransform3D(yaw_rad=0.25, tx_m=1.0, ty_m=-0.5, tz_m=0.0)

    obs1 = (
        ScanObservation(
            pass_id="p-acc", x_m=0.4, y_m=0.5, z_m=1.0,
            view_yaw_deg=15.0, distance_m=1.5, sharpness=0.85,
            has_photo=True, has_depth=True, registered=True,
        ),
        ScanObservation(
            pass_id="p-acc", x_m=0.6, y_m=0.5, z_m=1.0,
            view_yaw_deg=60.0, distance_m=1.6, sharpness=0.88,
            has_photo=True, has_depth=True, registered=True,
        ),
    )
    p_acc = RescanPassBundle(
        pass_id="p-acc",
        scope=scope,
        model_revision="rev-1",
        transform=tf,
        landmark_rmse_m=0.015,
        landmark_count=4,
        tracking_ok=True,
        measured_cell_ids=("M1",),
        observations=obs1,
    )
    p_lost = RescanPassBundle(
        pass_id="p-lost",
        scope=scope,
        model_revision="rev-1",
        transform=tf,
        landmark_rmse_m=0.02,
        landmark_count=4,
        tracking_ok=False,
        measured_cell_ids=("M2",),
    )
    p_rej = RescanPassBundle(
        pass_id="p-rej",
        scope=scope,
        model_revision="rev-1",
        transform=tf,
        landmark_rmse_m=0.02,
        landmark_count=4,
        tracking_ok=True,
        measured_cell_ids=("M3",),
    )
    p_rb = RescanPassBundle(
        pass_id="p-rb",
        scope=scope,
        model_revision="rev-1",
        transform=tf,
        landmark_rmse_m=0.02,
        landmark_count=4,
        tracking_ok=True,
        measured_cell_ids=("M4",),
    )
    assert session.submit_pass(p_acc) is True
    assert session.submit_pass(p_rb) is True
    assert session.rollback_pass("p-rb", reason="blur") is True
    assert session.submit_pass(p_lost) is False
    assert session.reject_pass(p_rej, reason="glare") is True

    ckpt_path = tmp_path / "session-checkpoint.json"
    saved = session.save_checkpoint(ckpt_path)
    assert saved == ckpt_path
    raw = json.loads(ckpt_path.read_text(encoding="utf-8"))
    assert raw["schema_version"] == CHECKPOINT_SCHEMA_VERSION

    # Restoring without world map or verified landmarks never claims aligned
    reloaded_unaligned = GuidedRescanSession.load_checkpoint(ckpt_path, expected_scope=scope)
    assert reloaded_unaligned.alignment_state == ALIGNMENT_STATE_NEEDS_ALIGNMENT
    assert reloaded_unaligned.covered_cells == {"M1"}
    assert [p.pass_id for p in reloaded_unaligned.accepted_passes] == ["p-acc"]
    assert [s.bundle.pass_id for s in reloaded_unaligned.unregistered_segments] == ["p-lost"]
    assert [d.bundle.pass_id for d in reloaded_unaligned.rejected_passes] == ["p-rej"]
    assert [d.bundle.pass_id for d in reloaded_unaligned.rolled_back_passes] == ["p-rb"]
    assert reloaded_unaligned.layer_styles[LAYER_RECONSTRUCTED_MODEL].opacity == pytest.approx(0.4)
    assert reloaded_unaligned.layer_styles[LAYER_RECONSTRUCTED_MODEL].wireframe is True
    cov = reloaded_unaligned.evaluate_coverage(
        bounds_xy_m=(0.0, 0.0, 1.0, 1.0),
        thresholds=CoverageThresholds(
            cell_size_m=1.0,
            min_observations=2,
            min_angle_spread_deg=20.0,
            max_distance_m=4.0,
            min_sharpness=0.5,
            min_photo_observations=1,
            min_depth_observations=1,
        ),
    )
    assert cov.covered_cells == 1

    # Restoring with a valid world map and matching revision claims aligned
    reloaded_aligned = GuidedRescanSession.load_checkpoint(
        ckpt_path,
        expected_scope=scope,
        current_reference=ref_v1,
        checkpoint_has_map=True,
    )
    assert reloaded_aligned.alignment_state == ALIGNMENT_STATE_ALIGNED

    # Restoring against a newer model_revision invalidates prior passes and forces needs_alignment
    ref_v2 = ReferenceAssetDescriptor(
        asset_id="ref-persist",
        scope=scope,
        model_revision="rev-2",
        axis_convention="Z_UP_RIGHT_HANDED",
    )
    reloaded_v2 = GuidedRescanSession.load_checkpoint(
        ckpt_path,
        expected_scope=scope,
        current_reference=ref_v2,
        checkpoint_has_map=True,
    )
    assert reloaded_v2.alignment_state == ALIGNMENT_STATE_NEEDS_ALIGNMENT
    assert reloaded_v2.accepted_passes == []
    assert reloaded_v2.covered_cells == set()
    assert [d.bundle.pass_id for d in reloaded_v2.invalidated_passes] == ["p-acc"]
    assert reloaded_v2.revision_history == ["rev-1", "rev-2"]

    # Cross-tenant reload denied
    with pytest.raises(TenantAccessError):
        GuidedRescanSession.load_checkpoint(ckpt_path, expected_scope=other_scope)

    # Tampered pass bundle tenant inside checkpoint denied
    tampered_bundle = json.loads(ckpt_path.read_text(encoding="utf-8"))
    tampered_bundle["accepted_passes"][0]["scope"]["organization_id"] = "org-beta"
    with pytest.raises(TenantAccessError):
        GuidedRescanSession.from_checkpoint_bundle(tampered_bundle, expected_scope=scope)

    # Corrupt JSON or incompatible schema raises AlignmentGateError
    bad_json = tmp_path / "corrupt.json"
    bad_json.write_text("{not valid json", encoding="utf-8")
    with pytest.raises(AlignmentGateError):
        GuidedRescanSession.load_checkpoint(bad_json, expected_scope=scope)

    bad_schema = dict(raw, schema_version="guided-rescan-checkpoint-v999")
    with pytest.raises(AlignmentGateError):
        GuidedRescanSession.from_checkpoint_bundle(bad_schema, expected_scope=scope)
