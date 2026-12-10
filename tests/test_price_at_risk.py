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
    assert not any(row["review_item_ids"] for row in inventory["lines"])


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


def test_lines_split_only_by_provenance_status_get_distinct_identities():
    observed, inferred = (
        replace(device(f"device:{name}", "receptacle_duplex", x, 0.95),
                provenance=(Provenance(source_kind="pdf", source_id="synthetic-plan", page=1,
                                       confidence=0.95, derivation=name),))
        for name, x in (("observed", 0), ("inferred", 1))
    )
    building = BuildingModel(model_id="model:statuses", electrical_devices=(observed, inferred))
    inventory = prepare_price_at_risk(building, config=CONFIG)
    assert len({row["line_id"] for row in inventory["lines"]}) == 2
    assert sorted(row["line"]["design_status"] for row in inventory["lines"]) == ["inferred", "observed"]


def _unsure(entity):
    return replace(entity, confidence=0.2,
                   provenance=tuple(replace(record, confidence=0.2) for record in entity.provenance))


def test_unsure_support_assembly_puts_its_sure_components_at_risk():
    from test_shared_supports import case, selected
    building = selected(case.__wrapped__())
    building = replace(building, support_assemblies=tuple(
        _unsure(assembly) for assembly in building.support_assemblies))
    assert all(component.confidence >= 0.8 for component in building.support_components)
    inventory = prepare_price_at_risk(building, config=CONFIG)
    support_lines = [row for row in inventory["lines"] if row["line"]["category"] == "support_component"]
    assert support_lines
    assembly_ids = {assembly.id for assembly in building.support_assemblies}
    for row in support_lines:
        assert row["at_risk"] is True
        assert "review_listed_entity" in row["risk_reasons"]
        assert assembly_ids & set(row["flagged_entity_ids"])
    linked = {item for row in support_lines for item in row["review_item_ids"]}
    assert {f"review:entity:{identity}" for identity in assembly_ids} <= linked
    assert not linked & set(inventory["unattached_review_item_ids"])


def test_unsure_fitting_selection_puts_its_fitting_line_at_risk():
    from test_fitting_consumers import _selected
    building = _selected()
    assert building.fitting_selections
    building = replace(building, fitting_selections=tuple(
        replace(selection, confidence=0.2) for selection in building.fitting_selections))
    inventory = prepare_price_at_risk(building, config=CONFIG)
    selection_ids = {selection.id for selection in building.fitting_selections}
    fitting_lines = [row for row in inventory["lines"] if selection_ids & set(row["flagged_entity_ids"])]
    assert fitting_lines and all(row["at_risk"] for row in fitting_lines)
    assert not any(f"review:entity:{identity}" in inventory["unattached_review_item_ids"]
                   for identity in selection_ids)


def test_low_line_confidence_alone_marks_the_line_at_risk(monkeypatch):
    building = model()

    def empty_review(canonical, config):
        return ConfidenceReviewManifest(model_id=canonical.model_id,
                                        confidence_threshold=config.confidence_threshold,
                                        items=(), collections=("electrical_devices",))

    monkeypatch.setattr(price_at_risk_module, "build_confidence_review", empty_review)
    inventory = prepare_price_at_risk(building, config=CONFIG)
    receptacles = next(row for row in inventory["lines"] if row["line"]["item_type"] == "receptacle_duplex")
    assert receptacles["at_risk"] is True
    assert receptacles["flagged_entity_ids"] == []
    assert {"line_confidence_below_threshold", "line_provenance_below_threshold"} <= set(receptacles["risk_reasons"])


def test_zero_amount_at_risk_line_is_still_listed():
    building = model()
    request = request_for(building, rates={"receptacle_duplex": 0, "switch": 3100})
    report = price_takeoff_at_risk(building, config=CONFIG, request=request, strict=True)
    receptacles = line(report, "receptacle_duplex")
    assert report["priced_at_risk_cents"] == 0
    assert report["at_risk_line_ids"] == [receptacles["line_id"]]
    assert report["priced_at_risk_line_ids"] == [receptacles["line_id"]]


def _assert_linked(building, collection):
    identities = {entity.id for entity in getattr(building, collection)}
    assert identities
    inventory = prepare_price_at_risk(building, config=CONFIG)
    lines = [row for row in inventory["lines"] if identities & set(row["flagged_entity_ids"])]
    assert lines and all(row["at_risk"] for row in lines)
    assert not any(f"review:entity:{identity}" in inventory["unattached_review_item_ids"]
                   for identity in identities)


def _lowered(building, collection):
    return replace(building, **{collection: tuple(
        replace(entity, confidence=0.2) for entity in getattr(building, collection))})


