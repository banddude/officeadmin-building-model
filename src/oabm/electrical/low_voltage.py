"""Low-voltage, security, and fire-alarm system classification, cabling, and pathway scope."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from oabm.model import BuildingModel, ElectricalDevice, ElectricalEquipment

LOW_VOLTAGE_VERSION = "1.0.0"

LV_SYSTEM_DOMAINS: frozenset[str] = frozenset({
    "data",
    "telecom",
    "fire_alarm",
    "security",
    "access_control",
    "cctv",
    "av",
})

_DEVICE_TO_DOMAIN: dict[str, str] = {
    "data_jack": "data",
    "wap": "data",
    "telecom_outlet": "telecom",
    "smoke_detector": "fire_alarm",
    "heat_detector": "fire_alarm",
    "horn_strobe": "fire_alarm",
    "pull_station": "fire_alarm",
    "duct_detector": "fire_alarm",
    "card_reader": "access_control",
    "rex_sensor": "access_control",
    "door_contact": "security",
    "motion_sensor": "security",
    "camera": "cctv",
    "av_outlet": "av",
}

_HEADEND_TYPES: dict[str, str] = {
    "facp": "fire_alarm",
    "fire_alarm_panel": "fire_alarm",
    "idf_rack": "data",
    "mdf_rack": "data",
    "nvr": "cctv",
    "access_control_panel": "access_control",
    "security_panel": "security",
}


def classify_lv_domain(system: str | None, kind: str) -> str | None:
    if system and system.strip().lower() in LV_SYSTEM_DOMAINS:
        return system.strip().lower()
    k = kind.strip().lower()
    if k in _DEVICE_TO_DOMAIN:
        return _DEVICE_TO_DOMAIN[k]
    if k in _HEADEND_TYPES:
        return _HEADEND_TYPES[k]
    return None


def select_lv_cable_type(
    domain: str,
    *,
    is_plenum: bool = False,
    is_riser: bool = False,
    is_outdoor_wet: bool = False,
) -> str:
    """Choose cable jacket/type by LV system domain and installation rating."""
    if domain == "fire_alarm":
        if is_outdoor_wet:
            return "FPLR_wet_rated"
        return "FPLP" if is_plenum else "FPLR"
    if domain in ("data", "telecom"):
        if is_outdoor_wet:
            return "Cat6A_OSP"
        return "Cat6A_CMP" if is_plenum else ("Cat6A_CMR" if is_riser else "Cat6_CM")
    if domain in ("security", "access_control"):
        return "shielded_security_CMP" if is_plenum else "shielded_security_CMR"
    if domain == "cctv":
        return "Cat6_CMP_PoE" if is_plenum else "Cat6_CMR_PoE"
    return "av_shielded_CMP" if is_plenum else "av_shielded_CMR"


@dataclass(frozen=True)
class LvDeviceScopeItem:
    device_id: str
    device_type: str
    domain: str
    scope_mode: str  # "stub_up_only" | "full_cabling"
    pathway: str
    cable_type: str | None
    firestop_required: bool
    nfpa72_applicable: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "device_id": self.device_id,
            "device_type": self.device_type,
            "domain": self.domain,
            "scope_mode": self.scope_mode,
            "pathway": self.pathway,
            "cable_type": self.cable_type,
            "firestop_required": self.firestop_required,
            "nfpa72_applicable": self.nfpa72_applicable,
        }


@dataclass(frozen=True)
class LvHeadEndItem:
    equipment_id: str
    name: str
    equipment_type: str
    domain: str
    dedicated_power_required: bool
    nfpa72_applicable: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "equipment_id": self.equipment_id,
            "name": self.name,
            "equipment_type": self.equipment_type,
            "domain": self.domain,
            "dedicated_power_required": self.dedicated_power_required,
            "nfpa72_applicable": self.nfpa72_applicable,
        }


@dataclass(frozen=True)
class LowVoltagePlan:
    version: str
    model_id: str
    devices: tuple[LvDeviceScopeItem, ...]
    head_ends: tuple[LvHeadEndItem, ...]
    counts_by_domain: dict[str, int]
    firestop_penetration_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "model_id": self.model_id,
            "devices": [d.to_dict() for d in self.devices],
            "head_ends": [h.to_dict() for h in self.head_ends],
            "counts_by_domain": dict(self.counts_by_domain),
            "firestop_penetration_count": self.firestop_penetration_count,
        }


def derive_low_voltage_plan(
    model: BuildingModel,
    *,
    cabling_in_scope_domains: frozenset[str] = frozenset({"fire_alarm"}),
) -> LowVoltagePlan:
    """Derive LV/security/fire-alarm cabling, pathway, firestop, and head-end plan."""
    devices_out: list[LvDeviceScopeItem] = []
    head_ends_out: list[LvHeadEndItem] = []
    counts: dict[str, int] = {}
    firestop_count = 0

    for dev in model.electrical_devices:
        domain = classify_lv_domain(dev.system, dev.device_type)
        if not domain:
            continue
        counts[domain] = counts.get(domain, 0) + 1
        attrs = dev.attributes or {}
        is_plenum = bool(attrs.get("plenum_rated") or attrs.get("in_plenum"))
        is_riser = bool(attrs.get("riser"))
        is_wet = bool(attrs.get("outdoor") or attrs.get("wet_location"))
        firestop = bool(attrs.get("fire_rated_penetration"))
        if firestop:
            firestop_count += 1

        cabling_in_scope = bool(attrs.get("cabling_in_scope", domain in cabling_in_scope_domains))
        if domain in ("data", "telecom") and not cabling_in_scope:
            scope_mode = "stub_up_only"
            pathway = str(attrs.get("pathway") or "conduit_stub_up_to_ceiling")
            cable = None
        else:
            scope_mode = "full_cabling"
            pathway = str(
                attrs.get("pathway")
                or ("emt_conduit" if domain == "fire_alarm" else "j_hook_or_cable_tray")
            )
            cable = select_lv_cable_type(
                domain,
                is_plenum=is_plenum,
                is_riser=is_riser,
                is_outdoor_wet=is_wet,
            )

        devices_out.append(
            LvDeviceScopeItem(
                device_id=dev.id,
                device_type=dev.device_type,
                domain=domain,
                scope_mode=scope_mode,
                pathway=pathway,
                cable_type=cable,
                firestop_required=firestop,
                nfpa72_applicable=(domain == "fire_alarm"),
            )
        )

    for eq in model.electrical_equipment:
        domain = classify_lv_domain(eq.system, eq.equipment_type)
        if not domain:
            continue
        head_ends_out.append(
            LvHeadEndItem(
                equipment_id=eq.id,
                name=eq.name or eq.id,
                equipment_type=eq.equipment_type,
                domain=domain,
                dedicated_power_required=True,
                nfpa72_applicable=(domain == "fire_alarm"),
            )
        )

    return LowVoltagePlan(
        version=LOW_VOLTAGE_VERSION,
        model_id=model.model_id,
        devices=tuple(devices_out),
        head_ends=tuple(head_ends_out),
        counts_by_domain=dict(sorted(counts.items())),
        firestop_penetration_count=firestop_count,
    )
