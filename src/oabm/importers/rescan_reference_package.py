"""Versioned, offline-usable reference package contract for guided rescanning (Part of #335).

Packages lightweight derivatives of prior site scans and a specific reconstructed
model revision with explicit SHA-256 digests, tenant scope, axis/unit conventions,
and measured-vs-inferred geometry provenance so an AR capture client can verify
references offline without mutating originals or silently claiming alignment.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import shutil
from typing import Any, Mapping, Sequence

from oabm.model import BuildingModel
from oabm.reports.source_coverage import model_fingerprint

from .guided_rescan_session import (
    DEFAULT_AXIS_CONVENTION,
    AlignmentGateError,
    GuidedRescanSession,
    ReferenceAssetDescriptor,
    TenantAccessError,
    TenantScope,
)

REFERENCE_PACKAGE_SCHEMA_VERSION = "guided-rescan-reference-package-v1"
MANIFEST_FILENAME = "reference_manifest.json"
DEFAULT_CHECKPOINT_RELPATH = "session_checkpoint.json"

ROLE_PRIOR_SCAN = "prior_scan"
ROLE_RECONSTRUCTED_MODEL = "reconstructed_model"
ROLE_WORLD_MAP_CHECKPOINT = "world_map_checkpoint"
ROLE_COVERAGE_SNAPSHOT = "coverage_snapshot"
VALID_ROLES: frozenset[str] = frozenset(
    {
        ROLE_PRIOR_SCAN,
        ROLE_RECONSTRUCTED_MODEL,
        ROLE_WORLD_MAP_CHECKPOINT,
        ROLE_COVERAGE_SNAPSHOT,
    }
)

REF_STATUS_READY = "ready"
REF_STATUS_MISSING_REFERENCE = "missing_reference"
REF_STATUS_CORRUPT_REFERENCE = "corrupt_reference"
REF_STATUS_STALE_REVISION = "stale_revision"
REF_STATUS_UNSUPPORTED_DEVICE = "unsupported_device"
REF_STATUS_INVALID_CONVENTION = "invalid_convention"

_GEOMETRY_COLLECTIONS: tuple[tuple[str, str], ...] = (
    ("spaces", "space_id"),
    ("walls", "wall_id"),
    ("slabs", "slab_id"),
    ("ceilings", "ceiling_id"),
    ("openings", "opening_id"),
    ("site_features", "feature_id"),
    ("structural_members", "member_id"),
    ("obstacles", "obstacle_id"),
    ("electrical_equipment", "equipment_id"),
    ("electrical_devices", "device_id"),
)


@dataclass(frozen=True)
class ReferenceAssetInput:
    """Source file to copy into a versioned offline reference package."""

    role: str
    source_path: str | Path
    source_id: str
    pass_id: str | None = None


@dataclass(frozen=True)
class ReferenceFileEntry:
    """Verified local file entry stored inside a reference package manifest."""

    role: str
    relative_path: str
    sha256: str
    size_bytes: int
    source_id: str
    pass_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "relative_path": self.relative_path,
            "sha256": self.sha256,
            "size_bytes": self.size_bytes,
            "source_id": self.source_id,
            "pass_id": self.pass_id,
        }


@dataclass(frozen=True)
class GeometryProvenanceSummary:
    """Separates direct measurements from inferred/user geometry for AR overlays."""

    measured_element_ids: tuple[str, ...] = ()
    inferred_element_ids: tuple[str, ...] = ()
    user_element_ids: tuple[str, ...] = ()
    unknown_element_ids: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "measured_element_ids": list(self.measured_element_ids),
            "inferred_element_ids": list(self.inferred_element_ids),
            "user_element_ids": list(self.user_element_ids),
            "unknown_element_ids": list(self.unknown_element_ids),
        }


@dataclass(frozen=True)
class RescanReferencePackageManifest:
    """Versioned manifest describing an offline-usable guided rescan reference."""

    schema_version: str
    package_id: str
    scope: TenantScope
    model_id: str
    model_revision: str
    model_sha256: str
    axis_convention: str
    unit: str
    files: tuple[ReferenceFileEntry, ...]
    provenance: GeometryProvenanceSummary
    has_world_map_checkpoint: bool = False
    checkpoint_relative_path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            'schema_version': self.schema_version,
            "package_id": self.package_id,
            "scope": {
                "organization_id": self.scope.organization_id,
                "project_id": self.scope.project_id,
            },
            "model_id": self.model_id,
            "model_revision": self.model_revision,
            "model_sha256": self.model_sha256,
            "axis_convention": self.axis_convention,
            "unit": self.unit,
            "files": [entry.to_dict() for entry in self.files],
            "provenance": self.provenance.to_dict(),
            "has_world_map_checkpoint": self.has_world_map_checkpoint,
            "checkpoint_relative_path": self.checkpoint_relative_path,
        }


@dataclass(frozen=True)
class OfflineReferenceLoadResult:
    """Outcome of loading and verifying a cached offline reference package."""

    status: str
    reason_codes: tuple[str, ...]
    manifest: RescanReferencePackageManifest | None
    reference_descriptor: ReferenceAssetDescriptor | None
    missing_paths: tuple[str, ...] = ()
    corrupt_paths: tuple[str, ...] = ()
    usable_offline: bool = False


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _safe_relative_path(package_dir: Path, rel_path: str) -> Path | None:
    if not rel_path or rel_path.startswith("/") or "\\" in rel_path:
        return None
    parts = Path(rel_path).parts
    if any(part in ("", ".", "..") for part in parts):
        return None
    resolved_root = package_dir.resolve()
    candidate = (resolved_root / rel_path).resolve()
    try:
        candidate.relative_to(resolved_root)
    except ValueError:
        return None
    return candidate


def extract_model_provenance_summary(model: BuildingModel) -> GeometryProvenanceSummary:
    """Classify model geometry IDs by provenance derivation without upgrading inferred items."""
    measured: list[str] = []
    inferred: list[str] = []
    user: list[str] = []
    unknown: list[str] = []

    for attr_name, id_field in _GEOMETRY_COLLECTIONS:
        collection = getattr(model, attr_name, ()) or ()
        for idx, item in enumerate(collection):
            element_id = getattr(item, id_field, None) or getattr(item, "id", None) or f"{attr_name}:{idx}"
            raw_prov = getattr(item, "provenance", None)
            if raw_prov is None:
                provs = ()
            elif isinstance(raw_prov, (tuple, list)):
                provs = tuple(raw_prov)
            else:
                provs = (raw_prov,)
            derivations = {getattr(pr, "derivation", None) for pr in provs if pr is not None}
            derivations.discard(None)
            if "inferred" in derivations:
                inferred.append(str(element_id))
            elif derivations and derivations.issubset({"observed", "source_observed"}):
                measured.append(str(element_id))
            elif "user" in derivations:
                user.append(str(element_id))
            else:
                unknown.append(str(element_id))

    return GeometryProvenanceSummary(
        measured_element_ids=tuple(sorted(set(measured))),
        inferred_element_ids=tuple(sorted(set(inferred))),
        user_element_ids=tuple(sorted(set(user))),
        unknown_element_ids=tuple(sorted(set(unknown))),
    )


def build_rescan_reference_package(
    package_dir: str | Path,
    *,
    package_id: str,
    scope: TenantScope,
    model: BuildingModel,
    model_revision: str,
    assets: Sequence[ReferenceAssetInput],
    axis_convention: str = DEFAULT_AXIS_CONVENTION,
    unit: str = "m",
    session: GuidedRescanSession | None = None,
) -> RescanReferencePackageManifest:
    """Materialize a versioned, offline-usable reference package without mutating source files."""
    if unit != "m":
        raise AlignmentGateError(f"Unsupported reference package unit: {unit!r}")
    if not axis_convention:
        raise AlignmentGateError("axis_convention is required")
    if not model_revision:
        raise AlignmentGateError("model_revision is required")
    if session is not None and (
        session.scope.organization_id != scope.organization_id
        or session.scope.project_id != scope.project_id
    ):
        raise TenantAccessError("Session scope does not match reference package scope")

    root = Path(package_dir)
    assets_dir = root / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)

    entries: list[ReferenceFileEntry] = []
    has_world_map = False
    for index, asset in enumerate(assets):
        if asset.role not in VALID_ROLES:
            raise AlignmentGateError(f"Unsupported reference asset role: {asset.role!r}")
        src_path = Path(asset.source_path)
        if not src_path.is_file():
            raise AlignmentGateError(f"Reference asset source not found: {src_path}")
        safe_name = f"{index:03d}_{asset.role}_{src_path.name}"
        rel_path = f"assets/{safe_name}"
        dst_path = root / rel_path
        shutil.copy2(src_path, dst_path)
        entries.append(
            ReferenceFileEntry(
                role=asset.role,
                relative_path=rel_path,
                sha256=_sha256_file(dst_path),
                size_bytes=dst_path.stat().st_size,
                source_id=asset.source_id,
                pass_id=asset.pass_id,
            )
        )
        if asset.role == ROLE_WORLD_MAP_CHECKPOINT:
            has_world_map = True

    checkpoint_relpath: str | None = None
    if session is not None:
        ckpt_path = root / DEFAULT_CHECKPOINT_RELPATH
        session.save_checkpoint(ckpt_path)
        checkpoint_relpath = DEFAULT_CHECKPOINT_RELPATH
        entries.append(
            ReferenceFileEntry(
                role=ROLE_COVERAGE_SNAPSHOT,
                relative_path=checkpoint_relpath,
                sha256=_sha256_file(ckpt_path),
                size_bytes=ckpt_path.stat().st_size,
                source_id=f"session:{session.session_id}",
            )
        )

    manifest = RescanReferencePackageManifest(
        schema_version=REFERENCE_PACKAGE_SCHEMA_VERSION,
        package_id=package_id,
        scope=scope,
        model_id=model.model_id,
        model_revision=model_revision,
        model_sha256=model_fingerprint(model),
        axis_convention=axis_convention,
        unit=unit,
        files=tuple(entries),
        provenance=extract_model_provenance_summary(model),
        has_world_map_checkpoint=has_world_map,
        checkpoint_relative_path=checkpoint_relpath,
    )
    manifest_path = root / MANIFEST_FILENAME
    manifest_path.write_text(
        json.dumps(manifest.to_dict(), sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )
    return manifest


def _parse_manifest(data: Mapping[str, Any]) -> RescanReferencePackageManifest:
    if data.get('schema_version') != REFERENCE_PACKAGE_SCHEMA_VERSION:
        raise ValueError(f"Incompatible schema_version: {data.get('schema_version')!r}")
    scope_data = data["scope"]
    scope = TenantScope(
        organization_id=str(scope_data["organization_id"]),
        project_id=str(scope_data["project_id"]),
    )
    files = tuple(
        ReferenceFileEntry(
            role=str(item["role"]),
            relative_path=str(item["relative_path"]),
            sha256=str(item["sha256"]),
            size_bytes=int(item["size_bytes"]),
            source_id=str(item["source_id"]),
            pass_id=None if item.get("pass_id") is None else str(item["pass_id"]),
        )
        for item in data["files"]
    )
    prov_data = data.get("provenance") or {}
    provenance = GeometryProvenanceSummary(
        measured_element_ids=tuple(str(x) for x in prov_data.get("measured_element_ids", ())),
        inferred_element_ids=tuple(str(x) for x in prov_data.get("inferred_element_ids", ())),
        user_element_ids=tuple(str(x) for x in prov_data.get("user_element_ids", ())),
        unknown_element_ids=tuple(str(x) for x in prov_data.get("unknown_element_ids", ())),
    )
    return RescanReferencePackageManifest(
        schema_version=str(data['schema_version']),
        package_id=str(data["package_id"]),
        scope=scope,
        model_id=str(data["model_id"]),
        model_revision=str(data["model_revision"]),
        model_sha256=str(data["model_sha256"]),
        axis_convention=str(data["axis_convention"]),
        unit=str(data["unit"]),
        files=files,
        provenance=provenance,
        has_world_map_checkpoint=bool(data.get("has_world_map_checkpoint", False)),
        checkpoint_relative_path=(
            None
            if data.get("checkpoint_relative_path") is None
            else str(data["checkpoint_relative_path"])
        ),
    )


def load_rescan_reference_package(
    package_dir: str | Path,
    *,
    expected_scope: TenantScope,
    current_model_revision: str | None = None,
    expected_axis_convention: str = DEFAULT_AXIS_CONVENTION,
    device_supports_lidar: bool = True,
) -> OfflineReferenceLoadResult:
    """Verify a local offline reference package and return a gated load result."""
    if not device_supports_lidar:
        return OfflineReferenceLoadResult(
            status=REF_STATUS_UNSUPPORTED_DEVICE,
            reason_codes=("device_lacks_lidar_support",),
            manifest=None,
            reference_descriptor=None,
            usable_offline=False,
        )

    root = Path(package_dir)
    manifest_path = root / MANIFEST_FILENAME
    if not manifest_path.is_file():
        return OfflineReferenceLoadResult(
            status=REF_STATUS_MISSING_REFERENCE,
            reason_codes=("manifest_not_found",),
            manifest=None,
            reference_descriptor=None,
            missing_paths=(MANIFEST_FILENAME,),
            usable_offline=False,
        )

    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
        if not isinstance(raw, Mapping):
            raise ValueError("Manifest root must be a JSON object")
        manifest = _parse_manifest(raw)
    except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError):
        return OfflineReferenceLoadResult(
            status=REF_STATUS_CORRUPT_REFERENCE,
            reason_codes=("manifest_corrupt_or_incompatible",),
            manifest=None,
            reference_descriptor=None,
            corrupt_paths=(MANIFEST_FILENAME,),
            usable_offline=False,
        )

    if (
        manifest.scope.organization_id != expected_scope.organization_id
        or manifest.scope.project_id != expected_scope.project_id
    ):
        raise TenantAccessError("Cross-tenant or cross-project offline reference package denied")

    if manifest.unit != "m" or manifest.axis_convention != expected_axis_convention:
        return OfflineReferenceLoadResult(
            status=REF_STATUS_INVALID_CONVENTION,
            reason_codes=("incompatible_unit_or_axis_convention",),
            manifest=manifest,
            reference_descriptor=None,
            usable_offline=False,
        )

    missing: list[str] = []
    corrupt: list[str] = []
    for entry in manifest.files:
        safe_path = _safe_relative_path(root, entry.relative_path)
        if safe_path is None:
            corrupt.append(entry.relative_path)
            continue
        if not safe_path.is_file():
            missing.append(entry.relative_path)
            continue
        if safe_path.stat().st_size != entry.size_bytes or _sha256_file(safe_path) != entry.sha256:
            corrupt.append(entry.relative_path)

    if missing:
        return OfflineReferenceLoadResult(
            status=REF_STATUS_MISSING_REFERENCE,
            reason_codes=("missing_reference_assets",),
            manifest=manifest,
            reference_descriptor=None,
            missing_paths=tuple(missing),
            corrupt_paths=tuple(corrupt),
            usable_offline=False,
        )
    if corrupt:
        return OfflineReferenceLoadResult(
            status=REF_STATUS_CORRUPT_REFERENCE,
            reason_codes=("checksum_or_path_verification_failed",),
            manifest=manifest,
            reference_descriptor=None,
            corrupt_paths=tuple(corrupt),
            usable_offline=False,
        )

    descriptor = ReferenceAssetDescriptor(
        asset_id=manifest.package_id,
        scope=manifest.scope,
        model_revision=manifest.model_revision,
        axis_convention=manifest.axis_convention,
        unit_scale_m=1.0,
        has_world_map=manifest.has_world_map_checkpoint,
    )

    if current_model_revision is not None and manifest.model_revision != current_model_revision:
        return OfflineReferenceLoadResult(
            status=REF_STATUS_STALE_REVISION,
            reason_codes=("model_revision_mismatch",),
            manifest=manifest,
            reference_descriptor=descriptor,
            usable_offline=False,
        )

    return OfflineReferenceLoadResult(
        status=REF_STATUS_READY,
        reason_codes=(),
        manifest=manifest,
        reference_descriptor=descriptor,
        usable_offline=True,
    )
