from __future__ import annotations

import json
from pathlib import Path

import pytest

from oabm.importers.guided_rescan_session import (
    AlignmentGateError,
    GuidedRescanSession,
    ReferenceAssetDescriptor,
    TenantAccessError,
    TenantScope,
)
from oabm.importers.rescan_reference_package import (
    MANIFEST_FILENAME,
    REF_STATUS_CORRUPT_REFERENCE,
    REF_STATUS_INVALID_CONVENTION,
    REF_STATUS_MISSING_REFERENCE,
    REF_STATUS_READY,
    REF_STATUS_STALE_REVISION,
    REF_STATUS_UNSUPPORTED_DEVICE,
    ROLE_PRIOR_SCAN,
    ROLE_RECONSTRUCTED_MODEL,
    ROLE_WORLD_MAP_CHECKPOINT,
    ReferenceAssetInput,
    build_rescan_reference_package,
    extract_model_provenance_summary,
    load_rescan_reference_package,
)
from oabm.model import BuildingModel, Level, Point3, Polygon3D, Polyline3D, Provenance, Space, Wall


def _synthetic_model() -> BuildingModel:
    return BuildingModel(
        model_id="model-synth-01",
        name="Synthetic Bay",
        levels=[Level(id="L1", name="Level 1", elevation_m=0.0)],
        spaces=[
            Space(
                id="space-measured-1",
                name="Bay A",
                level_id="L1",
                footprint=Polygon3D(
                    points=[
                        Point3(x=0.0, y=0.0, z=0.0),
                        Point3(x=4.0, y=0.0, z=0.0),
                        Point3(x=4.0, y=3.0, z=0.0),
                        Point3(x=0.0, y=3.0, z=0.0),
                    ]
                ),
                height_m=3.0,
                provenance=(Provenance(source_kind="lidar_scan", source_id="scan-001", derivation="observed"),),
            ),
            Space(
                id="space-inferred-1",
                name="Bay B",
                level_id="L1",
                footprint=Polygon3D(
                    points=[
                        Point3(x=4.0, y=0.0, z=0.0),
                        Point3(x=8.0, y=0.0, z=0.0),
                        Point3(x=8.0, y=3.0, z=0.0),
                        Point3(x=4.0, y=3.0, z=0.0),
                    ]
                ),
                height_m=3.0,
                provenance=(Provenance(source_kind="plan_pdf", source_id="sheet-1", derivation="inferred"),),
            ),
        ],
        walls=[
            Wall(
                id="wall-user-1",
                name="Partition 1",
                level_id="L1",
                centerline=Polyline3D(points=(Point3(x=4.0, y=0.0, z=0.0), Point3(x=4.0, y=3.0, z=0.0))),
                thickness_m=0.15,
                height_m=3.0,
                provenance=(Provenance(source_kind="manual", source_id="user-1", derivation="user"),),
            ),
            Wall(
                id="wall-unknown-1",
                name="Partition 2",
                level_id="L1",
                centerline=Polyline3D(points=(Point3(x=0.0, y=0.0, z=0.0), Point3(x=0.0, y=3.0, z=0.0))),
                thickness_m=0.15,
                height_m=3.0,
                provenance=(),
            ),
        ],
    )


def _stage_sources(tmp_path: Path) -> list[ReferenceAssetInput]:
    src_dir = tmp_path / "originals"
    src_dir.mkdir()
    scan_file = src_dir / "prior_scan.usdz"
    scan_file.write_bytes(b"SYNTHETIC_PRIOR_SCAN_V1")
    model_file = src_dir / "reconstructed_model.json"
    model_file.write_text(json.dumps({"model_id": "model-synth-01", "version": 1}))
    world_map_file = src_dir / "world_map.arkit"
    world_map_file.write_bytes(b"SYNTHETIC_WORLD_MAP_BYTES")
    return [
        ReferenceAssetInput(
            role=ROLE_PRIOR_SCAN,
            source_path=scan_file,
            source_id="scan-001",
            pass_id="pass-01",
        ),
        ReferenceAssetInput(
            role=ROLE_RECONSTRUCTED_MODEL,
            source_path=model_file,
            source_id="model-synth-01",
        ),
        ReferenceAssetInput(
            role=ROLE_WORLD_MAP_CHECKPOINT,
            source_path=world_map_file,
            source_id="world-map-01",
            pass_id="pass-01",
        ),
    ]


