"""Guided, metric 3D registration with independent holdout landmarks.

This is an offline candidate fit, never a live AR tracking or merge receipt.
"""
from __future__ import annotations

import hashlib
import json
import math
import re

import numpy as np

from oabm.model import BuildingModel, ContractError
from oabm.reports.physical_routes import _snapshot
from oabm.reports.source_coverage import model_fingerprint
from oabm.reports.source_coverage_cli import _source_hash
from oabm.routing.physical_capture import CANDIDATE_BYTES, capture
from oabm.routing.physical_verify_types import VerificationStop

VERSION = "guided-scan-registration-v1"
# A guided landmark set is interactive and bounded; never silently truncate it.
MAX_LANDMARKS = 128
MIN_GROUP_LANDMARKS = 3
THRESHOLDS = (
    "min_pair_separation_m", "min_axis_spread_m",
    "max_pair_distance_error_m", "max_relative_distance_error",
    "max_fit_rms_m", "max_fit_residual_m",
    "max_holdout_rms_m", "max_holdout_residual_m",
    "max_up_deviation_rad", "max_roundtrip_error_m",
)
LIMITATIONS = (
    "Landmarks and frame normalization are caller assertions, not independently observed or authenticated.",
    "The source bytes are hashed, not parsed; the digest does not establish registration or path freshness.",
    "Residuals describe only the supplied fit and independent holdout landmarks against explicit caller thresholds.",
    "No live relocalization, tracking quality, physical accuracy, coverage, model mutation or merge authorization is established.",
)


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(value):
    return hashlib.sha256(_json(value).encode("utf-8")).hexdigest()


def _capture(value, label):
    try:
        return capture(value, byte_limit=CANDIDATE_BYTES)
    except VerificationStop as exc:
        raise ContractError(f"invalid or oversized {label}") from exc


def _text(value, label):
    if type(value) is not str or not value.strip():
        raise ContractError(f"{label} must be explicit nonempty text")
    return value


def _finite(value, label):
    try:
        valid = type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        valid = False
    if not valid:
        raise ContractError(f"{label} must be finite numeric data")
    return float(value)


def _point(value):
    if type(value) is not list or len(value) != 3:
        raise ContractError("landmark coordinates must be a three-element metric array")
    return [_finite(component, "landmark coordinate") for component in value]


def _request(value):
    request = _capture(value, "guided registration request")
    keys = {"version", "source", "target", "fit", "holdout", "thresholds"}
    if type(request) is not dict or set(request) != keys or request["version"] != VERSION:
        raise ContractError("invalid guided registration request")
    source, target = request["source"], request["target"]
    if type(source) is not dict or set(source) != {
        "source_id", "source_sha256", "frame_id", "length_unit", "handedness", "up_axis"
    }:
        raise ContractError("invalid scan source binding")
    if type(target) is not dict or set(target) != {"model_id", "model_sha256", "frame_id"}:
        raise ContractError("invalid project target binding")
    for record, key in ((source, "source_sha256"), (target, "model_sha256")):
        if type(record[key]) is not str or re.fullmatch(r"[a-f0-9]{64}", record[key]) is None:
            raise ContractError("invalid source or target digest")
    _text(source["source_id"], "source identity")
    _text(target["model_id"], "model identity")
    _text(source["frame_id"], "source frame")
    _text(target["frame_id"], "target frame")
    if source["frame_id"] == target["frame_id"]:
        raise ContractError("source and target frame identities must be distinct")
    if (source["length_unit"], source["handedness"], source["up_axis"]) != ("m", "right", "+Z"):
        raise ContractError("source must be explicitly normalized to right-handed metre +Z-up coordinates")

    thresholds = request["thresholds"]
    if type(thresholds) is not dict or set(thresholds) != set(THRESHOLDS):
        raise ContractError("all guided registration thresholds must be explicit")
    for name in THRESHOLDS:
        value = _finite(thresholds[name], name)
        if value <= 0:
            raise ContractError("guided registration thresholds must be positive")
        thresholds[name] = value
    if thresholds["max_up_deviation_rad"] > math.pi:
        raise ContractError("up-axis tolerance cannot exceed pi radians")

    if any(type(request[key]) is not list or len(request[key]) < MIN_GROUP_LANDMARKS
           for key in ("fit", "holdout")):
        raise ContractError("at least three fit and three independent holdout landmarks are required")
    if len(request["fit"]) + len(request["holdout"]) > MAX_LANDMARKS:
        raise ContractError("guided landmark set exceeds supported size")
    source_ids, target_ids = set(), set()
    for key in ("fit", "holdout"):
        for row in request[key]:
            if type(row) is not dict or set(row) != {
                "source_landmark_id", "target_landmark_id", "source_xyz_m", "target_xyz_m"
            }:
                raise ContractError("invalid landmark correspondence fields")
            source_id = _text(row["source_landmark_id"], "source landmark ID")
            target_id = _text(row["target_landmark_id"], "target landmark ID")
            if source_id in source_ids or target_id in target_ids:
                raise ContractError("landmark identities must be one-to-one and disjoint across fit and holdout")
            source_ids.add(source_id)
            target_ids.add(target_id)
            row["source_xyz_m"] = _point(row["source_xyz_m"])
            row["target_xyz_m"] = _point(row["target_xyz_m"])
        request[key].sort(key=lambda row: (row["source_landmark_id"], row["target_landmark_id"]))
    return request


