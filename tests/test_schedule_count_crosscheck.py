"""Tests for legend/schedule count self-checks wired into confidence review and price_at_risk (#241)."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from oabm.model import BuildingModel, ContractError
from oabm.qa import (
    ALLOWED_SCHEDULE_KINDS,
    SCHEDULE_COUNT_CROSSCHECK_VERSION,
    ReviewConfig,
    build_confidence_review,
    crosscheck_schedule_counts,
)
from oabm.reports.price_at_risk import (
    VERSION as PRICE_AT_RISK_VERSION,
    prepare_price_at_risk,
    price_takeoff_at_risk,
    validate_price_at_risk,
)

ROOT = Path(__file__).resolve().parents[1]


def _routed_garage() -> BuildingModel:
    return BuildingModel.load(ROOT / "fixtures" / "model" / "v1" / "garage-route.json")


def test_exact_match_produces_no_disagreements_or_review_items() -> None:
    model = _routed_garage()
    check = crosscheck_schedule_counts(
        model,
        source_id="E601",
        schedule_kind="equipment_schedule",
        expected_counts={"evse": 1, "panelboard": 1},
    )
    assert check["version"] == SCHEDULE_COUNT_CROSSCHECK_VERSION
    assert check["exact_match"] is True
    assert check["disagreements"] == []
    assert len(check["rows"]) == 2

    manifest = build_confidence_review(
        model,
        ReviewConfig(confidence_threshold=0.0),
        schedule_count_crosschecks=[check],
    )
    assert not any(
        item.entity_kind == "schedule_count_crosscheck" for item in manifest.items
    )


def test_count_mismatch_flags_entities_in_review_and_price_at_risk() -> None:
    model = _routed_garage()
    check = crosscheck_schedule_counts(
        model,
        source_id="E601",
        schedule_kind="device_schedule",
        expected_counts={"evse": 2, "panelboard": 1},
    )
    assert check["exact_match"] is False
    assert len(check["disagreements"]) == 1
    dis = check["disagreements"][0]
    assert dis["item_type"] == "evse"
    assert dis["model_count"] == 1
    assert dis["expected_count"] == 2
    assert dis["delta"] == -1
    assert dis["entity_ids"] == ["device:evse"]

    config = ReviewConfig(confidence_threshold=0.0)
    manifest = build_confidence_review(
        model,
        config,
        schedule_count_crosschecks=[check],
    )
    review_items = [
        item for item in manifest.items if item.entity_kind == "schedule_count_crosscheck"
    ]
    assert len(review_items) == 1
    assert review_items[0].entity_ids == ("device:evse",)
    assert review_items[0].reasons == ("schedule_count_mismatch_device_schedule",)

    prepared = prepare_price_at_risk(
        model,
        config=config,
        schedule_count_crosschecks=[check],
    )
    evse_lines = [
        row
        for row in prepared["lines"]
        if "device:evse" in row["line"]["source_entity_ids"]
    ]
    assert evse_lines
    assert all(row["at_risk"] is True for row in evse_lines)
    assert all(
        review_items[0].item_id in row["review_item_ids"] for row in evse_lines
    )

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
                "unit_price_cents": 10000,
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
        schedule_count_crosschecks=[check],
    )
    assert report["priced_at_risk_cents"] >= 10000 * len(evse_lines)
    validated = validate_price_at_risk(
        model,
        config=config,
        request=request,
        report=report,
        schedule_count_crosschecks=[check],
    )
    assert validated == report


def test_zero_model_count_surfaces_as_model_wide_review_item() -> None:
    model = _routed_garage()
    check = crosscheck_schedule_counts(
        model,
        source_id="E701",
        schedule_kind="fixture_schedule",
        expected_counts={"luminaire": 4},
    )
    assert check["exact_match"] is False
    assert check["disagreements"][0]["entity_ids"] == []
    assert check["disagreements"][0]["model_count"] == 0
    assert check["disagreements"][0]["expected_count"] == 4

    config = ReviewConfig(confidence_threshold=0.0)
    manifest = build_confidence_review(
        model,
        config,
        schedule_count_crosschecks=[check],
    )
    review_items = [
        item for item in manifest.items if item.entity_kind == "schedule_count_crosscheck"
    ]
    assert len(review_items) == 1
    assert review_items[0].entity_ids == ()
    assert review_items[0].reasons == ("schedule_count_mismatch_fixture_schedule",)

    prepared = prepare_price_at_risk(
        model,
        config=config,
        schedule_count_crosschecks=[check],
    )
    assert review_items[0].item_id in prepared["model_wide_review_item_ids"]


def test_in_scope_only_filters_out_of_scope_devices() -> None:
    model = _routed_garage()
    evse = model.electrical_devices[0]
    existing_evse = replace(
        evse,
        attributes={**evse.attributes, "pdf_electrical": {"scope_status": "existing"}},
    )
    scoped_model = replace(model, electrical_devices=(existing_evse,))

    check_all = crosscheck_schedule_counts(
        scoped_model,
        source_id="E101",
        schedule_kind="symbol_legend",
        expected_counts={"evse": 1},
        in_scope_only=False,
    )
    assert check_all["exact_match"] is True

    check_in_scope = crosscheck_schedule_counts(
        scoped_model,
        source_id="E101",
        schedule_kind="symbol_legend",
        expected_counts={"evse": 1},
        in_scope_only=True,
    )
    assert check_in_scope["exact_match"] is False
    assert check_in_scope["disagreements"][0]["model_count"] == 0


def test_stale_sha_and_mismatched_model_id_fail_closed() -> None:
    model = _routed_garage()
    check = crosscheck_schedule_counts(
        model,
        source_id="E601",
        schedule_kind="device_schedule",
        expected_counts={"evse": 2},
    )
    stale_sha = {**check, "model_sha256": "0" * 64}
    with pytest.raises(ValueError, match="model_sha256"):
        build_confidence_review(
            model,
            ReviewConfig(confidence_threshold=0.0),
            schedule_count_crosschecks=[stale_sha],
        )

    wrong_id = {**check, "model_id": "model:other"}
    with pytest.raises(ValueError, match="model_id"):
        build_confidence_review(
            model,
            ReviewConfig(confidence_threshold=0.0),
            schedule_count_crosschecks=[wrong_id],
        )


def test_invalid_inputs_fail_closed() -> None:
    model = _routed_garage()
    assert "fixture_schedule" in ALLOWED_SCHEDULE_KINDS

    with pytest.raises(ContractError):
        crosscheck_schedule_counts(
            model,
            source_id="",
            schedule_kind="device_schedule",
            expected_counts={"evse": 1},
        )
    with pytest.raises(ContractError):
        crosscheck_schedule_counts(
            model,
            source_id="E601",
            schedule_kind="unknown_schedule",
            expected_counts={"evse": 1},
        )
    with pytest.raises(ContractError):
        crosscheck_schedule_counts(
            model,
            source_id="E601",
            schedule_kind="device_schedule",
            expected_counts={},
        )
    with pytest.raises(ContractError):
        crosscheck_schedule_counts(
            model,
            source_id="E601",
            schedule_kind="device_schedule",
            expected_counts={"evse": -1},
        )
    with pytest.raises(ContractError):
        crosscheck_schedule_counts(
            model,
            source_id="E601",
            schedule_kind="device_schedule",
            expected_counts={"evse": True},
        )
