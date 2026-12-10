"""Tests for assembly-vs-takeoff quantity self-checks (#241)."""
from __future__ import annotations

from pathlib import Path

import pytest

from oabm.model import BuildingModel, ContractError
from oabm.quantities import extract_quantities
from oabm.reports.assembly_quantity_crosscheck import (
    ASSEMBLY_QUANTITY_CROSSCHECK_VERSION,
    crosscheck_assembly_quantities,
)

ROOT = Path(__file__).resolve().parents[1]


def _routed_garage() -> BuildingModel:
    return BuildingModel.load(ROOT / "fixtures" / "model" / "v1" / "garage-route.json")


def test_exact_match_passes_cleanly() -> None:
    model = _routed_garage()
    takeoff = extract_quantities(model)
    evse_item = next(item for item in takeoff.items if item.item_type == "evse")
    panel_item = next(item for item in takeoff.items if item.item_type == "panelboard")

    result = crosscheck_assembly_quantities(
        model,
        source_id="asm-spec-1",
        expected_quantities=[
            {
                "assembly_id": "asm:evse-drop",
                "category": evse_item.category,
                "item_type": "evse",
                "unit": evse_item.unit,
                "expected_quantity": float(evse_item.quantity),
            },
            {
                "assembly_id": "asm:panel",
                "category": panel_item.category,
                "item_type": "panelboard",
                "unit": panel_item.unit,
                "expected_quantity": float(panel_item.quantity),
            },
        ],
    )
    assert result["version"] == ASSEMBLY_QUANTITY_CROSSCHECK_VERSION
    assert result["model_id"] == model.model_id
    assert len(result["model_sha256"]) == 64
    assert result["exact_match"] is True
    assert result["disagreements"] == []
    assert len(result["rows"]) == 2
    assert all(row["within_tolerance"] is True for row in result["rows"])


def test_quantity_mismatch_and_tolerance_behavior() -> None:
    model = _routed_garage()
    takeoff = extract_quantities(model)
    conduit_item = next(item for item in takeoff.items if item.unit == "m")
    expected = float(conduit_item.quantity) + 0.5

    strict_result = crosscheck_assembly_quantities(
        model,
        source_id="asm-spec-2",
        expected_quantities=[
            {
                "assembly_id": "asm:feeder",
                "category": conduit_item.category,
                "item_type": conduit_item.item_type,
                "unit": conduit_item.unit,
                "expected_quantity": expected,
            }
        ],
    )
    assert strict_result["exact_match"] is False
    assert len(strict_result["disagreements"]) == 1
    dis = strict_result["disagreements"][0]
    assert dis["kind"] == "quantity_mismatch"
    assert dis["assembly_id"] == "asm:feeder"
    assert dis["entity_ids"] == sorted(conduit_item.source_entity_ids)
    assert dis["delta"] == pytest.approx(-0.5)

    tolerant_result = crosscheck_assembly_quantities(
        model,
        source_id="asm-spec-2",
        expected_quantities=[
            {
                "assembly_id": "asm:feeder",
                "category": conduit_item.category,
                "item_type": conduit_item.item_type,
                "unit": conduit_item.unit,
                "expected_quantity": expected,
            }
        ],
        absolute_tolerance=0.5,
    )
    assert tolerant_result["exact_match"] is True
    assert tolerant_result["disagreements"] == []


def test_unit_mismatch_and_missing_item_report_distinct_disagreements() -> None:
    model = _routed_garage()
    result = crosscheck_assembly_quantities(
        model,
        source_id="asm-spec-3",
        expected_quantities=[
            {
                "item_type": "evse",
                "unit": "m",
                "expected_quantity": 1.0,
            },
            {
                "assembly_id": "asm:lighting",
                "item_type": "luminaire",
                "unit": "each",
                "expected_quantity": 6,
            },
        ],
    )
    assert result["exact_match"] is False
    by_type = {dis["item_type"]: dis for dis in result["disagreements"]}
    assert by_type["evse"]["kind"] == "unit_mismatch"
    assert by_type["evse"]["entity_ids"] == ["device:evse"]
    assert by_type["luminaire"]["kind"] == "quantity_mismatch"
    assert by_type["luminaire"]["entity_ids"] == []
    assert by_type["luminaire"]["model_quantity"] == 0.0
    assert by_type["luminaire"]["delta"] == -6.0