@pytest.mark.parametrize("collection", [
    "support_assemblies", "support_interfaces", "support_selection_outcomes",
])
def test_each_unsure_support_row_is_linked_to_its_lines(collection):
    from test_shared_supports import case, selected
    _assert_linked(_lowered(selected(case.__wrapped__()), collection), collection)


@pytest.mark.parametrize("collection", [
    "fitting_selections", "fitting_interfaces", "fitting_selection_outcomes",
])
def test_each_unsure_fitting_row_is_linked_to_its_lines(collection):
    from test_fitting_consumers import _selected
    _assert_linked(_lowered(_selected(), collection), collection)


def test_unsure_raceway_selection_outcome_is_linked_to_its_route_line():
    import test_raceway_selections as raceways
    base = raceways.base.__wrapped__()
    building = raceways.selected(base, raceways.inputs.__wrapped__(base))
    _assert_linked(_lowered(building, "raceway_selection_outcomes"), "raceway_selection_outcomes")


def test_unsure_box_selection_outcome_is_linked_to_its_box_line():
    import test_electrical_boxes as boxes
    building = boxes.selected(boxes.base.__wrapped__(), boxes.entry.__wrapped__())
    _assert_linked(_lowered(building, "box_selection_outcomes"), "box_selection_outcomes")


def test_price_at_risk_records_company_and_job_threshold_policy_in_binding():
    from oabm.qa.review_threshold_policy import ThresholdLayer, ThresholdPolicy

    building = model()
    policy = ThresholdPolicy(
        policy_id="pol-acme-2026",
        company=ThresholdLayer(
            layer="company",
            confidence_threshold=0.30,
            actor_id="owner@acme",
            explanation="Company baseline review threshold",
        ),
        jobs=(
            ThresholdLayer(
                layer="job",
                job_id="job-101",
                confidence_threshold=0.90,
                actor_id="pm@acme",
                explanation="Tighten threshold for hospital TI",
            ),
        ),
    )
    company_resolved = policy.resolve()
    job_resolved = policy.resolve("job-101")

    company_inv = prepare_price_at_risk(building, config=company_resolved)
    assert company_inv["binding"]["confidence_threshold"] == 0.30
    assert company_inv["binding"]["threshold_policy"] == company_resolved.to_dict()
    assert not line({"rows": company_inv["lines"]}, "receptacle_duplex")["at_risk"]

    job_inv = prepare_price_at_risk(building, config=job_resolved)
    assert job_inv["binding"]["confidence_threshold"] == 0.90
    assert job_inv["binding"]["threshold_policy"] == job_resolved.to_dict()
    assert line({"rows": job_inv["lines"]}, "receptacle_duplex")["at_risk"]


def test_price_at_risk_rejects_stale_threshold_policy_binding():
    from oabm.qa.review_threshold_policy import ThresholdLayer, ThresholdPolicy

    building = model()
    policy_a = ThresholdPolicy(
        policy_id="pol-a",
        company=ThresholdLayer(
            layer="company",
            confidence_threshold=0.75,
            actor_id="alice",
            explanation="Initial company threshold",
        ),
    )
    policy_b = ThresholdPolicy(
        policy_id="pol-b",
        company=ThresholdLayer(
            layer="company",
            confidence_threshold=0.75,
            actor_id="bob",
            explanation="Updated company threshold",
        ),
    )
    resolved_a = policy_a.resolve()
    resolved_b = policy_b.resolve()
    inv = prepare_price_at_risk(building, config=resolved_a)
    request = {
        "version": inv["version"],
        "binding": inv["binding"],
        "currency": "USD",
        "entries": [
            {
                "line_id": row["line_id"],
                "line_sha256": row["line_sha256"],
                "disposition": "price",
                "unit": row["line"]["unit"],
                "unit_price_cents": 2500,
                "rate_reference": "cat-1",
                "rate_revision": "r1",
            }
            for row in inv["lines"]
        ],
    }
    report = price_takeoff_at_risk(building, config=resolved_a, request=request, strict=True)
    assert validate_price_at_risk(building, config=resolved_a, request=request, report=report) == report

    with pytest.raises(ContractError, match="stale price at risk snapshot binding"):
        price_takeoff_at_risk(building, config=resolved_b, request=request, strict=True)

    with pytest.raises(ContractError, match="stale price at risk snapshot binding"):
        validate_price_at_risk(building, config=ReviewConfig(confidence_threshold=0.75), request=request, report=report)



