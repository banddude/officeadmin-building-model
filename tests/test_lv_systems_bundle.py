"""Tests for unified LV, security, and fire-alarm bundle (#236)."""
from oabm.electrical.fire_alarm_sizing import BatteryCalcInput, NacCircuitInput
from oabm.electrical.lv_systems_bundle import build_lv_systems_bundle
from oabm.model import BuildingModel, ElectricalDevice, ElectricalEquipment, Point3, Pose


def test_lv_systems_bundle_takeoff_and_nfpa72():
    model = BuildingModel(
        model_id="lv-demo",
        electrical_equipment=[
            ElectricalEquipment(
                id="facp-1",
                name="FACP-1",
                equipment_type="facp",
                pose=Pose(position=Point3(x=0.0, y=0.0, z=1.5)),
            ),
            ElectricalEquipment(
                id="idf-1",
                name="IDF-1",
                equipment_type="idf_rack",
                pose=Pose(position=Point3(x=2.0, y=0.0, z=1.5)),
            ),
        ],
        electrical_devices=[
            ElectricalDevice(
                id="dj-1",
                device_type="data_jack",
                system="data",
                pose=Pose(position=Point3(x=4.0, y=1.0, z=0.45)),
                attributes={"fire_rated_penetration": True},
            ),
            ElectricalDevice(
                id="hs-1",
                device_type="horn_strobe",
                system="fire_alarm",
                pose=Pose(position=Point3(x=5.0, y=1.0, z=2.2)),
                attributes={"plenum_rated": True, "fire_rated_penetration": True},
            ),
            ElectricalDevice(
                id="cr-1",
                device_type="card_reader",
                system="access_control",
                pose=Pose(position=Point3(x=3.0, y=2.0, z=1.2)),
                attributes={"plenum_rated": True},
            ),
        ],
    )
    bundle = build_lv_systems_bundle(
        model,
        cabling_in_scope_domains=frozenset({"fire_alarm", "access_control"}),
        cable_tray_lf=40.0,
        nac_circuits=[NacCircuitInput("NAC-1", "14", 150.0, 1.8)],
        battery_input=BatteryCalcInput(standby_amps=0.35, alarm_amps=2.2),
    )
    assert bundle.plan.counts_by_domain["data"] == 1
    assert bundle.plan.counts_by_domain["fire_alarm"] == 1
    assert bundle.pathway_takeoff.conduit_stub_count >= 1
    assert bundle.pathway_takeoff.dedicated_power_circuits == 2
    assert bundle.pathway_takeoff.firestop_kit_count == 2
    assert "FPLP" in bundle.pathway_takeoff.cable_lf_by_type
    assert bundle.all_nac_compliant is True
    assert bundle.battery_result is not None and bundle.battery_result.recommended_battery_ah >= 12.0
    assert "# Low-Voltage, Security & Fire Alarm Summary" in bundle.to_markdown()
