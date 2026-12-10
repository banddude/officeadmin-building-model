"""Independent source inventory must not inherit omissions from manual intake."""
from copy import deepcopy
from importlib.resources import files
import json
from pathlib import Path

import pytest

from oabm.electrical.manual_device_intake import manual_intake_request_sha256
from oabm.electrical.manual_intake_coverage import reconcile_manual_intake
from oabm.electrical.manual_intake_independent_coverage import (
    MAX_INVENTORY_ITEMS, MAX_SOURCE_ID_LENGTH,
    reconcile_manual_intake_against_inventory, validate_manual_intake_independent_coverage,
)
from oabm.reports.source_coverage import inventory_fingerprint, model_fingerprint
from test_manual_intake_coverage import setup


def inventory(request, ids):
    source_sha256 = request["source_sha256"]
    return {
        "source_sha256": source_sha256,
        "object_ids": ids,
        "inventory_sha256": inventory_fingerprint(source_sha256, ids),
    }


def only_admitted(request):
    result = deepcopy(request)
    result.pop("request_sha256")
    result["items"] = [row for row in result["items"] if row["source_item_id"] == "item:1"]
    result["request_sha256"] = manual_intake_request_sha256(**result)
    return result


def reconcile(model, request, source, supplied, **kwargs):
    return reconcile_manual_intake_against_inventory(
        model, intake_request=request, source_path=source, inventory=supplied, **kwargs
    )


def test_strict_intake_alone_cannot_detect_an_entirely_missing_row(tmp_path):
    model, request, source = setup(tmp_path)
    request = only_admitted(request)
    before = model.to_json()
    old_candidate, old_report = reconcile_manual_intake(
        model, intake_request=request, source_path=source, strict=True
    )
    assert len(old_report["coverage"]["rows"]) == 1
    supplied = inventory(request, ["item:1", "item:missing"])
    candidate, report = reconcile(model, request, source, supplied)
    assert report["missing_intake_ids"] == ["item:missing"]
    assert report["unresolved_intake_ids"] == []
    assert report["coverage"]["rows"] == [
        {"source_id": "item:1", "status": "mapped",
         "canonical_ids": ["device:manual-1", "port:manual-1"]},
        {"source_id": "item:missing", "status": "unresolved"},
    ]
    assert candidate.to_json() == old_candidate.to_json()
    assert report["candidate_model_sha256"] == model_fingerprint(candidate)
    assert report["inventory_independence"] == "caller_supplied_not_verified"
    with pytest.raises(ValueError, match="unresolved"):
        reconcile(model, request, source, supplied, strict=True)
    assert model.to_json() == before


def test_missing_and_incomplete_rows_are_separate(tmp_path):
    model, request, source = setup(tmp_path)
    supplied = inventory(request, ["item:missing", "item:bulk", "item:1"])
    original = deepcopy((request, supplied))
    candidate, report = reconcile(model, request, source, supplied)
    assert report["missing_intake_ids"] == ["item:missing"]
    assert report["unresolved_intake_ids"] == ["item:bulk"]
    assert [r["status"] for r in report["coverage"]["rows"]] == [
        "mapped", "unresolved", "unresolved"
    ]
    assert report["coverage"]["inventory_sha256"] == supplied["inventory_sha256"]
    assert len(candidate.electrical_devices) == len(model.electrical_devices) + 1
    assert (request, supplied) == original


@pytest.mark.parametrize("ids", [["item:1"], ["item:bulk"]])
def test_unexpected_intake_id_refuses_even_when_unresolved(tmp_path, ids):
    model, request, source = setup(tmp_path)
    before = model.to_json()
    with pytest.raises(ValueError, match="outside"):
        reconcile(model, request, source, inventory(request, ids))
    assert model.to_json() == before


