"""Tests for model-derived install-height and lift/access analysis (#234)."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from oabm.labor import (
    ELEVATION_ACCESS_VERSION,
    analyze_install_heights,
)
from oabm.model import (
    BuildingModel,
    ContractError,
    ElectricalDevice,
    Point3,
    Pose,
    Provenance,
)

ROOT = Path(__file__).resolve().parents[1]


def _routed_garage() -> BuildingModel:
    return BuildingModel.load(ROOT / "fixtures" / "model" / "v1" / "garage-route.json")


def _device_at(identity: str, z_m: float) -> ElectricalDevice:
    return ElectricalDevice(
        id=identity,
        device_type="luminaire",
        pose=Pose(position=Point3(x=1.0, y=1.0, z=z_m)),
        confidence=0.95,
        provenance=(
            Provenance(
                source_kind="pdf",
                source_id="synthetic-highbay",
                page=1,
                confidence=0.95,
            ),
        ),
    )


def test_classifies_ground_ladder_scissor_and_boom_tiers() -> None:
    base = _routed_garage()
    model = replace(
        base,
        electrical_devices=(
            *base.electrical_devices,
            _device_at("device:ladder-light", 3.2),
            _device_at("device:scissor-light", 6.0),
            _device_at("device:boom-light", 9.5),
        ),
    )
    report = analyze_install_heights(
        model,
        site_conditions=["occupied_space", "prevailing_wage"],
        mobilizations=3,
    )
    assert report["version"] == ELEVATION_ACCESS_VERSION
    assert report["model_id"] == model.model_id
    assert len(report["model_sha256"]) == 64
    assert report["mobilizations"] == 3
    assert report["site_conditions"] == ["occupied_space", "prevailing_wage"]

    by_id = {row["entity_id"]: row for row in report["entities"]}
    assert by_id["device:ladder-light"]["equipment"] == "step_ladder"
    assert by_id["device:scissor-light"]["equipment"] == "scissor_lift"
    assert by_id["device:boom-light"]["equipment"] == "boom_lift"

    req_equip = {row["equipment"] for row in report["required_equipment"]}
    assert {"step_ladder", "scissor_lift", "boom_lift"}.issubset(req_equip)
    assert "none" not in req_equip


def test_custom_company_height_bands_and_validation() -> None:
    model = _routed_garage()
    custom_bands = [
        {"band_id": "low", "max_height_m": 1.0, "equipment": "none"},
        {"band_id": "lift", "max_height_m": None, "equipment": "scissor_lift"},
    ]
    report = analyze_install_heights(model, height_bands=custom_bands)
    assert [b["band_id"] for b in report["bands"]] == ["low", "lift"]

    with pytest.raises(ContractError):
        analyze_install_heights(model, mobilizations=0)
    with pytest.raises(ContractError):
        analyze_install_heights(model, site_conditions=["unknown_flag"])
    with pytest.raises(ContractError):
        analyze_install_heights(
            model,
            height_bands=[{"band_id": "only", "max_height_m": 3.0, "equipment": "none"}],
        )
    with pytest.raises(ContractError):
        analyze_install_heights(
            model,
            height_bands=[
                {"band_id": "a", "max_height_m": 4.0, "equipment": "none"},
                {"band_id": "b", "max_height_m": 3.0, "equipment": "step_ladder"},
                {"band_id": "c", "max_height_m": None, "equipment": "scissor_lift"},
            ],
        )