def test_extract_model_provenance_summary_distinguishes_measured_and_inferred() -> None:
    summary = extract_model_provenance_summary(_synthetic_model())
    assert summary.measured_element_ids == ("space-measured-1",)
    assert summary.inferred_element_ids == ("space-inferred-1",)
    assert summary.user_element_ids == ("wall-user-1",)
    assert summary.unknown_element_ids == ("wall-unknown-1",)

    # Mixed observed + inferred provenance must remain inferred (never upgraded to measured).
    mixed_model = BuildingModel(
        model_id="model-mixed-01",
        name="Mixed Provenance",
        levels=[Level(id="L1", name="Level 1", elevation_m=0.0)],
        walls=[
            Wall(
                id="wall-mixed-1",
                name="Mixed Partition",
                level_id="L1",
                centerline=Polyline3D(points=(Point3(x=0.0, y=0.0, z=0.0), Point3(x=2.0, y=0.0, z=0.0))),
                thickness_m=0.15,
                height_m=3.0,
                provenance=(
                    Provenance(source_kind="lidar_scan", source_id="scan-1", derivation="observed"),
                    Provenance(source_kind="plan_pdf", source_id="sheet-1", derivation="inferred"),
                ),
            )
        ],
    )
    mixed_summary = extract_model_provenance_summary(mixed_model)
    assert mixed_summary.inferred_element_ids == ("wall-mixed-1",)
    assert mixed_summary.measured_element_ids == ()


def test_build_and_load_offline_package_with_checkpoint_handoff(tmp_path: Path) -> None:
    scope = TenantScope(organization_id="org-alpha", project_id="proj-01")
    model = _synthetic_model()
    assets = _stage_sources(tmp_path)
    original_scan_bytes = Path(assets[0].source_path).read_bytes()

    package_dir = tmp_path / "pkg_rev1"
    pre_manifest = build_rescan_reference_package(
        package_dir,
        package_id="pkg-001",
        scope=scope,
        model=model,
        model_revision="rev-1",
        assets=assets,
    )
    assert pre_manifest.has_world_map_checkpoint is True
    assert pre_manifest.checkpoint_relative_path is None
    assert Path(assets[0].source_path).read_bytes() == original_scan_bytes

    load_res = load_rescan_reference_package(
        package_dir,
        expected_scope=scope,
        current_model_revision="rev-1",
    )
    assert load_res.status == REF_STATUS_READY
    assert load_res.usable_offline is True
    assert load_res.reference_descriptor is not None
    assert load_res.manifest is not None
    assert load_res.manifest.provenance.measured_element_ids == ("space-measured-1",)
    assert load_res.manifest.provenance.inferred_element_ids == ("space-inferred-1",)

    # Now build a package that embeds a GuidedRescanSession checkpoint and verify handoff.
    session = GuidedRescanSession(
        session_id="sess-001",
        scope=scope,
        reference=load_res.reference_descriptor,
        expected_axis_convention=load_res.reference_descriptor.axis_convention,
    )
    pkg_with_ckpt = tmp_path / "pkg_rev1_ckpt"
    manifest_ckpt = build_rescan_reference_package(
        pkg_with_ckpt,
        package_id="pkg-001",
        scope=scope,
        model=model,
        model_revision="rev-1",
        assets=assets,
        session=session,
    )
    assert manifest_ckpt.checkpoint_relative_path is not None

    loaded_ckpt = load_rescan_reference_package(
        pkg_with_ckpt,
        expected_scope=scope,
        current_model_revision="rev-1",
    )
    assert loaded_ckpt.status == REF_STATUS_READY
    assert loaded_ckpt.usable_offline is True
    assert loaded_ckpt.reference_descriptor is not None

    restored = GuidedRescanSession.load_checkpoint(
        pkg_with_ckpt / manifest_ckpt.checkpoint_relative_path,
        expected_scope=scope,
        current_reference=loaded_ckpt.reference_descriptor,
    )
    assert restored.session_id == "sess-001"
    assert restored.scope == scope


def test_load_unsupported_device_returns_explicit_status(tmp_path: Path) -> None:
    scope = TenantScope(organization_id="org-alpha", project_id="proj-01")
    package_dir = tmp_path / "pkg_device"
    build_rescan_reference_package(
        package_dir,
        package_id="pkg-dev",
        scope=scope,
        model=_synthetic_model(),
        model_revision="rev-1",
        assets=_stage_sources(tmp_path),
    )

    res = load_rescan_reference_package(
        package_dir,
        expected_scope=scope,
        current_model_revision="rev-1",
        device_supports_lidar=False,
    )
    assert res.status == REF_STATUS_UNSUPPORTED_DEVICE
    assert res.usable_offline is False
    assert res.reference_descriptor is None


def test_load_missing_manifest_or_deleted_asset(tmp_path: Path) -> None:
    scope = TenantScope(organization_id="org-alpha", project_id="proj-01")
    empty_dir = tmp_path / "empty_pkg"
    empty_dir.mkdir()
    missing_manifest = load_rescan_reference_package(
        empty_dir,
        expected_scope=scope,
    )
    assert missing_manifest.status == REF_STATUS_MISSING_REFERENCE
    assert missing_manifest.usable_offline is False

    package_dir = tmp_path / "pkg_missing_asset"
    manifest = build_rescan_reference_package(
        package_dir,
        package_id="pkg-miss",
        scope=scope,
        model=_synthetic_model(),
        model_revision="rev-1",
        assets=_stage_sources(tmp_path),
    )
    deleted_rel = manifest.files[0].relative_path
    (package_dir / deleted_rel).unlink()

    res = load_rescan_reference_package(
        package_dir,
        expected_scope=scope,
        current_model_revision="rev-1",
    )
    assert res.status == REF_STATUS_MISSING_REFERENCE
    assert res.usable_offline is False
    assert deleted_rel in res.missing_paths


