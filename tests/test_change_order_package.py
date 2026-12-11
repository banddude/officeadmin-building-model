"""Tests for unified revision comparison and change-order package (#235)."""
from oabm.model import BuildingModel, ElectricalDevice, Point3, Pose
from oabm.reports.change_order_package import build_change_order_package


def test_change_order_package_net_deltas_no_double_counting():
    orig_dev = ElectricalDevice(id="r-1", device_type="duplex_receptacle", pose=Pose(position=Point3(x=1.0, y=0.0, z=0.45)))
    removed_dev = ElectricalDevice(id="r-2", device_type="duplex_receptacle", pose=Pose(position=Point3(x=2.0, y=0.0, z=0.45)))
    added_dev = ElectricalDevice(id="sw-1", device_type="single_pole_switch", pose=Pose(position=Point3(x=3.0, y=0.0, z=1.2)))

    base = BuildingModel(model_id="job-101", electrical_devices=[orig_dev, removed_dev])
    revised = BuildingModel(model_id="job-101", electrical_devices=[orig_dev, added_dev])

    pkg = build_change_order_package(base, revised)
    assert pkg.has_changes is True
    assert pkg.added_entity_ids == ("sw-1",)
    assert pkg.removed_entity_ids == ("r-2",)
    assert "r-1" not in pkg.added_entity_ids and "r-1" not in pkg.removed_entity_ids
    assert any(a.delta_quantity == 1.0 for a in pkg.additions)
    assert any(d.delta_quantity == -1.0 for d in pkg.deletions)
    assert pkg.to_dict()["original_scope_double_counted"] is False
    assert "# Revision Comparison & Change Order" in pkg.to_markdown()
