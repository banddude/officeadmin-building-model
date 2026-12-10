"""Test actual canonical quantity deltas, external price decisions, and replay."""
from copy import deepcopy
from dataclasses import replace
from fractions import Fraction

import pytest

from oabm.model import BuildingModel, ContractError, ElectricalDevice, Point3, Pose
from oabm.reports.revision_pricing import (
    MAX_CENTS, VERSION, _amount, prepare_revision_pricing,
    price_revision_net_quantities, validate_revision_net_pricing,
)


def device(identity, kind, x=0):
    return ElectricalDevice(id=identity, device_type=kind,
                            pose=Pose(position=Point3(x=x, y=0, z=0)))


def models():
    before = BuildingModel(model_id="model:pricing",
                           electrical_devices=(device("device:old", "receptacle_duplex"),))
    after = replace(before, electrical_devices=(device("device:new", "switch"),))
    return before, after


def request_for(before, after):
    inventory = prepare_revision_pricing(before, after)
    return {"version": VERSION, "binding": inventory["binding"], "currency": "USD",
            "entries": [
                {"delta_id": row["delta"]["delta_id"], "delta_sha256": row["delta_sha256"],
                 "disposition": "price", "unit": row["delta"]["unit"],
                 "direction": row["direction"],
                 "unit_price_cents": 2500 if row["direction"] == "addition" else 1200,
                 "rate_reference": "synthetic-rate", "rate_revision": "1"}
                for row in inventory["quantity_deltas"]
            ]}


def test_real_quantity_addition_and_credit_and_snapshot_replay():
    before, after = models()
    raw_before, raw_after = before.to_json(), after.to_json()
    request = request_for(before, after)
    original_request = deepcopy(request)
    report = price_revision_net_quantities(before, after, request=request, strict=True)
    assert len(report["rows"]) == 2
    assert report["priced_additions_cents"] == 2500
    assert report["priced_deductions_cents"] == 1200
    assert report["priced_net_subtotal_cents"] == 1300
    assert sorted(row["amount_cents"] for row in report["rows"]) == [-1200, 2500]
    assert report["all_net_deltas_dispositioned"] is True
    assert report["change_order_complete"] is False
    assert validate_revision_net_pricing(before, after, request=request, report=report) == report
    reversed_request = {**request, "entries": list(reversed(request["entries"]))}
    assert price_revision_net_quantities(before, after, request=reversed_request, strict=True) == report
    assert (before.to_json(), after.to_json(), request) == (raw_before, raw_after, original_request)


def test_missing_price_and_explicit_exclusion_distinguished():
    before, after = models()
    request = request_for(before, after)
    request["entries"].pop()
    report = price_revision_net_quantities(before, after, request=request)
    assert len(report["unresolved_delta_ids"]) == 1
    unresolved = next(row for row in report["rows"] if row["status"] == "unresolved")
    assert unresolved["amount_cents"] is None and unresolved["decision"] is None
    assert report["all_net_deltas_dispositioned"] is False
    with pytest.raises(ContractError, match="unresolved"):
        price_revision_net_quantities(before, after, request=request, strict=True)
    request["entries"].append({
        "delta_id": unresolved["delta"]["delta_id"], "delta_sha256": unresolved["delta_sha256"],
        "disposition": "exclude", "reason": "Independent price review excludes this basis",
    })
    reviewed = price_revision_net_quantities(before, after, request=request, strict=True)
    assert reviewed["all_net_deltas_dispositioned"]
    assert not reviewed["change_order_complete"]
    row = next(row for row in reviewed["rows"] if row["status"] == "excluded")
    assert row["amount_cents"] is None and row["decision"]["reason"]


def test_equal_quantity_move_and_unchanged_snapshot_do_not_create_price():
    before, _ = models()
    after = replace(before, electrical_devices=(device("device:old", "receptacle_duplex", x=1),))
    for target, expected_changes in ((before, 0), (after, 1)):
        request = request_for(before, target)
        assert request["entries"] == []
        report = price_revision_net_quantities(before, target, request=request, strict=True)
        assert len(report["object_changes"]) == expected_changes
        assert not report["rows"] and report["priced_net_subtotal_cents"] == 0
        assert report["change_order_complete"] is False


@pytest.mark.parametrize("field,value", [
    ("unit_price_cents", -1), ("unit_price_cents", True),
    ("unit_price_cents", 1.5), ("unit_price_cents", MAX_CENTS + 1),
    ("unit", "wrong"), ("direction", "wrong"), ("rate_reference", ""),
    ("rate_revision", ""), ("delta_sha256", "f" * 64), ("delta_id", "unknown"),
    ("disposition", "exclude"), ("extra", True),
])
def test_malformed_price_decisions_fail_closed(field, value):
    before, after = models()
    request = request_for(before, after)
    request["entries"][0][field] = value
    with pytest.raises(ContractError):
        price_revision_net_quantities(before, after, request=request)


def test_stale_or_forged_requests_and_reports_refused():
    before, after = models()
    request = request_for(before, after)
    report = price_revision_net_quantities(before, after, request=request)
    with pytest.raises(ContractError, match="stale"):
        price_revision_net_quantities(before, replace(after, name="edited"), request=request)
    tampered = deepcopy(report)
    tampered["priced_net_subtotal_cents"] += 1
    with pytest.raises(ContractError, match="does not match"):
        validate_revision_net_pricing(before, after, request=request, report=tampered)
    tampered = deepcopy(report)
    tampered["change_order_complete"] = True
    with pytest.raises(ContractError, match="does not match"):
        validate_revision_net_pricing(before, after, request=request, report=tampered)
    duplicate = deepcopy(request)
    duplicate["entries"].append(duplicate["entries"][0])
    with pytest.raises(ContractError, match="duplicate"):
        price_revision_net_quantities(before, after, request=duplicate)
    with pytest.raises(ContractError):
        price_revision_net_quantities(before, after, request={**request, "currency": "usd"})
    with pytest.raises(ContractError):
        price_revision_net_quantities(before, after, request=request, strict=1)
    with pytest.raises(ValueError, match="different model identities"):
        prepare_revision_pricing(before, replace(after, model_id="model:other"))


@pytest.mark.parametrize("quantity,rate,expected", [
    (Fraction(1, 2), 1, 1), (Fraction(-1, 2), 1, -1),
    (Fraction(1, 3), 1, 0), (Fraction(-1, 3), 1, 0),
    (Fraction(3, 2), 7, 11), (Fraction(-3, 2), 7, -11),
    (Fraction(1, 10), 0, 0),
])
def test_round_once_per_signed_line(quantity, rate, expected):
    assert _amount(quantity, rate) == expected


def test_amount_overflow_refused():
    with pytest.raises(ContractError, match="range"):
        _amount(Fraction(2), MAX_CENTS)