def test_panel_schedule_crosscheck_marks_panel_and_conductor_lines_at_risk(tmp_path):
    from oabm.model import Conductor, Polyline3D, Route
    from oabm.reports.panel_schedule_crosscheck import crosscheck_panel_schedule
    from test_panel_schedule_crosscheck import request_for as crosscheck_request_for, source_row, without_duplicate
    from test_panel_schedule_report import two_panels

    base = without_duplicate(two_panels.__wrapped__())
    circuit_a = next(c for c in base.circuits if c.id == "circuit:a")
    ports_by_id = {p.id: p for p in base.ports}
    prov = circuit_a.provenance
    route = Route(
        id="route:circuit-a",
        route_type="conduit",
        start_port_id=circuit_a.source_port_id,
        end_port_id=circuit_a.load_port_ids[0],
        centerline=Polyline3D(points=(ports_by_id[circuit_a.source_port_id].pose.position, ports_by_id[circuit_a.load_port_ids[0]].pose.position)),
        nominal_diameter_m=0.021,
        confidence=0.95,
        provenance=prov,
    )
    building = replace(
        base,
        routes=(*base.routes, route),
        conductors=(
            *base.conductors,
            Conductor(
                id="cond:circuit-a",
                circuit_id="circuit:a",
                role="hot",
                material="copper",
                size="12 AWG",
                count=2,
                insulation="THHN",
                route_ids=(route.id,),
                confidence=0.95,
                provenance=prov,
            ),
        ),
    )
    source, crosscheck_req = crosscheck_request_for(
        building,
        tmp_path,
        rows=[source_row("item:one", "1", 250, poles=2, voltage=240, phase="single")],
    )
    crosscheck = crosscheck_panel_schedule(
        building,
        source_path=source,
        request=crosscheck_req,
        strict=False,
    )

    low_threshold = ReviewConfig(confidence_threshold=0.5)
    clean_inv = prepare_price_at_risk(building, config=low_threshold)
    clean_conductor = next(
        row for row in clean_inv["lines"]
        if "cond:circuit-a" in row["line"]["source_entity_ids"]
    )
    assert not any(
        item_id.startswith("review:crosscheck:") for item_id in clean_conductor["review_item_ids"]
    )
    panel_id = crosscheck["panel_id"]
    clean_panel = next(
        row for row in clean_inv["lines"]
        if panel_id in row["line"]["source_entity_ids"]
    )
    assert clean_panel["at_risk"] is False

    flagged_inv = prepare_price_at_risk(
        building,
        config=low_threshold,
        panel_schedule_crosschecks=[crosscheck],
    )
    flagged_panel = next(
        row for row in flagged_inv["lines"]
        if panel_id in row["line"]["source_entity_ids"]
    )
    assert flagged_panel["at_risk"] is True
    assert panel_id in flagged_panel["flagged_entity_ids"]
    assert any(
        item_id.startswith("review:crosscheck:") for item_id in flagged_panel["review_item_ids"]
    )
    flagged_conductor = next(
        row for row in flagged_inv["lines"]
        if "cond:circuit-a" in row["line"]["source_entity_ids"]
    )
    assert flagged_conductor["at_risk"] is True
    assert "circuit:a" in flagged_conductor["flagged_entity_ids"]
    assert any(item_id.startswith("review:crosscheck:") for item_id in flagged_conductor["review_item_ids"])

    request = {
        "version": flagged_inv["version"],
        "binding": flagged_inv["binding"],
        "currency": "USD",
        "entries": [
            {
                "line_id": row["line_id"],
                "line_sha256": row["line_sha256"],
                "disposition": "price",
                "unit": row["line"]["unit"],
                "unit_price_cents": 1000,
                "rate_reference": "cat-1",
                "rate_revision": "r1",
            }
            for row in flagged_inv["lines"]
        ],
    }
    report = price_takeoff_at_risk(
        building,
        config=low_threshold,
        request=request,
        strict=True,
        panel_schedule_crosschecks=[crosscheck],
    )
    assert flagged_conductor["line_id"] in report["priced_at_risk_line_ids"]
    assert report["priced_at_risk_cents"] > 0
    assert (
        validate_price_at_risk(
            building,
            config=low_threshold,
            request=request,
            report=report,
            panel_schedule_crosschecks=[crosscheck],
        )
        == report
    )

    with pytest.raises(ContractError, match="stale price at risk snapshot binding"):
        validate_price_at_risk(
            building,
            config=low_threshold,
            request=request,
            report=report,
        )


