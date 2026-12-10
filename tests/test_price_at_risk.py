"""#241 public tests: priced takeoff with the amount resting on unsure lines."""
from copy import deepcopy
from dataclasses import replace

import pytest

import oabm.reports.price_at_risk as price_at_risk_module
from oabm.model import BuildingModel, ContractError, ElectricalDevice, Level, Point3, Pose, Provenance
from oabm.qa import ReviewConfig
from oabm.qa.confidence_review import ConfidenceReviewManifest, ReviewItem
from oabm.reports.price_at_risk import (
    VERSION, prepare_price_at_risk, price_takeoff_at_risk, validate_price_at_risk,
)

CONFIG = ReviewConfig(confidence_threshold=0.8)
RATES = {"receptacle_duplex": 4250, "switch": 3100}


def device(identity, kind, x, confidence):
    return ElectricalDevice(
        id=identity, device_type=kind, pose=Pose(position=Point3(x=x, y=0, z=0)),
        confidence=confidence,
        provenance=(Provenance(source_kind="pdf", source_id="synthetic-plan", page=1,
                               confidence=confidence),),
    )


def model():
    return BuildingModel(model_id="model:price-at-risk", electrical_devices=(
        device("device:receptacle-sure", "receptacle_duplex", 0, 0.95),
        device("device:receptacle-unsure", "receptacle_duplex", 1, 0.4),
        device("device:switch", "switch", 2, 0.99),
    ))


def request_for(building, *, config=CONFIG, rates=RATES):
    inventory = prepare_price_at_risk(building, config=config)
    return {"version": VERSION, "binding": inventory["binding"], "currency": "USD",
            "entries": [
                {"line_id": row["line_id"], "line_sha256": row["line_sha256"],
                 "disposition": "price", "unit": row["line"]["unit"],
                 "unit_price_cents": rates[row["line"]["item_type"]],
                 "rate_reference": "synthetic-rate", "rate_revision": "1"}
                for row in inventory["lines"]
            ]}


def line(report, item_type):
    return next(row for row in report["rows"] if row["line"]["item_type"] == item_type)


def test_whole_line_with_an_unsure_entity_counts_as_at_risk():
    building = model()
    raw = building.to_json()
    request = request_for(building)
    original = deepcopy(request)
    report = price_takeoff_at_risk(building, config=CONFIG, request=request, strict=True)
    receptacles = line(report, "receptacle_duplex")
    assert receptacles["at_risk"] is True
    assert receptacles["flagged_entity_ids"] == ["device:receptacle-unsure"]
    assert receptacles["review_item_ids"] == ["review:entity:device:receptacle-unsure"]
    assert receptacles["amount_cents"] == 8500
    assert line(report, "switch")["at_risk"] is False
    assert report["priced_total_cents"] == 11600
    assert report["priced_at_risk_cents"] == 8500
    assert report["priced_not_at_risk_cents"] == 3100
    assert report["at_risk_share_of_priced_total"] == {"numerator": 85, "denominator": 116}
    assert report["all_lines_dispositioned"] is True
    assert report["bid_complete"] is False
    assert validate_price_at_risk(building, config=CONFIG, request=request, report=report) == report
    reordered = {**request, "entries": list(reversed(request["entries"]))}
    assert price_takeoff_at_risk(building, config=CONFIG, request=reordered, strict=True) == report
    assert (building.to_json(), request) == (raw, original)


def test_threshold_is_explicit_and_bound():
    building = model()
    with pytest.raises(ContractError, match="ReviewConfig"):
        prepare_price_at_risk(building, config={"confidence_threshold": 0.8})
    lenient = ReviewConfig(confidence_threshold=0.3)
    request = request_for(building, config=lenient)
    report = price_takeoff_at_risk(building, config=lenient, request=request, strict=True)
    assert report["priced_at_risk_cents"] == 0
    assert report["at_risk_share_of_priced_total"] == {"numerator": 0, "denominator": 1}
    with pytest.raises(ContractError, match="stale"):
        price_takeoff_at_risk(building, config=CONFIG, request=request)


