"""Crosscheck real canonical panel ownership, preserving source ambiguity."""
from copy import deepcopy
from dataclasses import replace
import hashlib

import pytest

from oabm.model import ContractError
from oabm.reports.panel_schedule_crosscheck import (
    VERSION, crosscheck_panel_schedule, validate_panel_schedule_crosscheck,
)
from oabm.reports.source_coverage import model_fingerprint
from test_panel_schedule_report import two_panels


def source_row(identity, label, va, *, poles=1, voltage=120, phase="A"):
    return {"source_item_id": identity, "page": 1, "circuit_number": label,
            "poles": poles, "phase": phase, "voltage_v": voltage, "load_va": va}


def without_duplicate(model):
    return replace(model, circuits=tuple(c for c in model.circuits if c.id != "circuit:b"))


def request_for(model, tmp_path, rows=None):
    source = tmp_path / "synthetic-schedule.dat"
    source.write_bytes(b"Public synthetic schedule inventory")
    return source, {
        "version": VERSION,
        "model_sha256": model_fingerprint(model),
        "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
        "panel_id": "equipment:panel-a",
        "absolute_tolerances": {"voltage_v": 0, "load_va": 0},
        "rows": rows if rows is not None else [
            source_row("item:one", "1", 100, poles=2, voltage=240, phase="single"),
            source_row("item:zero-one", "01", 0),
        ],
    }


def check(model, source, request, **kwargs):
    return crosscheck_panel_schedule(model, source_path=source, request=request, **kwargs)


def test_panel_bound_exact_labels_and_zero_load(two_panels, tmp_path):
    model = without_duplicate(two_panels)
    source, request = request_for(model, tmp_path)
    before = model.to_json()
    original = deepcopy(request)
    report = check(model, source, request, strict=True)
    assert report["all_listed_facts_match"] is True
    assert report["source_completeness_verified"] is report["panel_identity_verified"] is False
    assert report["code_verification_performed"] is False
    by_label = {row["source"]["circuit_number"]: row for row in report["source_rows"]}
    assert by_label["1"]["model"]["circuit_id"] == "circuit:a"
    assert by_label["01"]["model"]["circuit_id"] == "circuit:c"
    assert by_label["01"]["model"]["load_va"] == 0
    assert report["unmatched_model_rows"] == []
    assert model.to_json() == before and request == original
    assert validate_panel_schedule_crosscheck(
        model, source_path=source, request=request, report=report
    ) == report
    reordered = {**request, "rows": list(reversed(request["rows"]))}
    assert check(model, source, reordered, strict=True) == report


def test_duplicate_model_and_source_labels_are_not_arbitrarily_paired(two_panels, tmp_path):
    source, request = request_for(two_panels, tmp_path)
    request["rows"].append(source_row("item:duplicate", "01", 0))
    report = check(two_panels, source, request)
    assert {row["status"] for row in report["source_rows"]} == {"ambiguous_label"}
    assert all(row["model"] is None for row in report["source_rows"])
    ambiguous = {row["circuit_number"]: row for row in report["ambiguous_labels"]}
    assert ambiguous["1"]["model_circuit_ids"] == ["circuit:a", "circuit:b"]
    assert ambiguous["01"]["source_item_ids"] == ["item:duplicate", "item:zero-one"]
    assert len(report["unmatched_model_rows"]) == 3
    with pytest.raises(ContractError, match="unresolved"):
        check(two_panels, source, request, strict=True)


def test_source_only_model_only_and_unknown_label(two_panels, tmp_path):
    model = without_duplicate(two_panels)
    source, request = request_for(model, tmp_path, [
        source_row("item:foreign", "2", 25, phase="B"),
        source_row("item:unlabeled", None, 5),
        source_row("item:zero-one", "01", 0),
    ])
    report = check(model, source, request)
    assert {row["source"]["source_item_id"]: row["status"] for row in report["source_rows"]} == {
        "item:foreign": "source_only", "item:unlabeled": "source_label_unknown",
        "item:zero-one": "match",
    }
    assert [(row["model"]["circuit_id"], row["status"]) for row in report["unmatched_model_rows"]] == [
        ("circuit:a", "model_only"),
    ]


def test_model_unknown_label_remains_unmatched(two_panels, tmp_path):
    source, request = request_for(two_panels, tmp_path, [source_row("item:one", "1", 25, phase="B")])
    request["panel_id"] = "equipment:panel-b"
    report = check(two_panels, source, request)
    assert report["source_rows"][0]["status"] == "match"
    [unmatched] = report["unmatched_model_rows"]
    assert unmatched["model"]["circuit_id"] == "circuit:d"
    assert unmatched["status"] == "model_label_unknown"


def test_known_differences_and_unknown_facts_survive(two_panels, tmp_path):
    model = without_duplicate(two_panels)
    model = replace(model, circuits=tuple(replace(c, poles=None) if c.id == "circuit:a" else c
                                          for c in model.circuits))
    source, request = request_for(model, tmp_path)
    request["rows"][0].update(load_va=100.1, phase=None)
    request["absolute_tolerances"]["load_va"] = .1
    report = check(model, source, request)
    row = next(row for row in report["source_rows"] if row["source"]["circuit_number"] == "1")
    assert row["status"] == "unknown_facts"
    comparison = {row["field"]: row["status"] for row in row["comparisons"]}
    assert comparison == {"poles": "model_unknown", "phase": "source_unknown",
                          "voltage_v": "match", "load_va": "match"}
    request["rows"][0]["load_va"] = 100.11
    changed = check(model, source, request)
    row = next(row for row in changed["source_rows"] if row["source"]["circuit_number"] == "1")
    assert row["status"] == "mismatch"
    assert row["model"]["confidence"] == model.circuits[0].confidence


@pytest.mark.parametrize("field,value", [
    ("page", True), ("page", 0), ("poles", True), ("poles", 0),
    ("load_va", -1), ("load_va", float("nan")), ("voltage_v", 0),
    ("voltage_v", True), ("phase", ""), ("circuit_number", ""),
    ("source_item_id", ""),
])
def test_invalid_source_facts_refused(two_panels, tmp_path, field, value):
    source, request = request_for(two_panels, tmp_path)
    request["rows"][0][field] = value
    with pytest.raises(ContractError):
        check(two_panels, source, request)


def test_stale_sources_models_and_tampered_report_refused(two_panels, tmp_path):
    model = without_duplicate(two_panels)
    source, request = request_for(model, tmp_path)
    report = check(model, source, request)
    forged = deepcopy(report)
    forged["source_completeness_verified"] = True
    with pytest.raises(ContractError, match="does not match"):
        validate_panel_schedule_crosscheck(model, source_path=source, request=request, report=forged)
    with pytest.raises(ContractError, match="stale"):
        check(replace(model, name="edited"), source, request)
    with pytest.raises(ContractError, match="not a panelboard"):
        check(model, source, {**request, "panel_id": "equipment:transformer"})
    bad = deepcopy(request)
    bad["rows"].append(bad["rows"][0])
    with pytest.raises(ContractError, match="duplicate"):
        check(model, source, bad)
    bad = deepcopy(request)
    bad["absolute_tolerances"]["load_va"] = -1
    with pytest.raises(ContractError):
        check(model, source, bad)
    source.write_bytes(b"changed synthetic bytes")
    with pytest.raises(ContractError, match="source bytes"):
        check(model, source, request)