def test_unsure_level_and_host_mark_dependent_device_line_at_risk():
    from oabm.model import Polyline3D, Wall

    sure_prov = (Provenance(source_kind="pdf", source_id="synthetic-plan", page=1, confidence=0.95),)
    unsure_prov = (Provenance(source_kind="pdf", source_id="synthetic-plan", page=1, confidence=0.35),)
    sure_level = Level(id="level:sure", name="L1", elevation_m=0, confidence=0.95, provenance=sure_prov)
    unsure_level = Level(id="level:unsure", name="L2", elevation_m=3.0, confidence=0.35, provenance=unsure_prov)
    unsure_wall = Wall(
        id="wall:unsure",
        level_id=sure_level.id,
        centerline=Polyline3D(points=(Point3(x=0.0, y=0.0, z=0.0), Point3(x=4.0, y=0.0, z=0.0))),
        thickness_m=0.15,
        height_m=3.0,
        confidence=0.35,
        provenance=unsure_prov,
    )
    dev_sure = replace(device("device:sure-l1", "switch", 0, 0.95), level_id=sure_level.id)
    dev_unsure_level = replace(device("device:unsure-l2", "receptacle_duplex", 1, 0.95), level_id=unsure_level.id)
    dev_unsure_host = replace(
        device("device:unsure-host", "luminaire", 2, 0.95),
        level_id=sure_level.id,
        host_id=unsure_wall.id,
    )
    building = BuildingModel(
        model_id="model:shaping-level-host",
        levels=(sure_level, unsure_level),
        walls=(unsure_wall,),
        electrical_devices=(dev_sure, dev_unsure_level, dev_unsure_host),
    )

    inventory = prepare_price_at_risk(building, config=CONFIG)
    by_type = {row["line"]["item_type"]: row for row in inventory["lines"]}

    assert by_type["switch"]["at_risk"] is False
    assert by_type["receptacle_duplex"]["at_risk"] is True
    assert "level:unsure" in by_type["receptacle_duplex"]["flagged_entity_ids"]
    assert by_type["luminaire"]["at_risk"] is True
    assert "wall:unsure" in by_type["luminaire"]["flagged_entity_ids"]


def test_unsure_port_and_circuit_mark_connected_route_and_device_lines_at_risk():
    from oabm.model import Circuit, Conductor, ElectricalEquipment, Polyline3D, Port, Route, Vector3

    sure_prov = (Provenance(source_kind="pdf", source_id="synthetic-plan", page=1, confidence=0.95),)
    unsure_prov = (Provenance(source_kind="pdf", source_id="synthetic-plan", page=1, confidence=0.35),)
    panel = ElectricalEquipment(
        id="equip:panel-1",
        equipment_type="panelboard",
        name="LP-1",
        pose=Pose(position=Point3(x=0.0, y=0.0, z=1.5)),
        confidence=0.95,
        provenance=sure_prov,
    )
    receptacle = device("device:rec-1", "receptacle_duplex", 3.0, 0.95)
    source_port = Port(
        id="port:panel-1",
        owner_id=panel.id,
        domain="electrical",
        role="source",
        pose=Pose(position=Point3(x=0.0, y=0.0, z=1.5)),
        direction=Vector3(x=1.0, y=0.0, z=0.0),
        confidence=0.35,
        provenance=unsure_prov,
    )
    load_port = Port(
        id="port:rec-1",
        owner_id=receptacle.id,
        domain="electrical",
        role="load",
        pose=Pose(position=Point3(x=3.0, y=0.0, z=0.4)),
        direction=Vector3(x=-1.0, y=0.0, z=0.0),
        confidence=0.95,
        provenance=sure_prov,
    )
    route = Route(
        id="route:r1",
        route_type="conduit",
        start_port_id=source_port.id,
        end_port_id=load_port.id,
        centerline=Polyline3D(points=(Point3(x=0.0, y=0.0, z=1.5), Point3(x=3.0, y=0.0, z=0.4))),
        nominal_diameter_m=0.021,
        confidence=0.95,
        provenance=sure_prov,
    )
    circuit = Circuit(
        id="circuit:c1",
        name="LP-1-1",
        source_port_id=source_port.id,
        load_port_ids=(load_port.id,),
        circuit_number="1",
        route_ids=(route.id,),
        confidence=0.35,
        provenance=unsure_prov,
    )
    conductor = Conductor(
        id="cond:c1",
        circuit_id=circuit.id,
        role="hot",
        material="copper",
        size="12 AWG",
        count=2,
        insulation="THHN",
        route_ids=(route.id,),
        confidence=0.95,
        provenance=sure_prov,
    )
    building = BuildingModel(
        model_id="model:shaping-ports-circuits",
        electrical_equipment=(panel,),
        electrical_devices=(receptacle,),
        ports=(source_port, load_port),
        routes=(route,),
        circuits=(circuit,),
        conductors=(conductor,),
    )

    inventory = prepare_price_at_risk(building, config=CONFIG)
    by_entity = {
        entity_id: row
        for row in inventory["lines"]
        for entity_id in row["line"]["source_entity_ids"]
    }
    assert by_entity[panel.id]["at_risk"] is True
    assert source_port.id in by_entity[panel.id]["flagged_entity_ids"]
    assert by_entity[receptacle.id]["at_risk"] is True
    assert circuit.id in by_entity[receptacle.id]["flagged_entity_ids"]
    assert by_entity[route.id]["at_risk"] is True
    assert source_port.id in by_entity[route.id]["flagged_entity_ids"]
    assert circuit.id in by_entity[route.id]["flagged_entity_ids"]
    assert by_entity[conductor.id]["at_risk"] is True
    assert source_port.id in by_entity[conductor.id]["flagged_entity_ids"]
    assert circuit.id in by_entity[conductor.id]["flagged_entity_ids"]