def test_unpriced_and_excluded_at_risk_lines_are_never_hidden():
    building = model()
    request = request_for(building)
    receptacles = next(entry for entry in request["entries"]
                       if entry["unit_price_cents"] == RATES["receptacle_duplex"])
    request["entries"].remove(receptacles)
    report = price_takeoff_at_risk(building, config=CONFIG, request=request)
    assert report["priced_at_risk_cents"] == 0
    assert report["unresolved_at_risk_line_ids"] == [receptacles["line_id"]]
    assert report["all_lines_dispositioned"] is False
    assert line(report, "receptacle_duplex")["amount_cents"] is None
    with pytest.raises(ContractError, match="unresolved"):
        price_takeoff_at_risk(building, config=CONFIG, request=request, strict=True)
    request["entries"].append({"line_id": receptacles["line_id"],
                               "line_sha256": receptacles["line_sha256"],
                               "disposition": "exclude", "reason": "Owner furnished"})
    excluded = price_takeoff_at_risk(building, config=CONFIG, request=request, strict=True)
    assert excluded["excluded_at_risk_line_ids"] == [receptacles["line_id"]]
    assert line(excluded, "receptacle_duplex")["amount_cents"] is None


def test_review_items_outside_any_priced_line_are_listed():
    building = replace(model(), levels=(Level(id="level:1", name="L1", elevation_m=0,
                                              confidence=0.3),))
    inventory = prepare_price_at_risk(building, config=CONFIG)
    assert "review:entity:level:1" in inventory["unattached_review_item_ids"]
    assert all("level:1" not in row["flagged_entity_ids"] for row in inventory["lines"])


def test_model_wide_review_items_are_listed(monkeypatch):
    building = model()

    def manifest_with_model_warning(canonical, config):
        return ConfidenceReviewManifest(
            model_id=canonical.model_id, confidence_threshold=config.confidence_threshold,
            items=(ReviewItem(item_id="review:warning:synthetic:model", entity_kind="model",
                              entity_ids=(), reasons=("quantity_warning_synthetic",),
                              detail="quantity warning synthetic: whole takeoff",
                              confidence=None, provenance=(), crops=()),),
            collections=("electrical_devices",),
        )

    monkeypatch.setattr(price_at_risk_module, "build_confidence_review", manifest_with_model_warning)
    inventory = prepare_price_at_risk(building, config=CONFIG)
    assert inventory["model_wide_review_item_ids"] == ["review:warning:synthetic:model"]
    assert not any(row["at_risk"] for row in inventory["lines"])


@pytest.mark.parametrize("mutate, message", [
    (lambda r: r["entries"][0].update(unit="ft"), "conflicting unit"),
    (lambda r: r["entries"][0].update(unit_price_cents=-1), "nonnegative"),
    (lambda r: r["entries"][0].update(unit_price_cents=1.5), "nonnegative"),
    (lambda r: r["entries"][0].update(line_sha256="0" * 64), "stale takeoff line"),
    (lambda r: r["entries"].append(dict(r["entries"][0])), "duplicate"),
    (lambda r: r["entries"][0].update(line_id="line:unknown"), "unknown"),
    (lambda r: r["entries"][0].update(disposition="guess"), "unsupported"),
    (lambda r: r.update(currency="usd"), "currency"),
    (lambda r: r.update(version="other"), "version"),
    (lambda r: r.update(extra=True), "fields"),
])
def test_malformed_requests_are_refused(mutate, message):
    building = model()
    request = request_for(building)
    mutate(request)
    with pytest.raises(ContractError, match=message):
        price_takeoff_at_risk(building, config=CONFIG, request=request)


def test_changed_model_or_tampered_report_is_refused():
    building = model()
    request = request_for(building)
    report = price_takeoff_at_risk(building, config=CONFIG, request=request)
    moved = replace(building, electrical_devices=building.electrical_devices[:2])
    with pytest.raises(ContractError, match="stale"):
        price_takeoff_at_risk(moved, config=CONFIG, request=request)
    tampered = deepcopy(report)
    tampered["priced_at_risk_cents"] = 0
    with pytest.raises(ContractError, match="does not match"):
        validate_price_at_risk(building, config=CONFIG, request=request, report=tampered)
