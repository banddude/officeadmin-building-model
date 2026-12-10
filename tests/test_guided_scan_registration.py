"""Synthetic rigid transforms, independent landmarks and fail-closed checks."""
from copy import deepcopy
from dataclasses import replace
import hashlib

import numpy as np
import pytest

from oabm.importers.scan_registration import (
    VERSION, fit_guided_scan_registration, validate_guided_scan_registration,
)
from oabm.model import BuildingModel, ContractError, CoordinateSystem
from oabm.reports.source_coverage import model_fingerprint


def setup(tmp_path):
    model = BuildingModel(model_id="model:site", coordinate_system=CoordinateSystem(frame_id="project"))
    source = tmp_path / "synthetic-scan.dat"
    source.write_bytes(b"synthetic scan reference, not a real scan")
    fit = [(0,0,0), (2,0,0), (0,2,0)]
    holdout = [(0,0,2), (2,2,1), (3,1,2)]

    def rows(points, prefix):
        return [{
            "source_landmark_id": f"{prefix}:source:{i}",
            "target_landmark_id": f"{prefix}:target:{i}",
            "source_xyz_m": list(point),
            "target_xyz_m": [3-point[1], -2+point[0], 1+point[2]],
        } for i, point in enumerate(points)]

    request = {
        "version": VERSION,
        "source": {"source_id": "scan:synthetic", "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                   "frame_id": "scan", "length_unit": "m", "handedness": "right", "up_axis": "+Z"},
        "target": {"model_id": model.model_id, "model_sha256": model_fingerprint(model), "frame_id": "project"},
        "fit": rows(fit, "fit"),
        "holdout": rows(holdout, "holdout"),
        "thresholds": {
            "min_pair_separation_m": .1, "min_axis_spread_m": .05,
            "max_pair_distance_error_m": .02, "max_relative_distance_error": .01,
            "max_fit_rms_m": .01, "max_fit_residual_m": .02,
            "max_holdout_rms_m": .01, "max_holdout_residual_m": .02,
            "max_up_deviation_rad": .01, "max_roundtrip_error_m": .001,
        },
    }
    return model, source, request


def run(model, source, request):
    return fit_guided_scan_registration(model, source_path=source, request=request)


def test_known_rigid_transform_and_inverse_preserve_metric_scale(tmp_path):
    model, source, request = setup(tmp_path)
    before = model.to_json()
    original = deepcopy(request)
    report = run(model, source, request)
    assert report["status"] == "candidate_passes_landmark_checks" and not report["reason_codes"]
    assert report["tracking_verified"] is report["merge_authorized"] is report["applied_to_model"] is False
    assert report["transform"]["scale"] == 1
    matrix = np.asarray(report["transform"]["source_to_project"])
    inverse = np.asarray(report["transform"]["project_to_source"])
    expected = np.array([[0,-1,0,3], [1,0,0,-2], [0,0,1,1], [0,0,0,1]])
    np.testing.assert_allclose(matrix, expected, atol=1e-10)
    np.testing.assert_allclose(matrix @ inverse, np.eye(4), atol=1e-10)
    assert np.linalg.det(matrix[:3,:3]) == pytest.approx(1)
    assert report["metrics"]["holdout_max_residual_m"] < 1e-10
    assert validate_guided_scan_registration(model, source_path=source, request=request, report=report) == report
    reordered = deepcopy(request)
    reordered["fit"].reverse()
    reordered["holdout"].reverse()
    assert run(model, source, reordered) == report
    assert model.to_json() == before and request == original


def test_holdout_failure_cannot_be_repaired_by_fitting_to_holdout(tmp_path):
    model, source, request = setup(tmp_path)
    reference = run(model, source, request)
    request["holdout"][0]["target_xyz_m"][0] += .4
    report = run(model, source, request)
    assert report["status"] == "needs_alignment" and report["transform"] is None
    assert "holdout_residual_exceeds_threshold" in report["reason_codes"]
    assert report["metrics"]["fit_rms_m"] == reference["metrics"]["fit_rms_m"]
    assert report["metrics"]["holdout_max_residual_m"] == pytest.approx(.4)


def test_wrong_metric_scale_refused(tmp_path):
    model, source, request = setup(tmp_path)
    for row in request["fit"] + request["holdout"]:
        row["source_xyz_m"] = [v*2 for v in row["source_xyz_m"]]
    report = run(model, source, request)
    assert report["transform"] is None and "metric_distance_mismatch" in report["reason_codes"]


def test_reflected_nonplanar_landmarks_cannot_admit_proper_alignment(tmp_path):
    model, source, request = setup(tmp_path)
    for row in request["fit"] + request["holdout"]:
        x, y, z = row["source_xyz_m"]
        row["target_xyz_m"] = [-x,y,z]
    report = run(model, source, request)
    assert report["transform"] is None
    assert "holdout_residual_exceeds_threshold" in report["reason_codes"]


@pytest.mark.parametrize("case,reason", [
    ("duplicate", "landmarks_not_distinct_or_well_spaced"),
    ("collinear", "fit_landmarks_collinear_or_ill_conditioned"),
    ("planar", "combined_landmarks_do_not_disambiguate_3d_orientation"),
])
def test_degenerate_landmarks_do_not_return_transform(tmp_path, case, reason):
    model, source, request = setup(tmp_path)
    if case == "duplicate":
        request["holdout"][0]["source_xyz_m"] = request["fit"][0]["source_xyz_m"][:]
    elif case == "collinear":
        request["fit"][2]["source_xyz_m"] = [4,0,0]
    else:
        for row in request["fit"] + request["holdout"]:
            x,y,_ = row["source_xyz_m"]
            row["source_xyz_m"] = [x,y,0]
            row["target_xyz_m"] = [3-y,-2+x,1]
        # Keep the projected holdout distinct from the fit set.
        request["holdout"][0]["source_xyz_m"] = [1,3,0]
        request["holdout"][0]["target_xyz_m"] = [0,-1,1]
    report = run(model, source, request)
    assert report["transform"] is None and reason in report["reason_codes"]


def test_distinct_landmark_ids_and_explicit_frame_conventions_required(tmp_path):
    model, source, request = setup(tmp_path)
    for change in ("duplicate_source", "duplicate_target", "wrong_units", "wrong_up",
                   "wrong_handedness", "same_frame", "too_few", "bool_coord", "nan_threshold"):
        bad = deepcopy(request)
        if change == "duplicate_source":
            bad["holdout"][0]["source_landmark_id"] = bad["fit"][0]["source_landmark_id"]
        elif change == "duplicate_target":
            bad["holdout"][0]["target_landmark_id"] = bad["fit"][0]["target_landmark_id"]
        elif change == "wrong_units":
            bad["source"]["length_unit"] = "ft"
        elif change == "wrong_up":
            bad["source"]["up_axis"] = "+Y"
        elif change == "wrong_handedness":
            bad["source"]["handedness"] = "left"
        elif change == "same_frame":
            bad["source"]["frame_id"] = "project"
        elif change == "too_few":
            bad["holdout"].pop()
        elif change == "bool_coord":
            bad["fit"][0]["source_xyz_m"][0] = True
        else:
            bad["thresholds"]["max_fit_rms_m"] = float("nan")
        with pytest.raises(ContractError):
            run(model, source, bad)


def test_stale_source_or_model_and_tampered_receipt_refused(tmp_path):
    model, source, request = setup(tmp_path)
    report = run(model, source, request)
    bad = deepcopy(report)
    bad["merge_authorized"] = True
    with pytest.raises(ContractError, match="does not match"):
        validate_guided_scan_registration(model, source_path=source, request=request, report=bad)
    bad = deepcopy(report)
    bad["transform"]["source_to_project"][0][3] += 1
    with pytest.raises(ContractError, match="does not match"):
        validate_guided_scan_registration(model, source_path=source, request=request, report=bad)
    with pytest.raises(ContractError, match="stale"):
        run(replace(model, name="different revision"), source, request)
    source.write_bytes(b"other synthetic data")
    with pytest.raises(ContractError, match="source bytes"):
        run(model, source, request)