def test_load_corrupt_asset_corrupt_manifest_and_path_traversal(tmp_path: Path) -> None:
    scope = TenantScope(organization_id="org-alpha", project_id="proj-01")
    package_dir = tmp_path / "pkg_corrupt"
    manifest = build_rescan_reference_package(
        package_dir,
        package_id="pkg-corrupt",
        scope=scope,
        model=_synthetic_model(),
        model_revision="rev-1",
        assets=_stage_sources(tmp_path),
    )

    # 1. Tamper with a staged asset file.
    tampered_rel = manifest.files[0].relative_path
    (package_dir / tampered_rel).write_bytes(b"CORRUPTED_BYTES")
    res_tampered = load_rescan_reference_package(
        package_dir,
        expected_scope=scope,
        current_model_revision="rev-1",
    )
    assert res_tampered.status == REF_STATUS_CORRUPT_REFERENCE
    assert res_tampered.usable_offline is False
    assert tampered_rel in res_tampered.corrupt_paths

    # 2. Inject path traversal in manifest.
    manifest_path = package_dir / MANIFEST_FILENAME
    raw = json.loads(manifest_path.read_text())
    raw["files"][0]["relative_path"] = "../escape.bin"
    manifest_path.write_text(json.dumps(raw))
    res_traversal = load_rescan_reference_package(
        package_dir,
        expected_scope=scope,
        current_model_revision="rev-1",
    )
    assert res_traversal.status == REF_STATUS_CORRUPT_REFERENCE
    assert res_traversal.usable_offline is False

    # 3. Malformed JSON manifest.
    manifest_path.write_text("{not valid json")
    res_bad_json = load_rescan_reference_package(
        package_dir,
        expected_scope=scope,
        current_model_revision="rev-1",
    )
    assert res_bad_json.status == REF_STATUS_CORRUPT_REFERENCE
    assert res_bad_json.usable_offline is False


def test_load_stale_revision_and_invalid_convention(tmp_path: Path) -> None:
    scope = TenantScope(organization_id="org-alpha", project_id="proj-01")
    assets = _stage_sources(tmp_path)

    with pytest.raises(AlignmentGateError):
        build_rescan_reference_package(
            tmp_path / "pkg_bad_unit",
            package_id="pkg-ft",
            scope=scope,
            model=_synthetic_model(),
            model_revision="rev-1",
            assets=assets,
            unit="ft",
        )

    package_dir = tmp_path / "pkg_rev_check"
    build_rescan_reference_package(
        package_dir,
        package_id="pkg-rev",
        scope=scope,
        model=_synthetic_model(),
        model_revision="rev-1",
        assets=assets,
    )

    res_stale = load_rescan_reference_package(
        package_dir,
        expected_scope=scope,
        current_model_revision="rev-2",
    )
    assert res_stale.status == REF_STATUS_STALE_REVISION
    assert res_stale.usable_offline is False

    res_axis = load_rescan_reference_package(
        package_dir,
        expected_scope=scope,
        current_model_revision="rev-1",
        expected_axis_convention="Y_UP_RIGHT_HANDED",
    )
    assert res_axis.status == REF_STATUS_INVALID_CONVENTION
    assert res_axis.usable_offline is False


def test_tenant_isolation_on_build_and_load(tmp_path: Path) -> None:
    scope_a = TenantScope(organization_id="org-alpha", project_id="proj-01")
    scope_b = TenantScope(organization_id="org-beta", project_id="proj-01")
    assets = _stage_sources(tmp_path)

    package_dir = tmp_path / "pkg_tenant"
    build_rescan_reference_package(
        package_dir,
        package_id="pkg-tenant",
        scope=scope_a,
        model=_synthetic_model(),
        model_revision="rev-1",
        assets=assets,
    )

    with pytest.raises(TenantAccessError):
        load_rescan_reference_package(
            package_dir,
            expected_scope=scope_b,
            current_model_revision="rev-1",
        )

    ref_b = ReferenceAssetDescriptor(
        asset_id="pkg-tenant",
        scope=scope_b,
        model_revision="rev-1",
        axis_convention="Z_UP_RIGHT_HANDED",
    )
    session_b = GuidedRescanSession(
        session_id="sess-b",
        scope=scope_b,
        reference=ref_b,
    )
    with pytest.raises(TenantAccessError):
        build_rescan_reference_package(
            tmp_path / "pkg_mismatch",
            package_id="pkg-mismatch",
            scope=scope_a,
            model=_synthetic_model(),
            model_revision="rev-1",
            assets=assets,
            session=session_b,
        )