def test_complete_inventory_passes_strict_without_raising_confidence(tmp_path):
    model, request, source = setup(tmp_path)
    request = only_admitted(request)
    supplied = inventory(request, ["item:1"])
    candidate, report = reconcile(model, request, source, supplied, strict=True)
    assert report["strict"] is True
    assert report["missing_intake_ids"] == report["unresolved_intake_ids"] == []
    assert report["registration"] == report["source_authentication"] == "not_verified"
    device = next(d for d in candidate.electrical_devices if d.id == "device:manual-1")
    assert device.confidence == 0.8 and device.provenance[0].derivation == "user"


@pytest.mark.parametrize("ids", [
    [], ["item:1", "item:1"], [" "], [True], "item:1",
    ("item:1",), ["x" * (MAX_SOURCE_ID_LENGTH + 1)],
    [f"item:{i}" for i in range(MAX_INVENTORY_ITEMS + 1)],
])
def test_inventory_admission_fails_closed(tmp_path, ids):
    model, request, source = setup(tmp_path)
    supplied = {"source_sha256": request["source_sha256"],
                "object_ids": ids, "inventory_sha256": "a" * 64}
    with pytest.raises(ValueError):
        reconcile(model, request, source, supplied)


def test_stale_inventory_and_source_bytes_refuse(tmp_path):
    model, request, source = setup(tmp_path)
    supplied = inventory(request, ["item:1", "item:bulk"])
    stale = deepcopy(supplied)
    stale["object_ids"].append("item:missing")
    with pytest.raises(ValueError, match="stale source inventory"):
        reconcile(model, request, source, stale)
    different_source = {**request, "source_sha256": "b" * 64}
    with pytest.raises(ValueError, match="differs from the source file"):
        reconcile(model, request, source, inventory(different_source, supplied["object_ids"]))
    source.write_bytes(b"changed synthetic bytes")
    with pytest.raises(ValueError, match="differs"):
        reconcile(model, request, source, supplied)


def test_determinism_and_saved_report_reconstruction(tmp_path):
    model, request, source = setup(tmp_path)
    supplied = inventory(request, ["item:missing", "item:bulk", "item:1"])
    candidate, report = reconcile(model, request, source, supplied)
    reversed_request = deepcopy(request)
    reversed_request["items"].reverse()
    reversed_inventory = inventory(request, list(reversed(supplied["object_ids"])))
    replay, other = reconcile(model, reversed_request, source, reversed_inventory)
    assert report == other and candidate.to_json() == replay.to_json()

    def verify(value, current_inventory=supplied):
        return validate_manual_intake_independent_coverage(
            model, intake_request=request, source_path=source,
            inventory=current_inventory, report=value
        )

    checked, raw = verify(report)
    assert checked.to_json() == candidate.to_json() and json.loads(raw) == report
    for key, value in [
        ("missing_intake_ids", []), ("unresolved_intake_ids", []),
        ("candidate_model_sha256", "a" * 64), ("applied_to_original", 0),
        ("inventory_independence", "verified"), ("strict", True),
    ]:
        tampered = deepcopy(report)
        tampered[key] = value
        with pytest.raises(ValueError):
            verify(tampered)
    changed_inventory = inventory(request, ["item:1", "item:bulk", "item:new"])
    with pytest.raises(ValueError, match="differs"):
        verify(report, changed_inventory)


def test_schema_copies_identical_and_strict_unknown_flags(tmp_path):
    name = "manual-intake-independent-coverage-v1.schema.json"
    root = Path(__file__).resolve().parents[1]
    assert (root / "contracts" / name).read_text() == (
        files("oabm.electrical._manual_coverage_contracts").joinpath(name).read_text()
    )
    model, request, source = setup(tmp_path)
    supplied = inventory(request, ["item:1", "item:bulk"])
    with pytest.raises(ValueError, match="strict must be boolean"):
        reconcile(model, request, source, supplied, strict=1)
    with pytest.raises(ValueError, match="inventory fields"):
        reconcile(model, request, source, {**supplied, "unexpected": True})
