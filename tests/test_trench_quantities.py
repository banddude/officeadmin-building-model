"""Tests for model-derived underground trench and restoration quantities (#230)."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from oabm.model import BuildingModel, ContractError
from oabm.reports.trench_quantities import (
    TRENCH_QUANTITIES_VERSION,
    derive_trench_quantities,
)

ROOT = Path(__file__).resolve().parents[1]


def _routed_garage() -> BuildingModel:
    return BuildingModel.load(ROOT / "fixtures" / "model" / "v1" / "garage-route.json")


def test_single_hardscape_trench_computes_cut_bedding_sawcut_and_restoration() -> None:
    model = _routed_garage()
    route = model.routes[0]

    report = derive_trench_quantities(
        model,
        trench_specs=[
            {
                "route_id": route.id,
                "width_m": 0.45,
                "depth_m": 0.75,
                "bedding_depth_m": 0.15,
                "surface_type": "asphalt",
                "dig_method": "machine",
                "swell_factor": 1.25,
            }
        ],
    )
    assert report["version"] == TRENCH_QUANTITIES_VERSION
    assert report["model_id"] == model.model_id
    assert len(report["model_sha256"]) == 64
    assert len(report["trenches"]) == 1

    trench = report["trenches"][0]
    length = trench["length_m"]
    assert length > 0
    assert trench["cut_volume_m3"] == pytest.approx(round(length * 0.45 * 0.75, 4), abs=1e-3)
    assert trench["bedding_volume_m3"] == pytest.approx(round(length * 0.45 * 0.15, 4), abs=1e-3)
    assert trench["saw_cut_length_m"] == pytest.approx(round(2.0 * length, 4), abs=1e-3)
    assert trench["warning_tape_length_m"] == pytest.approx(length, abs=1e-4)
    assert report["totals"]["restoration_area_m2_by_surface"]["asphalt"] == pytest.approx(
        trench["restoration_area_m2"], abs=1e-4
    )


def test_shared_trench_deduplicates_excavation_for_multiple_routes() -> None:
    base = _routed_garage()
    r1 = base.routes[0]
    r2 = replace(r1, id="route:evse-parallel", fitting_ids=())
    model = replace(base, routes=(r1, r2))

    report = derive_trench_quantities(
        model,
        trench_specs=[
            {
                "route_id": r1.id,
                "width_m": 0.5,
                "depth_m": 0.6,
                "surface_type": "soil",
                "shared_trench_id": "main-feeder",
            },
            {
                "route_id": r2.id,
                "width_m": 0.6,
                "depth_m": 0.6,
                "surface_type": "soil",
                "shared_trench_id": "main-feeder",
            },
        ],
    )
    assert report["totals"]["trench_count"] == 1
    trench = report["trenches"][0]
    assert trench["shared"] is True
    assert trench["route_ids"] == sorted([r1.id, r2.id])
    assert trench["width_m"] == 0.6
    assert trench["saw_cut_length_m"] == 0.0


def test_invalid_trench_specs_fail_closed() -> None:
    model = _routed_garage()
    rid = model.routes[0].id

    with pytest.raises(ContractError):
        derive_trench_quantities(model, trench_specs=[])
    with pytest.raises(ContractError):
        derive_trench_quantities(
            model,
            trench_specs=[{"route_id": "route:missing", "width_m": 0.4, "depth_m": 0.6, "surface_type": "soil"}],
        )
    with pytest.raises(ContractError):
        derive_trench_quantities(
            model,
            trench_specs=[
                {"route_id": rid, "width_m": 0.4, "depth_m": 0.5, "bedding_depth_m": 0.6, "surface_type": "soil"}
            ],
        )
    with pytest.raises(ContractError):
        derive_trench_quantities(
            model,
            trench_specs=[{"route_id": rid, "width_m": 0.4, "depth_m": 0.5, "surface_type": "lava"}],
        )
