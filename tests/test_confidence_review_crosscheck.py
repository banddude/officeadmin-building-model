"""Tests for panel schedule crosscheck items on the confidence review manifest (#241)."""
from copy import deepcopy
from dataclasses import replace

import pytest

from oabm.qa.confidence_review import (
    ConfidenceReviewManifest,
    EvidenceReference,
    ReviewConfig,
    build_confidence_review,
    fingerprint_provenance,
)
from oabm.reports.panel_schedule_crosscheck import crosscheck_panel_schedule
from test_panel_schedule_crosscheck import request_for, source_row, without_duplicate
from test_panel_schedule_report import two_panels


def test_matching_panel_crosscheck_adds_no_review_items(two_panels, tmp_path):
    model = without_duplicate(two_panels)
    source, request = request_for(model, tmp_path)
    report = crosscheck_panel_schedule(model, source_path=source, request=request, strict=True)
    config = ReviewConfig(confidence_threshold=0.5)

    baseline = build_confidence_review(model, config)
    with_crosscheck = build_confidence_review(
        model, config, panel_schedule_crosschecks=[report]
    )
    assert with_crosscheck.to_dict() == baseline.to_dict()


def test_panel_crosscheck_mismatches_appear_on_review_manifest_and_round_trip(
    two_panels, tmp_path
):
    model = without_duplicate(two_panels)
    # Row "1" mismatches load_va (100 vs 250); row "99" is source_only;
    # model circuit "01" (circuit:c) is model_only.
    source, request = request_for(
        model,
        tmp_path,
        rows=[
            source_row("item:one", "1", 250, poles=2, voltage=240, phase="single"),
            source_row("item:ninety-nine", "99", 500),
        ],
    )
    report = crosscheck_panel_schedule(model, source_path=source, request=request, strict=False)
    before = model.to_json()
    config = ReviewConfig(confidence_threshold=0.5)

    circuit_a = next(c for c in model.circuits if c.id == "circuit:a")
    prov = circuit_a.provenance[0]
    evidence = [
        EvidenceReference(
            ref_id="crop:circuit-a",
            entity_id="circuit:a",
            source_kind=prov.source_kind,
            source_id=prov.source_id,
            page=prov.page,
            fingerprint=fingerprint_provenance(prov, entity_id="circuit:a"),
        )
    ]

    manifest = build_confidence_review(
        model,
        config,
        evidence=evidence,
        panel_schedule_crosschecks=[report],
    )
    assert model.to_json() == before

    crosscheck_items = [
        item for item in manifest.items if item.item_id.startswith("review:crosscheck:")
    ]
    by_reason = {item.reasons[0]: item for item in crosscheck_items}
    assert set(by_reason) == {
        "panel_schedule_crosscheck_mismatch",
        "panel_schedule_crosscheck_source_only",
        "panel_schedule_crosscheck_model_only",
    }

    mismatch = by_reason["panel_schedule_crosscheck_mismatch"]
    assert mismatch.entity_ids == ("circuit:a", "equipment:panel-a")
    assert "load_va" in mismatch.detail
    assert "source circuit 1" in mismatch.detail
    assert len(mismatch.crops) == 1
    assert mismatch.crops[0]["ref_id"] == "crop:circuit-a"

    source_only = by_reason["panel_schedule_crosscheck_source_only"]
    assert source_only.entity_ids == ("equipment:panel-a",)
    assert "source circuit 99" in source_only.detail

    model_only = by_reason["panel_schedule_crosscheck_model_only"]
    assert model_only.entity_ids == ("circuit:c", "equipment:panel-a")

    # Round-trip and deduplication/order independence
    reloaded = ConfidenceReviewManifest.from_dict(manifest.to_dict())
    assert reloaded.to_dict() == manifest.to_dict()
    duplicated = build_confidence_review(
        model,
        config,
        evidence=evidence,
        panel_schedule_crosschecks=[report, deepcopy(report)],
    )
    assert duplicated.to_dict() == manifest.to_dict()


def test_panel_crosscheck_validation_fails_closed(two_panels, tmp_path):
    model = without_duplicate(two_panels)
    source, request = request_for(model, tmp_path)
    report = crosscheck_panel_schedule(model, source_path=source, request=request, strict=True)
    config = ReviewConfig(confidence_threshold=0.5)

    # Stale model_sha256
    stale = {**report, "model_sha256": "0" * 64}
    with pytest.raises(ValueError, match="model_sha256"):
        build_confidence_review(model, config, panel_schedule_crosschecks=[stale])

    # Unknown panel_id
    bad_panel = {**report, "panel_id": "equipment:nonexistent"}
    with pytest.raises(ValueError, match="panel_id"):
        build_confidence_review(model, config, panel_schedule_crosschecks=[bad_panel])

    # Unsupported version
    bad_version = {**report, "version": "2.0.0"}
    with pytest.raises(ValueError, match="version"):
        build_confidence_review(model, config, panel_schedule_crosschecks=[bad_version])

    # Passing a single dict instead of a sequence
    with pytest.raises(TypeError, match="sequence"):
        build_confidence_review(model, config, panel_schedule_crosschecks=report)  # type: ignore[arg-type]

    # Mutated model makes previously valid report stale
    changed_model = replace(model, circuits=tuple(c for c in model.circuits if c.id != "circuit:c"))
    with pytest.raises(ValueError, match="model_sha256"):
        build_confidence_review(changed_model, config, panel_schedule_crosschecks=[report])