def test_invalid_inputs_fail_closed() -> None:
    model = _routed_garage()
    valid_row = [{"item_type": "evse", "unit": "each", "expected_quantity": 1}]

    with pytest.raises(ContractError):
        crosscheck_assembly_quantities(model, source_id="", expected_quantities=valid_row)
    with pytest.raises(ContractError):
        crosscheck_assembly_quantities(model, source_id="s1", expected_quantities=[])
    with pytest.raises(ContractError):
        crosscheck_assembly_quantities(
            model, source_id="s1", expected_quantities=valid_row, absolute_tolerance=-0.1
        )
    with pytest.raises(ContractError):
        crosscheck_assembly_quantities(
            model,
            source_id="s1",
            expected_quantities=[
                {"item_type": "evse", "unit": "each", "expected_quantity": 1, "extra": 2}
            ],
        )
    with pytest.raises(ContractError):
        crosscheck_assembly_quantities(
            model,
            source_id="s1",
            expected_quantities=[
                {"item_type": "evse", "unit": "each", "expected_quantity": 1},
                {"item_type": "evse", "unit": "each", "expected_quantity": 2},
            ],
        )


def test_assembly_crosscheck_wires_into_review_price_at_risk_and_3d(tmp_path: Path) -> None:
    from oabm.exports import export_confidence_highlighted_glb
    from oabm.qa import ReviewConfig, build_confidence_review
    from oabm.reports.price_at_risk import (
        VERSION as PRICE_AT_RISK_VERSION,
        prepare_price_at_risk,
        price_takeoff_at_risk,
        validate_price_at_risk,
    )

    model = _routed_garage()
    check = crosscheck_assembly_quantities(
        model,
        source_id="asm-spec-wired",
        expected_quantities=[
            {
                "assembly_id": "asm:evse-drop",
                "item_type": "evse",
                "unit": "each",
                "expected_quantity": 2,
            },
            {
                "assembly_id": "asm:lighting",
                "item_type": "luminaire",
                "unit": "each",
                "expected_quantity": 3,
            },
        ],
    )
    config = ReviewConfig(confidence_threshold=0.0)
    manifest = build_confidence_review(
        model,
        config,
        assembly_quantity_crosschecks=[check],
    )
    asm_items = [
        item for item in manifest.items if item.entity_kind == "assembly_quantity_crosscheck"
    ]
    assert len(asm_items) == 2

    prepared = prepare_price_at_risk(
        model,
        config=config,
        assembly_quantity_crosschecks=[check],
    )
    evse_rows = [
        row for row in prepared["lines"] if "device:evse" in row["line"]["source_entity_ids"]
    ]
    assert evse_rows and all(row["at_risk"] is True for row in evse_rows)
    missing_item = next(item for item in asm_items if item.entity_ids == ())
    assert missing_item.item_id in prepared["model_wide_review_item_ids"]

    request = {
        "version": PRICE_AT_RISK_VERSION,
        "binding": prepared["binding"],
        "currency": "USD",
        "entries": [
            {
                "line_id": row["line_id"],
                "line_sha256": row["line_sha256"],
                "disposition": "price",
                "unit": row["line"]["unit"],
                "unit_price_cents": 12000,
                "rate_reference": "synthetic-rate",
                "rate_revision": "1",
            }
            for row in prepared["lines"]
        ],
    }
    report = price_takeoff_at_risk(
        model,
        config=config,
        request=request,
        assembly_quantity_crosschecks=[check],
    )
    assert report["priced_at_risk_cents"] >= 12000 * len(evse_rows)
    assert validate_price_at_risk(
        model,
        config=config,
        request=request,
        report=report,
        assembly_quantity_crosschecks=[check],
    ) == report

    glb_path, glb_manifest, gltf_opts = export_confidence_highlighted_glb(
        model,
        tmp_path / "asm_unsure.glb",
        config=config,
        assembly_quantity_crosschecks=[check],
    )
    assert glb_path.exists() and glb_path.stat().st_size > 0
    assert "device:evse" in gltf_opts["emphasized_ids"]
    assert len(glb_manifest.items) == len(manifest.items)

    stale = {**check, "model_sha256": "0" * 64}
    with pytest.raises(ValueError, match="model_sha256"):
        build_confidence_review(model, config, assembly_quantity_crosschecks=[stale])