def _coordinates(rows, field):
    return np.asarray([row[field] for row in rows], dtype=np.float64)


def _pair_distances(points):
    left, right = np.triu_indices(len(points), k=1)
    return np.linalg.norm(points[left] - points[right], axis=1)


def _spread(points):
    centered = points - points.mean(axis=0)
    return np.linalg.svd(centered, compute_uv=False) / math.sqrt(len(points))


def _rigid_fit(source, target):
    """Proper rotation only; singular-vector correction forbids reflection."""
    source_mean = source.mean(axis=0)
    target_mean = target.mean(axis=0)
    covariance = (source - source_mean).T @ (target - target_mean)
    u, _, vt = np.linalg.svd(covariance)
    if np.linalg.det(vt.T @ u.T) < 0:
        vt[-1, :] *= -1
    rotation = vt.T @ u.T
    translation = target_mean - rotation @ source_mean
    if not np.isfinite(rotation).all() or not np.isfinite(translation).all() or np.linalg.det(rotation) <= 0:
        raise ContractError("rigid transform is not finite and proper")
    return rotation, translation


def _apply(points, rotation, translation):
    return points @ rotation.T + translation


def _residuals(source, target, rotation, translation):
    residuals = np.linalg.norm(_apply(source, rotation, translation) - target, axis=1)
    return float(np.sqrt(np.mean(residuals * residuals))), float(residuals.max()), residuals


def _matrix(rotation, translation):
    result = np.eye(4, dtype=np.float64)
    result[:3, :3] = rotation
    result[:3, 3] = translation
    if not np.isfinite(result).all():
        raise ContractError("registration matrix is nonfinite")
    return result.tolist()


