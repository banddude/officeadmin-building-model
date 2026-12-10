"""Unit tests for Title 24 LPD lighting check report."""
from __future__ import annotations

from oabm.model import (
    BuildingModel,
    ElectricalDevice,
    Level,
    Point3,
    Polygon3D,
    Pose,
    Space,
)
from oabm.reports.title24_lighting import (
    TITLE24_LIGHTING_VERSION,
    derive_title24_lighting_report,
)


def _rect(w: float, d: float, z: float = 0.0) -> Polygon3D:
    return Polygon3D(points=(
        Point3(x=0.0, y=0.0, z=z),
        Point3(x=w, y=0.0, z=z),
        Point3(x=w, y=d, z=z),
        Point3(x=0.0, y=d, z=z),
    ))


def _make_model(devices: tuple[ElectricalDevice, ...]) -> BuildingModel:
    return BuildingModel(
        model_id="t24-demo",
        levels=(Level(id="lvl:1", name="Level 1", elevation_m=0.0),),
        spaces=(
            Space(
                id="space:office-1",
                name="Open Office",
                level_id="lvl:1",
                footprint=_rect(10.0, 10.0),  # 100 m^2 = 1076.39 ft^2
                height_m=3.0,
                usage="office",
            ),
        ),
        electrical_devices=devices,
    )


def test_title24_lighting_pass_and_fixture_schedule():
    devices = (
        ElectricalDevice(
            id="dev:l1",
            device_type="troffer",
            pose=Pose(position=Point3(x=2.0, y=2.0, z=2.8)),
            level_id="lvl:1",
            space_id="space:office-1",
            system="lighting",
            attributes={"wattage_w": 36.0, "fixture_type": "A1"},
        ),
        ElectricalDevice(
            id="dev:l2",
            device_type="troffer",
            pose=Pose(position=Point3(x=6.0, y=2.0, z=2.8)),
            level_id="lvl:1",
            space_id="space:office-1",
            system="lighting",
            attributes={"wattage_w": 36.0, "fixture_type": "A1"},
        ),
        ElectricalDevice(
            id="dev:r1",
            device_type="receptacle",
            pose=Pose(position=Point3(x=1.0, y=0.0, z=0.45)),
            level_id="lvl:1",
            space_id="space:office-1",
            system="power",
            attributes={"load_va": 180.0},
        ),
    )
    report = derive_title24_lighting_report(_make_model(devices))
    assert report.version == TITLE24_LIGHTING_VERSION
    assert report.overall_status == "pass"
    assert report.total_connected_watts == 72.0
    assert report.fixture_schedule_counts == {"A1": 2}
    assert report.spaces[0].status == "pass"
    assert report.spaces[0].margin_watts > 0
    assert report.to_dict()["overall_status"] == "pass"


def test_title24_lighting_fail_with_custom_allowance():
    devices = (
        ElectricalDevice(
            id="dev:l1",
            device_type="high_bay",
            pose=Pose(position=Point3(x=5.0, y=5.0, z=2.8)),
            level_id="lvl:1",
            space_id="space:office-1",
            attributes={"wattage_w": 800.0, "fixture_type": "HB"},
        ),
    )
    report = derive_title24_lighting_report(
        _make_model(devices),
        lpd_allowances_w_per_sqft={"office": 0.50},
    )
    assert report.overall_status == "fail"
    assert report.spaces[0].status == "fail"
    assert report.spaces[0].allowed_lpd_w_per_sqft == 0.50
    assert report.spaces[0].margin_watts < 0


def test_title24_lighting_incomplete_missing_watts_and_excludes_demo():
    devices = (
        ElectricalDevice(
            id="dev:l-missing",
            device_type="downlight",
            pose=Pose(position=Point3(x=2.0, y=2.0, z=2.8)),
            level_id="lvl:1",
            space_id="space:office-1",
            attributes={"fixture_type": "D1"},
        ),
        ElectricalDevice(
            id="dev:l-demo",
            device_type="troffer",
            pose=Pose(position=Point3(x=4.0, y=4.0, z=2.8)),
            level_id="lvl:1",
            space_id="space:office-1",
            attributes={"wattage_w": 90.0, "scope_status": "removed"},
        ),
    )
    report = derive_title24_lighting_report(_make_model(devices))
    assert report.overall_status == "incomplete"
    assert report.missing_wattage_device_ids == ("dev:l-missing",)
    assert report.excluded_demo_luminaire_ids == ("dev:l-demo",)
    assert report.total_connected_watts == 0.0
    assert report.spaces[0].status == "incomplete"