def test_unresolved_raceway_and_box_selection_outcomes_mark_lines_at_risk():
    from oabm.model import (
        BoxSelectionOutcome,
        ElectricalEquipment,
        Polyline3D,
        Port,
        RacewaySelectionOutcome,
        Route,
        Vector3,
    )

    sure_prov = (Provenance(source_kind="pdf", source_id="synthetic-plan", page=1, confidence=0.95),)
    unsure_prov = (Provenance(source_kind="pdf", source_id="synthetic-plan", page=1, confidence=0.35),)
    panel = ElectricalEquipment(
        id="equip:panel-u",
        equipment_type="panelboard",
        name="LP-U",
        pose=Pose(position=Point3(x=0.0, y=0.0, z=1.5)),
        confidence=0.95,
        provenance=sure_prov,
    )
    receptacle = device("device:rec-unresolved-box", "receptacle_duplex", 2.0, 0.95)
    p1 = Port(
        id="port:u-src",
        owner_id=panel.id,
        domain="electrical",
        role="source",
        pose=Pose(position=Point3(x=0.0, y=0.0, z=1.5)),
        direction=Vector3(x=1.0, y=0.0, z=0.0),
        confidence=0.95,
        provenance=sure_prov,
    )
    p2 = Port(
        id="port:u-load",
        owner_id=receptacle.id,
        domain="electrical",
        role="load",
        pose=Pose(position=Point3(x=2.0, y=0.0, z=0.4)),
        direction=Vector3(x=-1.0, y=0.0, z=0.0),
        confidence=0.95,
        provenance=sure_prov,
    )
    route = Route(
        id="route:unresolved-raceway",
        route_type="conduit",
        start_port_id=p1.id,
        end_port_id=p2.id,
        centerline=Polyline3D(points=(Point3(x=0.0, y=0.0, z=1.5), Point3(x=2.0, y=0.0, z=0.4))),
        nominal_diameter_m=0.021,
        confidence=0.95,
        provenance=sure_prov,
    )
    raceway_outcome = RacewaySelectionOutcome(
        id="raceway-outcome:unresolved",
        intent_id="intent:raceway:1",
        route_id=route.id,
        status="unresolved",
        selected_selection_id=None,
        reason_codes=("no_qualifying_rule",),
        confidence=0.35,
        provenance=unsure_prov,
    )
    box_outcome = BoxSelectionOutcome(
        id="box-outcome:unresolved",
        intent_id="intent:box:1",
        occupant_ids=(receptacle.id,),
        status="unresolved",
        selected_box_id=None,
        reason_codes=("no_qualifying_rule",),
        confidence=0.35,
        provenance=unsure_prov,
    )
    building = BuildingModel(
        model_id="model:unresolved-outcomes",
        schema_version="1.2.0",
        electrical_equipment=(panel,),
        electrical_devices=(receptacle,),
        ports=(p1, p2),
        routes=(route,),
        raceway_selection_outcomes=(raceway_outcome,),
        box_selection_outcomes=(box_outcome,),
    )

    inventory = prepare_price_at_risk(building, config=CONFIG)
    by_entity = {
        entity_id: row
        for row in inventory["lines"]
        for entity_id in row["line"]["source_entity_ids"]
    }
    assert by_entity[route.id]["at_risk"] is True
    assert raceway_outcome.id in by_entity[route.id]["flagged_entity_ids"]
    assert by_entity[receptacle.id]["at_risk"] is True
    assert box_outcome.id in by_entity[receptacle.id]["flagged_entity_ids"]