def _evaluate(request):
    t = request["thresholds"]
    source_fit = _coordinates(request["fit"], "source_xyz_m")
    target_fit = _coordinates(request["fit"], "target_xyz_m")
    source_holdout = _coordinates(request["holdout"], "source_xyz_m")
    target_holdout = _coordinates(request["holdout"], "target_xyz_m")
    source = np.concatenate((source_fit, source_holdout))
    target = np.concatenate((target_fit, target_holdout))
    reasons = []
    metrics = {}
    transform = None

    with np.errstate(over="raise", invalid="raise", divide="raise"):
        source_dist = _pair_distances(source)
        target_dist = _pair_distances(target)
        min_separation = float(min(source_dist.min(), target_dist.min()))
        metrics["min_pair_separation_m"] = min_separation
        if min_separation < t["min_pair_separation_m"]:
            reasons.append("landmarks_not_distinct_or_well_spaced")

        for name, a, b in (("fit", source_fit, target_fit), ("holdout", source_holdout, target_holdout)):
            spread = min(float(_spread(a)[1]), float(_spread(b)[1]))
            metrics[f"{name}_second_axis_spread_m"] = spread
            if spread < t["min_axis_spread_m"]:
                reasons.append(f"{name}_landmarks_collinear_or_ill_conditioned")
        third_spread = min(float(_spread(source)[2]), float(_spread(target)[2]))
        metrics["combined_third_axis_spread_m"] = third_spread
        if third_spread < t["min_axis_spread_m"]:
            reasons.append("combined_landmarks_do_not_disambiguate_3d_orientation")

        # Degenerate or duplicated correspondences do not produce a transform.
        if reasons:
            return reasons, metrics, None

        distance_errors = abs(source_dist - target_dist)
        relative_errors = distance_errors / target_dist
        metrics["max_pair_distance_error_m"] = float(distance_errors.max())
        metrics["max_relative_distance_error"] = float(relative_errors.max())
        if (metrics["max_pair_distance_error_m"] > t["max_pair_distance_error_m"]
                or metrics["max_relative_distance_error"] > t["max_relative_distance_error"]):
            reasons.append("metric_distance_mismatch")

        # Holdout coordinates never enter this fit.
        rotation, translation = _rigid_fit(source_fit, target_fit)
        inverse_rotation = rotation.T
        inverse_translation = -inverse_rotation @ translation
        for name, a, b in (("fit", source_fit, target_fit), ("holdout", source_holdout, target_holdout)):
            rms, maximum, residuals = _residuals(a, b, rotation, translation)
            metrics[f"{name}_rms_m"] = rms
            metrics[f"{name}_max_residual_m"] = maximum
            metrics[f"{name}_residuals"] = [
                {"source_landmark_id": row["source_landmark_id"],
                 "target_landmark_id": row["target_landmark_id"], "residual_m": float(error)}
                for row, error in zip(request[name], residuals)
            ]
            if rms > t[f"max_{name}_rms_m"] or maximum > t[f"max_{name}_residual_m"]:
                reasons.append(f"{name}_residual_exceeds_threshold")

        metrics["up_deviation_rad"] = float(np.arccos(np.clip(rotation[2, 2], -1.0, 1.0)))
        if metrics["up_deviation_rad"] > t["max_up_deviation_rad"]:
            reasons.append("normalized_up_axes_disagree")
        source_roundtrip = _apply(_apply(source, rotation, translation), inverse_rotation, inverse_translation)
        target_roundtrip = _apply(_apply(target, inverse_rotation, inverse_translation), rotation, translation)
        metrics["max_roundtrip_error_m"] = float(max(
            np.linalg.norm(source_roundtrip-source, axis=1).max(),
            np.linalg.norm(target_roundtrip-target, axis=1).max(),
        ))
        if metrics["max_roundtrip_error_m"] > t["max_roundtrip_error_m"]:
            reasons.append("transform_roundtrip_exceeds_threshold")
        if not reasons:
            transform = {
                "source_to_project": _matrix(rotation, translation),
                "project_to_source": _matrix(inverse_rotation, inverse_translation),
                "matrix_convention": "row-major 4x4; column homogeneous points",
                "length_unit": "m",
                "scale": 1,
            }
    return reasons, metrics, transform


def fit_guided_scan_registration(model: BuildingModel, *, source_path, request):
    """Fit a rigid candidate and validate it against separate held-out landmarks.

    An invalid or stale request raises; a geometrically inadequate candidate
    returns explicit reasons and no usable transform. No live tracking is
    asserted even for a candidate that passes all supplied landmark checks.
    """
    request = _request(request)
    model, _ = _snapshot(model)
    target = request["target"]
    if (model.model_id != target["model_id"]
            or model.coordinate_system.frame_id != target["frame_id"]
            or model_fingerprint(model) != target["model_sha256"]):
        raise ContractError("stale or incompatible project model/frame binding")
    try:
        source_hash = _source_hash(source_path)
    except (OSError, ValueError, TypeError) as exc:
        raise ContractError("invalid or inaccessible scan source") from exc
    if source_hash != request["source"]["source_sha256"]:
        raise ContractError("scan source bytes differ from request")

    try:
        reasons, metrics, transform = _evaluate(request)
        # Check the actual report encoding before any successful handoff.
        _json(metrics)
    except (FloatingPointError, np.linalg.LinAlgError, OverflowError, ValueError) as exc:
        if isinstance(exc, ContractError):
            raise
        reasons, metrics, transform = ["numeric_registration_unresolved"], {}, None
    return _capture({
        "version": VERSION,
        "request_sha256": _digest(request),
        "source": request["source"],
        "target": target,
        "thresholds": request["thresholds"],
        "fit_landmarks": request["fit"],
        "holdout_landmarks": request["holdout"],
        "status": "candidate_passes_landmark_checks" if transform is not None else "needs_alignment",
        "reason_codes": reasons,
        "metrics": metrics,
        "transform": transform,
        "tracking_verified": False,
        "merge_authorized": False,
        "applied_to_model": False,
        "limitations": list(LIMITATIONS),
    }, "guided registration report")


def validate_guided_scan_registration(model, *, source_path, request, report):
    """Recompute the candidate on the current source and project model."""
    actual = _capture(report, "guided registration report")
    expected = fit_guided_scan_registration(model, source_path=source_path, request=request)
    if _json(actual) != _json(expected):
        raise ContractError("guided registration report does not match current inputs")
    return expected
